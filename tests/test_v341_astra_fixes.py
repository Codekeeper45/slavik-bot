"""v34.1: real SQLite, pipeline and dispatch. Telegram and HTTP stay local."""
import asyncio
import json
import sqlite3
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from scripts import pre_deploy_check, art_replay
from scripts.backfill_vault_titles import backfill_vault_titles
from slavik_bot.art_pipeline import ArtPipeline, _scene_with_cast
from slavik_bot.art_review import ask_slavik_about_art
from slavik_bot.config import Settings
from slavik_bot.context_threads import build_reply_thread_and_artifact_block
from slavik_bot.db import Database
from slavik_bot.diagnostics import DiagnosticsMonitor, HELPERS
from slavik_bot.knowledge_base import search_lore_in_time
from slavik_bot.llm import LLMClient, TERRA
from slavik_bot.memory_engine.dream import run_chat_dream
from slavik_bot.memory_engine.engine import MemoryEngine, _dedup_admitted_facts, clean_recall_query, _fts_content_terms
from slavik_bot.quotas import consume_art_when_ready
from slavik_bot.tool_domains.chat_history_digest import run_chat_digest
from slavik_bot.tool_domains.dispatch import ToolDispatchMixin
from tests.test_v83_art_ref_precision import _tiny_png_bytes

CID = -341


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "test.db")
    await d.connect()
    await d.upsert_chat(CID, "Тест")
    try:
        yield d
    finally:
        await d.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "", "   ", 0, []])
async def test_empty_edit_never_deletes(value):
    ex = ToolDispatchMixin()
    ex.ctx = NS()
    ex._do_delete_my_messages = AsyncMock()
    for ids in ([], [7]):
        out = await ex._execute_inner("delete_my_message", {"msg_ids": ids, "new_text": value})
        assert out.startswith("Ошибка")
    ex._do_delete_my_messages.assert_not_called()


@pytest.mark.asyncio
async def test_edit_rights_and_second_revision(db):
    await db.save_message(CID, 6, 5, "Маша", "", None, "чай?")
    await db.save_message(CID, 7, 99, "Славик", "", None, "чай", is_bot=True)
    m = NS(id=7, sender_id=99, message="чай", date=datetime.now(timezone.utc),
           reply_to=NS(forum_topic=True, reply_to_top_id=3, reply_to_msg_id=6))
    client = NS(get_me=AsyncMock(return_value=NS(id=99)), get_messages=AsyncMock(return_value=m),
                edit_message=AsyncMock())
    ex = ToolDispatchMixin()
    ex.ctx = NS(client=client, chat_id=CID, msg_id=9, sender_id=5, db=db, thread_id=3, chat={}, is_owner=False)
    for sender, topic, ok in ((4, 3, False), (5, 8, False), (5, 3, True)):
        ex.ctx.sender_id, ex.ctx.thread_id = sender, topic
        result = await ex._execute_inner("delete_my_message", {"msg_ids": [7], "new_text": "чай + ром"})
        assert ("изменён" in result) == ok
    client.edit_message.assert_awaited_once()
    db.find_turn_by_sent_msg_id = AsyncMock(return_value={"sent_msg_ids": [7], "final_text": "**чай**"})
    async def block():
        return await build_reply_thread_and_artifact_block(
            db, chat_id=CID, sender_name="Маша", reply_to_id=7, can_edit_own=True,
            tgt=await db.get_message_by_id(CID, 7))
    assert "чай + ром" in await block()
    db.find_turn_by_sent_msg_id.return_value["final_text"] = "**чай + ром**"
    assert "**чай + ром**" in await block()


