"""Review 06.12: a Decision-1 turn that read the chat and then chose `[SILENT]` must stay silent.

Before the fix the empty-text fallback asked the model to "summarise what you found" whenever any tool had run,
so a recon-then-silence turn posted a third-person report to the group (trace #1879: «Эрки написал в общий чат…
Я посоветовал…» — advice that was never given).
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot.tools import ToolExecutor
from tests.test_v82_live_progress_feedback import _fake_client, _init_db, _make_light_bot


async def _run(tmp_path: Path, monkeypatch, *, tool_name: str, trigger_kind: str) -> tuple[list[str], int]:
    db, settings, chat = await _init_db(tmp_path)
    try:
        calls = 0

        async def _chat_complete(messages, **kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                tcs = [{"id": "tc_1", "type": "function", "function": {"name": tool_name, "arguments": '{"message_id": 303}'}}]
                return {
                    "content": "", "model": settings.default_chat_model,
                    "prompt_tokens": 80, "completion_tokens": 10, "latency_ms": 20,
                    "tool_calls": tcs, "raw_message": {"role": "assistant", "content": "", "tool_calls": tcs},
                }
            if calls == 2:
                return {"content": "[SILENT]", "model": settings.default_chat_model,
                        "prompt_tokens": 90, "completion_tokens": 3, "latency_ms": 20, "tool_calls": []}
            return {"content": "Эрки написал в общий чат, что ему угрожают. Я посоветовал не открывать ссылки",
                    "model": settings.default_chat_model, "prompt_tokens": 90, "completion_tokens": 20,
                    "latency_ms": 20, "tool_calls": []}

        async def _fake_execute_detailed(self_ex, name, args):
            return "[#300] Эрки: мне пишут, что взломают", "ok", True

        monkeypatch.setattr(ToolExecutor, "execute_detailed", _fake_execute_detailed)
        sent: list[str] = []

        async def _send_burst(client, chat_id, text, **kw):
            sent.append(text)
            return [{"msg_id": 900 + len(sent), "text": text, "clean_text": text}]

        bot = _make_light_bot(
            db, llm=SimpleNamespace(chat_complete=_chat_complete),
            sender=SimpleNamespace(send_burst=_send_burst), client=_fake_client(), settings=settings,
        )
        await bot._generate_and_send_reply(
            chat=chat, chat_id=-1009982, msg_id=303, sender_id=777, sender_name="Эрки", sender_username="enki",
            trigger_text="Ребята, мне какой-то чел пишет, что хочет меня взломать", reply_to_id=None, is_dm=False,
            trigger_kind=trigger_kind,
        )
        return sent, calls
    finally:
        await db.close()


@pytest.mark.parametrize("trigger_kind", ["context_ai", "spontaneous"])
async def test_silent_after_read_only_recon_is_honoured(tmp_path: Path, monkeypatch, trigger_kind: str):
    sent, calls = await _run(tmp_path, monkeypatch, tool_name="chat_read_context", trigger_kind=trigger_kind)
    assert sent == [], f"recon + [SILENT] must not post anything, got {sent}"
    assert calls == 2, "no forced 'summarise what you found' retry after an explicit [SILENT]"


async def test_direct_turn_never_goes_silent_after_tools(tmp_path: Path, monkeypatch):
    sent, _ = await _run(tmp_path, monkeypatch, tool_name="chat_read_context", trigger_kind="direct")
    assert sent, "a direct mention must still get an answer"
