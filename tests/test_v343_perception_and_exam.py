"""v34.3 local contracts. Real SQLite and worker dispatch, no Telegram or hosted inference."""
import asyncio
import json
import subprocess
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from scripts.cleanup_solution_cards import cleanup
from slavik_bot.art_pipeline import ArtPipeline, ArtJob, _has_caption
from slavik_bot.background_tasks import _save_worker_receipts, execute_tool
from slavik_bot.chat_learner import run_chat_curiosity_pass
from slavik_bot.db import Database
from slavik_bot.memory_engine.afterthought import _credit_replies
from slavik_bot.memory_engine.engine import MemoryEngine, _same_statement
from slavik_bot.memory_engine.relationships import _near_dup
from slavik_bot.shadow_bench.perception import MODES, select
from slavik_bot.solution_kb import _save_unique, card_query
from slavik_bot.tg_client import SlavikUserbot, _is_silent_token, _track_turn

CID = -1002567687026


@pytest.fixture
def dbfile(tmp_path):
    return tmp_path / "test.db"


async def connect(path):
    db = Database(path)
    await db.connect()
    await MemoryEngine(db).ensure_schema()
    await db.upsert_chat(CID, "test", chat_type="supergroup")
    await db.update_chat(CID, enabled=1)
    return db


def test_statements_and_protocol():
    for compare in (_same_statement, _near_dup):
        for a, b in [("разрешил", "не разрешил"), ("№18", "№19"), ("-20", "+20"),
                     ("±20", "20"), ("−20", "+20")]:
            stem = "На прошлой неделе по этому делу он наконец "
            assert not compare(stem + a, stem + b)
        assert compare("Всё хорошо!", "все хорошо")
    assert _is_silent_token("\ufeff[SIL\u200bENT]\ufe0f")
    assert not _is_silent_token("обсудим [SILENT]")
    assert _has_caption("а вот и я", ["заголовок", "а вот", "и я"])
    assert _has_caption("С новым годом!", ["С НОВЫМ ГОДОМ!"])
    assert _has_caption("ёлка", ["ЕЛКА"])
    assert not _has_caption("а вот и я", ["а вот и ты"])


@pytest.mark.asyncio
async def test_card_cursor_relevance_merge_and_cleanup(dbfile):
    db = await connect(dbfile)
    try:
        card = dict(slug="alpha", scope="global", source_kind="web_deep",
                    problem_signature="распознавание речи артикуляция",
                    non_obvious_fix="читать видео покадрово")
        keeper, new = await _save_unique(db, **card)
        assert new
        card["slug"] = "beta"
        assert await _save_unique(db, **card) == (keeper, False)
        for term in ("как дела", "а что там", "[фото]", "what is this"):
            assert not await db.search_solution_cards(card_query(term, [dict(media_desc="артикуляция речи")]))
        assert await db.search_solution_cards("распознавание речи")
        other = await db.upsert_solution_card(**card)
        await db.upsert_solution_card(**dict(card, slug="private", scope="chat_33"))
        for mid in range(1, 10):
            await db.save_message(CID, mid, 3, "user", "", None, "текст для нового окна")
        llm = NS(chat_complete=AsyncMock(return_value={"content": "{}"}))
        result = await run_chat_curiosity_pass(db, None, llm, CID)
        assert result.get("skipped") == "no_unknown_terms", result
        meta = json.loads(await db.get_setting(f"chat_curiosity_meta_{CID}"))
        assert meta["last_msg_id"] == 9 and meta["last_run_at"]
        llm.chat_complete.reset_mock()
        assert (await run_chat_curiosity_pass(db, None, llm, CID))["skipped"] == "no_new_messages"
        llm.chat_complete.assert_not_called()
    finally:
        await db.close()
    assert cleanup(dbfile) == [other]
    assert cleanup(dbfile, True, [keeper, other]) == [other]
    assert cleanup(dbfile, True, [keeper, other]) == []
    assert cleanup(dbfile) == []