def test_distinct_facts_and_exact_search_terms():
    base = dict(family="atomic", subject_user_id=1, statement="Иван любит чай", source_chat_id=CID)
    facts = [base, dict(base, statement="Иван не любит чай"), dict(base, subject_user_id=2),
             dict(base, source_chat_id=7), dict(base, statement="Встреча в 18 часов"),
             dict(base, statement="Встреча в 19 часов"), dict(base, authored_at=24), dict(base, author_id=11)]
    assert _dedup_admitted_facts(facts + [base.copy()]) == facts
    query = '[переслано (цитата, оригинал из канала «Новости»)] «Оно» #42 #43 1 2026 [#12345] #123456'
    cleaned = clean_recall_query(query)
    assert "Новости" not in cleaned and "#123" not in cleaned and "#42 #43" in cleaned
    assert {"оно", "42", "43", "1", "2026"} <= set(_fts_content_terms(query))
    url = "https://t.me/Example/123#12345"
    assert clean_recall_query(url) == url and _fts_content_terms(url) == [url.lower()]
    assert clean_recall_query("[цитата из книги]") == "[цитата из книги]"


@pytest.mark.asyncio
async def test_lore_epoch_and_single_load(db, monkeypatch):
    import aiosqlite
    await db.upsert_lore("old", "Old", "", "Old")
    started, resume = asyncio.Event(), asyncio.Event()
    original, reads = aiosqlite.Cursor.fetchall, []

    async def delayed(cur):
        rows = await original(cur)
        if cur.description and "slug" in {col[0] for col in cur.description}:
            reads.append(len(rows))
            if len(reads) == 1:
                started.set()
                await resume.wait()
        return rows

    monkeypatch.setattr(aiosqlite.Cursor, "fetchall", delayed)
    tasks = asyncio.gather(*(db.list_lore() for _ in range(5)))
    await asyncio.wait_for(started.wait(), 2)
    await db.delete_lore("old")
    resume.set()
    assert await tasks == [[]] * 5
    assert reads == [1, 0] and await db.list_lore() == []


@pytest.mark.asyncio
async def test_partial_ro_pool_closes_failed_reader(tmp_path, monkeypatch):
    import aiosqlite
    original, readers = aiosqlite.Connection.create_function, []

    async def configure(conn, *args, **kw):
        readers.append(conn)
        if len(readers) == 3:
            raise sqlite3.OperationalError("failed reader")
        return await original(conn, *args, **kw)

    monkeypatch.setattr(aiosqlite.Connection, "create_function", configure)
    d = Database(tmp_path / "pool.db")
    await d.connect()
    try:
        assert len(d._ro_pool) == 1
        with pytest.raises(ValueError):
            await readers[-1].execute("SELECT 1")
    finally:
        await d.close()


@pytest.mark.asyncio
async def test_lore_timeout_reuses_completed_lane(db):
    await db.upsert_lore("test", "Рудольф", "рудольф", "Рудольф")
    db.search_lore = AsyncMock(wraps=db.search_lore)
    async def stall(*a, **kw):
        await asyncio.sleep(5)
    db.fts_search_vec = AsyncMock(side_effect=stall)
    rows, status = await search_lore_in_time(db, budget_sec=.2, query="рудольф", chat_id=CID)
    assert status == "local:timeout" and rows[0]["slug"] == "test"
    db.search_lore.assert_awaited_once()


