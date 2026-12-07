"""Comprehensive unit & integration tests for Slavik v9.0 Root-Cause Upgrades (Waves 0–5)."""
from __future__ import annotations

import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database, _serialize_steps_json
from slavik_bot.diagnostics import compute_next_recurrence, parse_natural_when
from slavik_bot.harness import TurnLedger, default_before_tool_registry
from slavik_bot.llm import LLMClient, is_stt_refusal
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine.engine import AuthorityTier, MemoryEngine
from slavik_bot.persona import AUTONOMOUS_SKILLS_RULES, SLAVIK_DEEP_PROMPT
from slavik_bot.pricing import evaluate_turn_anomalies
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.quotas import QuotaManager
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.telemetry_analytics import compute_benchmark_payload, take_benchmark_snapshot
from slavik_bot.tg_client import SlavikUserbot, _classify_feedback_sentiment
from slavik_bot.time_parser import parse_natural_when as tp_parse_natural_when
from slavik_bot.tool_domains.analytics import compile_term_pattern, run_chat_analytics
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

TZ_LOCAL = timezone(timedelta(hours=5))


# ---------------------------------------------------------------------------
# Wave 1: Observability, Structural steps_json, STT Guard, Delivery Hygiene
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w1_global_snapshot_normalizes_chat_id_zero_and_excludes_art_bg():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "w1.db")
        await db.connect()
        try:
            cid = -100123456
            await db.upsert_chat(cid, "LiveGroup", "", "supergroup")
            # 1 real LLM turn + 1 background art delivery trace
            await db.save_turn_trace(
                chat_id=cid, user_id=42, trigger_msg_id=101,
                model="opencode-go/deepseek-v4.1-flash",
                steps=[{"tool": "chat_analytics", "args": "{}", "out": "ok", "ok": True, "ms": 40}],
                prompt_tokens=8000, cached_tokens=7200, completion_tokens=180,
                total_ms=2800, llm_ms=2600, tools_ms=40, recall_ms=14,
                llm_rounds=1, tool_calls_count=1, final_text="Отличный ответ по делу",
                trigger_kind="direct", turn_id="t_real_1",
            )
            await db.save_turn_trace(
                chat_id=cid, user_id=42, trigger_msg_id=102,
                model="gpt-image-2.6", steps=[], prompt_tokens=0, cached_tokens=0,
                completion_tokens=0, total_ms=19000, llm_ms=0, tools_ms=0,
                trigger_kind="art_bg", turn_id="art_bg_1",
            )
            # Passing chat_id=0 MUST normalize to global (None), NOT filter WHERE chat_id=0!
            snap = await take_benchmark_snapshot(db, chat_id=0, window_hours=24, note="test_global")
            assert snap["turns_count"] == 1, f"Expected 1 real LLM turn (excluding art_bg), got {snap}"
            bench = await compute_benchmark_payload(db, chat_id=0, hours=24)
            core = next(s for s in bench["subsystems"] if s["key"] == "core_llm")
            assert core["metrics"]["turns"] == 1
        finally:
            await db.close()


def test_w1_steps_json_never_corrupts_on_huge_trace_and_token_burn_calibrated():
    huge_steps = [
        {"tool": f"tool_{i}", "args": "a" * 3000, "args_obj": {"blob": "b" * 2000}, "out": "c" * 5000, "ok": True, "ms": 99}
        for i in range(45)
    ]
    serialized = _serialize_steps_json(huge_steps, max_chars=24000)
    assert len(serialized) <= 24000
    parsed = json.loads(serialized)
    assert isinstance(parsed, list) and len(parsed) == 45

    # Heavily cached 22k prompt (92% cache hit) should NOT trigger false token_burn!
    flags_cached, asc_cached, eff_cached = evaluate_turn_anomalies(
        prompt_tokens=22000, cached_tokens=20240, completion_tokens=220,
        total_ms=3400, llm_ms=3300, tools_ms=0, recall_ms=18,
        llm_rounds=1, tool_calls_count=0, final_text_len=160,
    )
    assert "token_burn" not in flags_cached
    assert asc_cached == 0
    assert eff_cached["effective_tokens"] < 5000

    # Uncached 30k prompt burn STILL triggers token_burn!
    flags_burn, asc_burn, _ = evaluate_turn_anomalies(
        prompt_tokens=30000, cached_tokens=1000, completion_tokens=400,
        total_ms=15000, llm_ms=14000, tools_ms=0, recall_ms=15,
        llm_rounds=3, tool_calls_count=2, final_text_len=100,
    )
    assert "token_burn" in flags_burn and asc_burn >= 15


