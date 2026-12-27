"""v37.7: real local SQLite, simulated transports and deterministic evidence."""
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts.audit_s2_authority import audit
from slavik_bot import analysis_jobs as jobs, style_coach
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.harness import TurnLedger, begin_call_scratch, end_call_scratch
from slavik_bot.llm import DecisionProviderCooldownError, LLMClient
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.pricing import infer_subsystem_from_session
from slavik_bot.provider_health import ProviderHealth
from slavik_bot.telemetry import telemetry_scope, current_scope
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.primitives import exec_read_skill
from slavik_bot.tool_domains.video_inspect import VideoInspectMixin

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def db(tmp_path):
    db = Database(tmp_path / "local.db")
    await db.connect()
    await db.upsert_chat(-100, "Test")
    await jobs.write(db, "UPDATE chats SET enabled=1")
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
async def llm():
    client = LLMClient(Settings(
        google_genai_api_keys=tuple(f"key{i}" for i in range(13)),
        custom_llm_base_url="https://custom.test/v1", custom_llm_api_key="custom",
        cliproxy_api_key="cp", muse_image_api_key="m", muse_image_base_url="https://muse.test",
        openrouter_api_key="", opencode_go_api_key="",
    ))
    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: pytest.fail(str(r.url))))
    try:
        yield client
    finally:
        await client.close()


async def test_skill_sections_and_raw_handle(tmp_path):
    raw = Path("skills/video_studio.md").read_text()
    assert len(raw) > 9000 and raw in exec_read_skill(name="video_studio")
    tail = exec_read_skill(name="video_studio#7")
    assert "preflight_verify_media" in tail and "available_sections" in tail
    assert "## 6." not in tail and "truncated=false" in tail
    (tmp_path / "test_one.md").write_text("x" * 34000 + "END")
    (tmp_path / "test_only.md").write_text("second")
    ambiguous = exec_read_skill(name="test", skills_dir=tmp_path)
    assert "test_one" in ambiguous and "test_only" in ambiguous and "second" not in ambiguous
    (tmp_path / "test.md").write_text("exact match")
    assert "exact match" in exec_read_skill(name="test", skills_dir=tmp_path)
    scratch, token = begin_call_scratch()
    try:
        preview = exec_read_skill(name="test_one", skills_dir=tmp_path)
        assert len(preview) <= 32000 and "truncated=true" in preview
        assert scratch.raw_out.endswith("END")
    finally:
        end_call_scratch(token)


async def test_empty_media_tail_and_foreign_word():
    clean = SlavikUserbot._clean_final_text
    for s in ("[]", "[\u200b]", "()", "(\ufeff )"):
        assert clean(s) == ""
    for s in (
        "?", "...", "😍", "Это обычный ответ", "Это слово сәлем", "Нужен Python",
        "Спасибо по-японски будет ありがとう", "По-японски: ありがとう", "Угловая скорость ω",
    ):
        assert clean(s, trigger_text="Как сказать спасибо?") == s


async def test_price_and_scope(db, llm):
    await db._apply_migrations()
    assert [infer_subsystem_from_session(s) for s in (
        "analysis:1:3", "analysis_reduce:1", "bg_task_123", "chat_digest", "emotion_v35"
    )] == ["analysis_map", "analysis_reduce", "background_task", "chat_digest", "emotion_v35"]
    events = []
    llm.set_usage_callback(events.append)
    with telemetry_scope(subsystem="analysis_map"):
        llm._dispatch_usage(model="test", subsystem="main_llm", ok=False,
                            error_kind="http_503", http_status=503, operation="page")
    assert not current_scope()["subsystem"]
    bot = NS(db=db)
    await SlavikUserbot._on_llm_usage(bot, events[0])
    assert await jobs.rows(db, "SELECT subsystem,operation,error_kind,http_status FROM model_usage_log") == [
        dict(subsystem="analysis_map", operation="page", error_kind="http_503", http_status=503)
    ]


async def add_map(db, jid, size=200):
    await jobs.write(db, """INSERT INTO analysis_jobs
        (id,fingerprint,chat_id,actor,trigger,spec,cursor,stage,updated)
        VALUES(?,?,-100,7,500,?,1,'map',?)""", jid, str(jid),
        json.dumps(dict(task="count", instructions="rank", username="x", destination=0, limit=size)), jid)
    await db.conn.executemany("""INSERT INTO analysis_rows(job_id,msg_id,ts,sender_id)
                                VALUES(?,?,1,7)""", [(jid, i) for i in range(1, size+1)])
    await db.conn.commit()


