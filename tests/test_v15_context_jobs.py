"""Offline protocol tests with a real file DB. Telegram and Terra are simulated."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot import analysis_jobs as jobs
from slavik_bot.db import Database
from slavik_bot.memory import mark_other_topic_rows
from slavik_bot.pricing import evaluate_turn_anomalies
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.turn_context import TurnUpdates, choose, resolve


class Client:
    def __init__(self):
        self.pages = []
        self.closed = False

    async def __call__(self, req):
        assert req.peer == -55
        return NS(topics=[NS(id=26369, title="Иллюстрации", closed=self.closed)])

    async def get_messages(self, chat_id, ids):
        if isinstance(ids, list):
            return [
                NS(id=i, chat_id=chat_id, sender_id=999, reply_to_msg_id=30001, reply_to=None) for i in ids
            ]
        header = NS(forum_topic=True, reply_to_top_id=26369, reply_to_msg_id=26369)
        return NS(chat_id=chat_id, id=ids, reply_to=header if ids == 31878 else None, sender_id=77)

    async def iter_messages(self, cid, offset_id, limit):
        self.pages.append(offset_id)
        for mid in range(offset_id - 1, max(0, offset_id - limit - 1), -1):
            yield NS(
                id=mid,
                chat_id=cid,
                date=datetime.fromtimestamp(1796000000 + mid, timezone.utc),
                sender_id=mid % 9 + 1,
                sender=NS(first_name="Участник"),
                reply_to=None,
                media=None,
                raw_text=f"Реплика {mid}",
                reply_to_msg_id=None,
            )


@pytest.fixture
async def ctx(tmp_path):
    db = Database(tmp_path / "test.sqlite")
    await db.connect()
    try:
        await db.upsert_chat(-55, "чат")
        await jobs.write(db, "UPDATE chats SET enabled=1")
        yield ToolContext(
            client=Client(),
            db=db,
            llm=None,
            memory=None,
            quotas=None,
            sender=None,
            art=None,
            fish=None,
            sandbox=None,
            settings=NS(owner_id=1, db_path=db.path),
            chat=await db.get_chat(-55),
            chat_id=-55,
            msg_id=30001,
            sender_id=77,
            sender_name="Автор",
            trigger_text="Разбери 30 тысяч сообщений",
            jobs_enabled=True,
        )
    finally:
        await db.close()


async def test_forum_target_and_author_updates(ctx):
    await choose(ctx, dict(reply_to_msg_id=31878, topic_id=26369))
    assert ctx.delivery_topic == 26369 and ctx.delivery_reply == 31878
    assert (ctx.thread_id, ctx.msg_id) == (0, 30001)
    with pytest.raises(ValueError):
        await resolve(ctx.client, -55, 1, 31878)
    ctx.client.closed = True
    with pytest.raises(ValueError):
        await resolve(ctx.client, -55, 26369)
    await choose(ctx, {"reset": True})
    assert ctx.delivery_reply == 30001
    await ctx.db.save_message(-55, 30001, 77, "Автор", "", None, "файл")
    updates = ctx.updates = TurnUpdates(30001)
    await updates.poll(ctx)
    ctx.sent_msg_ids_in_turn.append(30002)
    for mid, uid, tid, txt in [
        (30003, 10, 0, "чужое"),
        (30004, 77, 2, "другая тема"),
        (30005, 77, 0, "не архивом"),
    ]:
        await ctx.db.save_message(-55, mid, uid, "Автор", "", 30002, txt, thread_id=tid)
    executor = ToolExecutor(ctx)
    out = await executor.execute_outcome("delivery_target", {"reset": True})
    assert not out.ok and "не архивом" in out.display_out
    with pytest.raises(RuntimeError, match="не архивом"):
        await executor._sandbox_rpc("send_file", {})
    note = await updates.consume(ctx)
    assert "не архивом" in note and "чужое" not in note and "другая тема" not in note
    assert await updates.poll(ctx) == ""
    await ctx.db.save_message(-55, 30001, 77, "Автор", "", None, "изменено")
    assert "изменено" in await updates.consume(ctx)


def test_parallel_and_serial():
    names = ["chat_inspect_image"] * 3

    def flags(steps, args):
        return evaluate_turn_anomalies(
            prompt_tokens=100,
            cached_tokens=10,
            completion_tokens=10,
            tool_names=names,
            tool_calls_count=3,
            tool_steps=[dict(tool=name, step=step, args_obj=args) for name, step in zip(names, steps)],
        )[0]

    assert "unbatched_serial_calls" not in flags([1, 1, 1], {})
    assert "unbatched_serial_calls" not in flags([1, 2, 3], {"message_ids": [5, 6]})
    assert "unbatched_serial_calls" in flags([1, 2, 3], {})
    original = [{"thread_id": 0}, {"thread_id": 42}]
    assert mark_other_topic_rows(original, 0, general=True)[1]["_other_topic"]
    assert "_other_topic" not in original[1]


async def test_full_30k_and_resume(ctx):
    db = ctx.db
    spec = dict(action="start", limit=30000)
    jid = json.loads(await jobs.command(ctx, spec))["id"]
    assert json.loads(await jobs.command(ctx, spec))["id"] == jid
    ctx.sender_id = 13
    with pytest.raises(ValueError):
        await jobs.command(ctx, dict(action="sql", job_id=jid, sql="SELECT * FROM chat_messages"))
    ctx.sender_id = 77
    calls = []

    async def terra(messages, **kw):
        assert kw["model"] == jobs.MODEL and kw["allow_fallback"] is False
        data = json.loads(messages[-1]["content"])["data"]
        if not calls:
            calls.append("429")
            raise httpx.HTTPStatusError(
                "quota",
                request=httpx.Request("POST", "https://test.invalid"),
                response=httpx.Response(429, headers={"retry-after": "60"}),
            )
        if isinstance(data, dict):
            assert data["coverage"]["processed"] == 30000
            return {"content": "Итог"}
        if isinstance(data[0], str):
            return {"content": "Сводка"}
        calls.extend(r["msg_id"] for r in data)
        return {"content": jobs.dump({"rows": [[r["msg_id"], 2, "тест"] for r in data], "note": "Проверено"})}

    sender = AsyncMock(return_value=[{"msg_id": 31005, "text": "Итог", "reply_to": 30001}])
    bot = NS(
        db=db,
        client=ctx.client,
        me=NS(id=999),
        llm=NS(chat_complete=terra),
        sender=NS(send_burst=sender),
        _save_bot_message=AsyncMock(),
        _is_write_blocked=lambda _: False,
        quotas=NS(check_and_consume=AsyncMock(return_value=NS(allowed=True))),
    )
    for _ in range(100):
        assert await jobs.tick(bot)
    await db.close()
    await db.connect()
    await jobs.recover(db)
    for _ in range(201):
        assert await jobs.tick(bot)
    assert len(set(ctx.client.pages)) == len(ctx.client.pages) == 300
    assert not await jobs.tick(bot)
    status = json.loads(await jobs.command(ctx, dict(action="status")))
    assert "429" in status["error"] and status["processed"] == 0
    await jobs.write(db, "UPDATE analysis_jobs SET wake=0")
    for _ in range(1000):
        if not await jobs.tick(bot):
            break
    out = json.loads(await jobs.command(ctx, dict(action="results", job_id=jid)))
    assert out["stage"] == "done", out
    assert out["processed"] == len(set(calls[1:])) == len(calls[1:]) == 30000
    assert len(out["ranking"]) == 9
    sql = json.loads(
        await jobs.command(
            ctx,
            dict(
                action="sql",
                job_id=jid,
                sql="SELECT count(*) n,avg(score) mean FROM chat_messages WHERE label='тест'",
            ),
        )
    )
    assert sql["ok"] and "30000" in str(sql["rows"])
    assert not json.loads(
        await jobs.command(ctx, dict(action="sql", job_id=jid, sql="SELECT * FROM settings"))
    )["ok"]
    await jobs.recover(db)
    assert not await jobs.tick(bot)
    sender.assert_awaited_once()
    bot.quotas.check_and_consume.assert_awaited_once()


async def test_uncertain_no_replay_and_cancellation(ctx):
    job = json.loads(await jobs.command(ctx, dict(action="start", limit=3)))
    await jobs.write(ctx.db, "UPDATE analysis_jobs SET stage='sending'")
    await jobs.recover(ctx.db)
    assert json.loads(await jobs.command(ctx, dict(action="status")))["stage"] == "uncertain"
    assert not await jobs.tick(NS(db=ctx.db))
    with pytest.raises(ValueError):
        await jobs.command(ctx, dict(action="resume", job_id=job["id"]))
    jid = json.loads(await jobs.command(ctx, dict(action="start", limit=4)))["id"]
    stale = (await jobs.rows(ctx.db, "SELECT * FROM analysis_jobs WHERE id=?", jid))[0]
    await jobs.command(ctx, dict(action="cancel", job_id=jid))
    assert not await jobs.checkpoint(ctx.db, stale, "map")
    assert not await jobs.tick(NS(db=ctx.db))


async def test_tool_contracts_and_receipt(ctx):
    from slavik_bot.turn_context import audit_receipts

    ex = ToolExecutor(ctx)
    bad = await ex.execute_outcome("delivery_target", {"topic_id": 1, "reply_to_msg_id": 31878})
    assert not bad.ok
    ok = await ex.execute_outcome("delivery_target", {"reply_to_msg_id": 31878})
    assert ok.ok and ok.side_effects["delivery_target"]["topic_id"] == 26369
    check = await audit_receipts(ctx.client, -55, [31005], ctx.target)
    assert check["ok"] is False and check["actual"][0]["topic"] == 0
    job = await ex.execute_outcome("analysis_job", {"action": "start", "limit": 100})
    assert job.ok and job.side_effects["analysis_job"]["stage"] == "collect", job
    ctx.jobs_enabled = False
    assert not (await ex.execute_outcome("analysis_job", {"action": "start", "limit": 100})).ok
    ctx.tool_results["res#1"] = "z" * 5000
    for offset in range(0, 5000, 500):
        part = await ex.execute_outcome(
            "get_tool_result", {"handle": "res#1", "offset": offset, "limit": 500}
        )
        assert part.ok and "z" * 500 in part.display_out


async def test_search_exact_sender_and_default_scope(ctx):
    ex = ToolExecutor(ctx)
    ctx.client = None
    ctx.thread_id = 9
    ex._resolve_user = AsyncMock(return_value=(88, "Макс", ""))
    for mid, uid, tid in [(90, 88, 9), (91, -42, 9), (92, 88, 8)]:
        await ctx.db.save_message(-55, mid, uid, "Макс", "", None, "ранний разговор", thread_id=tid)
    out = await ex._do_chat_search(sender="Макс", query="разговор")
    assert [x["msg_id"] for x in out] == [90]
    out = await ex._do_chat_search(sender="Макс", query="разговор", topic_ids="all")
    assert {x["msg_id"] for x in out} == {90, 92}


async def test_relevant_promise_not_author_only(ctx):
    from slavik_bot.memory_engine.engine import MemoryEngine

    engine = MemoryEngine(ctx.db)
    await engine.upsert_memory_item(
        chat_id=-55,
        family="situation",
        kind="open_loop",
        subject_user_id=77,
        statement="Возвращаемся к афише фестиваля",
        salience=9,
    )
    irrelevant = await engine.recall_system1(
        chat_id=-55, sender_id=77, query="кто сейчас ведёт эфир?", dry_run=True
    )
    relevant = await engine.recall_system1(
        chat_id=-55, sender_id=77, query="вернёмся к афише фестиваля?", dry_run=True
    )
    assert not irrelevant.open_loops
    assert len(relevant.open_loops) == 1


async def test_topic_only_first_chunk_and_failed_selection(ctx):
    from slavik_bot.burst_sender import AntiBanSender

    sender = AntiBanSender()
    sender._send_one_text = AsyncMock(return_value=1234)
    rc = await sender.send_burst(
        ctx.client, ctx.chat_id, "Сообщение", thread_id=26369, return_receipts=True, already_typed_ms=900
    )
    assert sender._send_one_text.await_args.kwargs["reply_to"] == 26369
    assert rc[0]["msg_id"] == 1234 and rc[0]["reply_to"] is None
    ctx.client.closed = True
    ex = ToolExecutor(ctx)
    assert not (await ex.execute_outcome("delivery_target", {"topic_id": 26369})).ok
    assert not (await ex.execute_outcome("analysis_job", {"action": "start", "limit": 20})).ok
    assert not await jobs.rows(ctx.db, "SELECT * FROM analysis_jobs")
    assert (await ex.execute_outcome("delivery_target", {"reset": True})).ok


async def test_claude_director_sees_link_and_full_request(ctx):
    from slavik_bot.tg_client import SlavikUserbot
    from slavik_bot.turn_context import recall_brief
    from slavik_bot.voice_lab import DIRECTOR_MODEL

    memory = NS(
        shown_refs=["M-11"],
        open_loops=[],
        facts_situations=[
            dict(id=11, statement="афиша", authored_at=1, provenance="peer"),
            dict(id=12, statement="не показывать", authored_at=1),
        ],
    )
    ctx.llm = NS(chat_complete=AsyncMock(return_value={"content": "ТОН: игриво"}))
    recent = [
        dict(msg_id=1, sender_id=5, sender_name="Петя", text="соседний раздел", _other_topic=True),
        dict(msg_id=2, sender_id=6, sender_name="Лена", text="картина", reply_to_msg_id=1),
    ]
    await SlavikUserbot._voice_new_turn(
        ctx,
        chat=ctx.chat,
        chat_id=-55,
        recent=recent,
        msg_id=3,
        sender_name="Петя",
        trigger_text="x" * 700 + " не архивом",
        trigger_kind="direct",
        turn_id="test",
        scene_context=recall_brief(memory),
    )
    call = ctx.llm.chat_complete.await_args
    assert call.kwargs["model"] == DIRECTOR_MODEL and not call.kwargs["allow_fallback"]
    body = call.args[0][-1]["content"]
    assert all(x in body for x in ("афиша", "не архивом", "#2 → #1", "Лена"))
    assert "соседний раздел" not in body and "не показывать" not in body


async def test_forget_removes_derived_data_and_respects_scope(ctx):
    from slavik_bot.memory_engine.engine import MemoryEngine

    engine = MemoryEngine(ctx.db)
    jid = json.loads(await jobs.command(ctx, dict(action="start", limit=3)))["id"]
    bot = NS(db=ctx.db, client=ctx.client, me=NS(id=999))
    assert await jobs.tick(bot)
    row = (await jobs.rows(ctx.db, "SELECT * FROM analysis_rows WHERE job_id=?", jid))[0]
    await engine.forget_user(chat_id=-12, user_id=row["sender_id"])
    assert (await jobs.stats(ctx.db, jid))["collected"] == 3
    await engine.forget_user(chat_id=ctx.chat_id, user_id=row["sender_id"])
    assert (await jobs.stats(ctx.db, jid))["collected"] == 0
    assert not await jobs.rows(ctx.db, "SELECT id FROM analysis_jobs")
    new = json.loads(await jobs.command(ctx, dict(action="start", limit=3)))["id"]
    assert new != jid and await jobs.tick(bot)
    assert not await jobs.rows(ctx.db, "SELECT * FROM analysis_rows WHERE sender_id=?", row["sender_id"])


async def test_voice_tables_follow_the_connection(tmp_path):
    from slavik_bot import voice_lab

    for n in range(3):
        db = Database(tmp_path / f"voice{n}.sqlite")
        await db.connect()
        try:
            await voice_lab.ensure_tables(db)
            assert db.conn in voice_lab._READY
            assert await jobs.rows(db, "SELECT * FROM voice_wins") == []
        finally:
            await db.close()


def test_dream_needs_later_evidence_and_terminal_state():
    from slavik_bot.memory_engine.dream import verify_dream_output

    items = {i: dict(kind="open_loop", status="active", authored_at=5, pinned=i == 4) for i in range(1, 6)}
    decisions = [
        dict(item_id=1, src=[2], state="in_progress", how="начал"),
        dict(item_id=2, src=[1], state="resolved", how="старая запись"),
        dict(item_id=3, src=[2], state="uncertain", how="нужны данные"),
        dict(item_id=4, src=[2], state="cancelled", how="защищено"),
        dict(item_id=5, src=[2], state="resolved", how="закрыл задачу"),
    ]
    verified, _ = verify_dream_output(
        {"cleanup": {"resolved_loops": decisions}},
        msg_rows_by_id={1: dict(ts=4), 2: dict(ts=6)},
        active_items_by_id=items,
    )
    assert verified["cleanup"]["resolved_loops"] == [decisions[-1]]


async def test_stopped_page_cannot_advance_snapshot(ctx):
    job = json.loads(await jobs.command(ctx, dict(action="start", limit=3)))
    bot = NS(
        db=ctx.db,
        client=ctx.client,
        me=NS(id=999),
        llm=NS(chat_complete=AsyncMock(return_value={"content": '{"rows":[[1,0,"x"]],"note":"wrong id"}'})),
    )
    assert await jobs.tick(bot)
    assert await jobs.tick(bot)
    state = json.loads(await jobs.command(ctx, dict(action="status", job_id=job["id"])))
    assert state["stage"] == "map" and state["processed"] == 0 and state["wake"] > 0
    assert not await jobs.rows(ctx.db, "SELECT * FROM analysis_notes")


async def test_peak_voice_uses_december_character_and_two_director_ideas(ctx):
    from slavik_bot import voice_lab as voices
    from slavik_bot.style_coach import generate_style_coach_hint
    from slavik_bot.persona import build_static_system_prompt, SLAVIK_DEEP_PROMPT
    await ctx.db.set_setting("voice_profile", "new")
    active = voices.generation_profile(await voices.voice_profile(ctx.db, ctx.chat_id))
    assert active == "dec8_plus"
    assert voices.generation_profile("v14") == "new"
    prompt = build_static_system_prompt({"id": "slavik", "system_prompt": SLAVIK_DEEP_PROMPT},
                                        {}, [], voice_profile=active)
    assert prompt.startswith(SLAVIK_DEEP_PROMPT.strip()) and "Твой голос\n" not in prompt
    llm = NS(chat_complete=AsyncMock(return_value={"content": "Первый заход. Второй заход."}))
    hint = await generate_style_coach_hint(llm, chat_id=-55, chat_title="Тест", sender_name="Вася",
        trigger_text="Спасибо", recent_msgs=[], plus=True)
    assert hint["ok"] and hint["hint"].startswith("Первый заход")
    sys_msg, user_msg = llm.chat_complete.call_args.kwargs["messages"]
    assert "2 коротких захода" in user_msg["content"]
    assert "Спокойствие и панч" in sys_msg["content"]
    assert "НЕДАВНИЕ РЕПЛИКИ СЛАВИКА" not in sys_msg["content"]


async def test_analysis_blocked_rechecks_and_private_brief(ctx):
    j = json.loads(await jobs.command(ctx, {"action": "start", "limit": 12}))
    assert "#1 " in await jobs.pending_brief(ctx.db, -55, 77)
    assert not await jobs.pending_brief(ctx.db, -55, 78)
    await jobs.write(ctx.db, "UPDATE chats SET enabled=0")
    assert await jobs.tick(NS(db=ctx.db))
    assert not await jobs.tick(NS(db=ctx.db))
    assert json.loads(await jobs.command(ctx, {"action": "status"}))["stage"] == "blocked"
    assert json.loads(await jobs.command(ctx, {"action": "resume","job_id": j["id"]}))["stage"] == "collect"


async def test_quote_partial_is_not_a_success(monkeypatch):
    from slavik_bot.tool_domains import primitives as pr
    monkeypatch.setattr(pr, "_fetch_fx_rates", AsyncMock(return_value=({"KZT": 500}, "test")))
    # Metal quotes have their own provider since v16. Model a real upstream outage.
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(503))) as client:
        result = await pr.exec_live_quote(symbols=["USD/KZT","XAU/USD"],http_client=client)
    assert result["partial"] and not result["ok"]
    assert result["quotes"][0]["source"] == "test"
    assert result["quotes"][1]["requested"] == "XAU/USD" and not result["quotes"][1]["ok"]

async def test_revise_job_while_running(ctx):
    db=ctx.db
    start=json.loads(await jobs.command(ctx,dict(action="start",limit=30)))
    jid=start["id"]
    stale=(await jobs.rows(db,"SELECT * FROM analysis_jobs WHERE id=?",jid))[0]
    await db.save_message(ctx.chat_id,28,77,"Автор","",None,"источник")
    updated=json.loads(await jobs.command(ctx,dict(action="amend",job_id=jid,instructions="добавь сравнение")))
    assert updated["version"]==2
    assert not await jobs.checkpoint(db,stale,"map")
    source=json.loads(await jobs.command(ctx,dict(action="add_source",job_id=jid,message_id=28)))
    assert source["changes"][-1]["source_id"]==28
    await jobs.write(db,"UPDATE analysis_jobs SET stage='sending'")
    with pytest.raises(ValueError):
        await jobs.command(ctx,dict(action="amend",job_id=jid,instructions="другое"))


async def test_unlinked_not_consumed(ctx):
    u=TurnUpdates(ctx.msg_id)
    await ctx.db.save_message(ctx.chat_id,ctx.msg_id+1,ctx.sender_id,"Автор","",None,"покажи ещё график")
    assert "график" in await u.consume(ctx)
    assert not u.new_ids and not await u.poll(ctx)