def test_w1_stt_refusal_clean_backticks_caption_dedup_and_sentiment():
    # STT refusal detection
    assert is_stt_refusal("Для того чтобы я мог расшифровать голосовое сообщение, пожалуйста, прикрепите аудиофайл.")
    assert is_stt_refusal("Please attach an audio file to transcribe.")
    assert not is_stt_refusal("Да, слушай, завтра вечером пойдём катать в мафию")

    # Empty backtick suppression (#13784 fix)
    assert SlavikUserbot._clean_final_text("``") == ""
    assert SlavikUserbot._clean_final_text("```  `") == ""
    assert SlavikUserbot._clean_final_text("Норм ответ") == "Норм ответ"

    # Paraphrased post-media caption suppression
    assert SlavikUserbot._should_suppress_post_reply(
        "Вот свежий график активности чата за семь дней, лидером стал Аргон",
        ["Свежий график активности чата за семь дней, лидером вышел Аргон"],
        sent_media=True,
    )
    assert not SlavikUserbot._should_suppress_post_reply(
        "Кстати, завтра могу ещё по ночным часам отдельно посчитать",
        ["Свежий график активности чата за семь дней"],
        sent_media=True,
    )

    # Observability-only sentiment classifier
    assert _classify_feedback_sentiment("иди нахуй заебал не пиши сюда") == "negative"
    assert _classify_feedback_sentiment("хахах имба, спасибо бро круто сделал") == "positive"
    assert _classify_feedback_sentiment("а какая там версия была", default="neutral") == "neutral"


@pytest.mark.asyncio
async def test_w1_direct_gemini_stt_preferred_over_proxy():
    st = Settings(
        google_genai_api_keys=("fake_key_1",),
        cliproxy_api_key="fake_proxy",
        cliproxy_base_url="http://127.0.0.1:1/v1",
    )
    llm = LLMClient(st)
    called: list[str] = []

    async def _fake_direct(audio_bytes, *, mime_type="audio/ogg", timeout=45.0):
        called.append("direct")
        return "Привет от прямого Гемини"

    llm._transcribe_gemini_direct = _fake_direct  # type: ignore
    try:
        out = await llm.transcribe_audio(b"OGG_FAKE_BYTES")
        assert out == "Привет от прямого Гемини"
        assert called == ["direct"]
    finally:
        await llm.close()


