"""v8.2 Live AI-written progress feedback regression tests:
1. _generate_live_progress_ack uses Slavik's active chat model (zero hardcoded script templates),
   normalizes owner name, rejects leaked tool jargon, and returns "" on LLM failure.
2. Priority execution: [python_repl, chat_update] runs chat_update FIRST before python_repl blocks,
   preserves exact tool_call_id response order, and never double-fires the watchdog.
3. Live-ack watchdog fires Slavik's AI-written heads-up when a slow work tool runs without chat_update,
   sends via send_burst(return_receipts=True), saves to DB, and notifies Slavik in tool output.
4. Silence guarantees: never fires on allow_progress_updates=0, fast tools, direct delivery tools
   (send_voice / generate_art), spontaneous triggers, or when tool finishes mid-LLM-ack.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolExecutor


def _make_light_bot(db: Database, *, llm: object, sender: object, client: object, settings: Settings) -> SlavikUserbot:
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot.settings = settings
    bot.db = db
    bot.llm = llm
    bot.sender = sender
    bot.client = client
    bot.connected = True
    bot.me = SimpleNamespace(id=7000000001, username="slavik_userbot", first_name="Славик")
    bot.memory = SimpleNamespace(
        maybe_reflect_episode=AsyncMock(),
        consolidate_experiences=AsyncMock(),
    )
    bot.memory_engine = SimpleNamespace(
        resolve_sliding_window=AsyncMock(return_value={"messages": [], "window_count": 0}),
        build_prompt_memory=AsyncMock(return_value={"memory_block": "", "episodic": [], "semantic": []}),
        recall_system1=AsyncMock(return_value=SimpleNamespace(stable_world_block="", rendered_dynamic_block="")),
        consolidate_chat_system2=AsyncMock(),
        recompute_chat_federation=AsyncMock(),
    )
    bot.living = SimpleNamespace(
        get_cached_daily_life=lambda: {"blocks": []},
        get_or_generate_daily_life=AsyncMock(return_value={"blocks": []}),
        format_daily_life_hint=lambda dl: "",
    )
    bot.art = SimpleNamespace(get_active_jobs=lambda cid: [])
    bot.games = SimpleNamespace(get_active=AsyncMock(return_value=None))
    bot.quotas = SimpleNamespace(
        record_extra_outgoing=AsyncMock(),
        check_and_consume=AsyncMock(return_value=SimpleNamespace(allowed=True, reason="")),
        format_compact_quota_hint=AsyncMock(return_value=""),
    )
    bot.diag = SimpleNamespace(
        record_ok=lambda: None,
        record_llm_error=AsyncMock(),
        record_turn_trace=AsyncMock(),
    )
    bot.skills_forge = SimpleNamespace(
        list_index=lambda: [],
        match_approved_custom_skill=lambda txt: "",
        should_reflect_turn=lambda *a, **kw: False,
        maybe_reflect_turn=AsyncMock(),
    )
    bot.sandbox = SimpleNamespace(
        format_runtime_telemetry=lambda: "",
        workspace_for=lambda cid, is_owner=False: settings.db_path.parent,
    )
    bot.fish = SimpleNamespace()
    bot.vec_mem = SimpleNamespace(index_single_message=AsyncMock())
    bot.ref_engine = None
    bot.sticker_pack = None
    bot.media_gate = None
    bot._sleep_days_mem = {}
    bot._bg_tasks = set()
    bot._spawn_bg = lambda coro: coro.close() if asyncio.iscoroutine(coro) else None
    bot._send_owner_alert = AsyncMock()
    return bot


def _fake_client():
    @asynccontextmanager
    async def _action(chat_id, act):
        yield

    return SimpleNamespace(action=_action)


async def _init_db(tmp_path: Path, *, allow_progress_updates: int = 1) -> tuple[Database, Settings, dict]:
    settings = Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash",
        owner_id=1000000001,
        db_path=tmp_path / "v82.db",
    )
    db = Database(settings.db_path)
    await db.connect()
    await db.upsert_chat(-1009982, title="Test Chat", chat_type="supergroup")
    await db.update_chat(-1009982, enabled=1, allow_progress_updates=allow_progress_updates, allow_tg_links=1)
    await db.set_setting("sleep_done_0", "2099-01-01")
    await db.set_setting("sleep_done_-1009982", "2099-01-01")
    chat = await db.get_chat(-1009982)
    assert chat is not None
    return db, settings, chat


@pytest.mark.asyncio
async def test_1_generate_live_progress_ack_ai_only_no_templates(tmp_path: Path):
    db, settings, _ = await _init_db(tmp_path)
    try:
        calls = []

        async def _chat_complete(messages, **kw):
            calls.append((messages, kw))
            return {"content": "«Ща перерою историю чата для владельца, скоро вернусь!»"}

        bot = _make_light_bot(
            db,
            llm=SimpleNamespace(chat_complete=_chat_complete),
            sender=SimpleNamespace(),
            client=_fake_client(),
            settings=settings,
        )
        ack = await bot._generate_live_progress_ack(
            trigger_text="сделай разбор чата за неделю",
            sender_name="Owner",
            recent_snip="Owner: сделай разбор чата за неделю",
            tools_running=["get_chat_digest"],
            chat_model="google/gemini-3.1-pro",
        )
        assert ack == "Ща перерою историю чата для Owner, скоро вернусь"
        assert calls[0][1]["model"] == "google/gemini-3.1-pro"
        assert calls[0][1]["reasoning_effort"] == "none"
        assert calls[0][1]["session_key"] == "live_ack"

        # Leaked tool names MUST be rejected (return "", never a canned fallback!)
        bot.llm = SimpleNamespace(
            chat_complete=AsyncMock(return_value={"content": "Запускаю python_repl, сейчас посчитаю"})
        )
        assert await bot._generate_live_progress_ack(
            trigger_text="посчитай", tools_running=["python_repl"], chat_model="m1"
        ) == ""

        # LLM error/timeout MUST return "" (ZERO hardcoded script fallback!)
        bot.llm = SimpleNamespace(chat_complete=AsyncMock(side_effect=RuntimeError("upstream 503")))
        assert await bot._generate_live_progress_ack(
            trigger_text="посчитай", tools_running=["python_repl"], chat_model="m1"
        ) == ""
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_2_chat_update_runs_first_and_preserves_tool_call_id_order(tmp_path: Path, monkeypatch):
    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=1)
    try:
        exec_order: list[str] = []
        seen_step1_tool_ids: list[str] = []
        live_ack_calls = 0
        step_idx = 0

        async def _chat_complete(messages, **kw):
            nonlocal step_idx, live_ack_calls
            if kw.get("session_key") == "live_ack":
                live_ack_calls += 1
                return {"content": "Не должен был вызваться"}
            step_idx += 1
            if step_idx == 1:
                tcs = [
                    {"id": "tc_py_1", "type": "function", "function": {"name": "python_repl", "arguments": '{"code": "print(42)"}'}},
                    {"id": "tc_cu_2", "type": "function", "function": {"name": "chat_update", "arguments": '{"text": "Ща прогоню расчёт, секунду"}'}},
                ]
                return {
                    "content": "",
                    "model": "test/slavik-pro",
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "latency_ms": 50,
                    "tool_calls": tcs,
                    "raw_message": {"role": "assistant", "content": "", "tool_calls": tcs},
                }
            seen_step1_tool_ids.extend(m["tool_call_id"] for m in messages if m.get("role") == "tool")
            return {
                "content": "Готово, вышло 42",
                "model": "test/slavik-pro",
                "prompt_tokens": 120,
                "completion_tokens": 15,
                "latency_ms": 40,
                "tool_calls": [],
            }

        async def _fake_execute_detailed(self_ex, name, args):
            exec_order.append(f"start:{name}")
            if name == "chat_update":
                self_ex.ctx.progress_sent_in_turn = True
                self_ex.ctx.progress_texts_in_turn.append(args["text"])
                return "Промежуточная реплика #1/3 отправлена", "Промежуточная реплика #1/3 отправлена", True
            await asyncio.sleep(0.12)
            exec_order.append(f"end:{name}")
            return "42", "42", True

        monkeypatch.setattr(ToolExecutor, "execute_detailed", _fake_execute_detailed)

        sent_bursts: list[str] = []

        async def _send_burst(client, chat_id, text, **kw):
            sent_bursts.append(text)
            if kw.get("return_receipts"):
                return [{"msg_id": 500 + len(sent_bursts), "text": text, "clean_text": text}]
            return [500 + len(sent_bursts)]

        bot = _make_light_bot(
            db,
            llm=SimpleNamespace(chat_complete=_chat_complete),
            sender=SimpleNamespace(send_burst=_send_burst),
            client=_fake_client(),
            settings=settings,
        )
        bot._WATCHDOG_HEAVY_DELAY_SEC = 0.04
        bot._WATCHDOG_WORK_DELAY_SEC = 0.04

        await bot._generate_and_send_reply(
            chat=chat,
            chat_id=-1009982,
            msg_id=101,
            sender_id=1000000001,
            sender_name="Owner",
            sender_username="owner",
            trigger_text="посчитай сложную таблицу",
            reply_to_id=None,
            is_dm=False,
        )

        # chat_update MUST execute BEFORE python_repl starts!
        assert exec_order == ["start:chat_update", "start:python_repl", "end:python_repl"]
        # tool_call_id order in messages MUST match original assistant tool_calls order!
        assert seen_step1_tool_ids == ["tc_py_1", "tc_cu_2"]
        # Watchdog MUST NOT double-send when chat_update was explicitly called!
        assert live_ack_calls == 0
        assert sent_bursts == ["Готово, вышло 42"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_3_watchdog_sends_ai_ack_for_slow_work_tool_and_notifies_slavik(tmp_path: Path, monkeypatch):
    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=1)
    try:
        timeline: list[str] = []
        tool_out_seen_by_step2: list[str] = []
        step_idx = 0

        async def _chat_complete(messages, **kw):
            nonlocal step_idx
            if kw.get("session_key") == "live_ack":
                assert kw["model"] == settings.default_chat_model
                return {"content": "Ща прочешу архив за неделю, не пропадай"}
            step_idx += 1
            if step_idx == 1:
                tcs = [
                    {"id": "tc_dig_1", "type": "function", "function": {"name": "get_chat_digest", "arguments": '{"days": 7}'}},
                ]
                return {
                    "content": "",
                    "model": settings.default_chat_model,
                    "prompt_tokens": 100,
                    "completion_tokens": 15,
                    "latency_ms": 30,
                    "tool_calls": tcs,
                    "raw_message": {"role": "assistant", "content": "", "tool_calls": tcs},
                }
            tool_out_seen_by_step2.extend(m["content"] for m in messages if m.get("role") == "tool")
            return {
                "content": "Вот разбор тем за неделю",
                "model": settings.default_chat_model,
                "prompt_tokens": 140,
                "completion_tokens": 20,
                "latency_ms": 35,
                "tool_calls": [],
            }

        async def _fake_execute_detailed(self_ex, name, args):
            timeline.append(f"tool_start:{name}")
            await asyncio.sleep(0.22)
            timeline.append(f"tool_end:{name}")
            return "digest_ok: 3 темы", "digest_ok: 3 темы", True

        monkeypatch.setattr(ToolExecutor, "execute_detailed", _fake_execute_detailed)

        burst_calls: list[tuple[str, dict]] = []

        async def _send_burst(client, chat_id, text, **kw):
            burst_calls.append((text, kw))
            timeline.append(f"send:{text}")
            if kw.get("return_receipts"):
                return [{"msg_id": 700 + len(burst_calls), "text": text, "clean_text": text}]
            return [700 + len(burst_calls)]

        bot = _make_light_bot(
            db,
            llm=SimpleNamespace(chat_complete=_chat_complete),
            sender=SimpleNamespace(send_burst=_send_burst),
            client=_fake_client(),
            settings=settings,
        )
        bot._WATCHDOG_HEAVY_DELAY_SEC = 0.05
        bot._WATCHDOG_WORK_DELAY_SEC = 0.08

        await bot._generate_and_send_reply(
            chat=chat,
            chat_id=-1009982,
            msg_id=202,
            sender_id=1000000001,
            sender_name="Owner",
            sender_username="owner",
            trigger_text="сделай разбор тем за неделю",
            reply_to_id=None,
            is_dm=False,
        )

        # AI-written ack MUST be sent WHILE get_chat_digest is still running!
        assert timeline == [
            "tool_start:get_chat_digest",
            "send:Ща прочешу архив за неделю, не пропадай",
            "tool_end:get_chat_digest",
            "send:Вот разбор тем за неделю",
        ]
        # Watchdog send_burst MUST request receipts so DB persistence works!
        assert burst_calls[0][1].get("return_receipts") is True
        # Ack message MUST be saved in DB!
        saved_ack = await db.get_message_by_id(-1009982, 701)
        assert saved_ack is not None and "прочешу архив" in (saved_ack.get("text") or "")
        # Step 2 MUST know ack was already sent so it won't duplicate chat_update!
        assert any("ты уже коротко отписал в чат" in s for s in tool_out_seen_by_step2)
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,allow_prog,tool_name,tool_sleep,ack_sleep,trigger_kind",
    [
        ("disabled_in_chat", 0, "python_repl", 0.18, 0.0, "direct"),
        ("fast_tool_no_spam", 1, "get_chat_digest", 0.01, 0.0, "direct"),
        ("direct_delivery_voice", 1, "send_voice", 0.18, 0.0, "direct"),
        ("spontaneous_turn", 1, "get_chat_digest", 0.18, 0.0, "spontaneous"),
        ("tool_finishes_during_ack_llm", 1, "python_repl", 0.10, 0.25, "direct"),
    ],
)
async def test_4_watchdog_silence_guarantees(
    tmp_path: Path,
    monkeypatch,
    case_name: str,
    allow_prog: int,
    tool_name: str,
    tool_sleep: float,
    ack_sleep: float,
    trigger_kind: str,
):
    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=allow_prog)
    try:
        step_idx = 0
        tctx_captured = []

        async def _chat_complete(messages, **kw):
            nonlocal step_idx
            if kw.get("session_key") == "live_ack":
                if ack_sleep:
                    await asyncio.sleep(ack_sleep)
                return {"content": "Ща быстро гляну по делу"}
            step_idx += 1
            if step_idx == 1:
                tcs = [
                    {"id": "tc_1", "type": "function", "function": {"name": tool_name, "arguments": "{}"}},
                ]
                return {
                    "content": "",
                    "model": settings.default_chat_model,
                    "prompt_tokens": 80,
                    "completion_tokens": 10,
                    "latency_ms": 20,
                    "tool_calls": tcs,
                    "raw_message": {"role": "assistant", "content": "", "tool_calls": tcs},
                }
            return {
                "content": "Итоговый ответ готов",
                "model": settings.default_chat_model,
                "prompt_tokens": 90,
                "completion_tokens": 12,
                "latency_ms": 20,
                "tool_calls": [],
            }

        async def _fake_execute_detailed(self_ex, name, args):
            tctx_captured.append(self_ex.ctx)
            await asyncio.sleep(tool_sleep)
            return "ok", "ok", True

        monkeypatch.setattr(ToolExecutor, "execute_detailed", _fake_execute_detailed)

        sent_texts: list[str] = []

        async def _send_burst(client, chat_id, text, **kw):
            sent_texts.append(text)
            if kw.get("return_receipts"):
                return [{"msg_id": 800 + len(sent_texts), "text": text, "clean_text": text}]
            return [800 + len(sent_texts)]

        bot = _make_light_bot(
            db,
            llm=SimpleNamespace(chat_complete=_chat_complete),
            sender=SimpleNamespace(send_burst=_send_burst),
            client=_fake_client(),
            settings=settings,
        )
        bot._WATCHDOG_HEAVY_DELAY_SEC = 0.05
        bot._WATCHDOG_WORK_DELAY_SEC = 0.05

        await bot._generate_and_send_reply(
            chat=chat,
            chat_id=-1009982,
            msg_id=303,
            sender_id=1000000001,
            sender_name="Owner",
            sender_username="owner",
            trigger_text="тестовый запрос",
            reply_to_id=None,
            is_dm=False,
            trigger_kind=trigger_kind,
        )

        # In ALL silence cases, ONLY the final answer is sent — ZERO premature ack!
        assert sent_texts == ["Итоговый ответ готов"], f"case={case_name} sent={sent_texts}"
        # Even if cancelled mid-LLM-ack, progress_sent_in_turn MUST be cleanly reset to False!
        assert tctx_captured and tctx_captured[0].progress_sent_in_turn is False
    finally:
        await db.close()