@pytest.mark.asyncio
async def test_google_rotation_prefix_cooldown_and_terra_bulk():
    client = LLMClient(Settings(google_genai_api_keys=("A", "B"), openrouter_api_key="", cliproxy_api_key="c"))
    seen = []
    def respond(req):
        seen.append((req.url.host, req.headers.get("authorization"), json.loads(req.content)["model"]))
        return httpx.Response(200, json={"choices": [{"message": {"content": "да"}}]})
    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    msg = [{"role": "user", "content": "тест"}]
    model = "gemini-3.5-flash-lite"
    try:
        for prefix in ("", "google/", "openrouter/google/"):
            await client.chat_complete(msg, model=prefix + model, allow_fallback=False)
        assert [h for _, h, _ in seen] == ["Bearer A", "Bearer B", "Bearer A"]
        assert all(host == "generativelanguage.googleapis.com" for host, _, _ in seen)
        client._cool_google_key(0, model, 404)
        client._cool_google_key(1, model, 429)
        with pytest.raises(RuntimeError):
            await client.chat_complete(msg, model=model, allow_fallback=False)
        assert len(seen) == 3
        for key in ("chat_digest", "chat_scan_1"):
            await client.chat_complete(msg, model=TERRA, session_key=key)
            with pytest.raises(RuntimeError):
                await client.chat_complete(msg, model=TERRA, session_key=key, allow_fallback=False)
        assert len(seen) == 5 and all(m != TERRA for _, _, m in seen)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_scaledown_cooldown_survives_restart(db):
    client = LLMClient(Settings(openrouter_api_key="local"))
    try:
        await client.restore_decisions_cooldown(db)
        client._http.post = AsyncMock(return_value=httpx.Response(402))
        with pytest.raises(RuntimeError, match="402"):
            await client._call_openrouter_decisions("state", {"q": {"type": "noul", "question": "ok?"}}, model="scaledown/classify-1")
        client._decisions_402_until = 0
        await client.restore_decisions_cooldown(db)
        assert 21590 < client._decisions_402_until - time.monotonic() <= 21600
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [True, False])
async def test_dream_tokens_in_real_log(db, nested):
    await db.save_message(CID, 1, 1, "Маша", "", None, "День прошёл хорошо")
    engine = MemoryEngine(db)
    tokens = dict(prompt_tokens=3000, completion_tokens=120)
    model = "opencode-go/glm-5.3-flash"
    llm = NS(chat_complete=AsyncMock(return_value=dict(content='{"insights":[]}', model=model,
             **({"usage": tokens} if nested else tokens))))
    result = await run_chat_dream(db, engine, llm, CID, force=True, model_override="requested")
    assert result["ok"]
    log = (await engine.list_dream_logs(CID))[0]
    assert (log["model"], log["input_tokens"], log["output_tokens"]) == (model, 3000, 120)
    assert log["cost_usd"] > 0


@pytest.mark.asyncio
async def test_vault_invalidation_and_reset(db):
    desc = "Лис сидит на крыше."
    mid = await db.save_media_item(CID, 1, "photo", "старое", "тег", "старое сообщение", desc,
                                   "test.jpg", "image/jpeg", source_kind="auto_photo", sender_name="Иван")
    vid = await db.upsert_vec_item(chat_id=CID, thread_id=0, kind="vault", ref_id=mid, ts=time.time(),
                                  author="Иван", text="старое", vec_blob=b"xx", dim=1)
    assert backfill_vault_titles(db.path, apply=True)["updated"] == 1
    with sqlite3.connect(db.path) as conn:
        assert conn.execute("SELECT vec,dim FROM vec_index WHERE id=?", (vid,)).fetchone() == (None, 0)
        conn.execute("UPDATE vec_index SET vec=?,dim=1 WHERE id=?", (b"xx", vid))
    assert backfill_vault_titles(db.path, reset_stale_vecs=True)["updated"] == 1
    assert backfill_vault_titles(db.path, reset_stale_vecs=True, apply=True)["updated"] == 1
    assert backfill_vault_titles(db.path, reset_stale_vecs=True, apply=True)["updated"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("gaps,edit,blocked", [({1}, True, True), ({1, 2, 3}, False, True),
                                                ({1}, False, False), ({2}, True, False)])
async def test_reference_slots_on_file_and_background_jobs(db, gaps, edit, blocked):
    png = _tiny_png_bytes((100, 120, 130))
    llm = NS(generate_image=AsyncMock(return_value=(png, "image/png")))
    sender = NS(send_file_safe=AsyncMock(return_value=9001))
    pipe = ArtPipeline(settings=Settings(db_path=db.path), db=db, llm=llm, sender=sender)
    pipe._get_chat_roster = AsyncMock(return_value=[])
    pipe._archive_generated_to_chat_gallery = AsyncMock()
    pipe.run_prompt_master = AsyncMock(return_value={"prompt": "scene"})
    pipe._download_safe_ref_url = AsyncMock(side_effect=lambda url, **kw:
        None if int(url[-1]) in gaps else (png, "image/png"))
    await db.set_setting("visual_qa_enabled", "0")
    urls = ["https://example.org/" + str(i) for i in (1, 2, 3)]
    args = dict(chat=await db.get_chat(CID), client=NS(get_me=AsyncMock(return_value=NS(id=999))),
                raw_request="заказ", user_id=8, user_name="Маша", ref_urls=urls, edit_mode=edit)
    if blocked:
        with pytest.raises(RuntimeError, match="#1"):
            await pipe.generate_sync(**args)
    else:
        await pipe.generate_sync(**args)
    job = pipe.spawn_background_art(chat_id=CID, reply_to_msg_id=14, ask={"text": "первоначальный заказ"}, **args)
    await asyncio.gather(*list(pipe._tasks))
    if blocked:
        assert job.status == "failed" and "#1" in job.error
        llm.generate_image.assert_not_called()
        sender.send_file_safe.assert_not_called()
    else:
        assert job.status == "done", job.error
        assert pipe.run_prompt_master.await_count == 2
        for call in pipe.run_prompt_master.await_args_list:
            labels = call.kwargs["ref_image_labels"]
            assert [s.split("#")[1].split()[0] for s in labels] == [str(i) for i in range(1,4) if i not in gaps]
            assert f"#{min(gaps)}" in call.kwargs["ref_context"][0]
        assert "первоначальный заказ" in pipe.run_prompt_master.await_args.args[0]
        assert "первоначальный заказ" not in llm.generate_image.await_args.args[0]


def test_cast_structured_once():
    prompt = "cast (old):\n- old\nScene: a park"
    once = _scene_with_cast(prompt, ["герой"])
    assert "old" not in once and "Scene: a park" in once and once.count("герой") == 1
    assert _scene_with_cast(once, ["герой"]) == once


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, "{", "{}", '{"do":"maybe"}', '{"do":"send"}'])
async def test_art_decision_timeout_and_json(db, answer):
    chat = AsyncMock(return_value={"content": answer})
    if answer is None:
        chat.side_effect = asyncio.TimeoutError()
    decision = await ask_slavik_about_art(db=db, llm=NS(chat_complete=chat), settings=Settings(),
        chat=await db.get_chat(CID), author="Маша", order="рисунок", full_order="я" * 4000 + "последняя правка",
        remark="потерян герой", image_part=None, can_redo=True)
    assert decision.available == (answer == '{"do":"send"}')
    assert bool(decision.error) != decision.available
    assert "последняя правка" in chat.await_args.args[0][-1]["content"][0]["text"]