# ---------------------------------------------------------------------------
# Wave 2: Active Memory Agency, <50ms Recall SLA on 1500+ items, Dedup, S2 Scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w2_active_memory_agency_prompt_shown_refs_merge_resolve_portrait():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "w2.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cid = -100555222
            await db.upsert_chat(cid, "AgencyChat", "", "supergroup")

            # Seed fact + duplicate + open_loop + off-topic code experience
            f1 = await eng.upsert_memory_item(
                chat_id=cid, family="atomic", kind="fact", subject_user_id=77,
                statement="Алекс собирает мини-ПК на процессоре Ryzen для дома",
                associative_cues=["алекс", "ryzen", "мини-пк"],
                authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="peer_report",
            )
            # Near-duplicate MUST be caught at write time!
            f1_dup = await eng.upsert_memory_item(
                chat_id=cid, family="atomic", kind="fact", subject_user_id=77,
                statement="Алекс собирает мини-ПК на процессоре Ryzen для дома!",
                associative_cues=["комп"],
                authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="peer_report",
            )
            assert f1_dup.get("deduped") is True and int(f1_dup["id"]) == int(f1["id"])

            ol = await eng.upsert_memory_item(
                chat_id=cid, family="atomic", kind="open_loop",
                statement="Скинуть ссылку на билд завтра",
                authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION), provenance="self_asserted",
            )
            # Code-specific experience lesson should NOT pollute casual non-code banter
            await eng.upsert_memory_item(
                chat_id=cid, family="experience", kind="lesson",
                statement="В python_repl при рендере графиков matplotlib избегай KeyError на DataFrame",
                associative_cues=["python_repl", "matplotlib", "график", "алекс"],
                authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="inferred",
            )

            s1 = await eng.recall_system1(
                chat_id=cid, query="как там у Алекса мини-ПК на Ryzen?", sender_id=77, focused_user_ids=[77]
            )
            assert f"M-{f1['id']} v1" in s1.rendered_dynamic_block
            assert f"O-{ol['id']} v1" in s1.rendered_dynamic_block
            assert f"M-{f1['id']}" in s1.shown_refs
            assert f"O-{ol['id']}" in s1.shown_refs
            assert not any("matplotlib" in x["statement"].lower() for x in s1.facts_situations)

            # Prompt-shown refs unlock 1-step memory_change(supersede/merge) via Read-Before-Write hook!
            ledger = TurnLedger()
            for sr in s1.shown_refs:
                ledger.prompt_shown_refs.add(sr)
            hooks = default_before_tool_registry()
            assert hooks.check("memory_change", {"ref": f"M-{f1['id']}", "op": "supersede", "statement": "new"}, ledger) is None
            assert hooks.check("memory_change", {"ref": "M-999999", "op": "supersede", "statement": "new"}, ledger) is not None

            # Test remember(kind="portrait_note") + memory_change(resolve_loop) via ToolExecutor
            settings = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=Path(td) / "w2.db")
            ctx = ToolContext(
                client=SimpleNamespace(), db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
                quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(),
                fish=SimpleNamespace(), sandbox=SandboxManager(Path(td), Path(__file__)),
                settings=settings, chat={"chat_id": cid}, chat_id=cid, msg_id=10,
                sender_id=77, sender_name="Алекс", memory_engine=eng, is_owner_verified=True,
                ledger=ledger,
            )
            ex = ToolExecutor(ctx)
            p_out = json.loads(await ex.execute("remember", {"statement": "Любит короткие сухие ответы без воды", "kind": "portrait_note"}))
            assert p_out.get("ok") is True
            port = await eng.get_user_portrait(cid, 77)
            assert port and "короткие сухие ответы" in port["dynamic_note"]

            ol_out = json.loads(await ex.execute("memory_change", {"ref": f"O-{ol['id']}", "op": "resolve_loop"}))
            assert ol_out.get("ok") is True and ol_out.get("status") == "resolved"
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_w2_recall_system1_sla_under_50ms_on_large_corpus():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "sla.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cid = -100777888
            await db.upsert_chat(cid, "BigChat", "", "supergroup")
            now = time.time()
            # Bulk insert 1,400 items directly to simulate Toster Script's scale
            async with db._write_lock:
                rows = [
                    (
                        f"atomic:{cid}:s{i}", cid, cid, "chat", "federated", "atomic", "fact",
                        1000 + (i % 50), "", f"Участник {i % 50} обсуждал тему номер {i} и квантовый кофе {i}",
                        f"тема{i} | кофе{i}", "inferred", 1, "active", 0.7, 5, 0,
                        now - i, now - i, now - i, now - i, now - i, now - i, 1,
                    )
                    for i in range(1400)
                ]
                await eng.conn.executemany(
                    """INSERT INTO memory_items(
                         series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope, family, kind,
                         subject_user_id, slot_key, statement, associative_cues, provenance, authority_tier, status,
                         confidence, salience, pinned, authored_at, valid_from, recorded_at, modified_at,
                         last_confirmed_at, last_verified_use_at, version_num
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    rows,
                )
                await eng.conn.commit()
            await eng.upsert_memory_item(
                chat_id=cid, family="atomic", kind="fact", subject_user_id=501,
                statement="Кира делает плагины для Blender на Python",
                associative_cues=["кира", "blender", "плагины"],
                authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION), provenance="self_confirmed",
            )
            # Warm-up builds null calibration once
            await eng.recall_system1(chat_id=cid, query="Blender плагины Киры", sender_id=501)
            # Simulate a background write bumping corpus_rev by 1 (previously caused 250ms recalibration!)
            await eng.upsert_memory_item(
                chat_id=cid, family="atomic", kind="fact", subject_user_id=502,
                statement="Дима переехал на Wayland в Fedora",
                associative_cues=["дима", "wayland", "fedora"],
                authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="inferred",
            )
            s_hot = await eng.recall_system1(chat_id=cid, query="Blender плагины Киры", sender_id=501)
            assert s_hot.elapsed_ms < 50.0, f"Expected cached recall_system1 <50ms on 1400+ items, got {s_hot.elapsed_ms:.2f}ms"
            assert any("blender" in x["statement"].lower() for x in s_hot.facts_situations)
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_w2_memory_s2_wraps_telemetry_scope_and_splits_system_prompt():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "s2.db")
        await db.connect()
        try:
            cid = -100333444
            await db.upsert_chat(cid, "S2Chat", "", "supergroup")
            now = time.time()
            for i in range(1, 7):
                await db.save_message(cid, i, 42, "Вася", "vasya", None, f"Сегодня собираю игру на Godot шаг {i}", ts=now - (10 - i))

            captured_calls: list[dict] = []

            class _SpyLLM:
                async def chat_complete(self, messages, **kw):
                    from slavik_bot.telemetry import _CV_CHAT_ID
                    captured_calls.append({"messages": messages, "scope": {"chat_id": _CV_CHAT_ID.get()}})
                    return {"content": '["Делает игру на Godot"]', "prompt_tokens": 100, "completion_tokens": 20, "latency_ms": 50}

            eng = MemoryEngine(db)
            await eng.ensure_schema()
            mm = MemoryManager(db, _SpyLLM(), memory_engine=eng)  # type: ignore
            ok = await mm.maybe_update_user_facts(cid, 42, "Вася", "vasya", force=True)
            assert ok is True
            assert len(captured_calls) == 1
            assert captured_calls[0]["scope"]["chat_id"] == cid
            assert captured_calls[0]["messages"][0]["role"] == "system"
            assert captured_calls[0]["messages"][1]["role"] == "user"
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Wave 3: chat_analytics (exact Gemma vs Gemini separation), Delta Backfill, Vision media_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w3_chat_analytics_separates_gemma_vs_gemini_and_builds_user_profile():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "an.db")
        await db.connect()
        try:
            cid = -1002567687026
            await db.upsert_chat(cid, "Тостер Скрипт", "TosterScriptChat", "supergroup")
            now = time.time()
            await db.save_message(cid, 1, 10, "Алиса", "alice", None, "Гемма вчера круто сыграла в мафию!", ts=now - 3600)
            await db.save_message(cid, 2, 10, "Алиса", "alice", 1, "А ещё Гемму снова слили первой ахахах?", ts=now - 3500)
            await db.save_message(cid, 3, 20, "Боб", "bob", 2, "Гемини сегодня вообще всех переиграл", ts=now - 3400)
            await db.save_message(cid, 4, 10, "Алиса", "alice", 3, "Не путай Геммы и Гемини, это разные персонажи!", ts=now - 3300)

            res_chat = await run_chat_analytics(db, cid, chat_title="Тостер Скрипт", terms=["Гемма", "Гемини"])
            assert res_chat["ok"] is True
            assert res_chat["total_messages"] == 4
            assert res_chat["term_counts"]["Гемма"]["occurrences"] == 3
            assert res_chat["term_counts"]["Гемини"]["occurrences"] == 2

            res_user = await run_chat_analytics(
                db, cid, chat_title="Тостер Скрипт", target_user="Алиса", resolved_user=(10, "Алиса", "alice"),
                terms=["Гемма", "Гемини"],
            )
            assert res_user["mode"] == "user_profile"
            assert res_user["user"]["messages"] == 3
            assert res_user["term_counts"]["Гемма"]["occurrences"] == 3
            assert res_user["term_counts"]["Гемини"]["occurrences"] == 1
            assert res_user["social_graph"]["replies_to_top"][0]["user"].startswith("Боб")
            assert res_user["social_graph"]["replied_by_top"][0]["user"].startswith("Боб")
            assert len(res_user["sample_quotes"]) >= 2
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_w3_chat_inspect_image_media_id_and_no_chart_boilerplate():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "vis.db")
        await db.connect()
        try:
            cid = -1009911
            await db.upsert_chat(cid, "VisChat", "", "supergroup")
            img_path = Path(td) / "gemma.png"
            # Minimal valid PNG header bytes
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
            vid = await db.save_media_item(
                chat_id=cid, source_msg_id=0, title="Гемма реф", tags="гемма", note="",
                vision_desc="Рыжая девушка", media_kind="photo", file_path=str(img_path),
                mime_type="image/png", added_by=10,
            )
            seen_prompts: list[str] = []

            class _FakeVisLLM:
                async def vision_describe(self, raw, **kw):
                    seen_prompts.append(kw.get("prompt", ""))
                    return "Рыжая девушка-почтальон в кепке."

            class _EmptyClient:
                async def get_messages(self, *a, **kw):
                    return None

            settings = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=Path(td) / "vis.db")
            ctx = ToolContext(
                client=_EmptyClient(), db=db, llm=_FakeVisLLM(), memory=SimpleNamespace(),
                quotas=QuotaManager(db, 1529155574), sender=SimpleNamespace(), art=SimpleNamespace(),
                fish=SimpleNamespace(), sandbox=SandboxManager(Path(td), Path(__file__)),
                settings=settings, chat={"chat_id": cid, "strict_hard_limits": 1}, chat_id=cid, msg_id=1,
                sender_id=10, sender_name="User",
            )
            ex = ToolExecutor(ctx)
            # 1. Explicit media_id works cleanly and omits chart boilerplate on character inspection
            out1 = await ex.execute("chat_inspect_image", {"media_id": vid, "question": "Опиши внешность персонажа"})
            assert "Рыжая девушка-почтальон" in out1
            assert "радар-чарт" not in seen_prompts[-1]

            # 2. Passing vault ID into message_id auto-disambiguates gracefully!
            out2 = await ex.execute("chat_inspect_image", {"message_id": vid, "question": "Какие цифры на графике?"})
            assert f"media_id={vid}" in out2
            assert "радар-чарт" in seen_prompts[-1]
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Wave 4 & 5: Speaker Separation, Compact Schemas, Time Parser & Modular Facade
# ---------------------------------------------------------------------------


def test_w4_w5_speaker_separation_compact_schemas_and_time_parser():
    # Compact schemas with all 53 orthogonal tools
    names = [t["function"]["name"] for t in TOOL_SCHEMAS]
    assert len(names) == 54 and "chat_analytics" in names and "chat_sql" in names and "live_quote" in names and "chat_info" in names and "inspect_video" in names and "video_director" in names
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 32000
    assert ToolExecutor.is_read_only_call("chat_analytics", {}) is True

    # Persona has active memory + deep fact-checking + no tech-support loop
    assert "memory_change" in AUTONOMOUS_SKILLS_RULES
    assert "chat_analytics" in AUTONOMOUS_SKILLS_RULES
    assert "Глубокий фактчекинг" in SLAVIK_DEEP_PROMPT
    assert "техподдержки" in SLAVIK_DEEP_PROMPT

    # Prompt assembler separates other speakers in thread from current speaker
    now = time.time()
    recent = [
        {"msg_id": 100, "sender_id": 1, "sender_name": "Nayne Blackfield", "text": "Делаю свою инди-игру", "is_bot": 0, "ts": now - 30},
        {"msg_id": 101, "sender_id": 2, "sender_name": "один раз", "text": "Мне просто надо поставить винду", "is_bot": 0, "ts": now - 5},
    ]
    asm = assemble_chat_messages(
        static_sys="sys", dyn_ctx="ctx", recent_msgs=recent,
        sender_name="один раз", msg_id=101, trigger_text="Мне просто надо поставить винду",
    )
    tail_content = asm.messages[-1]["content"]
    assert "Nayne Blackfield" in tail_content and "различай, кому принадлежат их реплики" in tail_content

    # Time parser cleanly extracted into slavik_bot.time_parser and re-exported in diagnostics
    assert parse_natural_when is tp_parse_natural_when
    ts_p, rec_p, _ = parse_natural_when("через 30 минут", now_loc=datetime(2026, 12, 3, 12, 0, tzinfo=TZ_LOCAL))
    assert abs(ts_p - datetime(2026, 12, 3, 12, 30, tzinfo=TZ_LOCAL).timestamp()) < 2.0
    assert rec_p == ""
    assert compute_next_recurrence(ts_p, "daily") is not None


@pytest.mark.asyncio
async def test_w5_evolution_scoring_and_clean_panel_without_action_plans():
    from pathlib import Path
    from slavik_bot.evolution_scoring import PILLAR_SPECS, compute_evolution_payload, inspect_codebase_architecture
    from slavik_bot.omni_polygon import POLYGON_CASES, list_polygon_cases, record_polygon_verdict

    assert sum(p["max"] for p in PILLAR_SPECS) == 100.0
    assert [p["key"] for p in PILLAR_SPECS] == [
        "examiner_quality",
        "benchmarks_exams",
        "memory_search",
        "architecture",
        "efficiency_ops",
    ]

    # Real codebase architecture scan detects monoliths honestly (zero free 15/15)
    arch = inspect_codebase_architecture()
    assert 0.0 < arch["score"] < 15.0
    assert arch["monoliths"] and arch["monolith_penalty"] > 0.0

    # Without polygon run & with 67/100 AI Examiner score, overall is honestly well below 80 (not inflated to 95!)
    base = compute_evolution_payload(
        latest_eval={"status": "done", "overall_score": 100.0},
        latest_review={"overall_score": 67.0, "bot_version": "old"},
    )
    assert len(base["points"]) >= 12
    assert base["first_version"] == "v2.1"
    assert 45.0 <= base["current"]["score"] <= 75.0
    assert base["current"]["pillars"]["examiner_quality"] == 20.1
    assert base["current"]["pillars"]["benchmarks_exams"] == 10.0  # 0/15 without polygon!

    # Passing Omni AI Polygon + higher AI Examiner score genuinely raises score
    upgraded = compute_evolution_payload(
        latest_eval={"status": "done", "overall_score": 100.0},
        latest_polygon_eval={"status": "done", "overall_score": 88.0},
        latest_review={"overall_score": 86.0, "bot_version": "cur"},
    )
    assert upgraded["current"]["score"] > base["current"]["score"] + 15.0
    assert upgraded["current"]["pillars"]["benchmarks_exams"] > 22.0

    # Async generate_art short confirmation no longer triggers false heavy_tools_short_reply
    art_flags, _, _ = evaluate_turn_anomalies(
        tool_names=["find_chat_references", "chat_inspect_image", "generate_art"],
        tool_calls_count=3,
        prompt_tokens=10_000,
        cached_tokens=8_000,
        completion_tokens=40,
        total_ms=12_000,
        final_text_len=24,
        llm_rounds=2,
        sent_media_or_voice=False,
    )
    assert "heavy_tools_short_reply" not in art_flags

    # Omni AI Polygon has 24 cases across Tiers A (10), B (7), C (7) and persists cleanly to eval_runs
    assert len(POLYGON_CASES) == 24
    assert len(list_polygon_cases("A")) == 10
    assert len(list_polygon_cases("B")) == 7
    assert len(list_polygon_cases("C")) == 7
    assert len({c["case_id"] for c in POLYGON_CASES}) == 24

    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "poly.db")
        await db.connect()
        try:
            saved = await record_polygon_verdict(
                db,
                case_results=[
                    {"case_id": "poly_a01_susya_provenance", "passed": True, "score": 100.0},
                    {"case_id": "poly_c02_epistemic_calibration_triad", "passed": False, "score": 40.0, "error": "invented pg 19.4"},
                ],
                examiner="antigravity",
                drop_snapshot=False,
            )
            assert saved["mode"] == "polygon"
            assert saved["passed_cases"] == 1 and saved["total_cases"] == 2
            assert saved["overall_score"] == 70.0
        finally:
            await db.close()

    # Reviewer UI no longer renders cluttered 'План улучшений' action checklist
    rev_js = Path("slavik_bot/static/panel/views/telemetry_reviewer.js").read_text(encoding="utf-8")
    assert "План улучшений" not in rev_js
    charts_js = Path("slavik_bot/static/panel/views/telemetry_charts.js").read_text(encoding="utf-8")
    assert "buildEvolutionSvgChart" in charts_js and "buildSmoothBezierPath" in charts_js
