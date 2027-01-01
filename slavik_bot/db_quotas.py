"""Database layer: DbQuotas."""
from __future__ import annotations

from .db_base import Any, Optional, time
from .db_messages import DbMessages


class DbQuotas(DbMessages):
    # ---- Quotas & Subscriptions ----
    async def get_subscription(self, chat_id: int, user_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM subscriptions WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_user_subscriptions_all(self, user_id: int) -> list[dict[str, Any]]:
        """Return all subscription rows for `user_id` across groups and DMs."""
        cur = await self.ro_conn.execute(
            "SELECT * FROM subscriptions WHERE user_id = ?", (int(user_id),)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_user_group_chat_ids(self, user_id: int) -> set[int]:
        """Return group `chat_id`s (< 0) where `user_id` has actually sent at least one stored message."""
        cur = await self.ro_conn.execute(
            "SELECT DISTINCT chat_id FROM messages WHERE chat_id < 0 AND sender_id = ? AND is_bot = 0",
            (int(user_id),),
        )
        return {int(r["chat_id"]) for r in await cur.fetchall() if int(r["chat_id"] or 0) < 0}

    async def has_bot_message_in_chat(self, chat_id: int) -> bool:
        """Return True if Slavik has ever sent/stored a bot message in `chat_id`."""
        cur = await self.ro_conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND is_bot = 1 LIMIT 1",
            (int(chat_id),),
        )
        return bool(await cur.fetchone())

    async def dm_source_erased(self, chat_id: int, msg_id: int, author_id: int, ts: float) -> bool:
        """Includes Telegram-only sources that never had a local message row."""
        from .flight import is_origin_erased_locked
        con = self.ro_conn
        if await is_origin_erased_locked(con, chat_id, [msg_id], created_at=ts):
            return True
        if await (await con.execute(
            "SELECT 1 FROM memory_source_state WHERE chat_id=? AND msg_id=? AND availability='erased'",
            (chat_id, msg_id),
        )).fetchone():
            return True
        # MemoryEngine bootstraps fences separately from the base Database.
        if not await (await con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_erasure_fences'"
        )).fetchone():
            return False
        return bool(await (await con.execute(
            "SELECT 1 FROM memory_erasure_fences WHERE user_id=? AND chat_id IN (0,?) AND cutoff_ts>=?",
            (author_id, chat_id, ts),
        )).fetchone())

    async def dm_turn_active(self, target_uid: int, root_key: str) -> bool:
        return bool(await (await self.ro_conn.execute(
            "SELECT 1 FROM dm_turns WHERE target_uid=? AND root_key=? AND state='reserved'",
            (target_uid, root_key),
        )).fetchone())

    @staticmethod
    async def _dm_streak(conn, uid: int, since: float) -> int:
        # A reply between reservation and the first confirmed send cannot answer that send.
        row = await (await conn.execute(
            """
            WITH reply AS (
                SELECT COALESCE(MAX(ts), 0) AS last_ts FROM messages
                WHERE chat_id=:uid AND sender_id=:uid AND is_bot=0 AND ts>=:since
            ), turns(ts) AS (
                SELECT COALESCE(first_sent_at,started_at) FROM dm_turns
                WHERE target_uid=:uid AND state IN ('reserved','sent','partial','uncertain')
                UNION ALL
                SELECT m.ts FROM messages m
                LEFT JOIN delivery_receipts d USING(chat_id,msg_id)
                WHERE m.chat_id=:uid AND m.is_bot=1 AND m.media_type='proactive_dm'
                  AND m.ts>=:since AND COALESCE(d.delivery_group_id,'')=''
                  AND NOT EXISTS (SELECT 1 FROM dm_turns t
                                  WHERE t.target_uid=:uid AND t.first_msg_id=m.msg_id)
            )
            SELECT COUNT(*) FROM turns,reply WHERE ts>=:since AND ts>=last_ts
            """, {"uid": uid, "since": since},
        )).fetchone()
        return int(row[0])

    async def count_unanswered_bot_dm_streak(self, dm_chat_id: int, since_ts: float) -> int:
        return await self._dm_streak(self.ro_conn, dm_chat_id, since_ts)

    async def reserve_dm_turn(self, target_uid: int, root_key: str, *, is_owner: bool = False) -> tuple[str, int]:
        """Return (rejection reason or '', unanswered count) before any outgoing RPC."""
        if not root_key or target_uid <= 0:
            raise ValueError("Invalid DM reservation")
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            await self.conn.execute("DELETE FROM dm_turns WHERE started_at<?", (now - 7 * 86400,))
            streak = await self._dm_streak(self.conn, target_uid, now - 12 * 3600)
            duplicate = await (await self.conn.execute(
                "SELECT 1 FROM dm_turns WHERE target_uid=? AND root_key=?", (target_uid, root_key)
            )).fetchone()
            error = ""
            if duplicate:
                error = "duplicate_dm_in_turn"
            elif not is_owner and streak >= 2:
                error = "unanswered_dm_limit"
            else:
                await self.conn.execute(
                    "INSERT INTO dm_turns(target_uid,root_key,state,started_at) VALUES(?,?,'reserved',?)",
                    (target_uid, root_key, now),
                )
                streak += 1
            await self.conn.commit()
            return error, streak

    async def record_dm_part(
        self, target_uid: int, root_key: str, *, msg_id: int, sent_at: float, turn_id: str,
        requester_id: int, source_chat_id: int, source_msg_id: int, kind: str, delivery_group_id: str,
        sender_id: int, sender_name: str, text: str, description: str, media_type: str = "proactive_dm",
    ) -> None:
        """Checkpoint each confirmed delivery independently, including before a possible crash."""
        from .flight import save_receipts
        if msg_id <= 0:
            raise ValueError("Missing DM delivery ID")
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            updated = await self.conn.execute(
                """UPDATE dm_turns SET first_msg_id=COALESCE(first_msg_id,?),
                   first_sent_at=COALESCE(first_sent_at,?)
                   WHERE target_uid=? AND root_key=? AND state='reserved'""",
                (msg_id, sent_at, target_uid, root_key),
            )
            if not updated.rowcount:
                raise ValueError("DM reservation no longer active")
            await save_receipts(
                self.conn, target_uid, turn_id, [msg_id], [], requester_id=requester_id,
                source_chat_id=source_chat_id, source_msg_id=source_msg_id,
                delivery_kind=kind, delivery_group_id=delivery_group_id, thread_id=0, verified=True,
            )
            pruned = await self._save_message_locked(
                target_uid, msg_id, sender_id, sender_name, "", None, text,
                media_type, description, True, sent_at,
            )
            await self.conn.commit()
        if pruned:
            async with self._vec_lock, self._write_lock:
                await self._prune_message_vectors_locked(target_uid, pruned)
                await self.conn.commit()

    async def finalize_dm_turn(self, target_uid: int, root_key: str, state: str, *,
                               first_msg_id: int | None = None, first_sent_at: float | None = None) -> int:
        """Only a known rejection with no confirmed messages releases a reserved key."""
        if state not in ("failed", "sent", "partial", "uncertain"):
            raise ValueError("Invalid DM outcome")
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            if state == "failed":
                await self.conn.execute(
                    """DELETE FROM dm_turns WHERE target_uid=? AND root_key=?
                       AND state='reserved' AND first_msg_id IS NULL""", (target_uid, root_key),
                )
            else:
                await self.conn.execute(
                    """UPDATE dm_turns SET state=?, first_msg_id=COALESCE(first_msg_id,?),
                       first_sent_at=COALESCE(first_sent_at,?)
                       WHERE target_uid=? AND root_key=? AND state='reserved'""",
                    (state, first_msg_id, first_sent_at, target_uid, root_key),
                )
            streak = await self._dm_streak(self.conn, target_uid, time.time() - 12 * 3600)
            await self.conn.commit()
            return streak

    async def set_subscription(
        self,
        chat_id: int,
        user_id: int,
        tier: str,
        expires_at: Optional[float] = None,
        bonus_msg: Optional[int] = None,
        bonus_art: Optional[int] = None,
        bonus_music: Optional[int] = None,
    ) -> None:
        async with self._write_lock:
            cur = await self.get_subscription(chat_id, user_id)
            bm = (cur["bonus_msg"] if cur else 0) if bonus_msg is None else bonus_msg
            ba = (cur["bonus_art"] if cur else 0) if bonus_art is None else bonus_art
            bmu = (int(cur.get("bonus_music") or 0) if cur else 0) if bonus_music is None else int(bonus_music)
            await self.conn.execute(
                """
                INSERT INTO subscriptions(chat_id, user_id, tier, expires_at, bonus_msg, bonus_art, bonus_music, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    tier=excluded.tier, expires_at=excluded.expires_at,
                    bonus_msg=excluded.bonus_msg, bonus_art=excluded.bonus_art,
                    bonus_music=excluded.bonus_music, updated_at=excluded.updated_at
                """,
                (chat_id, user_id, tier, expires_at, bm, ba, bmu, time.time()),
            )
            await self.conn.commit()

    async def adjust_user_bonus(
        self, chat_id: int, user_id: int, delta_msg: int = 0, delta_art: int = 0, delta_music: int = 0
    ) -> dict[str, Any]:
        dm = int(delta_msg or 0)
        da = int(delta_art or 0)
        dmu = int(delta_music or 0)
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO subscriptions(chat_id, user_id, tier, expires_at, bonus_msg, bonus_art, bonus_music, updated_at)
                VALUES(?, ?, 'free', NULL, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    bonus_msg = subscriptions.bonus_msg + excluded.bonus_msg,
                    bonus_art = subscriptions.bonus_art + excluded.bonus_art,
                    bonus_music = subscriptions.bonus_music + excluded.bonus_music,
                    updated_at = excluded.updated_at
                """,
                (chat_id, user_id, dm, da, dmu, time.time()),
            )
            await self.conn.commit()
        return await self.get_subscription(chat_id, user_id)

    async def reset_user_daily_usage(self, day: str, chat_id: int, user_id: int) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "DELETE FROM usage_daily WHERE day = ? AND chat_id = ? AND user_id = ?",
                (day, chat_id, user_id),
            )
            await self.conn.execute(
                "DELETE FROM usage_window WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            await self.conn.commit()

    async def reset_all_usage(self, day: str, chat_id: Optional[int] = None) -> None:
        async with self._write_lock:
            if chat_id is not None:
                await self.conn.execute("DELETE FROM usage_daily WHERE day = ? AND chat_id = ?", (day, int(chat_id)))
                await self.conn.execute("DELETE FROM usage_window WHERE chat_id = ?", (int(chat_id),))
                await self.conn.execute(
                    "UPDATE chat_budget_daily SET msg_used = 0, art_used = 0, music_used = 0, last_art_ts = 0, warned_chat = 0 WHERE day = ? AND chat_id = ?",
                    (day, int(chat_id)),
                )
            else:
                await self.conn.execute("DELETE FROM usage_daily WHERE day = ?", (day,))
                await self.conn.execute("DELETE FROM usage_window")
                await self.conn.execute(
                    "UPDATE chat_budget_daily SET msg_used = 0, art_used = 0, music_used = 0, last_art_ts = 0, warned_chat = 0 WHERE day = ?",
                    (day,),
                )
            await self.conn.commit()

    async def list_subscriptions(self, chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        if chat_id is not None:
            cur = await self.ro_conn.execute(
                """
                SELECT s.*,
                       COALESCE(
                           (SELECT m.sender_name FROM messages m WHERE m.chat_id = s.chat_id AND m.sender_id = s.user_id ORDER BY m.ts DESC LIMIT 1),
                           (SELECT m.sender_name FROM messages m WHERE m.sender_id = s.user_id ORDER BY m.ts DESC LIMIT 1),
                           ''
                       ) as display_name,
                       COALESCE(
                           (SELECT m.sender_username FROM messages m WHERE m.chat_id = s.chat_id AND m.sender_id = s.user_id ORDER BY m.ts DESC LIMIT 1),
                           (SELECT m.sender_username FROM messages m WHERE m.sender_id = s.user_id ORDER BY m.ts DESC LIMIT 1),
                           ''
                       ) as username
                FROM subscriptions s
                WHERE s.chat_id = ?
                ORDER BY s.updated_at DESC
                """,
                (chat_id,),
            )
        else:
            cur = await self.ro_conn.execute(
                """
                SELECT s.*,
                       COALESCE((SELECT m.sender_name FROM messages m WHERE m.sender_id = s.user_id ORDER BY m.ts DESC LIMIT 1), '') as display_name,
                       COALESCE((SELECT m.sender_username FROM messages m WHERE m.sender_id = s.user_id ORDER BY m.ts DESC LIMIT 1), '') as username
                FROM subscriptions s
                ORDER BY s.updated_at DESC LIMIT 200
                """
            )
        return [dict(r) for r in await cur.fetchall()]

    async def get_user_daily_usage(self, day: str, chat_id: int, user_id: int) -> dict[str, Any]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM usage_daily WHERE day = ? AND chat_id = ? AND user_id = ?",
            (day, chat_id, user_id),
        )
        row = await cur.fetchone()
        if row:
            d = dict(row)
            d.setdefault("music_used", 0)
            d.setdefault("warned_music", 0)
            return d
        return {
            "day": day, "chat_id": chat_id, "user_id": user_id,
            "msg_used": 0, "art_used": 0, "music_used": 0,
            "warned_msg": 0, "warned_art": 0, "warned_music": 0,
        }

    async def get_chat_budget_daily(self, day: str, chat_id: int) -> dict[str, Any]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM chat_budget_daily WHERE day = ? AND chat_id = ?", (day, chat_id)
        )
        row = await cur.fetchone()
        if row:
            d = dict(row)
            d.setdefault("music_used", 0)
            d.setdefault("extra_music", 0)
            return d
        return {
            "day": day, "chat_id": chat_id, "msg_used": 0, "art_used": 0, "music_used": 0,
            "extra_msg": 0, "extra_art": 0, "extra_music": 0, "last_art_ts": 0.0, "warned_chat": 0,
        }

    async def mark_chat_budget_warned(self, day: str, chat_id: int) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used, music_used, warned_chat)
                VALUES(?, ?, 0, 0, 0, 1)
                ON CONFLICT(day, chat_id) DO UPDATE SET warned_chat = 1
                """,
                (day, int(chat_id)),
            )
            await self.conn.commit()

    async def add_chat_budget_used(
        self, day: str, chat_id: int, delta_msg: int = 0, delta_art: int = 0, delta_music: int = 0
    ) -> None:
        dm = max(0, int(delta_msg or 0))
        da = max(0, int(delta_art or 0))
        dmu = max(0, int(delta_music or 0))
        if not dm and not da and not dmu:
            return
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used, music_used)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(day, chat_id) DO UPDATE SET
                    msg_used = chat_budget_daily.msg_used + excluded.msg_used,
                    art_used = chat_budget_daily.art_used + excluded.art_used,
                    music_used = chat_budget_daily.music_used + excluded.music_used
                """,
                (day, int(chat_id), dm, da, dmu),
            )
            await self.conn.commit()

    async def add_chat_budget(
        self, day: str, chat_id: int, extra_msg: int = 0, extra_art: int = 0, extra_music: int = 0
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used, music_used, extra_msg, extra_art, extra_music)
                VALUES(?, ?, 0, 0, 0, ?, ?, ?)
                ON CONFLICT(day, chat_id) DO UPDATE SET
                    extra_msg = chat_budget_daily.extra_msg + excluded.extra_msg,
                    extra_art = chat_budget_daily.extra_art + excluded.extra_art,
                    extra_music = chat_budget_daily.extra_music + excluded.extra_music
                """,
                (day, chat_id, extra_msg, extra_art, extra_music),
            )
            await self.conn.commit()

    async def count_window_usage(self, chat_id: int, user_id: int, since_ts: float, kind: str = "msg") -> int:
        cur = await self.ro_conn.execute(
            "SELECT count(*) as c FROM usage_window WHERE chat_id = ? AND user_id = ? AND kind = ? AND ts >= ?",
            (chat_id, user_id, kind, since_ts),
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0

    async def oldest_window_usage_ts(self, chat_id: int, user_id: int, since_ts: float, kind: str = "msg") -> Optional[float]:
        cur = await self.ro_conn.execute(
            "SELECT min(ts) as m FROM usage_window WHERE chat_id = ? AND user_id = ? AND kind = ? AND ts >= ?",
            (chat_id, user_id, kind, since_ts),
        )
        row = await cur.fetchone()
        if not row or row["m"] is None:
            return None
        return float(row["m"])

    async def count_active_users_in_window(self, chat_id: int, since_ts: float) -> int:
        cur = await self.ro_conn.execute(
            "SELECT count(DISTINCT user_id) as c FROM usage_window WHERE chat_id = ? AND ts >= ?",
            (chat_id, since_ts),
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0

    async def refund_art_usage(self, day: str, chat_id: int, user_id: int, *, scope: str = "user") -> bool:
        """Undo one art charge: `scope="user"` came from increment_usage, `"chat"` from add_chat_budget_used."""
        if scope not in ("user", "chat"):
            return False
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE chat_budget_daily SET art_used = art_used - 1 WHERE day = ? AND chat_id = ? AND art_used > 0",
                (day, int(chat_id)),
            )
            changed = int(cur.rowcount or 0) > 0
            if scope == "user":
                cur_u = await self.conn.execute(
                    "UPDATE usage_daily SET art_used = art_used - 1 WHERE day = ? AND chat_id = ? AND user_id = ? AND art_used > 0",
                    (day, int(chat_id), int(user_id)),
                )
                changed = changed or int(cur_u.rowcount or 0) > 0
                await self.conn.execute(
                    """DELETE FROM usage_window WHERE id = (
                           SELECT id FROM usage_window WHERE chat_id = ? AND user_id = ? AND kind = 'art'
                           ORDER BY ts DESC LIMIT 1)""",
                    (int(chat_id), int(user_id)),
                )
            await self.conn.commit()
        return changed

    async def refund_music_usage(self, day: str, chat_id: int, user_id: int, *, scope: str = "user") -> bool:
        """Undo one Lyria music charge when generation fails so the user never loses their daily song."""
        if scope not in ("user", "chat"):
            return False
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE chat_budget_daily SET music_used = music_used - 1 WHERE day = ? AND chat_id = ? AND music_used > 0",
                (day, int(chat_id)),
            )
            changed = int(cur.rowcount or 0) > 0
            if scope == "user":
                cur_u = await self.conn.execute(
                    "UPDATE usage_daily SET music_used = music_used - 1 WHERE day = ? AND chat_id = ? AND user_id = ? AND music_used > 0",
                    (day, int(chat_id), int(user_id)),
                )
                changed = changed or int(cur_u.rowcount or 0) > 0
                await self.conn.execute(
                    """DELETE FROM usage_window WHERE id = (
                           SELECT id FROM usage_window WHERE chat_id = ? AND user_id = ? AND kind = 'music'
                           ORDER BY ts DESC LIMIT 1)""",
                    (int(chat_id), int(user_id)),
                )
            await self.conn.commit()
        return changed

    async def increment_usage(self, day: str, chat_id: int, user_id: int, kind: str, now_ts: float) -> int:
        m_inc = 1 if kind == "msg" else 0
        a_inc = 1 if kind == "art" else 0
        mu_inc = 1 if kind == "music" else 0
        last_art = now_ts if kind == "art" else 0.0
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO usage_daily(day, chat_id, user_id, msg_used, art_used, music_used)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, chat_id, user_id) DO UPDATE SET
                    msg_used = usage_daily.msg_used + excluded.msg_used,
                    art_used = usage_daily.art_used + excluded.art_used,
                    music_used = usage_daily.music_used + excluded.music_used
                """,
                (day, chat_id, user_id, m_inc, a_inc, mu_inc),
            )
            await self.conn.execute(
                """
                INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used, music_used, last_art_ts)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, chat_id) DO UPDATE SET
                    msg_used = chat_budget_daily.msg_used + excluded.msg_used,
                    art_used = chat_budget_daily.art_used + excluded.art_used,
                    music_used = chat_budget_daily.music_used + excluded.music_used,
                    last_art_ts = CASE WHEN excluded.last_art_ts > 0 THEN excluded.last_art_ts ELSE chat_budget_daily.last_art_ts END
                """,
                (day, chat_id, m_inc, a_inc, mu_inc, last_art),
            )
            window = await self.conn.execute(
                "INSERT INTO usage_window(chat_id, user_id, ts, kind) VALUES(?, ?, ?, ?)",
                (chat_id, user_id, now_ts, kind),
            )
            await self.conn.execute("DELETE FROM usage_window WHERE ts < ?", (now_ts - 86400,))
            await self.conn.commit()
            return int(window.lastrowid)

    async def refund_control_message(self, day, cid, uid, window_id):
        """Only reverse this exact charge, once. Never relax a hard group cap."""
        async with self._write_lock:
            try:
                cur = await self.conn.execute(
                    """DELETE FROM usage_window WHERE id=? AND chat_id=? AND user_id=? AND kind='msg'
                       AND NOT EXISTS (SELECT 1 FROM chats WHERE chat_id=? AND strict_hard_limits=1)""",
                    (window_id, cid, uid, cid))
                if cur.rowcount:
                    await self.conn.execute("UPDATE usage_daily SET msg_used=max(0,msg_used-1) WHERE day=? AND chat_id=? AND user_id=?", (day,cid,uid))
                    await self.conn.execute("UPDATE chat_budget_daily SET msg_used=max(0,msg_used-1) WHERE day=? AND chat_id=?", (day,cid))
                await self.conn.commit()
                return bool(cur.rowcount)
            except BaseException:
                await self.conn.rollback()
                raise

    async def refund_silent_turn_message(self, day, cid, uid, window_id):
        """Reverse a single message charge when Slavik chose ONLY a silent emoji reaction or [SILENT] (no text/media/art)."""
        async with self._write_lock:
            try:
                cur = await self.conn.execute(
                    "DELETE FROM usage_window WHERE id=? AND chat_id=? AND user_id=? AND kind='msg'",
                    (window_id, cid, uid),
                )
                if cur.rowcount:
                    await self.conn.execute(
                        "UPDATE usage_daily SET msg_used=max(0,msg_used-1) WHERE day=? AND chat_id=? AND user_id=?",
                        (day, cid, uid),
                    )
                    await self.conn.execute(
                        "UPDATE chat_budget_daily SET msg_used=max(0,msg_used-1) WHERE day=? AND chat_id=?",
                        (day, cid),
                    )
                await self.conn.commit()
                return bool(cur.rowcount)
            except BaseException:
                await self.conn.rollback()
                raise


    async def clear_user_warned(self, day: str, chat_id: int, user_id: int, kind: str) -> None:
        col = "warned_msg" if kind == "msg" else ("warned_music" if kind == "music" else "warned_art")
        async with self._write_lock:
            await self.conn.execute(
                f"UPDATE usage_daily SET {col} = 0 WHERE day = ? AND chat_id = ? AND user_id = ?",
                (day, chat_id, user_id),
            )
            await self.conn.commit()

    async def mark_user_warned(self, day: str, chat_id: int, user_id: int, kind: str) -> None:
        col = "warned_msg" if kind == "msg" else ("warned_music" if kind == "music" else "warned_art")
        async with self._write_lock:
            await self.conn.execute(
                f"""
                INSERT INTO usage_daily(day, chat_id, user_id, {col}) VALUES(?, ?, ?, 1)
                ON CONFLICT(day, chat_id, user_id) DO UPDATE SET {col} = 1
                """,
                (day, chat_id, user_id),
            )
            await self.conn.commit()

    async def get_top_daily_users(self, day: str, chat_id: int, limit: int = 30) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            """
            SELECT u.user_id, u.msg_used, u.art_used, u.music_used, u.warned_msg,
                   COALESCE(s.tier, 'free') as tier,
                   COALESCE(s.bonus_msg, 0) as bonus_msg,
                   COALESCE(s.bonus_art, 0) as bonus_art,
                   COALESCE(s.bonus_music, 0) as bonus_music,
                   COALESCE((SELECT m.sender_name FROM messages m WHERE m.chat_id = u.chat_id AND m.sender_id = u.user_id ORDER BY m.ts DESC LIMIT 1), '') as _sn,
                   COALESCE((SELECT m.sender_username FROM messages m WHERE m.chat_id = u.chat_id AND m.sender_id = u.user_id ORDER BY m.ts DESC LIMIT 1), '') as username
            FROM usage_daily u
            LEFT JOIN subscriptions s ON s.chat_id = u.chat_id AND s.user_id = u.user_id
            WHERE u.day = ? AND u.chat_id = ?
            ORDER BY u.msg_used DESC, u.art_used DESC, u.music_used DESC LIMIT ?
            """,
            (day, chat_id, limit),
        )
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            sn = str(d.pop("_sn", "") or "").strip()
            un = str(d.get("username") or "").strip()
            d["name"] = sn or un or str(d["user_id"])
            out.append(d)
        return out
