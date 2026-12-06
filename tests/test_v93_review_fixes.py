"""Review 05.12.2026 fixes: Decision-1 interjection protocol, text integrity, mute handling,
Decision-1 inputs (reply target + chat feedback) and the style_consult tool."""
from __future__ import annotations

import time
import types
from pathlib import Path

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor

CID = -1009300


def test_context_ai_protocol_only_for_decision1_turns():
    chk = SlavikUserbot._context_ai_check_missing
    # Decision-1 interjection without reading anything → one nudge
    assert "ПРОТОКОЛ" in chk("context_ai", "Это же Opus", set(), already_retried=False, last_step=False)
    # Dice-roll turns are a separate mode and stay untouched
    assert chk("spontaneous", "Это же Opus", set(), already_retried=False, last_step=False) == ""
    assert chk("direct", "Привет", set(), already_retried=False, last_step=False) == ""
    # Read the context / chose silence / already nudged / last step → pass
    assert chk("context_ai", "Это же Opus", {"chat_read_context"}, already_retried=False, last_step=False) == ""
    assert chk("context_ai", "[SILENT]", set(), already_retried=False, last_step=False) == ""
    assert chk("context_ai", "Это же Opus", set(), already_retried=True, last_step=False) == ""
    assert chk("context_ai", "Это же Opus", set(), already_retried=False, last_step=True) == ""


def test_text_integrity_catches_decoding_glitches_only():
    f = SlavikUserbot._text_integrity_issue
    assert f("Это тебеartunut")  # #1482
    assert f("Ну 久久爱 бывает")  # #1431
    assert f("Он хүртит туда")  # #1596
    for ok in ("Скинь iPhone-ом", "GPTшка норм", "код `ошибкаxyzw` тут", "смотри https://ex.com/путьabcd", "обычный текст"):
        assert f(ok) == "", ok
    # Quoting the user's own text is fine
    assert f("Ты написал 久久爱?", trigger_text="что такое 久久爱") == ""


def test_write_block_expires_and_reopens_alerts():
    bot = object.__new__(SlavikUserbot)
    bot._write_blocked_until = {CID: time.time() + 60}
    bot._kick_alerted = {CID}
    assert bot._is_write_blocked(CID) is True
    bot._write_blocked_until[CID] = time.time() - 1
    assert bot._is_write_blocked(CID) is False
    assert CID not in bot._kick_alerted and CID not in bot._write_blocked_until


