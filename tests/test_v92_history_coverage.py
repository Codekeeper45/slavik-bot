"""Local-cache tools must heal missing periods from Telegram instead of reporting the cache as the whole history."""
from __future__ import annotations

import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from slavik_bot.db import Database
from slavik_bot.history_sync import ensure_history_coverage, interior_holes, sync_history_range

CID = -1009200


class _FakeClient:
    """Mimics Telethon iter_messages(newest→oldest, offset_date) over a synthetic chat."""

    def __init__(self, msgs):
        self.msgs = sorted(msgs, key=lambda m: m.id, reverse=True)
        self.calls = 0

    async def iter_messages(self, chat_id, limit=None, offset_date=None, wait_time=None, **kw):
        self.calls += 1
        for m in self.msgs:
            if offset_date is not None and m.date >= offset_date:
                continue
            yield m


def _msg(mid: int, ts: float, text: str = "hi"):
    return types.SimpleNamespace(
        id=mid, date=datetime.fromtimestamp(ts, timezone.utc), raw_text=text, media=None, action=None,
        sender_id=100 + mid % 3, sender=types.SimpleNamespace(first_name=f"U{mid % 3}", last_name="", username=""),
        reply_to=None, fwd_from=None,
    )


@pytest.mark.asyncio
async def test_head_gap_and_interior_hole_are_fetched(tmp_path: Path):
    db = Database(tmp_path / "h.db")
    await db.connect()
    try:
        now = time.time()
        # Telegram: 1000 messages, one every 10 minutes, ids 1..1000 (≈7 days)
        tg = [_msg(i, now - (1000 - i) * 600) for i in range(1, 1001)]
        client = _FakeClient(tg)
        # Local cache after an accidental reset: only the last 30 messages
        for m in tg[-30:]:
            await db.save_message(CID, m.id, m.sender_id, "x", "", None, m.raw_text, ts=m.date.timestamp(), max_keep=25000)

        week_ago = now - 7 * 86400
        cov = await ensure_history_coverage(client, db, CID, start_ts=week_ago, max_keep=25000)
        assert cov["source"] == "local_cache+telegram"
        assert cov["complete"] is True
        # Everything inside the week is now local (1000 msgs span ~6.9 days → all of them)
        cur = await db.conn.execute("SELECT COUNT(*), MIN(msg_id) FROM messages WHERE chat_id=?", (CID,))
        n, mn = await cur.fetchone()
        assert n == 1000 and mn == 1
        assert cov["fetched_from_telegram"] == 970

        # Interior hole: delete ids 300..699 locally, coverage must detect and refill it
        await db.conn.execute("DELETE FROM messages WHERE chat_id=? AND msg_id BETWEEN 300 AND 699", (CID,))
        await db.conn.commit()
        holes = await interior_holes(db, CID)
        assert holes and holes[0]["missing_ids"] == 400
        cov2 = await ensure_history_coverage(client, db, CID, start_ts=week_ago, max_keep=25000)
        assert cov2["fetched_from_telegram"] == 400
        assert not await interior_holes(db, CID)

        # A covered period costs no Telegram scan at all
        calls_before = client.calls
        cov3 = await ensure_history_coverage(client, db, CID, start_ts=now - 86400, max_keep=25000)
        assert cov3["fetched_from_telegram"] == 0 and client.calls == calls_before
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sync_reports_truncation_honestly(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        now = time.time()
        client = _FakeClient([_msg(i, now - (500 - i) * 60) for i in range(1, 501)])
        res = await sync_history_range(client, db, CID, since_ts=now - 86400, max_msgs=100)
        assert res["saved"] == 100 and res["reached_since"] is False and "max_msgs" in res["stopped"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sync_keeps_ignored_users_as_context(tmp_path: Path):
    db = Database(tmp_path / "ig.db")
    await db.connect()
    try:
        now = time.time()
        msgs = [_msg(i, now - (50 - i) * 60) for i in range(1, 51)]
        await db.add_ignored_user(user_id=msgs[0].sender_id, username="", reason="test", added_by=1)
        client = _FakeClient(msgs)
        await sync_history_range(client, db, CID, since_ts=now - 86400)
        cur = await db.conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id=? AND sender_id=?", (CID, msgs[0].sender_id))
        assert (await cur.fetchone())[0] > 0  # ignore = no replies, history is still context
        cur = await db.conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (CID,))
        assert (await cur.fetchone())[0] > 0
    finally:
        await db.close()
