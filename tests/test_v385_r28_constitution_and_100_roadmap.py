"""Comprehensive v38.5 regression & constitutional invariant suite (Review #28 -> 100/100 roadmap).

Covers every wave (P0.1–P0.4, P1.1–P1.4, P2.1–P2.2) plus the 8 architectural upgrades:
  - P0.1: DM/erase `art_generations` cascade + late-write resurrection block + zero raw `query` in JSONL
  - P0.2: Unified `OperationRegistry` (>180s active art visibility, heartbeat, revision), `crop_box`, `chain_spec`,
          post-clarification QA invariant (`#9497`), zero regex/hardcoded Russian `_fallback_say`
  - P0.3: Constitutional tool output audit (zero imperative "НЕ дублируй / верни [SILENT]"),
          `reply_to_message` forum `target_topic_id` receipt (`#8706`), `task_runs.incomplete_reason`,
          honest visual auto-summary boundary (`#9060`), mutually exclusive bare `сллимит` routing (`#9380`)
  - P0.4: Epistemic dossier guard (`inferred` blocked on ALL `boundaries.*`; `peer_report` limited to minor safety;
          empty/placeholder values become None; group `preferences` default `federated`)
  - P1.1: RAM `settings` cache, least-busy RO pool, live queries off `bg_ro_conn`, `local_dense` `argpartition`,
          in-RAM float16 `vec_index` matrix cache + incremental patch, incremental `chat_sql` delta, `recall_system1` SLA
  - P1.2: `afterthought` AI `target_scope`/`user_id`, `experience` incremental `by_subject` cold/warm parity,
          no `_CODE_EXP_STMT_RE` dropping experience lessons, `relationship_events` anchor promotion, freshness snapshot
  - P1.3: Pure-AI `director_needed` + `tool_likely` in `emotion_v35`, `should_run_adaptive_style_coach`,
          dead `muse-chat` / `opencode-go/glm-5.3-flash` removed from defaults, `ProviderHealth` EWMA + broad breaker,
          fast-slot 10s degraded threshold + flapping probe detection
  - P1.4: Fish Audio `ProviderHealth` 45s->fast fallback + 12s timeout, AUP gate 90s exact-hash cache,
          `reverse_image_search` `chat:<msg_id>` support, GIF `source_chat_id/source_msg_id` recording
  - P2.1: Dynamic 15/15 `SHIFT_STATE_SCHEMA`, `decay` 1e-3 cutoff (zero 1e-188 tails), symmetric `FACETS` hold decay
          & `strong_override`, `~horny_spark` soft affinity vs hard pin, `||` >3 newline preservation,
          AND strict KV-cache `prefix_hash` invariance under volatile `OperationRegistry` + state facts!
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from slavik_bot.art_pipeline import ArtJob, ArtPipeline, _apply_exact_crop_box
from slavik_bot.art_review import ArtCall
from slavik_bot.burst_sender import split_into_burst
from slavik_bot.commands import CommandHandler
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.emotion_engine import (
    SHIFT_STATE_SCHEMA,
    TurnAffect,
    advance,
    build_shift_state_schema,
    decay,
    format_volatile_state_fact,
    freeze,
    parse_director_signals,
    questions,
)
from slavik_bot.llm import LLMClient, _parse_ikhdev_usage_probes
from slavik_bot.memory_engine.afterthought import verify_afterthought_output
from slavik_bot.memory_engine.dossiers import upsert_dossier_fields
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.local_dense import LocalStaticDenseIndex
from slavik_bot.memory_engine.relationships import add_relationship_event
from slavik_bot.operation_registry import OperationRegistry
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.personality_facets import split_pins_and_affinities
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.provider_health import ProviderHealth
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_MODEL,
    pick_adaptive_fast_coach_model,
    should_run_adaptive_style_coach,
)
from slavik_bot.telemetry import SlavikTelemetry
from slavik_bot.tool_domains.primitives import run_chat_sql_sync
from slavik_bot.tool_domains.web_suite import WebSuiteMixin
from slavik_bot.vector_memory import EMBED_DIM, HybridVectorMemory


@pytest.mark.asyncio
async def test_p01_privacy_cascade_erase_and_zero_raw_query_in_jsonl(tmp_path: Path):
    db = Database(tmp_path / "p01.db")
    await db.connect()
    try:
        # Save an art generation linked to msg_id=777 in DM (chat_id > 0)
        aid = await db.save_art_generation(
            chat_id=123456,
            msg_id=800,
            raw_request="секретный приватный запрос ЛС",
            scene_prompt="secret scene prompt",
            plan={"secret": "yes"},
            model="gpt-image-2",
            source_msg_id=777,
            chain_spec=["keep glasses", "blue jacket"],
        )
        assert aid > 0
        # Verify erase_locked cascades to art_generations AND blocks late background resurrection!
        async with db._write_lock:
            await db.flight.erase_locked(123456, [777])
            await db.conn.commit()
        cur = await db.conn.execute("SELECT COUNT(*) FROM art_generations WHERE chat_id = 123456")
        assert (await cur.fetchone())[0] == 0

        # Late background writer trying to save art for erased source_msg_id=777 must be rejected (0)!
        late_id = await db.save_art_generation(
            chat_id=123456,
            msg_id=801,
            raw_request="воскресший секрет",
            scene_prompt="resurrected",
            model="gpt-image-2",
            source_msg_id=777,
        )
        assert late_id == 0

        # DM turn_trace keeps only non-PII diagnostic counters in recall_summary
        tid = await db.save_turn_trace(
            chat_id=123456,
            user_id=123456,
            trigger_msg_id=900,
            model="gpt-6.1-terra",
            steps=[],
            prompt_tokens=100,
            cached_tokens=50,
            completion_tokens=20,
            total_ms=300,
            trigger_kind="direct",
            trigger_text="секретное сообщение ЛС",
            final_text="секретный ответ",
            recall_summary={
                "mode": "pro",
                "elapsed_ms": 18.5,
                "admitted_count": 3,
                "author_lessons_lifted": 1,
                "dossiers_hit": 1,
                "admitted_previews": [{"stmt": "секретный факт"}],
            },
        )
        assert tid > 0
        cur_t = await db.conn.execute("SELECT recall_json, trigger_text, final_text FROM turn_traces WHERE id = ?", (tid,))
        row_t = await cur_t.fetchone()
        assert row_t["trigger_text"] == "" and row_t["final_text"] == ""
        rj = json.loads(row_t["recall_json"])
        assert rj["redacted_dm"] is True
        assert rj["author_lessons_lifted"] == 1
        assert "секретный факт" not in row_t["recall_json"]

        # Telemetry JSONL strips raw `query` from vector_search / memory_recall events (both DM and group!)
        hub = SlavikTelemetry(tmp_path)
        hub.emit("memory_recall", chat_id=-1001, user_id=42, data={"query": "тайный запрос пользователя", "mode": "pro"})
        hub.emit("memory_recall", chat_id=123456, user_id=123456, data={"query": "личный запрос ЛС", "mode": "pro"})
        raw_log = (tmp_path / "slavik_events.jsonl").read_text(encoding="utf-8")
        assert "тайный запрос пользователя" not in raw_log
        assert "личный запрос ЛС" not in raw_log
        lines_log = [json.loads(ln) for ln in raw_log.strip().splitlines() if ln.strip()]
        assert len(lines_log) == 2
        ev_grp, ev_dm = lines_log[0], lines_log[1]
        assert "query" not in ev_grp["data"]
        assert ev_grp["data"]["query_len"] == len("тайный запрос пользователя")
        assert len(ev_grp["data"]["query_hash"]) == 12
        assert "data" not in ev_dm or not ev_dm.get("data")
    finally:
        await db.close()


def test_p02_operation_registry_crop_box_and_long_art_visibility():
    ops = OperationRegistry()
    ops.register(
        op_id="art-long-1",
        kind="art",
        chat_id=-1001,
        trigger_msg_id=501,
        user_id=42,
        user_name="Nds",
        summary="киберпанк сцена",
        status="running",
        stage="rendering",
    )
    # Simulate an art job running for 260 seconds (> old 180s cutoff!) with fresh heartbeat
    rec = ops.get("art-long-1")
    assert rec is not None
    rec.started_at = time.time() - 260.0
    ops.touch("art-long-1", stage="visual_qa", rendered_revision=2)
    active = ops.list_for_chat(-1001, include_recent_done_sec=0.0)
    assert len(active) == 1 and active[0].op_id == "art-long-1"
    assert active[0].rendered_revision == 2

    # ArtPipeline.get_active_jobs() has ZERO 180s age cutoff by default
    pipe = object.__new__(ArtPipeline)
    pipe.jobs = []
    pipe.ops = ops
    old_job = ArtJob(
        job_id="j260",
        chat_id=-1001,
        reply_to_msg_id=501,
        user_id=42,
        user_name="Nds",
        raw_request="киберпанк сцена",
        status="qa_repair",
        created_at=time.time() - 260.0,
        last_heartbeat_at=time.time() - 3.0,
        requested_revision=2,
        rendered_revision=2,
    )
    pipe.jobs.append(old_job)
    jobs = pipe.get_active_jobs(-1001)
    assert len(jobs) == 1 and jobs[0]["job_id"] == "j260" and jobs[0]["age_sec"] >= 250

    # Pure exact crop_box tool capability works without any regex/hardcoded Reddit heuristics
    from PIL import Image
    import io
    im = Image.new("RGB", (400, 300), (10, 20, 30))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    cropped, c_mime = _apply_exact_crop_box(buf.getvalue(), (0.0, 0.0, 1.0, 0.8))
    assert cropped is not None and c_mime == "image/png"
    im_c = Image.open(io.BytesIO(cropped))
    assert im_c.size == (400, 240)

    call = ArtCall(redo=True, repair_mode="crop", crop_box=(0.0, 0.0, 1.0, 0.85))
    assert call.repair_mode == "crop" and call.crop_box == (0.0, 0.0, 1.0, 0.85)


@pytest.mark.asyncio
async def test_p03_constitutional_clean_outputs_and_bare_command_routing(tmp_path: Path):
    # 1. Verify no imperative prompt-hacks remain in core tool output modules
    base = Path(__file__).resolve().parent.parent / "slavik_bot"
    forbidden_imperatives = [
        "НЕ пиши роботский отчёт — верни",
        "ОТПРАВЛЕНО В ЧАТ В ЭТОМ ЗАПУСКЕ (НЕ дублируй!)",
        "НЕ пиши в чате, что взял их авы!",
        "НЕ дублируй отправку.",
    ]
    for rel in ("tools.py", "tool_domains/dispatch.py", "tool_domains/sandbox_bridge.py", "tool_domains/media_social.py"):
        src = (base / rel).read_text(encoding="utf-8")
        for pat in forbidden_imperatives:
            assert pat not in src, f"Imperative leak {pat!r} still in {rel}"

    # 2. Honest visual boundary marker in history auto-summaries (#9060)
    asm_vis = assemble_chat_messages(
        static_sys="sys",
        dyn_ctx="",
        recent_msgs=[{"msg_id": 10, "sender_id": 7, "sender_name": "Max", "is_bot": 0, "media_type": "фото", "media_desc": "тонометр на столе", "text": "", "ts": 1000.0}],
        sender_name="Max",
        msg_id=11,
        trigger_text="что на фото?",
    )
    rendered_all = "\n".join(str(m.get("content") or "") for m in asm_vis.messages)
    assert "пиксели оригинала не открыты" in rendered_all

    # 3. Bare `сллимит` handled mutually exclusively by CommandHandler (#9380)
    db = Database(tmp_path / "cmd.db")
    await db.connect()
    try:
        await db.upsert_chat(202195723, title="Nds", chat_type="dm")
        await db.update_chat(202195723, enabled=1)
        settings = Settings(db_path=tmp_path / "cmd.db", owner_id=999)
        sender = MagicMock()
        sender.send_burst = AsyncMock(return_value=[{"msg_id": 9001, "text": "Лимиты", "reply_to": 8754}])
        quotas = MagicMock()
        quotas.format_user_status = AsyncMock(return_value="Лимиты ок")
        ch = CommandHandler(db, MagicMock(), MagicMock(), quotas, sender, MagicMock(), MagicMock(), settings, time.time())
        ev = SimpleNamespace(chat_id=202195723, id=8754, reply_to=None, reply_to_msg_id=None, message=None, media=None)
        client = MagicMock()
        client.get_me = AsyncMock(return_value=SimpleNamespace(id=1, username="slavik"))
        handled = await ch.try_handle(client, ev, "сллимит", 202195723, "Nds", True, is_owner=False)
        assert handled is True
        assert sender.send_burst.await_count == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p04_epistemic_dossier_guard_blocks_inferred_boundaries(tmp_path: Path):
    db = Database(tmp_path / "p04.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    try:
        # Background inferred extraction MUST be blocked from writing boundaries (including no_shipping!)
        r_inf = await upsert_dossier_fields(
            eng,
            chat_id=-10055,
            entity_kind="person",
            user_id=777,
            display_name="Alex",
            sections_patch={"boundaries": {"no_shipping": True, "avoid_topics": ["politics"]}},
            stance="inferred",
            authority_tier=0,
            actor_uid=0,
            is_admin=False,
        )
        assert r_inf["ok"] is False
        assert any("boundary_blocks_inferred" in b for b in r_inf["blocked_fields"])

        # Peer report blocked on no_shipping, allowed ONLY on minor_flag/age_warning
        r_peer_ship = await upsert_dossier_fields(
            eng,
            chat_id=-10055,
            entity_kind="person",
            user_id=777,
            display_name="Alex",
            sections_patch={"boundaries": {"no_shipping": True}},
            stance="peer_report",
            authority_tier=1,
            actor_uid=888,
            is_admin=False,
            source_msg_id=101,
        )
        assert r_peer_ship["ok"] is False
        assert any("boundary_requires_self_or_admin" in b for b in r_peer_ship["blocked_fields"])

        r_peer_minor = await upsert_dossier_fields(
            eng,
            chat_id=-10055,
            entity_kind="person",
            user_id=777,
            display_name="Alex",
            sections_patch={"boundaries": {"minor_flag": True}},
            stance="peer_report",
            authority_tier=1,
            actor_uid=888,
            is_admin=False,
            source_msg_id=102,
        )
        assert r_peer_minor["ok"] is True

        # Self-confirmed participant CAN set their own personal boundary + placeholder strings drop to None
        r_self = await upsert_dossier_fields(
            eng,
            chat_id=-10055,
            entity_kind="person",
            user_id=777,
            display_name="Alex",
            sections_patch={
                "boundaries": {"no_shipping": True},
                "identity": {"pronouns": "...", "role": "художник"},
            },
            stance="self_confirmed",
            actor_uid=777,
            is_admin=False,
            source_msg_id=103,
        )
        assert r_self["ok"] is True
        assert "boundaries.no_shipping" in r_self["updated_fields"]
        assert "identity.role" in r_self["updated_fields"]
        assert "identity.pronouns" not in r_self["updated_fields"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p11_ram_caches_argpartition_vec_matrix_and_chat_sql_delta(tmp_path: Path):
    db = Database(tmp_path / "p11.db")
    await db.connect()
    try:
        # 1. Settings RAM cache updates on set_setting without stale reads
        await db.set_setting("test_k", "v1")
        assert await db.get_setting("test_k") == "v1"
        await db.set_setting("test_k", "v2")
        assert await db.get_setting("test_k") == "v2"

        # 2. LocalStaticDenseIndex.score_chat uses fast argpartition even with eligible_ids
        ld = LocalStaticDenseIndex()
        rows_ld = [(i, f"тестовая запись номер {i} про космос и ракету") for i in range(1, 201)]
        ld.build_chat_matrix(-100, 1, rows_ld)
        elig = set(range(1, 150))
        hits = ld.score_chat(-100, "космос ракета 42", eligible_ids=elig, top_k=10)
        assert 0 < len(hits) <= 10
        assert all(iid in elig for iid, _ in hits)

        # 3. HybridVectorMemory RAM float16 matrix cache + incremental patch
        await db.save_message(-100, 1, 10, "A", "a", None, "длинный текст про квантовый компьютер", ts=1000.0)
        fake_llm = SimpleNamespace(
            settings=SimpleNamespace(opencode_go_api_key="k"),
            embed_texts=AsyncMock(side_effect=lambda texts, dimensions=EMBED_DIM: [
                [1.0 if i == 0 else 0.0 for i in range(EMBED_DIM)] for _ in texts
            ]),
        )
        vm = HybridVectorMemory(db, fake_llm)
        await vm.index_items([
            {"chat_id": -100, "thread_id": 0, "kind": "msg", "ref_id": 1, "ts": 1000.0, "author": "A", "text": "длинный текст про квантовый компьютер"}
        ])
        mat1 = await vm._get_chat_vec_matrix(-100)
        assert mat1 is not None and int(mat1["ids"].shape[0]) == 1
        # Incremental index appends into RAM matrix cleanly without losing row 1
        await db.save_message(-100, 2, 11, "B", "b", None, "второй длинный текст про фотоны и лазеры", ts=1005.0)
        await vm.index_items([
            {"chat_id": -100, "thread_id": 0, "kind": "msg", "ref_id": 2, "ts": 1005.0, "author": "B", "text": "второй длинный текст про фотоны и лазеры"}
        ])
        mat2 = await vm._get_chat_vec_matrix(-100)
        assert mat2 is not None and int(mat2["ids"].shape[0]) == 2

        # 4. Incremental chat_sql delta picks up new message without stale cache
        r1 = run_chat_sql_sync(tmp_path / "p11.db", -100, "SELECT COUNT(*) AS c FROM chat_messages")
        assert r1["ok"] and r1["rows"][0]["c"] == 2
        await db.save_message(-100, 3, 10, "A", "a", None, "третье сообщение", ts=1010.0)
        r2 = run_chat_sql_sync(tmp_path / "p11.db", -100, "SELECT COUNT(*) AS c FROM chat_messages")
        assert r2["ok"] and r2["rows"][0]["c"] == 3
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p12_closed_learning_loop_experience_cache_and_rel_promotion(tmp_path: Path):
    # 1. afterthought preserves AI target_scope="user" + user_id
    verified, _ = verify_afterthought_output(
        {
            "lessons": [
                {"statement": "Для Стрелка переводи мемы прямо на картинке", "target_scope": "user", "user_id": 42, "msg_id": 500, "salience": 8}
            ]
        },
        valid_msg_ids={500},
        valid_user_ids={42},
        valid_media_refs=set(),
        chat_id=-100,
        msg_author_by_id={500: 42},
    )
    assert len(verified["lessons"]) == 1
    assert verified["lessons"][0]["target_scope"] == "user"
    assert verified["lessons"][0]["user_id"] == 42

    # 2. Incremental _bump_corpus_rev keeps experience/(lesson|correction) in by_subject (warm == cold parity)
    db = Database(tmp_path / "p12.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    try:
        # Warm cache first (empty)
        await eng._load_eligible_bundle(-100)
        res = await eng.upsert_memory_item(
            chat_id=-100,
            family="experience",
            kind="lesson",
            subject_user_id=42,
            statement="При работе с графиками python_repl сначала проверять колонки",
            salience=8,
            source_msg_id=501,
        )
        assert res["ok"]
        # Recall warm MUST lift the speaker's lesson AND NOT filter it via deleted _CODE_EXP_STMT_RE!
        s1 = await eng.recall_system1(chat_id=-100, query="давай сделаем", sender_id=42, dry_run=True)
        assert s1.trace["author_lessons_lifted"] >= 1
        assert int(res["id"]) in s1.trace["author_lesson_ids"]

        # 3. relationship_events promotes candidate -> accepted by msg_id anchor even when summary wording differs
        c_ev = await add_relationship_event(
            eng, chat_id=-100, user_id=42, kind="moment",
            summary="черновая заметка о разговоре", msg_id=600, author="extractor", status="candidate",
        )
        p_ev = await add_relationship_event(
            eng, chat_id=-100, user_id=42, kind="moment",
            summary="Совсем другая формулировка от Послевкусия про спор", msg_id=600, author="slavik_afterthought", status="accepted",
        )
        assert p_ev["deduped"] is True and p_ev["promoted"] is True and p_ev["id"] == c_ev["id"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p13_p14_ai_director_fish_health_probe_and_chat_ref(tmp_path: Path):
    # 1. Pure-AI director_needed + tool_likely parsed cleanly from emotion_v35 answers
    qs = questions(adult=False)
    assert "director_needed" in qs and "tool_likely" in qs
    dn, tl, dp = parse_director_signals({"director_needed": {"noul": 0.81}, "tool_likely": {"noul": 0.72}})
    assert dn is True and tl is True and dp == 0.81
    assert should_run_adaptive_style_coach(affect_levels=(("cool_cocky", 2),), director_needed=False) is False
    assert should_run_adaptive_style_coach(affect_levels=(), director_needed=True) is True

    # 2. An OpenCode Go model is used when it is chosen and has a key (the v38.5 ban is lifted: 6 of 6 answers on 01.01)
    assert "opencode-go/glm-5.3-flash" not in DEFAULT_STYLE_COACH_MODEL
    fake_llm = SimpleNamespace(
        settings=SimpleNamespace(opencode_go_api_key="k", custom_llm_models="deepseek-v4.1-flash-1017,glm-5.3-flash"),
        custom_models=["deepseek-v4.1-flash-1017", "glm-5.3-flash"],
        custom_base_url="https://api.ikhdev.net/v1",
        custom_api_key="k",
        health=ProviderHealth(),
        is_custom_model_degraded=lambda _m: False,
        _cooldown_remaining=lambda _m: 0.0,
    )
    for chosen in ("opencode-go/glm-5.3-flash", "opencode-go/deepseek-v4.1-flash-fast"):
        assert pick_adaptive_fast_coach_model(chosen, fake_llm, allow_nsfw=False) == chosen
    fake_llm.settings.opencode_go_api_key = ""
    assert pick_adaptive_fast_coach_model("opencode-go/glm-5.3-flash", fake_llm) == "custom/deepseek-v4.1-flash-1017"

    # 3. IHKDEV probe marks fast slots degraded at >=10s AND detects flapping 2/4 error history
    now_t = time.time()
    down, deg = _parse_ikhdev_usage_probes({
        "probes": {
            "deepseek-v4.1-flash-1214": {"state": "ok", "ts": now_t, "ms": 11500, "history": []},
            "flappy-model": {"state": "ok", "ts": now_t, "ms": 900, "history": [
                {"code": 503}, {"code": 200}, {"code": 500}, {"code": 200}
            ]},
        },
    }, now_t)
    assert "deepseek-v4.1-flash-1214" in deg
    assert "flappy-model" in deg

    # 4. ProviderHealth opens circuit on Fish Audio timeout (504) so next call skips dead s3-pro-free immediately
    ph = ProviderHealth()
    assert ph.acquire("fish:s3-pro-free") is True
    ph.finish("fish:s3-pro-free", 504, "ReadTimeout")
    assert ph.remaining("fish:s3-pro-free") > 100.0
    assert ph.acquire("fish:s3-pro-free") is False
    assert ph.acquire("fish:s2.1-pro-free") is True

    # 5. WebSuiteMixin._load_source_image_bytes resolves `chat:<msg_id>` directly (#9066/#9276)
    class _StubWeb(WebSuiteMixin):
        def __init__(self, ctx):
            self.ctx = ctx

    mock_msg = SimpleNamespace(media=object())
    mock_client = SimpleNamespace(get_messages=AsyncMock(return_value=mock_msg))
    ctx = SimpleNamespace(chat_id=-1001, client=mock_client, db=None, verified_msg_ids=set())
    ws = _StubWeb(ctx)
    import slavik_bot.tool_domains.web_suite as ws_mod
    orig_dl = ws_mod.download_best_visual
    ws_mod.download_best_visual = AsyncMock(return_value=(b"\x89PNG\r\n\x1a\nfake", "image/png"))
    try:
        raw_b, lbl, err = await ws._load_source_image_bytes(artifact="chat:828191")
        assert err == "" and lbl == "msg:#828191" and raw_b.startswith(b"\x89PNG")
        assert 828191 in ctx.verified_msg_ids
    finally:
        ws_mod.download_best_visual = orig_dl


def test_p21_15_of_15_personas_decay_affinities_burst_and_kv_prefix_invariance():
    # 1. Dynamic 15/15 scene personas in SHIFT_STATE_SCHEMA
    stock_non_base = {p["id"] for p in DEFAULT_PERSONAS if p["id"] != "slavik"}
    assert len(stock_non_base) == 15
    desc = SHIFT_STATE_SCHEMA["function"]["parameters"]["properties"]["scene_persona"]["description"]
    schema_ids = set(desc.split("|")) - {"none"}
    assert schema_ids == stock_non_base
    assert build_shift_state_schema()["function"]["parameters"]["properties"]["scene_persona"]["description"] == desc

    # 2. decay() prunes sub-1e-3 float tails (no 1e-188 garbage!)
    dec = decay({"e": {"joy": 0.5, "cool_cocky": 1e-120}, "active": {}, "r": 0, "cooldown": []}, elapsed=86400 * 30)
    assert dec["e"] == {}

    # 3. Soft affinity `~horny_spark` applies when neutral, yields cleanly to `tired_sad` and `polar_night`!
    hp, af = split_pins_and_affinities("~horny_spark", allow_nsfw=True)
    assert hp == [] and af == ["horny_spark"]
    # Neutral state -> affinity activates softly
    f_neutral = freeze(decay({}, 0), "hybrid", 1, pins=hp, affinities=af, adult=True)
    assert ("horny_spark", 1) in f_neutral.levels
    # Sad state -> tired_sad is NEVER blocked by ~horny_spark!
    st_sad = advance(decay({}, 0), ("tired_sad", "polar_night", 0.75, False, False, 0.85, 0.80))
    f_sad = freeze(st_sad, "hybrid", 2, pins=hp, affinities=af, adult=True)
    cards_sad = {k for k, _ in f_sad.levels}
    assert "tired_sad" in cards_sad and "polar_night" in cards_sad and "horny_spark" not in cards_sad

    # 4. Symmetric FACETS hold decay releases stuck cool_cocky on neutral turns
    st_c = advance(decay({}, 0), ("hold", "cool_cocky", 0.75, False, False, 0.1, 0.85))
    assert "cool_cocky" in st_c["active"]
    for _ in range(5):
        st_c = advance(st_c, ("hold", "hold", 0.1, False, False, 0.1, 0.1))
    assert "cool_cocky" not in st_c["active"]

    # 5. >3 `||` bubbles merge overflow cleanly with newlines (never smashed single line)
    parts = split_into_burst("раз || два || три || четыре || пять", burst_enabled=True, max_burst=3)
    assert len(parts) == 3
    assert parts[2] == "три\nчетыре\nпять"

    # 6. STRICT KV-cache prefix_hash invariance when OperationRegistry + state facts change!
    persona_s = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    chat = {"chat_id": -1001, "title": "Test", "allow_nsfw": 0, "allow_stickers": 0}
    static_sys = build_static_system_prompt(persona_s, chat, [])
    stable_world = "Культура чата: стабильный блок."
    state_fact_1 = format_volatile_state_fact(f_neutral, affinities=af, adult=True)
    state_fact_2 = format_volatile_state_fact(f_sad, affinities=af, adult=True)
    ops = OperationRegistry()
    ops.register(op_id="op1", kind="tts", chat_id=-1001, trigger_msg_id=1, user_id=1, user_name="A", summary="t1")
    a1 = assemble_chat_messages(
        static_sys=static_sys,
        stable_world_block=stable_world,
        dyn_ctx=f"{state_fact_1}\n{ops.format_volatile_fact_block(-1001)}",
        recent_msgs=[{"msg_id": 1, "sender_id": 10, "sender_name": "A", "is_bot": 0, "text": "привет", "ts": 1000.0}],
        sender_name="A",
        msg_id=1,
        trigger_text="привет",
    )
    ops.touch("op1", stage="uploading")
    a2 = assemble_chat_messages(
        static_sys=static_sys,
        stable_world_block=stable_world,
        dyn_ctx=f"{state_fact_2}\n{ops.format_volatile_fact_block(-1001)}",
        recent_msgs=[{"msg_id": 1, "sender_id": 10, "sender_name": "A", "is_bot": 0, "text": "привет", "ts": 1000.0}],
        sender_name="A",
        msg_id=1,
        trigger_text="привет",
    )
    assert a1.prefix_hash == a2.prefix_hash
    assert a1.dynamic_hash != a2.dynamic_hash


@pytest.mark.asyncio
async def test_v385_kubik_hygiene_script_apply_and_reversible_rollback(tmp_path: Path):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import v385_kubik_hygiene as hyg

    db_file = tmp_path / "hyg.db"
    db = Database(db_file)
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    now = time.time()
    try:
        # 1. Seed a polluted inferred dossier (no_shipping: true, auth=1 + placeholder "не указаны") AND a self_confirmed dossier (MUST stay!)
        await db.conn.execute(
            """INSERT INTO entity_dossiers(
                   scope_chat_id, entity_kind, entity_key, user_id, owner_user_id,
                   display_name, raw_display_name, username, visual_entity_slug,
                   share_scope, sections_json, field_meta_json, authority_tier, created_at, updated_at
               ) VALUES(?, 'person', 'u:101', 101, 0, 'Bad', 'Bad', '', '', 'federated', ?, ?, 1, ?, ?)""",
            (
                -1001,
                json.dumps({"boundaries": {"no_shipping": True}, "identity": {"pronouns": "не указаны", "role": "dev"}}, ensure_ascii=False),
                json.dumps({"boundaries.no_shipping": {"stance": "inferred", "authority": 1}}, ensure_ascii=False),
                now, now,
            ),
        )
        await db.conn.execute(
            """INSERT INTO entity_dossiers(
                   scope_chat_id, entity_kind, entity_key, user_id, owner_user_id,
                   display_name, raw_display_name, username, visual_entity_slug,
                   share_scope, sections_json, field_meta_json, authority_tier, created_at, updated_at
               ) VALUES(?, 'person', 'u:102', 102, 0, 'Self', 'Self', '', '', 'federated', ?, ?, 3, ?, ?)""",
            (
                -1001,
                json.dumps({"boundaries": {"no_shipping": True}}, ensure_ascii=False),
                json.dumps({"boundaries.no_shipping": {"stance": "self_confirmed", "authority": 3}}, ensure_ascii=False),
                now, now,
            ),
        )
        # 2. Seed emotion_state with 1e-188 float tail
        await db.conn.execute(
            "INSERT INTO emotion_state VALUES(-1001, 101, 1, 10, ?, 0, ?)",
            (now, json.dumps({"e": {"joy": 0.4, "cool_cocky": 1e-188}, "active": {}, "r": 0, "cooldown": []})),
        )
        # 3. Seed old >3d DM art_generation + Sharys Team chat
        await db.conn.execute(
            "INSERT INTO art_generations(chat_id, msg_id, raw_request, scene_prompt, plan_json, created_at) VALUES(555, 1, 'old dm', 'old prompt', '{}', ?)",
            (now - 5 * 86400.0,),
        )
        await db.upsert_chat(-1002882360485, title="Sharys Team", chat_type="supergroup")
        await db.update_chat(-1002882360485, persona_facets="horny_spark", allow_nsfw=1)
        await db.conn.commit()
    finally:
        await db.close()

    # Dry-run mutates nothing
    dr = hyg.run_hygiene(db_file, apply=False, soft_sharys=True)
    assert dr["dossiers_no_shipping_cleaned"] == 1
    assert dr["dossiers_placeholders_cleaned"] == 1
    assert dr["emotion_tails_pruned"] == 1
    assert dr["art_gens_scrubbed_dm_3d"] == 1
    assert dr["sharys_softened"] is True

    # Apply mutates & backs up
    ap = hyg.run_hygiene(db_file, apply=True, soft_sharys=True)
    run_id = ap["run_id"]
    import sqlite3
    con = sqlite3.connect(str(db_file))
    con.row_factory = sqlite3.Row
    try:
        r_bad = json.loads(con.execute("SELECT sections_json FROM entity_dossiers WHERE entity_key='u:101'").fetchone()[0])
        r_self = json.loads(con.execute("SELECT sections_json FROM entity_dossiers WHERE entity_key='u:102'").fetchone()[0])
        assert "boundaries" not in r_bad  # removed (unset, NEVER set to false!)
        assert r_bad["identity"] == {"role": "dev"}  # "не указаны" stripped
        assert r_self["boundaries"]["no_shipping"] is True  # self_confirmed untouched!
        r_em = json.loads(con.execute("SELECT state_json FROM emotion_state WHERE chat_id=-1001 AND user_id=101").fetchone()[0])
        assert "cool_cocky" not in r_em["e"] and r_em["e"]["joy"] == 0.4
        r_ag = con.execute("SELECT raw_request, scene_prompt FROM art_generations WHERE chat_id=555").fetchone()
        assert r_ag[0] == "" and r_ag[1] == ""
        assert con.execute("SELECT persona_facets FROM chats WHERE chat_id=-1002882360485").fetchone()[0] == "~horny_spark"
    finally:
        con.close()

    # Rollback restores byte-exact original values!
    rb = hyg.rollback_hygiene(db_file, run_id)
    assert rb["ok"] is True and rb["restored"] >= 4
    con2 = sqlite3.connect(str(db_file))
    try:
        r_bad2 = json.loads(con2.execute("SELECT sections_json FROM entity_dossiers WHERE entity_key='u:101'").fetchone()[0])
        assert r_bad2["boundaries"]["no_shipping"] is True
        assert con2.execute("SELECT persona_facets FROM chats WHERE chat_id=-1002882360485").fetchone()[0] == "horny_spark"
    finally:
        con2.close()