@pytest.mark.asyncio
async def test_diagnostics_independent_threshold_and_retry_after_restart(db):
    diag = DiagnosticsMonitor(db, 1)
    alert = AsyncMock(return_value=False)
    await diag.note_helper("memory", False, alert_fn=alert)
    for _ in range(3):
        await diag.note_helper("lore", False, alert_fn=alert)
    assert HELPERS["memory"][0] not in alert.await_args.args[0]
    assert not await db.get_setting("helper_down:memory", "")
    assert await db.get_setting("helper_down:lore") == "pending:down"
    diag = DiagnosticsMonitor(db, 1)
    alert.return_value = True
    assert await diag.note_helper("lore", False, alert_fn=alert) == "down"
    assert await diag.note_helper("lore", False, alert_fn=alert) == ""
    alert.return_value = False
    await diag.note_helper("lore", True, alert_fn=alert)
    assert not diag.helper_healthy("lore")
    alert.return_value = True
    assert await diag.note_helper("lore", True, alert_fn=alert) == "restored"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish,expected", [("stop", 2), ("length", 0)])
async def test_digest_grounded_coverage(finish, expected):
    rows = [dict(msg_id=i, ts=1700000000+i, sender_name="А", text="в тексте [#9999 не источник]")
            for i in (341, 342)]
    llm = NS(chat_complete=AsyncMock(return_value={"content":"#341 #341 #9999", "finish_reason":finish}))
    ex = NS(ctx=NS(chat_id=CID, thread_id=0, chat={"aux_model_override":"test"}, llm=llm, turn_id="t"),
            _resolve_time_bounds=lambda **kw: (None, None, ""),
            _resolve_topic_ids=AsyncMock(return_value=([], {})),
            _fetch_tg_history=AsyncMock(return_value=(rows, "день")))
    out = await run_chat_digest(ex, focus="итоги")
    assert "извлечено уникальных=2" in out and "Передано с источниками=1" in out
    assert ("ЧАСТИЧНЫЙ" in out) == (expected == 0) and "#9999" not in out
    assert ("реально обработано=2" if expected else "суммаризатором=0") in out


