"""v8.2 / v8.5 Pure AI-first progress feedback tests:
1. Priority execution: [python_repl, chat_update] runs Slavik's explicit chat_update FIRST before python_repl blocks,
   preserves exact tool_call_id response order.
2. Parallel read-only batching is preserved across priority chat_update:
   [web_search(A), chat_update, web_search(B)] runs chat_update FIRST and then web_search(A) & web_search(B) IN PARALLEL!
3. Pure AI agency / silence guarantees: NO blind secondary LLM watchdog fires unsolicited messages when Slavik
   chooses not to call chat_update (fast or slow, direct or spontaneous).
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
    bot.me = SimpleNamespace(id=6783932220, username="slavik_sweet", first_name="Славик")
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
        skill_resolver=SimpleNamespace(resolve=AsyncMock(return_value=[])),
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
        note_chat_model=AsyncMock(return_value=""),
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


def _fake_client(typing_events: list[str] | None = None):
    @asynccontextmanager
    async def _action(chat_id, act):
        if typing_events is not None:
            typing_events.append(f"enter:{act}")
        try:
            yield
        finally:
            if typing_events is not None:
                typing_events.append(f"exit:{act}")

    return SimpleNamespace(action=_action)


async def _init_db(tmp_path: Path, *, allow_progress_updates: int = 1) -> tuple[Database, Settings, dict]:
    settings = Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash",
        owner_id=1529155574,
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
def _as_outcome(fake):
    from slavik_bot.harness import ToolOutcome

    async def run(self_ex, name, args, call_id=""):
        shown, raw, ok = await fake(self_ex, name, args)
        return ToolOutcome(tool=name, call_id=call_id, ok=ok, display_out=shown, raw_out=raw)
    return run


async def test_1_chat_update_runs_first_and_preserves_tool_call_id_order(tmp_path: Path, monkeypatch):
    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=1)
    try:
        exec_order: list[str] = []
        seen_step1_tool_ids: list[str] = []
        typing_events: list[str] = []
        step_idx = 0

        async def _chat_complete(messages, **kw):
            nonlocal step_idx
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
            await asyncio.sleep(0.08)
            exec_order.append(f"end:{name}")
            return "42", "42", True

        monkeypatch.setattr(ToolExecutor, "execute_outcome", _as_outcome(_fake_execute_detailed))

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
            client=_fake_client(typing_events),
            settings=settings,
        )

        await bot._generate_and_send_reply(
            chat=chat,
            chat_id=-1009982,
            msg_id=101,
            sender_id=1529155574,
            sender_name="Embro",
            sender_username="Embir1",
            trigger_text="посчитай сложную таблицу",
            reply_to_id=None,
            is_dm=False,
        )

        assert exec_order == ["start:chat_update", "start:python_repl", "end:python_repl"]
        assert seen_step1_tool_ids == ["tc_py_1", "tc_cu_2"]
        assert sent_bursts == ["Готово, вышло 42"]
        assert "enter:typing" in typing_events and "exit:typing" in typing_events
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_2_priority_chat_update_preserves_parallel_readonly_batch(tmp_path: Path, monkeypatch):
    """[web_search(A), chat_update, web_search(B)] must run chat_update FIRST and web_search(A)+web_search(B) IN PARALLEL!"""
    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=1)
    try:
        active_searches = 0
        max_concurrent_searches = 0
        seen_ids: list[str] = []
        step_idx = 0

        async def _chat_complete(messages, **kw):
            nonlocal step_idx
            step_idx += 1
            if step_idx == 1:
                tcs = [
                    {"id": "tc_ws_a", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "alpha"}'}},
                    {"id": "tc_cu_mid", "type": "function", "function": {"name": "chat_update", "arguments": '{"text": "Ща сверю два источника"}'}},
                    {"id": "tc_ws_b", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "beta"}'}},
                ]
                return {
                    "content": "", "model": "test/slavik", "prompt_tokens": 80, "completion_tokens": 15, "latency_ms": 20,
                    "tool_calls": tcs, "raw_message": {"role": "assistant", "content": "", "tool_calls": tcs},
                }
            seen_ids.extend(m["tool_call_id"] for m in messages if m.get("role") == "tool")
            return {
                "content": "Оба источника проверены", "model": "test/slavik",
                "prompt_tokens": 90, "completion_tokens": 10, "latency_ms": 20, "tool_calls": [],
            }

        async def _fake_execute_detailed(self_ex, name, args):
            nonlocal active_searches, max_concurrent_searches
            if name == "chat_update":
                self_ex.ctx.progress_sent_in_turn = True
                return "ok", "ok", True
            active_searches += 1
            max_concurrent_searches = max(max_concurrent_searches, active_searches)
            await asyncio.sleep(0.08)
            active_searches -= 1
            return f"res:{args['query']}", f"res:{args['query']}", True

        monkeypatch.setattr(ToolExecutor, "execute_outcome", _as_outcome(_fake_execute_detailed))

        sent_bursts: list[str] = []

        async def _send_burst(client, chat_id, text, **kw):
            sent_bursts.append(text)
            return [{"msg_id": 600 + len(sent_bursts), "text": text, "clean_text": text}]

        bot = _make_light_bot(
            db,
            llm=SimpleNamespace(chat_complete=_chat_complete),
            sender=SimpleNamespace(send_burst=_send_burst),
            client=_fake_client(),
            settings=settings,
        )
        await bot._generate_and_send_reply(
            chat=chat, chat_id=-1009982, msg_id=102, sender_id=1529155574,
            sender_name="Embro", sender_username="Embir1",
            trigger_text="сравни alpha и beta", reply_to_id=None, is_dm=False,
        )
        assert max_concurrent_searches == 2, "Priority chat_update broke parallel read-only batching!"
        assert seen_ids == ["tc_ws_a", "tc_cu_mid", "tc_ws_b"]
        assert sent_bursts == ["Оба источника проверены"]
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,allow_prog,tool_name,trigger_kind",
    [
        ("disabled_in_chat", 0, "python_repl", "direct"),
        ("slow_digest_ai_chose_silence", 1, "get_chat_digest", "direct"),
        ("direct_delivery_voice", 1, "send_voice", "direct"),
        ("spontaneous_turn", 1, "get_chat_digest", "spontaneous"),
    ],
)
async def test_3_no_unsolicited_watchdog_when_ai_does_not_call_chat_update(
    tmp_path: Path,
    monkeypatch,
    case_name: str,
    allow_prog: int,
    tool_name: str,
    trigger_kind: str,
):
    """Pure AI agency: when Slavik doesn't call chat_update himself, ZERO unsolicited secondary LLM messages are sent."""
    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=allow_prog)
    try:
        step_idx = 0
        llm_calls: list[dict] = []

        async def _chat_complete(messages, **kw):
            nonlocal step_idx
            llm_calls.append(dict(kw))
            step_idx += 1
            if step_idx == 1:
                tcs = [{"id": "tc_1", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}]
                return {
                    "content": "", "model": settings.default_chat_model,
                    "prompt_tokens": 80, "completion_tokens": 10, "latency_ms": 20,
                    "tool_calls": tcs, "raw_message": {"role": "assistant", "content": "", "tool_calls": tcs},
                }
            return {
                "content": "Итоговый ответ готов", "model": settings.default_chat_model,
                "prompt_tokens": 90, "completion_tokens": 12, "latency_ms": 20, "tool_calls": [],
            }

        async def _fake_execute_detailed(self_ex, name, args):
            await asyncio.sleep(0.06)
            return "ok", "ok", True

        monkeypatch.setattr(ToolExecutor, "execute_outcome", _as_outcome(_fake_execute_detailed))

        sent_texts: list[str] = []

        async def _send_burst(client, chat_id, text, **kw):
            sent_texts.append(text)
            return [{"msg_id": 800 + len(sent_texts), "text": text, "clean_text": text}]

        bot = _make_light_bot(
            db,
            llm=SimpleNamespace(chat_complete=_chat_complete),
            sender=SimpleNamespace(send_burst=_send_burst),
            client=_fake_client(),
            settings=settings,
        )

        await bot._generate_and_send_reply(
            chat=chat, chat_id=-1009982, msg_id=303, sender_id=1529155574,
            sender_name="Embro", sender_username="Embir1",
            trigger_text="тестовый запрос", reply_to_id=None, is_dm=False,
            trigger_kind=trigger_kind,
        )

        assert sent_texts == ["Итоговый ответ готов"], f"case={case_name} sent={sent_texts}"
        assert not any(c.get("session_key") == "live_ack" for c in llm_calls)
        assert not hasattr(SlavikUserbot, "_generate_live_progress_ack")
    finally:
        await db.close()