@pytest.mark.asyncio
async def test_background_evidence_and_receipts(dbfile):
    db = await connect(dbfile)
    try:
        engine = MemoryEngine(db)
        evidence = {(22, 7): ("parent", "Помню про Весенний отпуск")}
        use = dict(reply_id=22, memory_id=7, quote="весенний отпуск")
        assert not await _credit_replies(engine, {"used_in_reply": [dict(use, memory_id=8),
                                            dict(use, quote="летний отпуск")]}, evidence)
        for expected in (1, 0):
            assert await _credit_replies(engine, {"used_in_reply": [use, use]}, evidence) == expected
        await _save_worker_receipts(db, NS(chat_id=CID, origin_turn_id="parent", sent_msg_ids=[31, 32]))
        cur = await db.ro_conn.execute("SELECT msg_id FROM delivery_receipts WHERE turn_id='parent' ORDER BY msg_id")
        assert [x[0] for x in await cur.fetchall()] == [31, 32]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_controls_refund_once_and_hard_cap(dbfile):
    db = await connect(dbfile)
    try:
        for strict in (0, 1):
            await db.update_chat(CID, strict_hard_limits=strict)
            key = await db.increment_usage("day", CID, 2, "msg", time.time())
            assert not await db.refund_control_message("day", CID, 3, key)
            assert await db.refund_control_message("day", CID, 2, key) == (not strict)
            assert not await db.refund_control_message("day", CID, 2, key)
        art = ArtPipeline(NS(), db, None, None)
        refund = AsyncMock(return_value=True)
        job = ArtJob("abc", CID, 2, "user", "ask", quota_refund=refund)
        task = asyncio.create_task(asyncio.sleep(60))
        art._task_specs[task] = (job, {"kind": "art"})
        ctx = NS(art=art, chat_id=CID, sender_id=3, is_owner=False)
        args = dict(action="cancel", job_id="abc")
        assert not json.loads(await execute_tool(ctx, args))["ok"]
        ctx.sender_id = 2
        job.status = "delivering"
        assert not json.loads(await execute_tool(ctx, args))["ok"]
        job.status = "running"
        assert json.loads(await execute_tool(ctx, args))["refunded"]
        assert task.cancelled() and ctx.managed_own_work
        assert not json.loads(await execute_tool(ctx, args))["ok"]
        refund.assert_awaited_once()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_rights_before_turn_and_stop(dbfile):
    from datetime import datetime, timezone
    from telethon.tl import types as tl_types
    from telethon.tl.custom.participantpermissions import ParticipantPermissions
    db = await connect(dbfile)
    try:
        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.db, bot.me = db, NS(id=1)
        future_dt = datetime.fromtimestamp(time.time() + 36000, tz=timezone.utc)
        muted_perm = ParticipantPermissions(
            tl_types.ChannelParticipantBanned(
                peer=tl_types.PeerUser(1), kicked_by=2, date=future_dt,
                banned_rights=tl_types.ChatBannedRights(until_date=future_dt, send_messages=True),
            ),
            chat=False,
        )
        ok_perm = ParticipantPermissions(
            tl_types.ChannelParticipant(user_id=1, date=future_dt),
            chat=False,
        )
        query = AsyncMock(return_value=muted_perm)
        entity = AsyncMock(return_value=NS(default_banned_rights=tl_types.ChatBannedRights(until_date=None, send_messages=False)))
        bot.client = NS(get_permissions=query, get_entity=entity)
        bot._write_blocked_until = {CID: time.time() + 36000}
        assert await bot._blocked_for_turn(CID) and await bot._blocked_for_turn(CID)
        query.assert_awaited_once()
        # Chat-wide read-only still keeps bot blocked even if personal participant is unmuted
        bot._rights_retry.clear()
        query.return_value = ok_perm
        entity.return_value = NS(default_banned_rights=tl_types.ChatBannedRights(until_date=None, send_messages=True))
        assert await bot._blocked_for_turn(CID)
        assert CID in bot._write_blocked_until
        # Once both personal and chat-wide send_messages are open, block lifts cleanly
        bot._rights_retry.clear()
        entity.return_value = NS(default_banned_rights=tl_types.ChatBannedRights(until_date=None, send_messages=False))
        assert not await bot._blocked_for_turn(CID)
        assert CID not in bot._write_blocked_until

        @_track_turn
        async def work(self):
            assert asyncio.current_task() in self._turn_tasks
            return True

        assert await work(bot) and not bot._turn_tasks
        bot._draining = True
        assert await work(bot) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_full_matrix_on_isolated_pair(dbfile, tmp_path):
    specs = select(120)
    assert len({s["key"] for s in specs}) == 120 and len(MODES) == 10
    assert {6806, 6807, 6703, 6704, 6705, 6706, 6723, 6867, 6970, 6971} <= {
        i for s in specs for i in s["ids"]}
    assert {7, 8} <= {s["peak"] for s in specs}
    assert any(s["archive"] for s in specs)
    db = await connect(dbfile)
    try:
        await db.save_message(CID, 1, 123, "test", "", None, "hello", is_bot=True)
        await db.save_message(CID, 2, 456, "user", "", None, "hi")
        await db.save_turn_trace(chat_id=CID, user_id=456, trigger_msg_id=2, model="mock",
                                 steps=[], prompt_tokens=1, cached_tokens=0, completion_tokens=0,
                                 total_ms=0, trigger_text="hi")
        await db.save_message(CID, 3, 456, "user", "", None, "FORBIDDEN_FUTURE")
    finally:
        await db.close()
    before = dbfile.read_bytes()
    root = tmp_path / "exam"
    # Run the real network guard in its own process because audit hooks are irreversible.
    script = """
from scripts.run_ablation_exam import *
from slavik_bot.config import settings
from slavik_bot.llm import LLMClient
async def mock(*args, **kw):
    assert 'FORBIDDEN_FUTURE' not in str((args[1:],kw))
    return dict(content='отлично',model='gpt-6.1-terra',tool_calls=[],finish_reason='stop',
                prompt_tokens=1,completion_tokens=1,cached_tokens=0,latency_ms=1)
async def emb(*a,**kw): return []
LLMClient.chat_complete=mock
LLMClient.embed_texts=emb
replay_history.ROOT=Path(sys.argv[2])
calls=[]
replay_history.network(settings,calls)
sys.exit(asyncio.run(run(settings,Path(sys.argv[1]),Path(sys.argv[2]),1,MODES,calls)))
"""
    subprocess.run([sys.executable, "-c", script, str(dbfile), str(root)], check=True, timeout=180)
    assert dbfile.read_bytes() == before
    rows = json.loads((root / "results.json").read_text())
    assert len(rows) == len(MODES) and {r["mode"] for r in rows} == set(MODES)
    assert all(r["status"] in ("review", "unavailable") and len(r["records"]) == 2 for r in rows)
    assert all("отлично" in r["output_preview"] for r in rows)
    assert (root / "report.html").is_file()


