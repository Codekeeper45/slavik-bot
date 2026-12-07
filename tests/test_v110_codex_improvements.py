"""Real-DB regression suite for v11.0 Codex Audit Improvements (Waves 1-3).

Covers every concrete failure & recommendation from the Codex forensic review:
- Wave 1: thread-aware `chat_read_context(mode="thread")` (#2257), forum topic URLs (#2134-2135),
  scoped `chat_ant_search` / `get_chat_digest`, plain-text + tool `recall(lane="my_trace")`,
  full provenance `recall(lane="artifact_history")` (#2098-2109), 3-unit `count_mentions`,
  `voice_settings(search)` exact vs similar warning (#2170), `get_tool_result(query=...)`,
  `web_image_search` / `pinterest_search` `candidate_uninspected`, and `toster_archive` attribution.
- Wave 2: 3-stage association usage (`surfaced`/`opened`/`actually_used`), grounded relationship
  episodes (`slavik_action`/`human_reaction`/`unresolved_note`/`evidence_kind`), experiential
  `dream.py` shifts + no-bloat empty days, Decision-1 thread state (#2257) & `provider_cooldown`
  telemetry separation, auto `[ИСТОРИЯ ТВОЕГО АРТЕФАКТА]` with foreign-photo control case,
  and all 3 Codex `proactive_scheduler` scenarios with `allow_proactive=1`.
- Wave 3: StyleCoach anti-gag detection («сухпаёк») & non-mirroring prompt, multi-person portrait
  completeness QA (#2073-2075), and in-flight art clarification folding without double quota spend (#2112).
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.burst_sender import build_tg_msg_url, render_telegram_html
from slavik_bot.config import Settings
from slavik_bot.context_threads import (
    build_decision1_thread_state,
    build_reply_thread_and_artifact_block,
)
from slavik_bot.db import Database
from slavik_bot.llm import DecisionProviderCooldownError
from slavik_bot.memory_engine.associations import AssociationEngine
from slavik_bot.memory_engine.dream import run_chat_dream, verify_dream_output
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.proactive_scheduler import evaluate_proactive_candidate, run_proactive_sweep_once
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_PROMPT,
    build_style_coach_context,
    detect_overused_bot_motifs,
)
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tool_domains.toster_archive import TosterArchive
from slavik_bot.tools import ToolContext, ToolExecutor


async def _make_db_env(tmp_path: Path, chat_id: int = -1005551100):
    db = Database(tmp_path / "slavik_v110.db")
    await db.connect()
    await db.upsert_chat(chat_id, "Codex Lab", "", "supergroup")
    await db.update_chat(chat_id, enabled=1, allow_context_ai=1, allow_proactive=1, allow_tg_links=1, allow_art=1)
    settings = Settings(
        telegram_api_id=1,
        telegram_api_hash="h",
        telegram_phone="",
        cliproxy_base_url="http://127.0.0.1:1/v1",
        cliproxy_api_key="k",
        opencode_go_api_key="ok",
        owner_id=1529155574,
        owner_username="Embir1",
        db_path=tmp_path / "slavik_v110.db",
    )
    mem = MemoryEngine(db)
    await mem.ensure_schema()
    return db, settings, mem


# ---------------------------------------------------------------------------
# Wave 1: Thread context, topic deep links, ant_search/digest, my_trace, artifact_history, tool honesty
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w1_thread_context_parallel_threads_and_forum_urls(tmp_path: Path):
    db, settings, _ = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        now = time.time() - 600
        # Interleaved parallel threads in topic #7 + one message in topic #9 (must stay isolated!)
        msgs = [
            (100, 10, "Алиса", "alice", 0, None, 7, "Кто сталкивался с лимитами Codex на номере телефона?", now),
            (101, 20, "Боб", "bob", 0, None, 7, "По новым законам штрафы за парковку выросли", now + 10),
            (102, 30, "Виктор", "vik", 0, 100, 7, "Да, на старом номере лимит сбросился через сутки", now + 20),
            (103, 20, "Боб", "bob", 0, 101, 7, "И штрафы теперь приходят сразу в госуслуги", now + 30),
            (104, 10, "Алиса", "alice", 0, 102, 7, "А виртуальный номер для Codex пробовал кто?", now + 40),
            (105, 40, "Даша", "dasha", 0, None, 9, "Другой топик про рецепты пиццы", now + 50),
        ]
        for mid, sid, sn, su, isb, rep, tid, txt, ts in msgs:
            await db.save_message(
                cid, mid, sid, sn, su,
                reply_to_msg_id=rep, text=txt, is_bot=bool(isb), ts=ts, thread_id=tid,
            )

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=104, sender_id=10, sender_name="Алиса", thread_id=7,
        )
        ex = ToolExecutor(ctx)
        out = await ex.execute("chat_read_context", {"message_id": 102, "mode": "thread", "before": 5, "after": 5})

        assert "[Режим: thread" in out
        assert "[РОДИТЕЛЬ] [#100" in out
        assert "[>>> ЦЕЛЬ] [#102" in out
        assert "->#100 (Алиса)" in out
        assert "[ОТВЕТ] [#104" in out
        assert "Другой топик про рецепты" not in out  # topic #9 strictly isolated!
        assert "https://t.me/c/5551100/7/" in out  # forum topic URL (#2134-2135)

        # Verify burst_sender topic-aware deep-links (#2134-2135)
        u_topic = build_tg_msg_url(cid, 104, "", thread_id=7)
        assert u_topic == "https://t.me/c/5551100/7/104"
        rendered, pm = render_telegram_html("Глянь [сюда](#104) и #102", chat_id=cid, thread_id=7, allow_tg_links=True)
        assert pm == "html"
        assert 'href="https://t.me/c/5551100/7/104"' in rendered
        assert 'href="https://t.me/c/5551100/7/102"' in rendered
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w1_ant_search_and_digest_topic_sender_isolation(tmp_path: Path):
    db, settings, _ = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        now = time.time() - 300
        await db.save_message(cid, 200, 10, "Алиса", "alice", reply_to_msg_id=None, text="Запустили релиз v11 с новым поиском", ts=now, thread_id=10)
        await db.save_message(cid, 201, 20, "Боб", "bob", reply_to_msg_id=None, text="Соседнее сообщение Боба в топике 10", ts=now + 5, thread_id=10)
        await db.save_message(cid, 202, 10, "Алиса", "alice", reply_to_msg_id=None, text="Релиз v11 в другом топике 20 не должен попасть", ts=now + 10, thread_id=20)

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=205, sender_id=10, sender_name="Алиса", thread_id=10,
        )
        ex = ToolExecutor(ctx)
        out_ant = await ex.execute("chat_ant_search", {"query": "релиз", "sender": "Алиса"})
        assert "#200" in out_ant
        assert "#202" not in out_ant  # isolated to thread_id=10!
        assert "область=" in out_ant.lower() or "раздел" in out_ant.lower()

        out_dig = await ex.execute("get_chat_digest", {"period": "today"})
        assert "#200" in out_dig
        assert "#202" not in out_dig  # topic #20 excluded from topic #10 digest!
        assert "извлечено уникальных=" in out_dig.lower()
        assert "реально обработано=" in out_dig.lower()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w1_recall_my_trace_plaintext_and_artifact_history(tmp_path: Path):
    db, settings, mem = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        now = time.time() - 120
        # 1. Plain-text turn WITHOUT any tool calls + human follow-up
        await db.save_message(cid, 300, 10, "Алиса", "alice", reply_to_msg_id=None, text="Расскажи про метеорит и Дома", is_bot=False, ts=now)
        await db.save_message(cid, 301, 999, "Славик", "slavik", reply_to_msg_id=300, text="Дом из Форсажа объявит метеорит частью семьи", is_bot=True, ts=now + 5)
        await db.save_message(cid, 302, 10, "Алиса", "alice", reply_to_msg_id=301, text="Ахах реально, и накроет ему стол", is_bot=False, ts=now + 15)
        await db.save_turn_trace(
            turn_id="t_plain_1",
            chat_id=cid,
            trigger_msg_id=300,
            trigger_text="Расскажи про метеорит и Дома",
            user_id=10,
            model="gpt-test",
            final_text="Дом из Форсажа объявит метеорит частью семьи",
            steps=[],
            sent_msg_ids=[301],
            prompt_tokens=100,
            cached_tokens=50,
            completion_tokens=20,
            total_ms=900,
        )

        # 2. Multi-version comic artifact chain (#2098-2109)
        await db.save_message(cid, 400, 10, "Алиса", "alice", reply_to_msg_id=None, text="Перерисуй комикс и переведи 4 реплики на русский", media_type="photo", media_desc="4-панельный комикс на английском", is_bot=False, ts=now + 20)
        await db.save_message(cid, 401, 999, "Славик", "slavik", reply_to_msg_id=400, text="", media_type="photo", media_desc="Сгенерированный арт [рефы: фото #400]", is_bot=True, ts=now + 40)
        await db.save_art_generation(
            chat_id=cid, msg_id=401, job_id="job_c1", kind="art", model="img-pro", edit_mode=True,
            raw_request="Перерисуй комикс и переведи 4 реплики на русский",
            scene_prompt="Edit 4-panel comic translating bubbles to Russian",
            ref_notes="Keep all 4 panels from #400",
            refs=[{"kind": "chat_msg", "msg_id": 400}],
            participants=[], qa_verdict="НАЙДЕНО: пропали реплики в панели 3",
        )
        await db.save_message(cid, 402, 10, "Алиса", "alice", reply_to_msg_id=401, text="Ты ничего не изменил и пропали реплики!", is_bot=False, ts=now + 60)

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=402, sender_id=10, sender_name="Алиса", memory_engine=mem,
        )
        ex = ToolExecutor(ctx)

        out_tr = await ex.execute("recall", {"lane": "my_trace", "query": "метеорит"})
        assert "#301" in out_tr
        assert "метеорит частью семьи" in out_tr
        assert "накроет ему стол" in out_tr  # human follow-up surfaced!

        out_art = await ex.execute("recall", {"lane": "artifact_history", "msg_id": 401})
        assert "Перерисуй комикс" in out_art
        assert "#400" in out_art
        assert "пропали реплики" in out_art
        assert "Ты ничего не изменил" in out_art
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w1_tool_honesty_voice_search_get_tool_result_toster_and_budget(tmp_path: Path):
    # Global tool budget strictly preserved (53 tools, < 31,100 chars)
    assert len(TOOL_SCHEMAS) == 53
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100

    db, settings, _ = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        # 1. voice_settings(search) exact vs similar honesty (#2170)
        class _FakeFish:
            available = True

            async def search(self, query: str = "", language: str = "ru", limit: int = 12):
                return [
                    {"voice_id": "a" * 32, "title": "Голос Другого Персонажа", "languages": ["ru"], "uses": 42, "description": "похожий голос на редкий тембр"}
                ]

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=_FakeFish(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=10, sender_id=10, sender_name="Алиса",
        )
        ex = ToolExecutor(ctx)
        out_v = await ex.execute("voice_settings", {"action": "search", "query": "Точный Редкий Голос"})
        assert "similar_match" in out_v
        assert "не подставляй" in out_v.lower() or "точного совпадения" in out_v.lower()

        # 2. get_tool_result(query=...) jump-to-match
        ctx.tool_results["res_1"] = (
            "\n".join(f"строка {i}: обычный текст" for i in range(40))
            + "\nстрока 40: СЕКРЕТНЫЙ_МАРКЕР_99\nстрока 41: хвост"
        )
        out_gtr = await ex.execute("get_tool_result", {"handle": "res_1", "query": "СЕКРЕТНЫЙ_МАРКЕР_99"})
        assert "СЕКРЕТНЫЙ_МАРКЕР_99" in out_gtr

        # 3. TosterArchive attribution_basis / attribution_confidence
        arch_db = tmp_path / "toster.sqlite"
        con = sqlite3.connect(str(arch_db))
        con.executescript(
            """
            CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT, fmt TEXT, roster_json TEXT, n_utterances INTEGER);
            CREATE TABLE utterances(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT, source TEXT, text TEXT);
            CREATE TABLE passages(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speakers TEXT, text TEXT, vec BLOB);
            CREATE VIRTUAL TABLE utterances_fts USING fts5(utt_id UNINDEXED, text, speaker);
            INSERT INTO videos VALUES('abc12345678', 'Выпуск 1', '20260101', 120.0, 'done', 'mafia', '[]', 2);
            INSERT INTO utterances VALUES(1, 'abc12345678', 10.0, 14.0, 'Тостер', 'host_no_bubble', 'Кодовые слова на столе');
            INSERT INTO utterances VALUES(2, 'abc12345678', 20.0, 24.0, 'Gemma', 'speech_bubble', 'Точные слова из пузыря');
            INSERT INTO passages VALUES(1, 'abc12345678', 9.0, 15.0, 'Тостер', 'Тостер: Кодовые слова на столе', NULL);
            INSERT INTO passages VALUES(2, 'abc12345678', 19.0, 25.0, 'Gemma', 'Gemma: Точные слова из пузыря', NULL);
            INSERT INTO utterances_fts(utt_id, text, speaker) SELECT id, text, speaker FROM utterances;
            """
        )
        con.commit()
        con.close()
        ta = TosterArchive(str(arch_db))
        res_h = ta.search("Кодовые слова", None)
        assert res_h["results"][0]["attribution_basis"] == "host_no_bubble"
        assert res_h["results"][0]["attribution_confidence"] == "inferred"
        res_b = ta.search("пузыря", None)
        assert res_b["results"][0]["attribution_basis"] == "speech_bubble"
        assert res_b["results"][0]["attribution_confidence"] == "observed"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Wave 2: 3-stage associations, grounded episodes, experiential dream, Decision-1 & proactive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w2_three_stage_association_usage_only_cools_actually_used(tmp_path: Path):
    db, _, mem = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        r1 = await mem.upsert_memory_item(
            chat_id=cid, family="culture", kind="meme", subject_user_id=0,
            statement="Мем про армейский сухпаёк в чате", associative_cues="сухпаёк еда паёк",
            provenance="observed", salience=8, source_msg_id=10,
        )
        r2 = await mem.upsert_memory_item(
            chat_id=cid, family="situation", kind="event", subject_user_id=0,
            statement="Случай с бессонной настройкой роутера ночью", associative_cues="роутер вайфай паёк",
            provenance="observed", salience=8, source_msg_id=11,
        )
        id1, id2 = int(r1["id"]), int(r2["id"])
        assoc = AssociationEngine()
        res = await assoc.surface_associations(
            db, mem, cid,
            trigger_text="Кстати про сухпаёк и ночной роутер",
            include_self_lore=False,
        )
        assert f"mem:{id1}" in res.surfaced_keys
        assert f"mem:{id2}" in res.surfaced_keys

        # Slavik opened item 2 via memory_open, ONLY actually mentioned item 1 (армейский сухпаёк -> likely_used) in his delivered reply!
        outcome = assoc.mark_used(
            cid, res,
            delivered_text="Опять этот армейский сухпаёк вспоминаете, хватит уже",
            opened_refs=[f"M-{id2}"],
        )
        assert f"mem:{id1}" in outcome["actually_used"]
        assert f"mem:{id1}" in outcome["likely_used"]
        assert f"mem:{id2}" in outcome["opened"]
        assert f"mem:{id2}" not in outcome["actually_used"]

        # Next surface: item 1 (actually used) MUST be on cooldown, while item 2 (opened but unused in reply) stays available!
        res_next = await assoc.surface_associations(
            db, mem, cid,
            trigger_text="Кстати про сухпаёк и ночной роутер",
            include_self_lore=False,
        )
        assert f"mem:{id1}" not in res_next.surfaced_keys
        assert f"mem:{id2}" in res_next.surfaced_keys
        stats = assoc.get_usage_stats(cid)
        assert stats["surfaced"] >= 2 and stats["opened"] == 1 and stats["actually_used"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w2_grounded_episodes_and_experiential_dream_no_bloat(tmp_path: Path):
    db, _, mem = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        ev = await mem.add_relationship_event(
            chat_id=cid, user_id=77, kind="art", summary="Починил комикс с 4 панелями",
            msg_id=501, salience=7,
            slavik_action="перерисовал панель 3 и вернул реплики",
            human_reaction="сказал что теперь отлично",
            unresolved_note="обещал потом сделать обложку",
            reaction_msg_id=502,
            evidence_kind="observation",
        )
        assert ev["ok"] is True
        brief = await mem.get_relationship_brief(cid, 77)
        assert "[наблюдение]" in brief
        assert "действие:" in brief and "реакция:" in brief and "незакрыто:" in brief

        # Test Dream verification: rejects ungrounded opinion_shift without bot msg, keeps valid shift
        now = time.time()
        msg_map = {
            601: {"msg_id": 601, "sender_id": 77, "is_bot": 0, "ts": now},
            602: {"msg_id": 602, "sender_id": 999, "is_bot": 1, "ts": now + 10},
        }
        ver, _ = verify_dream_output(
            {
                "experiential_shifts": [
                    {"kind": "opinion_shift", "topic": "Фейк", "after": "я передумал", "src": [601]},  # human only -> dropped!
                    {"kind": "opinion_shift", "topic": "Rust", "before": "думал сложно", "after": "удобно для CLI", "user_id": 77, "src": [601, 602]},
                ],
                "portrait_diffs": [],
            },
            msg_rows_by_id=msg_map,
            active_items_by_id={},
            self_memory_since=now - 10,
        )
        assert len(ver["experiential_shifts"]) == 1
        assert ver["experiential_shifts"][0]["topic"] == "Rust"

        # Empty-shift day must record no_shift_today=True without inflating biography
        for i in range(10):
            await db.save_message(cid, 700 + i, 77, "Ник", "nik", reply_to_msg_id=None, text=f"Обычная болтовня {i}", is_bot=False, ts=now - 60 + i)

        class _NoShiftLLM:
            async def chat_complete(self, *a, **kw):
                return {"content": json.dumps({"questions": [], "insights": [], "portrait_diffs": [], "experiential_shifts": [], "cleanup": {}, "self_notes": [], "self_day": {}})}

        d_res = await run_chat_dream(db, mem, _NoShiftLLM(), cid, force=True)
        assert d_res["ok"] is True
        assert d_res["applied"]["no_shift_today"] is True
        assert d_res["applied"]["experiential_shifts"] == 0
        assert "без искусственного раздувания" in d_res["summary_md"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w2_decision1_thread_state_artifact_auto_block_and_cooldown_telemetry(tmp_path: Path):
    db, _, _ = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        now = time.time() - 100
        # Multi-hop thread (#800 -> #802 -> #804) interleaved with parallel topic (#801, #803)
        await db.save_message(cid, 800, 10, "Алиса", "alice", reply_to_msg_id=None, text="Сколько запросов даёт лимит Codex?", is_bot=False, ts=now, thread_id=5)
        await db.save_message(cid, 801, 20, "Боб", "bob", reply_to_msg_id=None, text="Сегодня приняли новый закон о налогах", is_bot=False, ts=now + 5, thread_id=5)
        await db.save_message(cid, 802, 30, "Вик", "vik", reply_to_msg_id=800, text="Зависит от привязки номера телефона", is_bot=False, ts=now + 10, thread_id=5)
        await db.save_message(cid, 803, 20, "Боб", "bob", reply_to_msg_id=801, text="И налоги вырастут в следующем квартале", is_bot=False, ts=now + 15, thread_id=5)

        recent = await db.get_recent_messages(cid, limit=10, thread_id=5)
        state_str, _ = await build_decision1_thread_state(
            db, chat_id=cid, chat_title="Тостер", thread_id=5, cur_mid=804,
            sender_name="Алиса", latest_body="А если сменить номер?", reply_to_id=802,
            reply_note=" (ответ Вик: «Зависит от привязки номера телефона»)",
            recent_msgs=recent,
        )
        assert "[ЭТА ВЕТКА #800]" in state_str or "предок #800" in state_str
        assert "[ЭТА ВЕТКА #802]" in state_str
        assert "[ПАРАЛЛЕЛЬНАЯ ТЕМА #801]" in state_str
        assert "[ПАРАЛЛЕЛЬНАЯ ТЕМА #803]" in state_str
        assert "параллельные темы" in state_str.lower()

        # Auto artifact chain: triggers on Slavik's art_generations msg, NOT on another user's photo!
        await db.save_message(cid, 900, 999, "Славик", "slavik", reply_to_msg_id=None, text="", media_type="photo", media_desc="Сгенерированный арт", is_bot=True, ts=now + 20)
        await db.save_art_generation(
            chat_id=cid, msg_id=900, job_id="j900", kind="art", model="img-pro", edit_mode=True,
            raw_request="Исправь третью руку на панели 2", scene_prompt="Fix hand", ref_notes="Keep panel 1",
            refs=[{"kind": "chat_msg", "msg_id": 899}], participants=[], qa_verdict="НАЙДЕНО: лишняя рука",
        )
        tgt_own = await db.get_message_by_id(cid, 900)
        blk_own = await build_reply_thread_and_artifact_block(
            db, chat_id=cid, sender_name="Алиса", reply_to_id=900, tgt=tgt_own
        )
        assert "ИСТОРИЯ ТВОЕГО АРТЕФАКТА (#900" in blk_own
        assert "Исправь третью руку" in blk_own

        # Control case: human discussing ANOTHER user's drawing -> zero artifact repair prompt!
        await db.save_message(cid, 905, 20, "Боб", "bob", reply_to_msg_id=None, text="Смотрите мой скетч!", media_type="photo", media_desc="карандашный набросок кота", is_bot=False, ts=now + 25)
        tgt_foreign = await db.get_message_by_id(cid, 905)
        blk_foreign = await build_reply_thread_and_artifact_block(
            db, chat_id=cid, sender_name="Алиса", reply_to_id=905, tgt=tgt_foreign
        )
        assert "ИСТОРИЯ ТВОЕГО АРТЕФАКТА" not in blk_foreign

        # Telemetry separation: provider_cooldown MUST NOT be mixed into meaningful_silences!
        assert issubclass(DecisionProviderCooldownError, RuntimeError)
        await db.log_decision(subsystem="context_ai", decision="reply", chat_id=cid, msg_id=1, score=0.85, threshold=0.68)
        await db.log_decision(subsystem="context_ai", decision="skip", chat_id=cid, msg_id=2, score=0.20, threshold=0.68)
        await db.log_decision(subsystem="context_ai", decision="provider_cooldown", chat_id=cid, msg_id=3, score=None, threshold=0.68, reason="429 cooldown")
        await db.log_decision(subsystem="context_ai", decision="provider_cooldown", chat_id=cid, msg_id=4, score=None, threshold=0.68, reason="429 cooldown")
        an = await db.get_behavior_summary(chat_id=cid, hours=24.0)
        health = an["decisions"]["context_ai_health"]
        assert health["meaningful_replies"] == 1
        assert health["meaningful_silences"] == 1
        assert health["provider_cooldowns"] == 2
        assert health["effective_reply_rate_pct"] == 50.0  # 1 / (1 + 1), NOT diluted by 2 cooldowns!
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w2_proactive_scheduler_three_codex_scenarios(tmp_path: Path):
    """Test all 3 Codex proactive scenarios in isolated allow_proactive=1 chats:
    (A) Slavik promised to return with a result, (B) human awaited an important event, (C) topic already exhausted."""
    db, _, mem = await _make_db_env(tmp_path)
    now = time.time()
    try:
        fake_bot = SimpleNamespace(
            db=db,
            memory_engine=mem,
            _last_proactive={},
            living=SimpleNamespace(get_cached_daily_life=lambda: {"topics": ["Спонтанная тема"]}),
        )

        # Scenario A: Promised return with result (`unresolved_note`)
        cid_a = -1009001
        await db.upsert_chat(cid_a, "Chat Promise", "", "supergroup")
        await db.update_chat(cid_a, enabled=1, allow_context_ai=1, allow_proactive=1)
        await db.save_message(cid_a, 10, 101, "Макс", "max", reply_to_msg_id=None, text="Глянешь потом бенчмарк SQLite?", is_bot=False, ts=now - 4 * 3600)
        await mem.add_relationship_event(
            chat_id=cid_a, user_id=101, kind="promise", summary="Обещал проверить бенчмарк SQLite",
            msg_id=10, salience=8, created_at=now - 4 * 3600,
            slavik_action="пообещал прогнать тесты", unresolved_note="вернуться к Максу с результатами бенчмарка SQLite",
        )
        ch_a = await db.get_chat(cid_a)
        cand_a = await evaluate_proactive_candidate(fake_bot, ch_a, now=now, allow_daily_spark=False)
        assert cand_a is not None and cand_a["kind"] == "promised_return"
        assert "SQLite" in cand_a["about"]

        # Scenario B: Human awaited an important event (`open_loop` >= 12h old)
        cid_b = -1009002
        await db.upsert_chat(cid_b, "Chat Event", "", "supergroup")
        await db.update_chat(cid_b, enabled=1, allow_context_ai=1, allow_proactive=1)
        await db.save_message(cid_b, 20, 202, "Лена", "lena", reply_to_msg_id=None, text="Завтра защита диплома, волнуюсь", is_bot=False, ts=now - 4 * 3600)
        await mem.upsert_memory_item(
            chat_id=cid_b, family="situation", kind="open_loop", subject_user_id=202,
            statement="У Лены завтра защита диплома", provenance="observed",
            salience=8, source_msg_id=20, authored_at=now - 18 * 3600,
        )
        ch_b = await db.get_chat(cid_b)
        cand_b = await evaluate_proactive_candidate(fake_bot, ch_b, now=now, allow_daily_spark=False)
        assert cand_b is not None and cand_b["kind"] == "open_loop"
        assert "диплом" in cand_b["about"].lower()

        # Scenario C: Topic already exhausted/resolved in recent messages -> stays silent!
        cid_c = -1009003
        await db.upsert_chat(cid_c, "Chat Exhausted", "", "supergroup")
        await db.update_chat(cid_c, enabled=1, allow_context_ai=1, allow_proactive=1)
        await db.save_message(cid_c, 30, 303, "Иван", "ivan", reply_to_msg_id=None, text="Ладно, вопрос закрыт, сервер уже починили, тема закрыта", is_bot=False, ts=now - 4 * 3600)
        await mem.upsert_memory_item(
            chat_id=cid_c, family="situation", kind="open_loop", subject_user_id=303,
            statement="У Ивана упал сервер", provenance="observed",
            salience=7, source_msg_id=29, authored_at=now - 18 * 3600,
        )
        ch_c = await db.get_chat(cid_c)
        cand_c = await evaluate_proactive_candidate(fake_bot, ch_c, now=now, allow_daily_spark=True)
        assert cand_c is None  # exhausted topic -> ZERO proactive poke!

        # Run full sweep once and verify only A & B scheduled agenda items
        sched = await run_proactive_sweep_once(fake_bot, now=now, bypass_time_gates=True, allow_daily_spark=False)
        sched_cids = {s["chat_id"] for s in sched}
        assert cid_a in sched_cids and cid_b in sched_cids and cid_c not in sched_cids
        # v11.1 P1-3: unresolved_note MUST stay OPEN at scheduling time (closed ONLY after confirmed delivery!)
        rem_unres = await mem.list_unresolved_relationship_notes(cid_a)
        assert len(rem_unres) == 1
        assert any(int(s.get("source_event_id") or 0) == int(rem_unres[0]["id"]) for s in sched if s["chat_id"] == cid_a)
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Wave 3: StyleCoach anti-gag, Persona budgets, Portrait completeness QA & In-flight Art folding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w3_style_coach_anti_gag_and_persona_budgets():
    # Repeated running gag ("сухпаёк") across last 8 replies MUST be detected and flagged!
    bot_replies = [
        "Ну про сухпаёк мы уже говорили",
        "Нормальная идея, попробуй через Redis",
        "Опять этот армейский сухпаёк влез в генетику",
        "Тут проще пересобрать индекс",
        "Даже голос подбираете как сухпаёк в походе",
    ]
    motifs = detect_overused_bot_motifs(bot_replies)
    assert any("сухпа" in m for m, _ in motifs)
    ctx_sc = build_style_coach_context(recent_bot_replies=bot_replies)
    assert "НЕДАВНИЕ РЕПЛИКИ СЛАВИКА" in ctx_sc
    assert "УЖЕ ЗАЕЗЖЕННЫЕ МОТИВЫ" in ctx_sc
    assert "анти-зеркало" in DEFAULT_STYLE_COACH_PROMPT.lower()

    # Persona prompt includes self-repair + control case + non-mirroring within <= 18,500 chars even with 12 stickers
    st12 = [{"doc_id": i, "alt_emoji": "🔥", "pack_short": f"p{i}", "description": "x" * 85} for i in range(1, 13)]
    static_sfw = build_static_system_prompt(DEFAULT_PERSONAS[0], {"allow_stickers": 1}, st12)
    static_nsfw = build_static_system_prompt(DEFAULT_PERSONAS[0], {"allow_stickers": 1, "allow_nsfw": 1}, st12)
    assert len(static_sfw) <= 18500
    assert len(static_nsfw) <= 18500
    assert "artifact_history" in static_sfw
    assert "чужой" in static_sfw.lower()
    assert "style_consult" in static_sfw


@pytest.mark.asyncio
async def test_w3_style_consult_accepts_goal_only_to_ask_glm_what_to_do(tmp_path: Path):
    db, settings, _ = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        await db.set_setting("style_coach_enabled", "1")
        captured: dict[str, Any] = {}

        class _FakeGLM:
            async def chat_complete(self, *, messages, model, **kw):
                captured["model"] = model
                captured["user"] = messages[-1]["content"]
                return {"content": "Ход: нарисуй киберпанк-карикатуру без лишних вопросов.\n1) Поехали", "model": model}

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=_FakeGLM(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=10, sender_id=10, sender_name="Алиса", trigger_text="накидай чё-нить похлеще",
        )
        out = await ToolExecutor(ctx).execute("style_consult", {"goal": "Что смелого лучше сделать по этой размытой просьбе?"})
        assert "киберпанк-карикатуру" in out
        assert "ЧТО СДЕЛАТЬ" in captured["user"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w3_multi_person_portrait_qa_completeness_and_inflight_art_folding(tmp_path: Path):
    db, settings, _ = await _make_db_env(tmp_path)
    cid = -1005551100
    try:
        # 1. Multi-person portrait QA (#2073-2075): missing participant triggers ok=False + unverified resemblance note
        captured_prompts: list[str] = []

        class _FakeVisionLLM:
            async def chat_complete(self, messages, **kw):
                parts = messages[0]["content"]
                captured_prompts.append(parts[0]["text"])
                return {
                    "content": json.dumps({
                        "ok": True,  # Even if model says ok=True, missing_people MUST force ok=False!
                        "problems": [],
                        "missing_people": ["Боб"],
                        "unverified_resemblance": [],
                        "repair_hint": "Add Bob on the right",
                    })
                }

        pipe = ArtPipeline(db=db, llm=_FakeVisionLLM(), sender=SimpleNamespace(), settings=settings)
        ok, findings = await pipe.visual_qa_check(
            b"\xff\xd8\xff\xe0" + b"\x00" * 64, "image/jpeg", "Group photo", "vision-m", False,
            expected_people=["Алиса", "Боб", "Чарли"], unverified_people=["Чарли"],
        )
        assert ok is False
        assert "ОЖИДАЕМЫЕ УЧАСТНИКИ" in captured_prompts[0]
        assert "пропущены участники: Боб" in findings
        assert "сходство не подтверждено для: Чарли" in findings

        # 2. In-flight art clarification folding (#2112): pre-render folds cleanly without double quota spend!
        job = ArtJob(job_id="j_live1", chat_id=cid, user_id=10, user_name="Алиса", raw_request="Нарисуй кота в кафе", status="running")
        pipe.jobs.append(job)
        quota_calls = 0

        class _FakeQuotas:
            async def consume_art(self, *a, **kw):
                nonlocal quota_calls
                quota_calls += 1
                return True, ""

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=_FakeQuotas(), sender=SimpleNamespace(), art=pipe, fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=50, sender_id=10, sender_name="Алиса",
        )
        ex = ToolExecutor(ctx)
        # Pre-render stage (`stage_generation_started=False`) -> folds directly into active job, 0 extra quota!
        res_fold = await ex.execute("generate_art", {"prompt": "Добавь ему ещё солнцезащитные очки"})
        assert "вшито" in res_fold.lower()
        assert "j_live1" in res_fold
        assert "солнцезащитные очки" in job.raw_request
        assert quota_calls == 0

        # Once rendering started (`stage_generation_started=True`) -> queues automatic post-render clarification edit, 0 extra quota!
        job.stage_generation_started = True
        res_wait = await ex.execute("generate_art", {"prompt": "И поменяй фон на тёмный"})
        assert "автоматическую доправку" in res_wait.lower()
        assert quota_calls == 0

        # A distinct brand-new scene (no overlap, not an edit/clarification) MUST NOT be swallowed as a clarification!
        res_new = await ex.execute("generate_art", {"prompt": "Нарисуй пингвина на Луне в скафандре"})
        assert "вшито" not in res_new.lower()
        assert "автоматическую доправку" not in res_new.lower()
    finally:
        await db.close()
