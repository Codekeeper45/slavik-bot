"""Capture actual Telethon requests before the network boundary."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, types
from telethon.errors import RPCError
from telethon.tl.functions.messages import SendMediaRequest, SendMultiMediaRequest

from slavik_bot.burst_sender import AntiBanSender
from slavik_bot.db import Database
from slavik_bot.flight import save_receipts
from slavik_bot.forum_delivery import ForumClient, send_in_topic
from slavik_bot.turn_context import Target, audit_receipts


CHAT, TOPIC, PARENT = -1001234567890, 26369, 34571


@pytest.fixture
def wire(monkeypatch):
    client = ForumClient(None, 12345, "test")
    client.get_input_entity = AsyncMock(return_value=types.InputPeerChannel(1234567890, 0))
    requests = []

    async def capture(self, req, **kwargs):
        assert bytes(req)
        requests.append(req)
        if req.reply_to and req.reply_to.quote_text:
            raise RPCError(req, "QUOTE_INVALID", 400)
        return types.UpdateShortSentMessage(id=34574, pts=1, pts_count=1, date=datetime.now(timezone.utc), out=True)

    monkeypatch.setattr(TelegramClient, "__call__", capture)
    return client, requests


@pytest.mark.parametrize("text, attempts", [
    ("ок", 1), ("[quote: в блокнот] ок", 2), ("[reply #456] ок", 1),
])
async def test_deleted_parent_has_independent_topic_even_on_retry(wire, text, attempts):
    client, requests = wire
    ids = await AntiBanSender().send_burst(
        client, CHAT, text, thread_id=TOPIC, reply_to=PARENT,
        quote_lookup={PARENT: "в блокнот"}, already_typed_ms=900,
    )
    assert ids == [34574] and len(requests) == attempts
    assert all((r.reply_to.reply_to_msg_id, r.reply_to.top_msg_id) == (PARENT, TOPIC) for r in requests)
    assert not requests[-1].reply_to.quote_text


async def test_root_and_general_and_parallel_sends(wire):
    client, requests = wire

    async def delayed(*args, **kw):
        await asyncio.sleep(0)
        return await client.send_message(*args, **kw)

    await asyncio.gather(*(send_in_topic(delayed, CHAT, str(t), thread_id=t, reply_to=r)
                           for t, r in [(1, PARENT), (TOPIC, None), (50, 51), (52, 53)]))
    assert {r.message: (r.reply_to.reply_to_msg_id, r.reply_to.top_msg_id) for r in requests} == {
        "1": (PARENT, None), str(TOPIC): (TOPIC, None), "50": (51, 50), "52": (53, 52),
    }


async def test_file_and_album(wire):
    client, requests = wire
    client._get_response_message = lambda *a: []
    photo = types.InputMediaPhoto(types.InputPhoto(2, 3, b""))
    for file in (types.InputMediaDice("🎲"), [photo, photo]):
        await send_in_topic(client.send_file, CHAT, file, thread_id=TOPIC, reply_to=PARENT)
    assert [type(r) for r in requests] == [SendMediaRequest, SendMultiMediaRequest]
    assert all(r.reply_to.top_msg_id == TOPIC for r in requests)


@pytest.mark.parametrize("actual,ok", [(0, False), (TOPIC, True), (None, None)])
async def test_audit_records_observed_topic_or_unknown(actual, ok, tmp_path):
    msg = SimpleNamespace(id=34574, chat_id=CHAT, reply_to_msg_id=actual,
                          reply_to=SimpleNamespace(forum_topic=bool(actual), reply_to_msg_id=actual))
    client = SimpleNamespace(get_messages=AsyncMock(return_value=[msg] if actual is not None else []))
    proof = await audit_receipts(client, CHAT, [34574], Target(TOPIC, None))
    assert proof["ok"] is ok
    db = Database(tmp_path / "forum.sqlite")
    await db.connect()
    try:
        await db.upsert_chat(CHAT, "чат")
        await db.save_message(CHAT, 34574, 55, "Славик", "", PARENT, "ок", is_bot=True, thread_id=TOPIC)
        await save_receipts(db.conn, CHAT, "tid", [34574], [{"tool": "delivery_receipt", **proof}])
        rows = await db.conn.execute_fetchall("SELECT thread_id,target_thread,verified FROM delivery_receipts")
        assert [tuple(row) for row in rows] == [(actual, TOPIC, ok)]
        if actual is not None:
            msg = await db.get_message_by_id(CHAT, 34574)
            assert msg["thread_id"] == actual and msg["reply_to_msg_id"] is None
    finally:
        await db.close()