@pytest.mark.asyncio
async def test_decision1_sees_reply_target_and_chat_feedback(tmp_path: Path):
    db = Database(tmp_path / "d1.db")
    await db.connect()
    try:
        bot = object.__new__(SlavikUserbot)
        bot.db = db
        bot.me = types.SimpleNamespace(id=7000000001)
        await db.save_message(CID, 10, 111, "Миша", "", None, "Ты про что?", ts=time.time() - 30)
        ev = types.SimpleNamespace(message=types.SimpleNamespace(reply_to=types.SimpleNamespace(reply_to_msg_id=10, forum_topic=False)))
        note = await bot._ctx_decision_reply_note(ev, CID)
        assert "Миша" in note and "Ты про что?" in note
        ev0 = types.SimpleNamespace(message=types.SimpleNamespace(reply_to=None))
        assert await bot._ctx_decision_reply_note(ev0, CID) == ""

        assert await bot._ctx_decision_feedback_note(CID) == ""
        await db.log_chat_feedback(
            chat_id=CID, feedback_kind="reply_to_bot", trigger_kind="context_ai", actor_name="Админ",
            preview="славик не лезь", sentiment="negative",
        )
        await db.log_chat_feedback(
            chat_id=CID, feedback_kind="reply_to_bot", trigger_kind="direct", actor_name="X", preview="прямой ответ",
        )
        fb = await bot._ctx_decision_feedback_note(CID)
        assert "славик не лезь" in fb and "прямой ответ" not in fb
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_style_consult_passes_facts_to_style_model(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "sc.db", owner_id=1000000001)
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.set_setting("style_coach_enabled", "1")
        seen: dict = {}

        async def _chat_complete(*, messages, model, **kw):
            seen["model"] = model
            seen["user"] = messages[-1]["content"]
            return {"content": "1) Лол, так это ж Opus\n2) ...\n3) ...", "model": model}

        llm = types.SimpleNamespace(chat_complete=_chat_complete)
        await db.save_message(CID, 5, 111, "Миша", "", None, "а опус там есть?", ts=time.time() - 10)
        ctx = ToolContext(
            client=None, db=db, llm=llm, memory=types.SimpleNamespace(), quotas=types.SimpleNamespace(),
            sender=types.SimpleNamespace(), art=types.SimpleNamespace(), fish=types.SimpleNamespace(),
            sandbox=types.SimpleNamespace(), settings=settings, chat={"chat_id": CID, "title": "T"},
            chat_id=CID, msg_id=5, sender_id=111, sender_name="Миша", is_owner_verified=False,
            trigger_text="а опус там есть?",
        )
        out = await ToolExecutor(ctx).execute("style_consult", {"facts": "#3: в тарифе Opus 4.7, лимит 5 запросов", "goal": "поддеть"})
        assert "Варианты подачи" in out and "Лол" in out
        assert "Opus 4.7" in seen["user"] and "поддеть" in seen["user"] and "glm" in seen["model"]
        assert "Ошибка" in await ToolExecutor(ctx).execute("style_consult", {})
        assert ToolExecutor.is_read_only_call("style_consult")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_owner_typed_messages_are_not_slaviks_words(tmp_path: Path, monkeypatch):
    from datetime import datetime, timezone

    from slavik_bot import tg_client as tgc

    db = Database(tmp_path / "own.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, title="T", username="", chat_type="group")
        await db.update_chat(CID, enabled=1)
        bot = object.__new__(SlavikUserbot)
        bot.db = db
        bot.settings = Settings(db_path=tmp_path / "own.db", owner_id=1000000001)
        bot.sender = types.SimpleNamespace(is_own_message=lambda c, m: (c, m) == (CID, 2))

        async def _no_sleep(_s):
            return None

        monkeypatch.setattr(tgc.asyncio, "sleep", _no_sleep)

        def _ev(mid: int, text: str):
            msg = types.SimpleNamespace(id=mid, date=datetime.now(timezone.utc), reply_to=None, media=None)
            return types.SimpleNamespace(is_private=False, chat_id=CID, id=mid, raw_text=text, media=None, message=msg)

        await bot._handle_outgoing_from_account(_ev(1, "это я, Owner, руками"))
        await bot._handle_outgoing_from_account(_ev(2, "а это бот"))  # bot-sent → ignored
        row = await db.get_message_by_id(CID, 1)
        assert row and not row["is_bot"] and row["sender_name"] == SlavikUserbot.OWNER_VIA_ACCOUNT_NAME
        assert int(row["sender_id"]) == 1000000001
        assert await db.get_message_by_id(CID, 2) is None
        assert await db.get_owner_manual_ids(CID) == {1}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_ignored_sender_never_triggers_but_owner_does(tmp_path: Path):
    db = Database(tmp_path / "ig.db")
    await db.connect()
    try:
        bot = object.__new__(SlavikUserbot)
        bot.db = db
        bot.settings = Settings(db_path=tmp_path / "ig.db", owner_id=1000000001)
        bot._write_blocked_until = {}
        bot._kick_alerted = set()
        await db.add_ignored_user(user_id=1000002723, username="nyavka_bot", reason="test", added_by=1)
        chat = {"chat_id": CID, "enabled": 1}

        def _ev(sid: int, uname: str):
            return types.SimpleNamespace(sender_id=sid, id=77, chat_id=CID, sender=types.SimpleNamespace(username=uname))

        assert await bot._classify_trigger(_ev(1000002723, "nyavka_bot"), "славик, ответь", chat, False) is None
        assert bot._trigger_meta[(CID, 77)]["reason"] == "ignored_sender"
    finally:
        await db.close()
