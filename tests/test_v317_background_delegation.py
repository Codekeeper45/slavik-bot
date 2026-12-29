"""Tests for v3.17 unified autonomous background task delegation (`background_task`)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import background_tasks as bt
from slavik_bot import music_studio
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.tool_domains import toster_archive
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


def _make_ctx(
    tmp_path: Path,
    *,
    mgr: bt.BackgroundTaskManager | None = None,
    llm: object = None,
    sender: object = None,
    client: object = None,
    bg_enabled: bool = True,
    chat_id: int = -1002567687026,
    sender_id: int = 42,
    is_owner: bool = False,
    turn_tools: list[dict] | None = None,
    target: object = None,
) -> ToolContext:
    return ToolContext(
        client=client if client is not None else SimpleNamespace(),
        db=None,
        llm=llm,
        memory=None,
        quotas=None,
        sender=sender,
        art=None,
        fish=None,
        sandbox=None,
        settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "bg.db", default_chat_model="gpt-6.1-terra"),
        chat={"chat_id": chat_id, "enabled": 1, "username": "TosterScriptChat", "allow_tg_links": 1},
        chat_id=chat_id,
        msg_id=101,
        sender_id=sender_id,
        sender_name="Тестер",
        sender_username="tester",
        is_dm=False,
        thread_id=5,
        reply_to_id=99,
        trigger_text="Собери полный разбор по архиву",
        turn_id="turn-orig-1",
        trigger_kind="direct",
        is_owner_verified=is_owner,
        target=target,
        bg_tasks_enabled=bg_enabled,
        bg_tasks=mgr,
        bg_turn_tools=list(turn_tools) if turn_tools is not None else [toster_archive.TOOL_SCHEMA, music_studio.TOOL_SCHEMA],
        bg_recent_snapshot="#99 Автор: старый контекст\n#101 Тестер: Собери полный разбор по архиву",
    )


def test_schema_and_prompt_budgets_unchanged():
    assert len(TOOL_SCHEMAS) == 56
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31_100
    assert bt.TOOL_SCHEMA["function"]["name"] == "background_task"
    assert "background_task" not in [t["function"]["name"] for t in TOOL_SCHEMAS]
    static = build_static_system_prompt(DEFAULT_PERSONAS[0], {"chat_id": -10, "allow_nsfw": 1}, [])
    assert len(static) < 15_600
    assert "background_task" in toster_archive.TOOL_SCHEMA["function"]["description"]
    assert "background_task" in music_studio.TOOL_SCHEMA["function"]["description"]
    assert ToolExecutor.is_read_only_call("background_task", {"action": "status"}) is True
    assert ToolExecutor.is_read_only_call("background_task", {"action": "start", "task": "x"}) is False
    assert ToolExecutor.is_read_only_call("background_task", {"action": "cancel", "job_id": "x"}) is False


async def test_background_start_runs_async_and_delivers_with_target(tmp_path):
    saved_msgs: list[tuple] = []
    sent_calls: list[dict] = []

    async def _send_burst(client, chat_id, text, **kwargs):
        sent_calls.append({"chat_id": chat_id, "text": text, **kwargs})
        return [{"msg_id": 555, "text": text, "clean_text": text, "reply_to": kwargs.get("reply_to")}]

    async def _save_bot_message(chat_id, msg_id, text, reply_to, thread_id=0):
        saved_msgs.append((chat_id, msg_id, text, reply_to, thread_id))

    bot = SimpleNamespace(_is_write_blocked=lambda cid: False, _save_bot_message=_save_bot_message)
    mgr = bt.BackgroundTaskManager(bot)

    gate = asyncio.Event()
    calls = {"n": 0}

    async def _chat_complete(messages, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            await gate.wait()
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "toster_archive", "arguments": json.dumps({"action": "schema"})},
                    }
                ],
            }
        return {"content": "Нашёл всё по архиву:\n[expand]\n- пункт 1\n- пункт 2\n[/expand]"}

    llm = SimpleNamespace(chat_complete=_chat_complete)
    sender = SimpleNamespace(send_burst=_send_burst)
    target = SimpleNamespace(topic=77, reply=101)
    ctx = _make_ctx(tmp_path, mgr=mgr, llm=llm, sender=sender, target=target)
    ex = ToolExecutor(ctx)

    out = await ex.execute_outcome("background_task", {"action": "start", "task": "Просканируй архив", "focus": "archive"})
    assert out.ok is True
    payload = json.loads(out.display_out)
    assert payload["ok"] is True and payload["status"] == "running"
    jid = payload["job_id"]
    assert out.side_effects.get("status") == "queued"

    # Non-blocking: job is still running and visible in status & pending_brief
    st_out = await ex.execute_outcome("background_task", {"action": "status"})
    st_data = json.loads(st_out.display_out)
    assert any(j["job_id"] == jid and j["status"] == "running" for j in st_data["jobs"])
    brief = mgr.pending_brief(ctx.chat_id)
    assert jid in brief and "running" in brief

    # Release worker and wait for completion
    gate.set()
    await asyncio.wait_for(mgr._jobs[jid]._asyncio_task, timeout=5.0)

    job = mgr._jobs[jid]
    assert job.status == "done"
    assert job.delivered is True
    assert len(sent_calls) == 1
    assert sent_calls[0]["chat_id"] == ctx.chat_id
    assert sent_calls[0]["thread_id"] == 77
    assert sent_calls[0]["reply_to"] == 101
    assert sent_calls[0]["auto_collapse"] is False
    assert "[expand]" in sent_calls[0]["text"]
    assert saved_msgs and saved_msgs[0][1] == 555 and saved_msgs[0][4] == 77


async def test_silent_after_media_delivery_avoids_duplicate_text(tmp_path, monkeypatch):
    sent_calls: list[dict] = []

    async def _send_burst(client, chat_id, text, **kwargs):
        sent_calls.append({"chat_id": chat_id, "text": text, **kwargs})
        return [{"msg_id": 777, "text": text}]

    bot = SimpleNamespace(_is_write_blocked=lambda cid: False, _save_bot_message=AsyncMock())
    mgr = bt.BackgroundTaskManager(bot)

    orig_exec = ToolExecutor.execute_outcome

    async def _fake_exec(self, name, args, *, call_id=""):
        if name == "generate_music":
            self.ctx.sent_media_in_turn = True
            self.ctx.sent_msg_ids_in_turn.append(888)
            return SimpleNamespace(display_out="Трек #1 отправлен в чат.", raw_out="", ok=True, status="ok", side_effects={})
        return await orig_exec(self, name, args, call_id=call_id)

    monkeypatch.setattr(ToolExecutor, "execute_outcome", _fake_exec)

    step = {"i": 0}

    async def _chat_complete(messages, **kwargs):
        step["i"] += 1
        if step["i"] == 1:
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "m1",
                        "type": "function",
                        "function": {"name": "generate_music", "arguments": json.dumps({"action": "generate", "prompt": "рок"})},
                    }
                ],
            }
        return {"content": "SILENT"}

    ctx = _make_ctx(tmp_path, mgr=mgr, llm=SimpleNamespace(chat_complete=_chat_complete), sender=SimpleNamespace(send_burst=_send_burst))
    res = mgr.spawn(ctx, task="Сгенерируй рок песню про Тостера", focus="music")
    jid = res["job_id"]
    await asyncio.wait_for(mgr._jobs[jid]._asyncio_task, timeout=5.0)

    job = mgr._jobs[jid]
    assert job.status == "done"
    assert job.delivered is True
    assert job.sent_msg_ids == [888]
    assert sent_calls == []  # no redundant duplicate message!


async def test_permission_and_recursive_spawn_isolation(tmp_path):
    """Worker strictly blocks forbidden tools and tools absent from originating turn_tools."""
    bot = SimpleNamespace(_is_write_blocked=lambda cid: False, _save_bot_message=AsyncMock())
    mgr = bt.BackgroundTaskManager(bot)

    observed_tool_results: list[str] = []
    step = {"i": 0}

    async def _chat_complete(messages, **kwargs):
        step["i"] += 1
        if step["i"] == 1:
            # Verify worker tool schema excludes forbidden tools and non-offered python_repl
            tool_names = {t["function"]["name"] for t in (kwargs.get("tools") or [])}
            assert "background_task" not in tool_names
            assert "analysis_job" not in tool_names
            assert "python_repl" not in tool_names
            assert "toster_archive" in tool_names
            # Attempt hallucinated forbidden + unauthorized calls
            return {
                "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "background_task", "arguments": '{"action":"start","task":"loop"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "python_repl", "arguments": '{"code":"print(1)"}'}},
                ],
            }
        for m in messages:
            if m.get("role") == "tool":
                observed_tool_results.append(str(m.get("content") or ""))
        return {"content": "Готово."}

    sender = SimpleNamespace(send_burst=AsyncMock(return_value=[{"msg_id": 900, "text": "Готово."}]))
    ctx = _make_ctx(
        tmp_path,
        mgr=mgr,
        llm=SimpleNamespace(chat_complete=_chat_complete),
        sender=sender,
        turn_tools=[toster_archive.TOOL_SCHEMA, bt.TOOL_SCHEMA],
    )
    res = mgr.spawn(ctx, task="Проверка изоляции")
    await asyncio.wait_for(mgr._jobs[res["job_id"]]._asyncio_task, timeout=5.0)
    assert len(observed_tool_results) == 2
    assert all("недоступен" in r for r in observed_tool_results)


async def test_dedup_limits_cancel_auth_and_write_block(tmp_path):
    gate = asyncio.Event()
    sent_calls: list[dict] = []

    async def _send_burst(client, chat_id, text, **kwargs):
        sent_calls.append({"chat_id": chat_id, "text": text})
        return [{"msg_id": 600, "text": text}]

    write_blocked = {"v": False}
    bot = SimpleNamespace(_is_write_blocked=lambda cid: write_blocked["v"], _save_bot_message=AsyncMock())
    mgr = bt.BackgroundTaskManager(bot)

    async def _slow_llm(messages, **kwargs):
        await gate.wait()
        return {"content": "Финал"}

    ctx = _make_ctx(tmp_path, mgr=mgr, llm=SimpleNamespace(chat_complete=_slow_llm), sender=SimpleNamespace(send_burst=_send_burst))

    # Disabled live flag refuses start
    ctx_off = _make_ctx(tmp_path, mgr=mgr, bg_enabled=False)
    off_res = json.loads(await bt.execute_tool(ctx_off, {"action": "start", "task": "x"}))
    assert off_res["ok"] is False

    # Spawn #1 + dedup same task
    r1 = mgr.spawn(ctx, task="Первая задача")
    assert r1["ok"] is True
    r1_dup = mgr.spawn(ctx, task="  первая   задача ")
    assert r1_dup["ok"] is True and r1_dup["deduplicated"] is True and r1_dup["job_id"] == r1["job_id"]

    # Spawn #2 & #3 hit per-chat limit (3), #4 refused
    r2 = mgr.spawn(ctx, task="Вторая задача")
    r3 = mgr.spawn(ctx, task="Третья задача")
    r4 = mgr.spawn(ctx, task="Четвёртая задача")
    assert r2["ok"] is True and r3["ok"] is True and r4["ok"] is False

    # Stranger cannot cancel r1; author CAN cancel r1
    deny = mgr.cancel_job(ctx.chat_id, r1["job_id"], actor_id=999, is_owner=False)
    assert deny["ok"] is False
    ok_cancel = mgr.cancel_job(ctx.chat_id, r1["job_id"], actor_id=ctx.sender_id, is_owner=False)
    assert ok_cancel["ok"] is True and ok_cancel["status"] == "cancelled"

    # Owner CAN cancel r2
    ok_owner = mgr.cancel_job(ctx.chat_id, r2["job_id"], actor_id=1, is_owner=True)
    assert ok_owner["ok"] is True

    # Write-block suppresses delivery of r3
    write_blocked["v"] = True
    gate.set()
    for jid in (r1["job_id"], r2["job_id"], r3["job_id"]):
        try:
            await asyncio.wait_for(mgr._jobs[jid]._asyncio_task, timeout=5.0)
        except asyncio.CancelledError:
            pass
    assert sent_calls == []


def test_restart_guard_tracks_bg_tasks():
    rg_path = Path(__file__).resolve().parent.parent / "scripts" / "restart_guard.py"
    spec = importlib.util.spec_from_file_location("rg_bg_test", rg_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    rows = [
        json.dumps({"ts": 100, "event": "bg_task_started", "chat_id": -5, "msg_id": 10, "data": {"job_id": "bg_12345678"}}),
    ]
    busy = mod.scan(rows, 50)
    assert len(busy) == 1 and "bg-bg_12345678" in busy[0]
    rows.append(json.dumps({"ts": 105, "event": "bg_task_finished", "chat_id": -5, "msg_id": 10, "data": {"job_id": "bg_12345678"}}))
    assert mod.scan(rows, 50) == []


async def test_analysis_jobs_peer_status_and_parallel_speedup(tmp_path):
    from datetime import datetime, timezone
    from slavik_bot import analysis_jobs as jobs
    from slavik_bot.db import Database

    db = Database(tmp_path / "aj.sqlite")
    await db.connect()
    try:
        await db.upsert_chat(-55, "Шар")
        await jobs.write(db, "UPDATE chats SET enabled=1")
        chat = await db.get_chat(-55)

        class _Client:
            async def iter_messages(self, cid, offset_id, limit):
                for mid in range(offset_id - 1, max(0, offset_id - limit - 1), -1):
                    yield SimpleNamespace(
                        id=mid, chat_id=cid, date=datetime.fromtimestamp(1796000000 + mid, timezone.utc),
                        sender_id=mid % 5 + 1, sender=SimpleNamespace(first_name="Участник"),
                        reply_to=None, media=None, raw_text=f"Реплика {mid}", reply_to_msg_id=None,
                    )

        author_ctx = ToolContext(
            client=_Client(), db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
            sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=db.path),
            chat=chat, chat_id=-55, msg_id=601, sender_id=77, sender_name="Эмбро",
            trigger_text="Разбери", jobs_enabled=True, is_dm=False,
        )
        started = json.loads(await jobs.command(author_ctx, {"action": "start", "limit": 560, "instructions": "секрет"}))
        jid = started["id"]

        # Another member in the same group chat sees safe progress via status, but cannot mutate/sql/results
        peer_ctx = ToolContext(
            client=_Client(), db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
            sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=db.path),
            chat=chat, chat_id=-55, msg_id=602, sender_id=88, sender_name="Макс",
            trigger_text="долго собирает", jobs_enabled=True, is_dm=False,
        )
        peer_status = json.loads(await jobs.command(peer_ctx, {"action": "status", "job_id": jid}))
        assert peer_status["id"] == jid and peer_status["other_author"] is True
        assert "instructions" not in peer_status and "result" not in peer_status
        for blocked_act in (
            {"action": "cancel", "job_id": jid},
            {"action": "sql", "job_id": jid, "sql": "SELECT 1"},
            {"action": "results", "job_id": jid},
        ):
            with pytest.raises(ValueError):
                await jobs.command(peer_ctx, blocked_act)

        # DM stranger still cannot peek
        peer_ctx.is_dm = True
        with pytest.raises(ValueError):
            await jobs.command(peer_ctx, {"action": "status", "job_id": jid})

        # Verify map uses low effort & 6x80 batching after warmup, while final reduce uses medium effort
        efforts: list[tuple[str, str, int]] = []

        async def _llm_complete(messages, **kw):
            payload = json.loads(messages[-1]["content"])["data"]
            if isinstance(payload, dict):
                efforts.append(("final", kw["reasoning_effort"], 1))
                return {"content": "Итог"}
            if isinstance(payload[0], str):
                efforts.append(("merge", kw["reasoning_effort"], len(payload)))
                return {"content": "Сводка"}
            efforts.append(("map", kw["reasoning_effort"], len(payload)))
            return {"content": jobs.dump({"rows": [[r["msg_id"], 1, "ок"] for r in payload], "note": "Заметка"})}

        bot = SimpleNamespace(
            db=db, client=_Client(), me=SimpleNamespace(id=999),
            llm=SimpleNamespace(chat_complete=_llm_complete),
            sender=SimpleNamespace(send_burst=AsyncMock(return_value=[{"msg_id": 901, "text": "Итог"}])),
            _save_bot_message=AsyncMock(), _is_write_blocked=lambda _: False,
            quotas=SimpleNamespace(check_and_consume=AsyncMock(return_value=SimpleNamespace(allowed=True))),
        )
        # Collect 560 msgs (6 pages of 100)
        for _ in range(6):
            assert await jobs.tick(bot)
        # Warmup map tick: 1 page of 80
        assert await jobs.tick(bot)
        assert (await jobs.stats(db, jid))["processed"] == 80
        # Three bounded waves of two 80-row pages.
        for expected in (240, 400, 560):
            assert await jobs.tick(bot)
            assert (await jobs.stats(db, jid))["processed"] == expected
        assert (await jobs.stats(db, jid))["processed"] == 560
        # Transition map -> reduce, then final reduce
        assert await jobs.tick(bot)
        assert await jobs.tick(bot)
        assert any(k == "map" and e == "low" and n == 80 for k, e, n in efforts)
        assert any(k == "final" and e == "medium" for k, e, _ in efforts)
    finally:
        await db.close()


async def test_slavik_finalize_work_reply_uses_full_persona_recent_chat_and_style_coach(tmp_path):
    from slavik_bot.db import Database
    from slavik_bot.persona import SLAVIK_DEEP_PROMPT

    db = Database(tmp_path / "fin.sqlite")
    await db.connect()
    try:
        await db.upsert_chat(-100500, "Шар", username="sharysteam18")
        await db.set_setting("chat_model", "gpt-6.1-terra")
        await db.set_setting("reasoning_effort", "medium")
        await db.set_setting("style_coach_enabled", "1")
        await db.save_message(-100500, 41221, 1, "Embro", "embro", None, "это займет еще минут 5")
        await db.save_message(-100500, 41222, 1, "Embro", "embro", None, "как то раз он анализировал всю ночь")
        chat = await db.get_chat(-100500)

        seen_calls: list[dict] = []

        async def _chat_complete(messages, **kw):
            seen_calls.append({"messages": messages, "kw": kw})
            if "glm" in str(kw.get("model") or ""):
                return {"content": "Пошути про 5 минут и сверни список в цитату"}
            return {"content": "Уложился быстрее ночи, держи грехи.\n[expand]\n• пункт 1 #10\n• пункт 2 #20\n[/expand]"}

        bot = SimpleNamespace(
            db=db,
            llm=SimpleNamespace(chat_complete=_chat_complete),
            settings=SimpleNamespace(owner_id=1, default_chat_model="gpt-6.1-terra", default_reasoning_effort="medium"),
            _clean_final_text=lambda txt, trigger_text="": txt.strip(),
        )
        out = await bt.slavik_finalize_work_reply(
            bot,
            chat_id=-100500,
            chat=chat,
            work_kind="analysis_job",
            sender_id=1,
            sender_name="Embro",
            trigger_text="перечисли все грехи чата",
            task="грехи",
            work_result="Сырой список: пункт 1 #10, пункт 2 #20",
            reply_to_id=41193,
            max_chars_hint=3300,
            is_owner=True,
        )
        assert "[expand]" in out and "Уложился быстрее ночи" in out
        # 1st call: StyleCoach (GLM), 2nd call: Slavik finishing turn (gpt-6.1-terra, medium)
        assert len(seen_calls) == 2
        final_call = seen_calls[-1]
        assert final_call["kw"]["model"] == "gpt-6.1-terra"
        assert final_call["kw"]["reasoning_effort"] == "medium"
        sys_txt = final_call["messages"][0]["content"]
        usr_txt = final_call["messages"][1]["content"]
        assert sys_txt.startswith(SLAVIK_DEEP_PROMPT.strip())
        assert "[expand]" in sys_txt
        assert "это займет еще минут 5" in usr_txt
        assert "Сырой список: пункт 1 #10" in usr_txt
        assert "Пошути про 5 минут" in usr_txt

        # Fail-open returns raw work_result on LLM crash
        bot_err = SimpleNamespace(
            db=db,
            llm=SimpleNamespace(chat_complete=AsyncMock(side_effect=RuntimeError("boom"))),
            settings=SimpleNamespace(owner_id=1, default_chat_model="gpt-6.1-terra", default_reasoning_effort="medium"),
        )
        fallback = await bt.slavik_finalize_work_reply(
            bot_err, chat_id=-100500, chat=chat, work_result="Сырой итог"
        )
        assert fallback == "Сырой итог"
    finally:
        await db.close()


async def test_analysis_job_and_background_task_delegate_final_turn_to_slavik(tmp_path):
    from datetime import datetime, timezone
    from slavik_bot import analysis_jobs as jobs
    from slavik_bot.db import Database

    db = Database(tmp_path / "aj_fin.sqlite")
    await db.connect()
    try:
        await db.upsert_chat(-55, "Шар", username="sharysteam18")
        await jobs.write(db, "UPDATE chats SET enabled=1")
        chat = await db.get_chat(-55)

        class _Client:
            async def get_messages(self, chat_id, ids):
                if isinstance(ids, list):
                    return [SimpleNamespace(id=i, chat_id=chat_id, sender_id=999, reply_to_msg_id=10, reply_to=None) for i in ids]
                return SimpleNamespace(id=ids, chat_id=chat_id, reply_to=None, sender_id=77)

            async def iter_messages(self, cid, offset_id, limit):
                for mid in range(offset_id - 1, max(0, offset_id - limit - 1), -1):
                    yield SimpleNamespace(
                        id=mid, chat_id=cid, date=datetime.fromtimestamp(1796000000 + mid, timezone.utc),
                        sender_id=1, sender=SimpleNamespace(first_name="Участник"),
                        reply_to=None, media=None, raw_text=f"Текст {mid}", reply_to_msg_id=None,
                    )

        ctx = ToolContext(
            client=_Client(), db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
            sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=db.path),
            chat=chat, chat_id=-55, msg_id=10, sender_id=77, sender_name="Embro",
            trigger_text="грехи", jobs_enabled=True, is_dm=False,
        )
        jid = json.loads(await jobs.command(ctx, {"action": "start", "limit": 3}))["id"]

        finalize_mock = AsyncMock(return_value="Собрал.\n[expand]\n• факт #9\n[/expand]")
        send_burst_mock = AsyncMock(return_value=[{"msg_id": 500, "text": "ok", "clean_text": "ok", "reply_to": 10}])

        async def _llm(messages, **kw):
            payload = json.loads(messages[-1]["content"])["data"]
            if isinstance(payload, dict):
                return {"content": "Сырой отчёт аналитика #9"}
            return {"content": jobs.dump({"rows": [[r["msg_id"], 1, "ок"] for r in payload], "note": "Заметка #9"})}

        bot = SimpleNamespace(
            db=db, client=_Client(), me=SimpleNamespace(id=999),
            llm=SimpleNamespace(chat_complete=_llm),
            sender=SimpleNamespace(send_burst=send_burst_mock),
            _save_bot_message=AsyncMock(), _is_write_blocked=lambda _: False,
            quotas=SimpleNamespace(check_and_consume=AsyncMock(return_value=SimpleNamespace(allowed=True))),
            finalize_completed_work=finalize_mock,
        )
        for _ in range(10):
            if not await jobs.tick(bot):
                break
        finalize_mock.assert_awaited_once()
        assert finalize_mock.await_args.kwargs["work_kind"] == "analysis_job"
        assert "Сырой отчёт аналитика #9" in finalize_mock.await_args.kwargs["work_result"]
        send_burst_mock.assert_awaited_once()
        assert "[expand]" in send_burst_mock.await_args.args[2]
        assert send_burst_mock.await_args.kwargs["chat_username"] == "sharysteam18"
        assert send_burst_mock.await_args.kwargs["auto_collapse"] is False
    finally:
        await db.close()

    # Also verify BackgroundTaskManager._deliver_result calls bot.finalize_completed_work
    bg_finalize = AsyncMock(return_value="Принёс готовое.\n[expand]\n- строка\n[/expand]")
    bg_send = AsyncMock(return_value=[{"msg_id": 601, "text": "ok", "clean_text": "ok", "reply_to": 101}])
    bg_bot = SimpleNamespace(
        _is_write_blocked=lambda cid: False,
        _save_bot_message=AsyncMock(),
        finalize_completed_work=bg_finalize,
    )
    mgr = bt.BackgroundTaskManager(bg_bot)
    bg_ctx = _make_ctx(
        tmp_path, mgr=mgr,
        llm=SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "Сырой вывод воркера"})),
        sender=SimpleNamespace(send_burst=bg_send),
    )
    r = mgr.spawn(bg_ctx, task="Сделай разбор")
    await asyncio.wait_for(mgr._jobs[r["job_id"]]._asyncio_task, timeout=5.0)
    bg_finalize.assert_awaited_once()
    assert bg_finalize.await_args.kwargs["work_kind"] == "background_task"
    assert "[expand]" in bg_send.await_args.args[2]


async def test_finalize_delivers_workspace_photo_gif_pdf_album_and_dedups(tmp_path):
    """Slavik's finishing turn sees unsent /workspace files, delivers media/GIF/PDF/album, and respects SHA dedup + chat flags."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "old.png").write_bytes(b"already-there")
    sandbox = SimpleNamespace(workspace_for=lambda cid, is_owner=False: ws)
    ctx = _make_ctx(tmp_path)
    ctx.sandbox = sandbox
    ex = ToolExecutor(ctx)

    before = bt._snapshot_workspace(ex)
    # Worker generates new files: a PNG, an animated MP4 GIF, a PDF, and an already-sent duplicate
    (ws / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nchart-bytes")
    (ws / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42gif-bytes")
    (ws / "report.pdf").write_bytes(b"%PDF-1.7 report")
    already_bytes = b"already-sent-video"
    (ws / "sent_already.mp4").write_bytes(already_bytes)
    (ws / "tmp_scratch.mp4").write_bytes(b"temp-ignore")

    import hashlib
    sent_hashes = {hashlib.sha256(already_bytes).hexdigest()}
    unsent = bt._diff_unsent_workspace_files(ex, before, sent_hashes)
    names = {f["name"] for f in unsent}
    assert names == {"chart.png", "clip.mp4", "report.pdf"}

    rpc_calls: list[tuple[str, dict]] = []

    async def _fake_rpc(method, args, **kw):
        rpc_calls.append((method, dict(args)))
        return {"ok": True, "sent_msg_id": 700 + len(rpc_calls)}

    ex._sandbox_rpc = _fake_rpc

    step = {"i": 0}
    seen_tool_names: set[str] = set()

    async def _chat_complete(messages, **kw):
        step["i"] += 1
        if step["i"] == 1:
            seen_tool_names.update(t["function"]["name"] for t in (kw.get("tools") or []))
            return {
                "content": "",
                "tool_calls": [
                    {"id": "w1", "type": "function", "function": {"name": "deliver_workspace_media", "arguments": json.dumps({"kind": "photo", "path": "/workspace/chart.png", "caption": "График"})}},
                    {"id": "w2", "type": "function", "function": {"name": "deliver_workspace_media", "arguments": json.dumps({"kind": "gif", "path": "/workspace/clip.mp4", "caption": "Гифка"})}},
                    {"id": "w3", "type": "function", "function": {"name": "deliver_workspace_media", "arguments": json.dumps({"kind": "file", "path": "/workspace/report.pdf", "as_document": True})}},
                ],
            }
        return {"content": "SILENT"}

    bot = SimpleNamespace(
        db=None,
        llm=SimpleNamespace(chat_complete=_chat_complete),
        settings=SimpleNamespace(owner_id=1, default_chat_model="gpt-6.1-terra", default_reasoning_effort="medium"),
    )
    chat_restricted = {"chat_id": ctx.chat_id, "allow_stickers": 0, "allow_voice": 0, "allow_reactions": 0}
    dstate: dict = {}
    out = await bt.slavik_finalize_work_reply(
        bot,
        chat_id=ctx.chat_id,
        chat=chat_restricted,
        work_kind="background_task",
        sender_name="Embro",
        task="Сделай график, гифку и PDF",
        work_result="Файлы готовы в /workspace.",
        workspace_files=unsent,
        executor=ex,
        allow_delivery_tools=True,
        delivery_state=dstate,
    )
    assert out == ""  # SILENT after sending media avoids redundant text bubble
    assert dstate["sent_media"] is True
    assert dstate["sent_msg_ids"] == [701, 702, 703]
    assert ("send_photo", {"path": "/workspace/chart.png", "caption": "График"}) in rpc_calls
    assert ("send_video", {"path": "/workspace/clip.mp4", "caption": "Гифка", "as_gif": True}) in rpc_calls
    assert ("send_file", {"path": "/workspace/report.pdf", "caption": "", "as_document": True}) in rpc_calls
    assert "deliver_workspace_media" in seen_tool_names
    # Chat flags strictly respected
    assert "send_sticker" not in seen_tool_names
    assert "send_voice" not in seen_tool_names
    assert "react_to_message" not in seen_tool_names


async def test_finalize_delivers_browser_artifacts_without_duplicate_screenshot(tmp_path, monkeypatch):
    from slavik_bot.tool_domains import browser, browser_files

    access_file = tmp_path / "access.env"
    access_file.write_text("CAMOFOX_ACCESS_KEY=testsecret\n", encoding="utf-8")
    monkeypatch.setattr(browser, "ACCESS", access_file)

    delivered_arts: list[tuple[str, bool, str]] = []

    async def _fake_deliver(executor, scope, args):
        delivered_arts.append((args["artifact"], bool(args.get("as_file")), str(args.get("caption") or "")))
        return {"ok": True, "sent": True, "sent_msg_id": 810 + len(delivered_arts)}

    monkeypatch.setattr(browser_files, "deliver", _fake_deliver)

    ctx = _make_ctx(tmp_path)
    ex = ToolExecutor(ctx)
    step = {"i": 0}

    async def _chat_complete(messages, **kw):
        step["i"] += 1
        if step["i"] == 1:
            tnames = {t["function"]["name"] for t in (kw.get("tools") or [])}
            assert "deliver_browser_artifact" in tnames
            return {
                "content": "",
                "tool_calls": [
                    {"id": "b1", "type": "function", "function": {"name": "deliver_browser_artifact", "arguments": json.dumps({"artifact": "art_shot_1", "caption": "Вот скрин"})}},
                    {"id": "b2", "type": "function", "function": {"name": "deliver_browser_artifact", "arguments": json.dumps({"artifact": "art_doc_2", "as_file": True})}},
                ],
            }
        return {"content": "SILENT"}

    bot = SimpleNamespace(
        db=None,
        llm=SimpleNamespace(chat_complete=_chat_complete),
        settings=SimpleNamespace(owner_id=1, default_chat_model="gpt-6.1-terra", default_reasoning_effort="medium"),
    )
    dstate: dict = {}
    out = await bt.slavik_finalize_work_reply(
        bot,
        chat_id=ctx.chat_id,
        chat=ctx.chat,
        work_kind="browser_agent",
        sender_name="Embro",
        task="Скачай PDF и сделай скрин",
        work_result="Всё скачано.",
        browser_artifacts=["art_doc_2"],
        browser_screenshot="art_shot_1",
        executor=ex,
        allow_delivery_tools=True,
        delivery_state=dstate,
    )
    assert out == ""
    assert dstate["sent_media"] is True
    assert set(dstate["sent_artifacts"]) == {"art_shot_1", "art_doc_2"}
    assert dstate["sent_msg_ids"] == [811, 812]
    assert delivered_arts == [("art_shot_1", False, "Вот скрин"), ("art_doc_2", True, "")]