@pytest.mark.asyncio
async def test_strict_publication(dbfile):
    from slavik_bot.solution_kb import harvest_chat_solutions
    db = await connect(dbfile)
    try:
        cards = [dict(problem_signature=f"Проблема соединения номер {i}",
                      non_obvious_fix="Запустить локальную проверку соединения", **flags)
                 for i, flags in enumerate(({}, {"is_universal": "false"}, {"is_universal": True}))]
        llm = NS(chat_complete=AsyncMock(return_value={"content": json.dumps(dict(new_cards=cards))}))
        await harvest_chat_solutions(db, llm, chat_id=CID, recent_msgs=[dict(text="разобрали проблему соединения вместе")] * 8)
        rows = await db.list_solution_cards(chat_id=CID)
        assert sorted(r["scope"] for r in rows) == [f"chat_{CID}", f"chat_{CID}", "global"]
        assert len(await db.list_solution_cards(chat_id=-11)) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_wal_hot_reads_bypass_writer(dbfile):
    db = await connect(dbfile)
    try:
        await db.set_setting("marker", "old")
        await db.conn.execute("UPDATE settings SET value='pending' WHERE key='marker'")
        assert await db.get_setting("marker") == "old"
        assert not await db.get_recent_messages(CID, limit=3)
        await db.conn.rollback()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_cancel_before_first_tick(dbfile):
    db = await connect(dbfile)
    try:
        pipe = ArtPipeline(NS(), db, None, None)
        album = NS(withdraw=AsyncMock())
        job = pipe.spawn_background_art(client=None, chat={}, chat_id=CID, reply_to_msg_id=3,
                                        user_id=23, user_name="user", raw_request="scene", album=album, album_slot=0)
        result = await pipe.cancel_job(CID, job.job_id, actor_id=55, is_owner=True)
        assert result["ok"]
        await asyncio.sleep(0)
        album.withdraw.assert_awaited_once_with(0)
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("already_present", [False, True])
async def test_final_caption_and_avatar_provenance(dbfile, already_present, monkeypatch):
    from slavik_bot.config import Settings
    from slavik_bot import art_evidence
    from tests.test_v83_art_ref_precision import _tiny_png_bytes
    db = await connect(dbfile)
    try:
        first = _tiny_png_bytes((100, 120, 130))
        last = _tiny_png_bytes((130, 120, 100))
        monkeypatch.setattr(art_evidence, "caption_strip", lambda *a: last)
        llm = NS(generate_image=AsyncMock(return_value=(first, "image/png")))
        sender = NS(send_file_safe=AsyncMock(return_value=9001))
        pipe = ArtPipeline(Settings(db_path=dbfile), db, llm, sender)
        pipe._get_chat_roster = AsyncMock(return_value=[])
        pipe._archive_generated_to_chat_gallery = AsyncMock()
        pipe.run_prompt_master = AsyncMock(return_value={"prompt": "scene"})
        pipe._fetch_avatar = AsyncMock(return_value=None)
        checked = []

        async def check(img, *a, **kw):
            checked.append(img)
            assert kw["unverified_people"] == ["Маша"]
            kw["readback"][:] = ["Подпись"] if already_present or img == last else []
            return True, ""

        pipe.visual_qa_check = check
        job = pipe.spawn_background_art(client=NS(get_me=AsyncMock(return_value=NS(id=99))),
                    chat=await db.get_chat(CID), chat_id=CID, reply_to_msg_id=3, user_id=8, user_name="Маша",
                    raw_request="Заказ", include_sender_avatar=True, ask={"exact_caption": "Подпись"})
        await asyncio.gather(*list(pipe._tasks))
        assert job.status == "done", job.error
        assert checked == ([first] if already_present else [first, last])
        assert job.to_dict()["avatars"] == {"loaded": [], "unresolved": ["Маша"], "reasons": {"Маша": "no_profile_photo"}}
        assert "Без аватара" in str(pipe.run_prompt_master.await_args)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_graph_visual_and_vector_visibility(dbfile, monkeypatch):
    import numpy as np
    from slavik_bot.memory_engine import engine as mod, visual_memory
    from slavik_bot.shadow_bench.perception import semantic
    from slavik_bot.vector_memory import EMBED_DIM
    db = await connect(dbfile)
    try:
        engine = MemoryEngine(db)
        await engine.ensure_schema()
        seed, link, vec = [await engine.upsert_memory_item(chat_id=CID, family="atomic",
                          statement=t, salience=9, pinned=i == 0, source_msg_id=21+i)
                           for i, t in enumerate(("Турнир бордовых кротов", "Раньше писал на питоне", "Плавание и велоспорт"))]
        gid = link["id"]
        monkeypatch.setattr(mod, "bounded_max_path_beam", lambda *a: [
            NS(node_id=gid, role="fact_candidate", activation=.8, depth=1, path=[seed["id"],gid], edge_types=["about"])]*2)
        monkeypatch.setattr(visual_memory, "list_personal_visual_memories", AsyncMock(return_value=[
            dict(subject_user_id=20, id=700, statement="фиолетовый шарф")]))
        result = await engine.recall_system1(chat_id=CID, sender_id=20, query="турнир кротов", mode_override="ultra")
        for key in (gid, 700):
            assert f"M-{key}" in result.shown_refs, result.rendered_dynamic_block
            assert result.rendered_dynamic_block.count(f"[M-{key}") == 1
        v = np.zeros(EMBED_DIM, dtype=np.float32)
        v[0] = 1.
        engine.vec_mem = NS(_get_query_vector=AsyncMock(return_value=v))
        for ref in (vec["id"], 888):
            await db.upsert_vec_item(chat_id=CID, thread_id=0, kind="memory_item", ref_id=ref, ts=time.time(),
                                     author="user", text="спорт", vec_blob=v.astype(np.float16).tobytes(), dim=len(v))
        semantic_hit = await semantic(engine, result)
        assert semantic_hit["available"] and semantic_hit["candidates"] == 1
        assert f'M-{vec["id"]}' in result.shown_refs
        assert "M-888" not in result.shown_refs
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_real_afterthought_uses_shown_and_delivered_only(dbfile):
    from slavik_bot.memory_engine.afterthought import run_chat_afterthought
    db = await connect(dbfile)
    try:
        engine = MemoryEngine(db)
        item = await engine.upsert_memory_item(chat_id=CID, family="atomic",
                                               statement="Зимой идём на турнир кротов", source_msg_id=10)
        ref = item["id"]
        answer = "Беру лопату на турнир кротов"
        await db.save_message(CID, 32, 123, "test", "", None, answer, is_bot=True)
        await db.save_turn_trace(chat_id=CID, user_id=456, trigger_msg_id=31, model="mock",
                                 turn_id="real", steps=[], prompt_tokens=1, cached_tokens=0, completion_tokens=0,
                                 total_ms=0, trigger_text="идёшь?", final_text=answer, sent_msg_ids=[32],
                                 recall_summary={"shown_refs": [f"M-{ref}"], "padding": "я"*6200})
        await db.log_chat_feedback(chat_id=CID, feedback_kind="reaction", actor_user_id=456, bot_msg_id=32,
                                   turn_id="real", emoji="👍")
        use = dict(reply_id=32, memory_id=ref, quote="турнир кротов")
        llm = NS(chat_complete=AsyncMock(return_value={"content": json.dumps({"used_in_reply": [use]})}))
        result = await run_chat_afterthought(db, engine, llm, CID, force=True)
        assert "Зимой идём" in str(llm.chat_complete.await_args), result
        cur = await db.ro_conn.execute("SELECT turn_id,item_version_id,use_kind FROM memory_verified_uses")
        assert [tuple(x) for x in await cur.fetchall()] == [("real", ref, "used_in_reply")], result
    finally:
        await db.close()


