"""Technical failures from the shadow replay of reviews 05.12/06.12 (style is a separate axis, not fixed here).

- «Мут 30 минут»: the model chose [SILENT] twice, code sent a false filler «тупанул, повтори» → silence is honoured.
- «Буду реже влезать» was an empty promise: no tool could do it → manage_self_settings(action="quieter") for
  Owner or a chat admin, returning the real before/after.
- #756548: the ignore-list refusal made Slavik invent «не буду по приказу» and drop the rest of the request →
  the refusal says how to be honest without service details and to finish the other parts.
- A no-refs art turn repeated an old «снова подцепилась аватарка» → the dispatch result says only it is true.
- Comic credits got garbled → Prompt Master lists untranslated lettering verbatim as «оставить без изменений».
- Persona: complaints are checked against own replies with a tool; multi-part requests fully; actions reported
  only from this turn's tool results.
"""
from __future__ import annotations

import inspect
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot import art_pipeline, tool_domains
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import DEFAULT_PERSONAS
from slavik_bot.tools import ToolContext, ToolExecutor
from tests.test_v82_live_progress_feedback import _fake_client, _init_db, _make_light_bot

CID = -100777


async def _ctx(td: str, *, sender_id: int, is_admin: bool):
    s = Settings()
    s.db_path = Path(td) / "t.db"
    s.owner_id = 1000000001
    db = Database(s.db_path)
    await db.connect()
    await db.upsert_chat(CID)
    await db.update_chat(CID, spontaneous_chance=0.08, context_reply_threshold=0.68, context_reply_cooldown_sec=25)

    async def _perms(chat_id, user_id):
        return SimpleNamespace(is_admin=is_admin, is_creator=False)

    client = SimpleNamespace(get_permissions=_perms)
    tctx = ToolContext(
        client=client, db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
        settings=s, chat={"chat_id": CID}, chat_id=CID, msg_id=10, sender_id=sender_id, sender_name="Макс",
    )
    return db, ToolExecutor(tctx)


@pytest.mark.parametrize("sender_id,is_admin,expect_sp", [(1000001066, True, 0.08), (1000000001, False, 0.04)])
async def test_quieter_for_chat_admin_or_owner_lowers_only_unasked_activity(sender_id, is_admin, expect_sp):
    ToolExecutor._quieter_admin_cd.clear()
    with tempfile.TemporaryDirectory() as td:
        db, ex = await _ctx(td, sender_id=sender_id, is_admin=is_admin)
        try:
            res = await ex._do_manage_self_settings("quieter", reason="Макс просит не лезть сходу")
            assert res["ok"] and res["changed"] is True and res["before"]["spontaneous_chance"] == 0.08
            assert res["after"] == {
                "spontaneous_chance": expect_sp,
                "context_reply_threshold": 0.78,
                "context_reply_cooldown_sec": 60,
            }
            ch = await db.get_chat(CID)
            assert float(ch["spontaneous_chance"]) == expect_sp
            assert float(ch["context_reply_threshold"]) == 0.78 and int(ch["context_reply_cooldown_sec"]) == 60
        finally:
            await db.close()


async def test_quieter_refused_for_ordinary_member_with_real_reason():
    with tempfile.TemporaryDirectory() as td:
        db, ex = await _ctx(td, sender_id=555, is_admin=False)
        try:
            with pytest.raises(PermissionError, match="админы этого чата или Owner"):
                await ex._do_manage_self_settings("quieter")
            assert float((await db.get_chat(CID))["context_reply_threshold"]) == 0.68
            with pytest.raises(PermissionError):
                await ex._do_manage_self_settings("update_chat", settings_patch={"spontaneous_chance": 0.5})
        finally:
            await db.close()


async def test_direct_turn_that_chooses_silence_twice_sends_no_filler(tmp_path: Path):
    db, settings, chat = await _init_db(tmp_path)
    try:
        calls = 0

        async def _chat_complete(messages, **kw):
            nonlocal calls
            calls += 1
            return {"content": "[SILENT]", "model": settings.default_chat_model, "prompt_tokens": 50,
                    "completion_tokens": 2, "latency_ms": 10, "tool_calls": []}

        sent: list[str] = []

        async def _send_burst(client, chat_id, text, **kw):
            sent.append(text)
            return [{"msg_id": 900 + len(sent), "text": text, "clean_text": text}]

        bot = _make_light_bot(db, llm=SimpleNamespace(chat_complete=_chat_complete),
                              sender=SimpleNamespace(send_burst=_send_burst), client=_fake_client(), settings=settings)
        await bot._generate_and_send_reply(
            chat=chat, chat_id=-1009982, msg_id=303, sender_id=777, sender_name="Макс", sender_username="max",
            trigger_text="Мут 30 минут", reply_to_id=None, is_dm=False, trigger_kind="direct",
        )
        assert calls == 2, "one plain-answer retry is still made"
        assert sent == [], f"silence chosen twice must not become «тупанул, повтори»: {sent}"
    finally:
        await db.close()


def test_honest_refusal_and_art_echo_guard_and_verbatim_credits():
    ms = inspect.getsource(tool_domains.media_social)
    assert "Не выдумывай другую причину" in ms and "Остальные части просьбы" in ms
    assert "реплаить на его сообщения нельзя" in ms and "Обратиться к нему можно" in ms
    dp = inspect.getsource(tool_domains.dispatch)
    assert "свои прошлые сообщения о прошлых генерациях не повторяй" in dp
    ap = inspect.getsource(art_pipeline)
    assert "«оставить без изменений, символ в символ»" in ap


def test_persona_checks_blame_with_tool_and_reports_only_tool_results():
    sp = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")["system_prompt"]
    assert "Упрёк проверь по своим репликам (`chat_search`)" in sp
    assert "несколько страниц/частей просьбы — все сразу" in sp
    assert "О сделанном — только по ответу инструмента;" in sp