@pytest.mark.asyncio
async def test_exact_quota_boundary(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("slavik_bot.quotas.asyncio.sleep", sleep)
    check = AsyncMock(side_effect=[NS(allowed=False, retry_after=90), NS(allowed=True)])
    assert (await consume_art_when_ready(check)).allowed
    sleep.assert_awaited_once_with(90)
    assert not (await consume_art_when_ready(AsyncMock(return_value=NS(allowed=False, retry_after=91)))).allowed


def test_predeploy_gate_fails_closed(monkeypatch):
    monkeypatch.setattr(pre_deploy_check, "CORE_TESTS", ["tests/missing-required-test.py"])
    assert pre_deploy_check.run_core_tests("unused") != 0
    monkeypatch.setattr(pre_deploy_check, "run_art_smoke", Mock(return_value=7))
    assert pre_deploy_check.main(["--skip-pytest", "--art", "job"]) == 7


@pytest.mark.asyncio
async def test_replay_fails_on_renderer_error(db, tmp_path, monkeypatch):
    monkeypatch.setattr(art_replay, "load_case", lambda *a: dict(job="x", gen=dict(edit_mode=0,
        raw_request="тест", chat_id=CID, ref_notes=""), old={}, blocks={}))
    monkeypatch.setattr(ArtPipeline, "run_prompt_master", AsyncMock(return_value={"prompt":"test"}))
    monkeypatch.setattr(LLMClient, "generate_image", AsyncMock(side_effect=RuntimeError("renderer error")))
    args = NS(jobs=["x"], db=db.path, draw=True, orders="", conc=1, out=tmp_path)
    original = art_replay.os.umask(0o077)
    try:
        assert await art_replay.replay(args) == 1
        assert "renderer error" in json.loads((tmp_path / "x.json").read_text())["error"]
    finally:
        art_replay.os.umask(original)


@pytest.mark.asyncio
async def test_distinct_facts_survive_write_and_maintenance(db):
    engine = MemoryEngine(db)
    await engine.ensure_schema()
    text = "Иван каждую среду собирается проводить встречи в "
    for i, end in enumerate(("18 часов", "19 часов", "19 часов"), 1):
        await engine.upsert_memory_item(chat_id=CID, statement=text + end, family="atomic",
                                        subject_user_id=7, source_msg_id=i, speaker_user_id=7)
    await engine.deduplicate_active_items(CID)
    rows = await db.conn.execute_fetchall("SELECT statement FROM memory_items WHERE scope_chat_id=? AND status='active'", (CID,))
    assert sorted(r[0] for r in rows) == [text+"18 часов", text+"19 часов"]


@pytest.mark.asyncio
async def test_clarification_reaches_generator_and_review(db):
    await db.set_setting("visual_qa_enabled", "1")
    png = _tiny_png_bytes()
    llm = NS(generate_image=AsyncMock(return_value=(png, "image/png")))
    pipe = ArtPipeline(settings=Settings(db_path=db.path), db=db, llm=llm,
                       sender=NS(send_file_safe=AsyncMock(return_value=9001)))
    pipe._get_chat_roster = AsyncMock(return_value=[])
    pipe._archive_generated_to_chat_gallery = AsyncMock()
    pipe.visual_qa_check = AsyncMock(return_value=(True, ""))
    async def plan(*args, **kw):
        assert "исходный заказ" in args[0]
        assert pipe.attach_clarification_to_active_job(CID, "добавь шарф", user_id=8, target_job_id=job.job_id)
        return {"prompt":"scene"}
    pipe.run_prompt_master = plan
    job = pipe.spawn_background_art(chat_id=CID, chat=await db.get_chat(CID), reply_to_msg_id=14,
                                   client=NS(get_me=AsyncMock(return_value=NS(id=999))), user_id=8, user_name="Маша",
                                   raw_request="пересказ", ask={"text":"исходный заказ"})
    await asyncio.gather(*list(pipe._tasks))
    assert job.status == "done", job.error
    assert "добавь шарф" in job.full_order and "добавь шарф" in llm.generate_image.await_args.args[0]
    assert "исходный заказ" not in llm.generate_image.await_args.args[0]
    assert pipe.visual_qa_check.await_args.kwargs["raw_request"] == job.full_order


def test_explicit_provider_gemini_routing_honors_configured_keys():
    llm = LLMClient(Settings(
        openrouter_api_key="or-live",
        opencode_go_api_key="oc-live",
        google_genai_api_keys=("g1",),
        cliproxy_api_key="cp-live",
    ))
    llm.configure_custom_provider("https://custom.example/v1", "ck")
    url_or, _, wire_or = llm._resolve_endpoint("openrouter/google/gemini-2.5-flash")
    assert "openrouter.ai" in url_or and wire_or == "google/gemini-2.5-flash"
    url_oc, _, wire_oc = llm._resolve_endpoint("opencode-go/gemini-decision-1")
    assert "opencode" in url_oc and wire_oc == "gemini-decision-1"
    url_cu, _, wire_cu = llm._resolve_endpoint("custom/gemini-2.5-pro")
    assert url_cu == "https://custom.example/v1" and wire_cu == "gemini-2.5-pro"
    url_gg, _, wire_gg = llm._resolve_endpoint("gemini-2.5-flash")
    assert "generativelanguage.googleapis.com" in url_gg and wire_gg == "gemini-2.5-flash"


def test_scene_with_cast_strips_blank_line_and_markdown_headers():
    p = "Cozy room.\n\n**CAST:**\n\n- Old Alice\n- Old Bob\n\nWarm light."
    out = _scene_with_cast(p, ["New Alice"])
    assert "Old Alice" not in out and "Old Bob" not in out
    assert "Cozy room." in out and "Warm light." in out and out.count("New Alice") == 1


@pytest.mark.asyncio
async def test_can_modify_own_dm_and_4000_char_guard():
    from slavik_bot.tool_domains._shared import can_modify_own, edit_own_message
    db = NS(get_message_by_id=AsyncMock(return_value=None))
    me = NS(id=999)
    m = NS(id=50, sender_id=999, date=datetime.now(timezone.utc), reply_to=None)
    client = NS(get_me=AsyncMock(return_value=me), get_messages=AsyncMock(return_value=m))
    c = NS(is_owner=False, is_dm=True, chat_id=42, sender_id=42, msg_id=51, thread_id=0, db=db, client=client, chat={})
    assert await can_modify_own(c, me, m) is True
    with pytest.raises(ValueError, match="4000"):
        await edit_own_message(c, 50, "я" * 4001)


@pytest.mark.asyncio
async def test_same_statement_punctuation_and_negation_safety(db):
    engine = MemoryEngine(db)
    await engine.ensure_schema()
    r1 = await engine.upsert_memory_item(chat_id=CID, statement="Алекс собирает мини-ПК для дома", family="atomic", subject_user_id=7)
    r2 = await engine.upsert_memory_item(chat_id=CID, statement="Алекс собирает мини-ПК для дома!", family="atomic", subject_user_id=7)
    r3 = await engine.upsert_memory_item(chat_id=CID, statement="Алекс не собирает мини-ПК для дома", family="atomic", subject_user_id=7)
    assert r2.get("deduped") is True and r2["id"] == r1["id"]
    assert not r3.get("deduped") and r3["id"] != r1["id"]


@pytest.mark.asyncio
async def test_art_review_redo_when_can_redo_false_sends(db):
    chat = AsyncMock(return_value={"content": '{"do": "redo", "say": "ладно, пусть будет"}'})
    decision = await ask_slavik_about_art(
        db=db, llm=NS(chat_complete=chat), settings=Settings(),
        chat=await db.get_chat(CID), author="Маша", order="рисунок", full_order="рисунок",
        remark="мелкий промах", image_part=None, can_redo=False, can_say=True,
    )
    assert decision.available is True and decision.redo is False and decision.say == "ладно, пусть будет"


@pytest.mark.asyncio
async def test_sticker_pack_without_user_avatar_does_not_crash(db):
    png = _tiny_png_bytes((255, 255, 255))
    llm = NS(generate_image=AsyncMock(return_value=(png, "image/png")))
    sender = NS(send_file_safe=AsyncMock(return_value=9002), send_burst=AsyncMock(return_value=[9003]))
    pipe = ArtPipeline(settings=Settings(db_path=db.path), db=db, llm=llm, sender=sender)
    pipe._fetch_avatar = AsyncMock(return_value=None)
    await db.set_setting("visual_qa_enabled", "0")
    job = pipe.spawn_sticker_pack_sheet(
        client=NS(get_me=AsyncMock(return_value=NS(id=999))),
        chat=await db.get_chat(CID), chat_id=CID, reply_to_msg_id=15,
        user_id=8, user_name="Маша", raw_request="котик стикеры",
        include_sender_avatar=True, count=4,
    )
    await asyncio.gather(*list(pipe._tasks))
    assert job.status != "failed" or "Не удалось загрузить ни один из указанных референсов" not in job.error


@pytest.mark.asyncio
async def test_style_coach_and_theory_strip_think_leak_and_riddle_discipline():
    from slavik_bot.style_coach import COACH_PRINCIPLES, _strip_coach_think, generate_style_coach_hint
    from slavik_bot.tool_domains.hypotheses import consult_theories
    from slavik_bot.tool_domains import toster_archive as ta

    assert _strip_coach_think("hidden reasoning\nGive one line.</think>Точно, копаю дальше") == "Точно, копаю дальше"
    assert _strip_coach_think("<think>secret</think>\nЖивой заход") == "Живой заход"
    assert "угадайк" in COACH_PRINCIPLES.lower()

    llm = NS(chat_complete=AsyncMock(return_value={"content": "Give one line.</think>Живой тон без догадки", "model": "opencode-go/glm-5.3-flash"}))
    res = await generate_style_coach_hint(
        llm, chat_id=CID, chat_title="Чат", sender_name="Embro",
        trigger_text="славик отгадывай", recent_msgs=[],
    )
    assert res["ok"] and res["hint"] == "Живой тон без догадки" and "</think>" not in res["hint"]

    llm_th = NS(chat_complete=AsyncMock(return_value={"content": "draft reasoning</think>Версия 1: логотипы с животными", "model": "opencode-go/glm-5.4"}))
    th_out = await consult_theories(llm_th, ("opencode-go/glm-5.4",), goal="найти общее", facts="5 колобков", draft="")
    assert "логотипы с животными" in th_out and "</think>" not in th_out

    st = Settings()
    assert ta.chat_allowed(st, -1003931608844)
    assert not ta.chat_allowed(st, -1003090698883)


@pytest.mark.asyncio
async def test_custom_show_secret_riddle_mode_and_character_riddles_skill(db):
    from pathlib import Path
    from slavik_bot.games import ChatGameManager
    from slavik_bot.skills_forge import _BUILTIN_SKILL_SLUGS

    assert "character_riddles" in _BUILTIN_SKILL_SLUGS
    skill_txt = (Path(__file__).resolve().parent.parent / "skills" / "character_riddles.md").read_text(encoding="utf-8")
    assert "HOST_ONLY_SECRET" in skill_txt and "toster_archive" in skill_txt and "inspect_image" in skill_txt

    gm = ChatGameManager(db, llm=None)
    started = await gm.start_game(
        CID, "custom_show", starter_id=10, starter_name="Embro",
        topic="Колобки и логотипы", secret_label="Лишний Грок: у остальных животное на логотипе",
    )
    assert started["ok"] is True
    active = await db.get_active_game(CID)
    assert active is not None and active["state"]["phase"] == "playing"
    summary = gm.format_group_context_summary(active)
    assert "HOST_ONLY_SECRET" in summary and "Лишний Грок" in summary

    c1 = await gm.advance_action(CID, "add_clue", target="С Базарией не связано")
    assert c1["ok"] is True and c1["clues_count"] == 1
    s2 = await gm.advance_action(CID, "set_secret", data={"secret": "Раунд 2: новый секрет", "reset_clues": True})
    assert s2["ok"] is True and s2["secret_saved"] is True
    active2 = await db.get_active_game(CID)
    assert active2["state"]["clues"] == [] and "Раунд 2" in gm.format_group_context_summary(active2)