async def test_round_robin_partial_pages_and_models(db, llm):
    await add_map(db, 6)
    await add_map(db, 7, 3)
    bot = NS(db=db, llm=llm)
    calls = []

    async def complete(messages, **kw):
        calls.append((kw["model"], current_scope()["subsystem"]))
        assert not kw["allow_fallback"]
        if current_scope()["subsystem"] == "analysis_reduce":
            return {"content": "отчёт"}
        batch = json.loads(messages[-1]["content"])["data"]
        records = [[r["msg_id"], 1, "ok"] for r in batch]
        if len(calls) == 1:
            records = [[], [1, 90, "bad"], [999, 2, "foreign"], records[1], records[1]]
        fence = chr(96) * 3
        return {"content": fence + "json\n" + json.dumps(dict(rows=records, note="n")) + "\n" + fence}

    llm.chat_complete = complete
    await jobs.tick(bot)
    assert (await jobs.stats(db, 6))["processed"] == 1
    await jobs.tick(bot)
    assert (await jobs.stats(db, 7))["processed"] == 3
    bot._active_turns_count = 1
    await jobs.tick(bot)
    assert (await jobs.stats(db, 6))["processed"] == 81
    assert calls == [(jobs.MAP_MODEL, "analysis_map")] * 3
    await jobs.tick(bot)
    bot._active_turns_count = 0
    await jobs.tick(bot)
    assert (await jobs.stats(db, 6))["processed"] == 200
    await jobs.tick(bot)
    assert calls[-1] == (jobs.FINAL_MODEL, "analysis_reduce")
    assert await jobs.map_model(db, None) == jobs.MODEL
    await db.set_setting("analysis_map_model", "custom/override")
    assert await jobs.map_model(db, llm) == "custom/override"


async def test_map_reserve_does_not_raise_attempts(db, llm):
    await add_map(db, 6)
    await db.set_setting("analysis_map_model", "gemini-3.5-flash-lite")
    await jobs.write(db, "UPDATE analysis_jobs SET attempts=8")
    for i in range(11):
        llm._cool_google_key(i, "gemini-3.5-flash-lite", 429)
    await jobs.tick(NS(db=db, llm=llm))
    job = (await jobs.rows(db, "SELECT * FROM analysis_jobs"))[0]
    assert job["attempts"] == 8 and 85 < job["wake"] - time.time() <= 90
    assert job["error"] == "DecisionProviderCooldownError"
    llm.health.google_keys.clear()
    llm.chat_complete = AsyncMock(return_value=dict(content='{"rows":[[0,1,"bad"]]}'))
    with pytest.raises(ValueError, match="no valid"):
        await jobs.classify_page(NS(llm=llm), job, json.loads(job["spec"]), [{"msg_id": 1}])


async def test_poison_row_shrinks_and_skips_instead_of_stalling(db, llm):
    await add_map(db, 9, size=2)
    await jobs.write(db, "UPDATE analysis_jobs SET attempts=7, error='RuntimeError ' WHERE id=9")
    llm.chat_complete = AsyncMock(side_effect=RuntimeError("empty_response"))
    await jobs.tick(NS(db=db, llm=llm))
    rows_after = await jobs.rows(db, "SELECT msg_id, label FROM analysis_rows WHERE job_id=9 ORDER BY msg_id")
    assert rows_after[0]["label"] == "skipped:RuntimeError"
    assert rows_after[1]["label"] is None