def test_context_finalization_in_another_task():
    from contextvars import Context
    from slavik_bot import telemetry, flight
    for scope in (telemetry.telemetry_scope(turn_id="temp"), flight.bind(NS())):
        Context().run(scope.__enter__)
        Context().run(scope.__exit__, None, None, None)


@pytest.mark.asyncio
async def test_drain_precedes_disconnect():
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot._bg_tasks = set()
    bot.commands, bot.vec_mem, bot.art = NS(), NS(), NS()
    bot.games = NS(stop_timers=lambda: None)
    bot.sandbox = NS(stop_all=AsyncMock())
    bot.client, bot.connected = NS(disconnect=AsyncMock()), True
    started, finish = asyncio.Event(), asyncio.Event()

    @_track_turn
    async def work(self):
        started.set()
        await finish.wait()
        assert self.connected

    active = asyncio.create_task(work(bot))
    await started.wait()
    shutdown = asyncio.create_task(bot.stop())
    await asyncio.sleep(0)
    assert not shutdown.done() and bot._draining
    finish.set()
    await asyncio.gather(active, shutdown)
    bot.client.disconnect.assert_awaited_once()
    assert not bot._turn_tasks


@pytest.mark.asyncio
async def test_worker_cancel_and_capability_boundary():
    from slavik_bot.background_tasks import BackgroundTaskManager, BackgroundTaskJob
    mgr = BackgroundTaskManager()
    job = BackgroundTaskJob("test", CID, 1, 0, 3, 100, "user", "", "исследовать")
    mgr._jobs[job.job_id] = job
    ctx = NS(bg_tasks=mgr, is_owner=False, chat_id=CID, sender_id=99,
             bg_turn_tools=[{"function": {"name": n}} for n in ("toster_archive", "background_task")])
    assert [t["function"]["name"] for t in mgr._worker_tools(ctx)] == ["toster_archive"]
    args = dict(action="cancel", job_id="test")
    assert not json.loads(await execute_tool(ctx, args))["ok"]
    ctx.sender_id = 100
    assert json.loads(await execute_tool(ctx, args))["status"] == "cancelled"
    assert ctx.managed_own_work
    assert not json.loads(await execute_tool(ctx, args))["ok"]


