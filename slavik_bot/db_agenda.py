"""Database layer: DbAgenda."""
from __future__ import annotations

from .db_base import Any, Optional, time
from .db_core import DbCore


class DbAgenda(DbCore):
    # ---- Ignored Users (Blacklist) ----
    async def add_ignored_user(
        self,
        user_id: int = 0,
        username: str = "",
        reason: str = "",
        added_by: int = 0,
    ) -> int:
        uid = int(user_id or 0)
        un = (username or "").strip().lstrip("@").lower()
        if uid <= 0 and not un:
            raise ValueError("Нужен user_id или username")
        async with self._write_lock:
            # Deduplicate by user_id or username
            if uid > 0:
                cur = await self.conn.execute("SELECT id FROM ignored_users WHERE user_id = ?", (uid,))
                row = await cur.fetchone()
                if row:
                    await self.conn.execute(
                        "UPDATE ignored_users SET username = CASE WHEN ? != '' THEN ? ELSE username END, reason = CASE WHEN ? != '' THEN ? ELSE reason END WHERE id = ?",
                        (un, un, reason, reason, row["id"]),
                    )
                    await self.conn.commit()
                    return int(row["id"])
            if un:
                cur = await self.conn.execute("SELECT id FROM ignored_users WHERE LOWER(username) = ?", (un,))
                row = await cur.fetchone()
                if row:
                    await self.conn.execute(
                        "UPDATE ignored_users SET user_id = CASE WHEN ? > 0 THEN ? ELSE user_id END, reason = CASE WHEN ? != '' THEN ? ELSE reason END WHERE id = ?",
                        (uid, uid, reason, reason, row["id"]),
                    )
                    await self.conn.commit()
                    return int(row["id"])
            cur = await self.conn.execute(
                "INSERT INTO ignored_users(user_id, username, reason, added_by, created_at) VALUES(?, ?, ?, ?, ?)",
                (uid, un, (reason or "").strip()[:200], int(added_by or 0), time.time()),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def remove_ignored_user(self, *, item_id: int = 0, user_id: int = 0, username: str = "") -> int:
        async with self._write_lock:
            if item_id > 0:
                cur = await self.conn.execute("DELETE FROM ignored_users WHERE id = ?", (int(item_id),))
                await self.conn.commit()
                return int(cur.rowcount or 0)
            uid = int(user_id or 0)
            un = (username or "").strip().lstrip("@").lower()
            deleted = 0
            if uid > 0:
                cur = await self.conn.execute("DELETE FROM ignored_users WHERE user_id = ?", (uid,))
                deleted += int(cur.rowcount or 0)
            if un:
                cur = await self.conn.execute("DELETE FROM ignored_users WHERE LOWER(username) = ?", (un,))
                deleted += int(cur.rowcount or 0)
            await self.conn.commit()
            return deleted

    async def list_ignored_users(self) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM ignored_users ORDER BY id DESC")
        return [dict(r) for r in await cur.fetchall()]

    async def is_user_ignored(self, user_id: int = 0, username: str = "") -> bool:
        uid = int(user_id or 0)
        un = (username or "").strip().lstrip("@").lower()
        if uid > 0 and un:
            cur = await self.ro_conn.execute(
                "SELECT 1 FROM ignored_users WHERE user_id = ? OR LOWER(username) = ? LIMIT 1",
                (uid, un),
            )
        elif uid > 0:
            cur = await self.ro_conn.execute("SELECT 1 FROM ignored_users WHERE user_id = ? LIMIT 1", (uid,))
        elif un:
            cur = await self.ro_conn.execute("SELECT 1 FROM ignored_users WHERE LOWER(username) = ? LIMIT 1", (un,))
        else:
            return False
        return (await cur.fetchone()) is not None

    async def create_agenda_item(
        self,
        chat_id: int,
        target_user: str,
        about: str,
        ping_at: float,
        *,
        recurrence: str = "",
        created_by: int = 0,
        thread_id: int = 0,
        source_event_id: int = 0,
        source_loop_id: int = 0,
        intent: str = "",
    ) -> int:
        async with self._write_lock:
            cur = await self.conn.execute(
                "INSERT INTO agenda_items(chat_id, target_user, about, ping_at, status, created_at, recurrence, created_by, thread_id, source_event_id, source_loop_id, intent) "
                "VALUES(?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
                (
                    chat_id,
                    target_user[:80],
                    about[:280],
                    ping_at,
                    time.time(),
                    (recurrence or "")[:20],
                    int(created_by or 0),
                    int(thread_id or 0),
                    int(source_event_id or 0),
                    int(source_loop_id or 0),
                    str(intent or "")[:32],
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def proactive_history(self, chat_id: int, *, days: float = 7.0) -> tuple[float, list[tuple[str, float]]]:
        """Last human message time and `(intent, sent_at)` of Slavik's own delivered initiatives, oldest first."""
        cid, since = int(chat_id), time.time() - float(days) * 86400.0
        cur = await self.ro_conn.execute(
            "SELECT ts FROM messages WHERE chat_id = ? AND is_bot = 0 ORDER BY ts DESC LIMIT 1", (cid,)
        )
        row = await cur.fetchone()
        cur = await self.ro_conn.execute(
            """SELECT intent, sent_at FROM agenda_items
               WHERE chat_id = ? AND created_by = 0 AND status = 'sent' AND sent_at >= ? ORDER BY sent_at""",
            (cid, since),
        )
        return float(row["ts"] or 0.0) if row else 0.0, [(str(r["intent"]), float(r["sent_at"])) for r in await cur.fetchall()]

    async def has_active_agenda_for_source(
        self, chat_id: int, *, source_event_id: int = 0, source_loop_id: int = 0
    ) -> bool:
        """Check whether an open promise/open_loop already has a pending/sending agenda item."""
        if int(source_event_id or 0) > 0:
            cur = await self.ro_conn.execute(
                "SELECT 1 FROM agenda_items WHERE chat_id = ? AND source_event_id = ? AND status IN ('pending', 'sending') LIMIT 1",
                (int(chat_id), int(source_event_id)),
            )
            if await cur.fetchone():
                return True
        if int(source_loop_id or 0) > 0:
            cur = await self.ro_conn.execute(
                "SELECT 1 FROM agenda_items WHERE chat_id = ? AND source_loop_id = ? AND status IN ('pending', 'sending') LIMIT 1",
                (int(chat_id), int(source_loop_id)),
            )
            if await cur.fetchone():
                return True
        return False

    async def list_chat_agenda(self, chat_id: int, status: str = "pending", limit: int = 20) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM agenda_items WHERE chat_id = ? AND status = ? ORDER BY ping_at ASC LIMIT ?",
            (int(chat_id), status, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def cancel_agenda_item(self, item_id: int, chat_id: Optional[int] = None) -> bool:
        async with self._write_lock:
            if chat_id is not None:
                cur = await self.conn.execute(
                    "UPDATE agenda_items SET status = 'cancelled' WHERE id = ? AND chat_id = ? AND status = 'pending'",
                    (int(item_id), int(chat_id)),
                )
            else:
                cur = await self.conn.execute(
                    "UPDATE agenda_items SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
                    (int(item_id),),
                )
            await self.conn.commit()
            return (cur.rowcount or 0) > 0

    async def list_due_agenda(self, now_ts: float, limit: int = 5) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM agenda_items WHERE status = 'pending' AND ping_at <= ? ORDER BY ping_at ASC LIMIT ?",
            (now_ts, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def list_agenda(self, limit: int = 20) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            """SELECT * FROM agenda_items
               ORDER BY status NOT IN ('pending', 'sending'),
                        CASE WHEN status IN ('pending', 'sending') THEN ping_at ELSE -ping_at END
               LIMIT ?""",
            (limit,),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def mark_agenda_status(self, item_id: int, status: str) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE agenda_items SET status = ?, sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END WHERE id = ?",
                (status, status, time.time(), item_id),
            )
            await self.conn.commit()

    async def recover_stuck_sending_agenda(self, older_than_sec: float = 300.0) -> int:
        """Reset agenda items left in `status='sending'` after an unclean crash back to `pending`."""
        cutoff = time.time() - max(60.0, float(older_than_sec))
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE agenda_items SET status = 'pending' WHERE status = 'sending' AND ping_at <= ?",
                (cutoff,),
            )
            await self.conn.commit()
            return int(cur.rowcount or 0)

    async def reschedule_agenda(self, item_id: int, ping_at: float) -> None:
        async with self._write_lock:
            await self.conn.execute("UPDATE agenda_items SET ping_at = ? WHERE id = ?", (ping_at, item_id))
            await self.conn.commit()

    async def count_pending_agenda(self, chat_id: int) -> int:
        cur = await self.ro_conn.execute(
            "SELECT count(*) AS c FROM agenda_items WHERE chat_id = ? AND status = 'pending'", (chat_id,)
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0

    # ---- Event Subscriptions (real ChatAction triggers) ----
    async def create_event_subscription(
        self,
        chat_id: int,
        event_type: str,
        instruction: str,
        *,
        media_ref: str = "",
        created_by: int = 0,
        thread_id: int = 0,
    ) -> int:
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute(
                "INSERT INTO event_subscriptions(chat_id, event_type, instruction, media_ref, created_by, thread_id, status, created_at) "
                "VALUES(?,?,?,?,?,?, 'active', ?)",
                (int(chat_id), str(event_type or "member_join")[:40], str(instruction)[:500],
                 str(media_ref or "")[:240], int(created_by or 0), int(thread_id or 0), now),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def list_event_subscriptions(self, chat_id: int, *, status: str = "active") -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM event_subscriptions WHERE chat_id = ? AND status = ? ORDER BY id ASC",
            (int(chat_id), str(status or "active")),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def cancel_event_subscription(self, sub_id: int, *, chat_id: int = 0) -> bool:
        async with self._write_lock:
            if chat_id:
                cur = await self.conn.execute(
                    "UPDATE event_subscriptions SET status = 'cancelled' WHERE id = ? AND chat_id = ? AND status = 'active'",
                    (int(sub_id), int(chat_id)),
                )
            else:
                cur = await self.conn.execute(
                    "UPDATE event_subscriptions SET status = 'cancelled' WHERE id = ? AND status = 'active'",
                    (int(sub_id),),
                )
            await self.conn.commit()
            return int(cur.rowcount or 0) > 0

    async def record_event_subscription_run(
        self, sub_id: int, chat_id: int, target_user_id: int, event_msg_id: int
    ) -> bool:
        """Atomically record an execution key; returns False if already fired (restart-safe idempotency)."""
        now = time.time()
        async with self._write_lock:
            try:
                await self.conn.execute(
                    "INSERT INTO event_subscription_runs(sub_id, chat_id, target_user_id, event_msg_id, fired_at) VALUES(?,?,?,?,?)",
                    (int(sub_id), int(chat_id), int(target_user_id or 0), int(event_msg_id or 0), now),
                )
                await self.conn.execute(
                    "UPDATE event_subscriptions SET last_fired_at = ?, fire_count = fire_count + 1 WHERE id = ?",
                    (now, int(sub_id)),
                )
                await self.conn.commit()
                return True
            except Exception:
                return False

    async def has_user_history_in_chat(self, chat_id: int, user_id: int) -> bool:
        cur = await self.ro_conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND sender_id = ? LIMIT 1",
            (int(chat_id), int(user_id)),
        )
        return (await cur.fetchone()) is not None