async def test_account_probe_per_model_and_google503(llm, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("slavik_bot.provider_health.time", NS(monotonic=lambda: clock[0]))
    h = llm.health
    for delay in (180, 600, 1800):
        assert h.acquire("custom")
        h.finish("custom", 402)
        h.finish("custom", 402)
        assert h.remaining("custom") == delay and not h.acquire("custom")
        clock[0] += delay
    assert h.acquire("custom") and not h.acquire("custom")
    h.finish("custom", 200)
    assert not h.remaining("custom") and not ProviderHealth().remaining("custom")
    for code in ("group_denied", "model_access_frozen"):
        llm._mark_model_cooldown("custom/a", 403, code)
        assert llm._cooldown_remaining("custom/a") > 21590
        assert not llm._cooldown_remaining("custom/b")
    llm._http.post = AsyncMock(return_value=httpx.Response(503, request=httpx.Request("POST", "https://test")))
    with pytest.raises(httpx.HTTPStatusError):
        await llm.chat_complete([{"role":"user","content":"x"}], model="gemini-3.5-flash-lite", allow_fallback=False)
    assert len(h.google_keys) == 1 and not llm._cooldown_remaining("gemini-3.5-flash-lite")
    assert await jobs.map_model(NS(get_setting=AsyncMock(return_value="")), llm) == jobs.MAP_MODEL


async def test_muse_breakers_and_style_reserve(llm, monkeypatch):
    llm._http.post = AsyncMock(return_value=httpx.Response(
        503, json={"error":{"message":"no usable account in pool"}}, request=httpx.Request("POST", "https://test")))
    with pytest.raises(RuntimeError):
        await llm._generate_image_muse("x", [], "", time.monotonic())
    assert llm._http.post.await_count == 1
    assert llm.health.remaining("muse/image") and not llm.health.remaining("muse-chat")
    assert await llm.muse_idea("test") == ""
    assert llm.health.remaining("muse-chat")
    h = ProviderHealth()
    for _ in range(2):
        h.finish("muse/image", 502, "upstream replied with text only")
    assert 119 < h.remaining("muse/image") <= 120
    monkeypatch.setattr(style_coach, "_style_coach_fallback_chain", lambda *a: ["custom/b", "custom/c"])
    llm.chat_complete = AsyncMock(side_effect=[RuntimeError("403"), {"content":"ok"}])
    await style_coach._call_style_llm(llm, mdl="custom/a", sys_msg="s", user_msg="u",
        temperature=0.2, max_tokens=30, reasoning_effort="none", session_key="style_coach", timeout=6)
    assert [c.kwargs["model"] for c in llm.chat_complete.await_args_list] == ["custom/a","gpt-6-luna"]


async def test_google_and_decision_attempts(llm):
    events = []
    llm.set_usage_callback(events.append)
    q = {"q":{"type":"noul","instructions":"test"}}
    llm._http.post = AsyncMock(side_effect=[
        httpx.Response(429), httpx.Response(503), httpx.ReadTimeout("timeout"),
        httpx.Response(200,json={"answers":{"q":{"noul":0.4}}}),
        httpx.Response(200,json={"choices":[{"message":{"content":"{}"}}]}),
    ])
    await llm._call_google_decisions("text", q)
    with pytest.raises(KeyError):
        await llm._cliproxy_decision("text",q,"gpt-6-luna","decision_scout",3)
    assert [(e["ok"],e["http_status"],e["error_kind"]) for e in events] == [
        (False,429,"http_429"), (False,503,"http_503"), (False,None,"timeout"),
        (True,200,""), (False,200,"missing_answer")]


async def test_video_inspect_no_observations(db, llm):
    await db.set_setting("aux_model", "text-only")
    await db.set_setting("vision_model", "vision")
    llm._prepare_video_for_tinsel = AsyncMock(return_value=(b"x"*500, "video/mp4", {"has_audio":False}))
    llm._build_timestamped_contact_sheet = AsyncMock(return_value=b"sheet")
    llm.vision_describe = AsyncMock(return_value="Не могу выполнить этот запрос: изображение/видео не было приложено (файл не читается)")
    llm._order_candidates_by_cooldown = lambda candidates: []
    inspector = VideoInspectMixin()
    inspector.ctx = NS(chat={}, db=db, llm=llm, settings=llm.settings)
    inspector._read_ws_file = lambda p: (Path(p), b"x"*500)
    scratch, token = begin_call_scratch()
    try:
        result = await inspector._do_inspect_video(file_path="test.mp4")
        assert not scratch.ok and "no_observations" in result
        assert scratch.side_effects["video"]["visual_status"] == "unavailable"
        assert llm.vision_describe.await_args.kwargs["model"] == "vision"
        llm.vision_describe.return_value = "На первом кадре мяч"
        report = await llm.video_describe(b"x"*500)
        assert report["ok"] and not report["native_video"]
    finally:
        end_call_scratch(token)


async def test_failed_inline_gif_and_reaction():
    ledger = TurnLedger()
    facts = ledger.delivery_facts([{"tool": "inline_gif", "ok": False}], reaction=True)
    assert facts == {"delivered_kinds":["reaction"], "undelivered":["gif"]}
    ledger.record_artifact(kind="document", msg_id=123)
    assert ledger.delivery_facts([], media=True)["delivered_kinds"] == ["document"]


async def test_authority_and_offline_rollback(db):
    engine = MemoryEngine(db)
    await engine.ensure_schema()

    async def situation(title, tier=1):
        result = await engine.upsert_memory_item(
            chat_id=-100, family="situation", kind="situation", title=title,
            statement=title, source_msg_id=100, authority_tier=tier,
            provenance="inferred" if tier==1 else "admin_policy")
        return result["id"]

    async def legacy(parent):
        record = await engine.change_item(item_id=parent, op="supersede", authority_tier=4,
            statement=f"Обновление {parent}", reason="compress_situation_update", expected_chat_id=-100)
        return record["new_id"]

    original = await situation("История первого похода")
    await jobs.write(db, "UPDATE memory_items SET confidence=0.43 WHERE id=?", original)
    revised = await engine.update_inferred_item(item_id=original, expected_chat_id=-100,
        source_msg_id=101, statement="Продолжение первого похода")
    new_id = revised["new_id"]
    sql = "SELECT provenance,authority_tier,confidence FROM memory_items WHERE id=?"
    assert (await jobs.rows(db, sql, new_id))[0] == dict(provenance="inferred",authority_tier=1,confidence=0.43)
    bad1 = await legacy(new_id)
    bad2 = await legacy(bad1)
    pinned = await legacy(await situation("Закреплённая серия про горы"))
    await jobs.write(db, "UPDATE memory_items SET pinned=1 WHERE id=?", pinned)
    protected = await legacy(await situation("Настоящее правило владельца", tier=4))
    with pytest.raises(PermissionError):
        await engine.update_inferred_item(item_id=protected, expected_chat_id=-100,
            source_msg_id=10, statement="Новый вывод")
    path = db.path
    await db.close()
    dry = audit(path)
    assert set(dry["ids"]) == {bad1,bad2}
    assert set(dry["disputed"]) == {pinned,protected}
    first = audit(path, "apply")
    assert Path(first["backup"]).exists()
    assert audit(path, "apply")["eligible"] == 0
    from contextlib import closing
    with closing(sqlite3.connect(path)) as conn:
        for i in (bad1,bad2):
            assert conn.execute(sql,(i,)).fetchone() == ("inferred",1,0.43)
        assert conn.execute(sql,(protected,)).fetchone()[1] == 4
    assert audit(path, "rollback")["restored"] == 2
    assert audit(path) == dry
    await db.connect()


async def test_job_start_and_status_estimate(db, llm):
    ctx = NS(db=db, llm=llm, chat_id=-100, sender_id=7, msg_id=500, jobs_enabled=True,
             trigger_kind="direct", trigger_text="Разбери историю", delivery_topic=0,
             delivery_reply=500, is_dm=False, is_owner=False, sender_username="x")
    start = json.loads(await jobs.command(ctx, dict(action="start", limit=801)))
    status = json.loads(await jobs.command(ctx, dict(action="status", job_id=start["id"])))
    for data in (start, status):
        assert data["rows_local"] == data["rows_collected"] == data["rows_classified"] == 0
        assert data["map_calls_estimate"] == 11 and data["model"] == jobs.MAP_MODEL
        assert data["rows_remaining"] == 0 and data["next_retry_at"] is None


async def test_google_reserve_includes_busy_keys_and_rotations(llm):
    model = "gemini-3.5-flash-lite"
    for idx in range(9):
        llm._cool_google_key(idx, model, 503)
    llm.health.google_busy[9] = 1
    llm._http.post = AsyncMock(return_value=httpx.Response(429, request=httpx.Request("POST", "https://test")))
    with telemetry_scope(subsystem="analysis_map"), pytest.raises(DecisionProviderCooldownError):
        await llm.chat_complete([{"role": "user", "content": "data"}], model=model, allow_fallback=False)
    assert llm._http.post.await_count == 1
    assert llm._http.post.await_args.kwargs["headers"]["Authorization"] == "Bearer key10"
    assert llm.health.google_map_capacity(model, 13)[0] == 2
    assert llm.health.google_map_capacity(model, 13)[1] > 0


async def test_partial_wave_preserves_progress_and_sleep(db, llm):
    await add_map(db, 1, size=170)
    bot = NS(db=db, llm=llm)
    llm.chat_complete = AsyncMock(side_effect=[
        dict(content=json.dumps({"rows": [[i, 1, "ok"] for i in range(1, 81)]})),
        dict(content=json.dumps({"rows": [[81, 1, "ok"]]})),
        DecisionProviderCooldownError(retry_after_s=2000),
    ])
    await jobs.tick(bot)
    await jobs.tick(bot)
    assert (await jobs.stats(db, 1))["processed"] == 81
    job = (await jobs.rows(db, "SELECT * FROM analysis_jobs"))[0]
    assert job["attempts"] == 0 and 295 < job["wake"] - time.time() <= 300