def test_media_prompt_and_forward_declaration():
    from slavik_bot.prompt_assembler import assemble_chat_messages
    for media_type in ("стикер", "гифка", "фото"):
        row = dict(ts=time.time(), sender_name="user", sender_id=3, msg_id=101, text="",
                   media_type=media_type, media_desc="улыбается")
        messages = assemble_chat_messages(static_sys="sys", dyn_ctx="", recent_msgs=[row],
                                          sender_name="user", msg_id=101, trigger_text="", forwarded=True).messages
        assert "улыбается" in str(messages) and "пересказ нужен лишь по просьбе" in str(messages)
        assert "Есть ли новая просьба" not in str(messages)


@pytest.mark.asyncio
async def test_historical_clue_cut_and_actual_trace_chains(dbfile):
    import sqlite3
    from contextlib import closing
    from slavik_bot.shadow_bench.perception import materialize, freeze
    db = await connect(dbfile)
    try:
        await db.save_message(CID, 1, 123, "test", "", None, "hello", is_bot=True)
        await db.save_message(CID, 799209, 42, "user", "Chess_Lady0", None, "Угадайте связь")
        await db.save_message(CID, 799210, 42, "user", "Chess_Lady0", None, "скрытый ответ")
        for i in (6806, 6807):
            await db.save_message(CID, 800000+i, 456, "user", "", None, str(i))
            await db.save_turn_trace(chat_id=CID, user_id=456, trigger_msg_id=800000+i, model="mock",
                                     steps=[], prompt_tokens=1, cached_tokens=0, completion_tokens=0,
                                     total_ms=0, trigger_text=str(i), final_text="эталон")
            await db.conn.execute("UPDATE turn_traces SET id=? WHERE trigger_msg_id=?", (i, 800000+i))
            await db.conn.commit()
    finally:
        await db.close()
    with closing(sqlite3.connect(dbfile)) as conn:
        scenes = materialize(conn, 100, NS(toster_archive_chats=str(CID)), time.time())
    assert scenes[0][1]["prompts"] == ["6806", "6807"]
    assert "эталон" not in str(scenes[0][1])
    case = next(c for s, c in scenes if s["key"] == "06-02")
    assert case["prompts"] == ["Угадайте связь"] and case["checks"]["expected_tools_all"] == ["toster_archive"]
    freeze(dbfile, case)
    with closing(sqlite3.connect(dbfile)) as conn:
        assert not conn.execute("SELECT * FROM messages WHERE msg_id>=799209").fetchall()
