"""Database layer: DbMessages."""
from __future__ import annotations

from .db_base import (
    Any,
    IngressReceipt,
    Optional,
    Path,
    _MESSAGE_UPSERT,
    _escape_like,
    asyncio,
    json,
    nullcontext,
    re,
    time,
)
from .db_core import DbCore


class DbMessages(DbCore):
    # ---- Messages ----
    async def save_message(
        self,
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        reply_to_msg_id: Optional[int],
        text: str,
        media_type: str = "",
        media_desc: str = "",
        is_bot: bool = False,
        ts: Optional[float] = None,
        max_keep: int = 4000,
        commit: bool = True,
        thread_id: int = 0,
        prune: bool = True,
        buttons_json: str = "",
    ) -> None:
        async with self._write_lock:
            pruned = await self._save_message_locked(
                chat_id, msg_id, sender_id, sender_name, sender_username, reply_to_msg_id,
                text, media_type, media_desc, is_bot, ts, max_keep, thread_id, prune, buttons_json,
            )
            if commit:
                await self.conn.commit()
        if pruned:
            async with self._vec_lock, self._write_lock:
                await self._prune_message_vectors_locked(chat_id, pruned)
                await self.conn.commit()

    async def ingest_live_message(
        self,
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        reply_to_msg_id: Optional[int],
        text: str,
        media_type: str = "",
        media_desc: str = "",
        is_bot: bool = False,
        ts: Optional[float] = None,
        max_keep: int = 4000,
        thread_id: int = 0,
        prune: bool = True,
        buttons_json: str = "",
    ) -> IngressReceipt:
        """Live ingress only. History and edits never advance the per-author clock."""
        ts = time.time() if ts is None else float(ts)
        # Only the pruning cadence needs the vector lock. Always acquire it before the writer.
        vector_guard = self._vec_lock if prune and msg_id % 100 == 0 else nullcontext()
        async with vector_guard, self._write_lock:
            existing = await (await self.conn.execute(
                """SELECT content_rev,ts FROM messages WHERE chat_id=? AND msg_id=?
                   UNION ALL SELECT content_rev,? FROM memory_source_state
                   WHERE chat_id=? AND msg_id=? AND availability='erased' LIMIT 1""",
                (chat_id, msg_id, ts, chat_id, msg_id),
            )).fetchone()
            pruned = await self._save_message_locked(
                chat_id, msg_id, sender_id, sender_name, sender_username, reply_to_msg_id,
                text, media_type, media_desc, is_bot, ts, max_keep, thread_id, prune, buttons_json,
            )
            prev_mid = seq = cursor = 0
            prev_ts = 0.0
            gap = None
            if sender_id > 0 and not is_bot:
                row = await (await self.conn.execute(
                    """SELECT last_msg_id,last_msg_ts,msg_seq,portrait_cursor
                       FROM chat_people_directory WHERE chat_id=? AND user_id=?""", (chat_id, sender_id)
                )).fetchone()
                if row:
                    prev_mid, prev_ts, seq, cursor = row
                if existing is None and msg_id > prev_mid and ts >= prev_ts:
                    gap = ts - prev_ts if prev_mid else None
                    seq += 1
                    await self.conn.execute(
                        """INSERT INTO chat_people_directory(chat_id,user_id,last_msg_id,last_msg_ts,msg_seq)
                           VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
                           last_msg_id=excluded.last_msg_id,last_msg_ts=excluded.last_msg_ts,msg_seq=excluded.msg_seq""",
                        (chat_id, sender_id, msg_id, ts, seq),
                    )
            if pruned:
                await self._prune_message_vectors_locked(chat_id, pruned)
            await self.conn.commit()
            receipt = IngressReceipt(
                chat_id, int(thread_id or 0), sender_id, msg_id, existing is None,
                existing["ts"] if existing else ts, prev_mid, prev_ts, gap, seq, cursor,
                existing["content_rev"] if existing else 1,
            )
        return receipt

    async def _save_message_locked(
        self,
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        reply_to_msg_id: Optional[int],
        text: str,
        media_type: str = "",
        media_desc: str = "",
        is_bot: bool = False,
        ts: Optional[float] = None,
        max_keep: int = 4000,
        thread_id: int = 0,
        prune: bool = True,
        buttons_json: str = "",
    ) -> list[int]:
        now = time.time() if ts is None else float(ts)
        # Upsert that PRESERVES the original timestamp / reply link / description of an already stored
        # message (re-saving a message to attach a media description must not move it to the end of the
        # history or drop who it replied to).
        pruned_mids: list[int] = []
        await self.conn.execute(
            _MESSAGE_UPSERT,
            (
                chat_id, msg_id, sender_id, sender_name or "", sender_username or "",
                reply_to_msg_id, text or "", media_type or "", media_desc or "",
                1 if is_bot else 0, now, int(thread_id or 0), buttons_json or "",
            ),
        )
        if prune and msg_id % 100 == 0:
            pcur = await self.conn.execute(
                """
                SELECT msg_id FROM messages WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM messages WHERE chat_id = ? ORDER BY ts DESC LIMIT ?
                )
                """,
                (chat_id, chat_id, max_keep),
            )
            pruned_mids = [int(r["msg_id"]) for r in await pcur.fetchall()]
            if pruned_mids:
                await self.conn.execute(
                    """
                    DELETE FROM messages WHERE chat_id = ? AND id NOT IN (
                        SELECT id FROM messages WHERE chat_id = ? ORDER BY ts DESC LIMIT ?
                    )
                    """,
                    (chat_id, chat_id, max_keep),
                )
        return pruned_mids

    async def _prune_message_vectors_locked(self, chat_id: int, pruned_mids: list[int]) -> None:
        for i in range(0, len(pruned_mids), 400):
            chunk = pruned_mids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            await self._delete_vec_by_query_locked(
                f"chat_id = ? AND kind = 'msg' AND ref_id IN ({ph})",
                [int(chat_id), *chunk],
            )

    async def save_messages_batch(
        self,
        rows: list[tuple[int, int, int, str, str, Optional[int], str, str, str, int, float, int]],
    ) -> int:
        """Atomically upsert a batch of historical messages under `_write_lock` without network awaits or pruning."""
        if not rows:
            return 0
        async with self._write_lock:
            cur = await self.conn.executemany(_MESSAGE_UPSERT, ((*row, "") for row in rows))
            await self.conn.commit()
        return cur.rowcount

    async def get_recent_messages(
        self, chat_id: int, limit: int = 80, thread_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        if thread_id is not None and int(thread_id) > 0:
            cur = await self.ro_conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND thread_id = ? ORDER BY ts DESC LIMIT ?",
                (chat_id, int(thread_id), limit),
            )
        else:
            cur = await self.ro_conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? ORDER BY ts DESC LIMIT ?",
                (chat_id, limit),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def search_messages(
        self, chat_id: int, query: str, sender_filter: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        q = f"%{_escape_like((query or '').strip().lower())}%"
        if sender_filter.strip():
            sf = f"%{_escape_like(sender_filter.strip().lstrip('@').lower())}%"
            cur = await self.ro_conn.execute(
                """
                SELECT * FROM messages
                WHERE chat_id = ? AND lower(text || ' ' || media_desc) LIKE ? ESCAPE '\\'
                  AND (lower(sender_name) LIKE ? ESCAPE '\\' OR lower(sender_username) LIKE ? ESCAPE '\\')
                ORDER BY ts DESC LIMIT ?
                """,
                (chat_id, q, sf, sf, limit),
            )
        else:
            cur = await self.ro_conn.execute(
                """
                SELECT * FROM messages
                WHERE chat_id = ? AND lower(text || ' ' || media_desc) LIKE ? ESCAPE '\\'
                ORDER BY ts DESC LIMIT ?
                """,
                (chat_id, q, limit),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def search_chat_documents(
        self,
        chat_id: int,
        query: str = "",
        *,
        sender_filter: str = "",
        thread_id: Optional[int] = None,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        """Dedicated SQLite query over chat document messages (not capped by recent 400 non-doc messages).
        Returns direct SQL LIKE hits merged with recent chat documents so callers can also apply
        Cyrillic<->Latin filename transliteration matching."""
        # Split into UNION ALL branches over `idx_messages_chat_media_ts(chat_id, media_type, ts DESC)` so SQLite
        # uses index range seeks instead of scanning all 25k messages via `idx_messages_chat_ts`!
        non_doc_excl = (
            " AND media_type NOT LIKE '%video/%'"
            " AND media_type NOT LIKE '%audio/%'"
            " AND media_type NOT LIKE '%image/gif%'"
            " AND media_type NOT LIKE '%tgsticker%'"
        )
        tid_sql = " AND thread_id = ?" if (thread_id is not None and int(thread_id) > 0) else ""
        tid_params: list[Any] = [int(thread_id)] if (thread_id is not None and int(thread_id) > 0) else []
        sf_sql = ""
        sf_params: list[Any] = []
        if sender_filter.strip():
            sf = f"%{_escape_like(sender_filter.strip().lstrip('@').lower())}%"
            sf_sql = " AND (lower(sender_name) LIKE ? ESCAPE '\\' OR lower(sender_username) LIKE ? ESCAPE '\\')"
            sf_params = [sf, sf]
        by_id: dict[int, dict[str, Any]] = {}
        q_clean = (query or "").strip().lower()
        base_union = (
            f"SELECT * FROM messages WHERE chat_id = ? AND media_type >= 'файл:' AND media_type < 'файл;'{non_doc_excl}{tid_sql}{sf_sql}"
            " UNION ALL "
            f"SELECT * FROM messages WHERE chat_id = ? AND media_type IN ('document', 'документ', 'file', 'картинка-файл'){tid_sql}{sf_sql}"
        )
        branch_params = [chat_id, *tid_params, *sf_params, chat_id, *tid_params, *sf_params]
        if q_clean:
            q_like = f"%{_escape_like(q_clean)}%"
            cur = await self.ro_conn.execute(
                f"SELECT * FROM ({base_union}) WHERE lower(text || ' ' || media_desc) LIKE ? ESCAPE '\\' ORDER BY ts DESC LIMIT ?",
                [*branch_params, q_like, max(20, min(250, int(limit or 80)))],
            )
            for r in await cur.fetchall():
                d = dict(r)
                by_id[int(d["msg_id"])] = d
        # Also pull recent document rows (sparse across chat history) for translit / empty-query listing
        rec_lim = max(120, min(350, int(limit or 80) * 3))
        cur_rec = await self.ro_conn.execute(
            f"SELECT * FROM ({base_union}) ORDER BY ts DESC LIMIT ?",
            [*branch_params, rec_lim],
        )
        for r in await cur_rec.fetchall():
            d = dict(r)
            by_id.setdefault(int(d["msg_id"]), d)
        rows = sorted(by_id.values(), key=lambda x: float(x.get("ts") or 0.0))
        return rows

    async def get_messages_since(self, chat_id: int, after_msg_id: int, limit: int = 500) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id > ? ORDER BY msg_id ASC LIMIT ?",
            (chat_id, after_msg_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_messages_today(self, chat_id: int, start_ts: float, limit: int = 500) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND ts >= ? ORDER BY ts DESC LIMIT ?",
            (chat_id, start_ts, limit),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def get_local_messages_range(
        self,
        chat_id: int,
        start_ts: float,
        end_ts: Optional[float] = None,
        limit: int = 15000,
        thread_id: int = 0,
        *,
        sender_id: Optional[int] = None,
        allow_partial: bool = False,
    ) -> tuple[Optional[float], Optional[float], list[dict[str, Any]]]:
        """Fast local SQLite lookup for a date range. Returns (min_ts, max_ts, chronological_rows).
        When allow_partial=False (default), returns (min_ts, max_ts, []) if local history starts after start_ts.
        When allow_partial=True, returns whatever local rows exist in [start_ts, end_ts) so callers can delta-backfill only the uncovered tail."""
        cid = int(chat_id)
        tid = int(thread_id or 0)
        rc = self.ro_conn
        if tid > 0:
            cur = await rc.execute(
                "SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts FROM messages WHERE chat_id = ? AND thread_id = ?",
                (cid, tid),
            )
        else:
            cur = await rc.execute(
                "SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts FROM messages WHERE chat_id = ?",
                (cid,),
            )
        bounds = await cur.fetchone()
        if not bounds or bounds["min_ts"] is None or bounds["max_ts"] is None:
            return None, None, []
        min_ts = float(bounds["min_ts"])
        max_ts = float(bounds["max_ts"])
        if not allow_partial and min_ts > float(start_ts):
            return min_ts, max_ts, []
        lim = max(1, min(15000, int(limit or 2000)))
        clauses = ["chat_id = ?", "ts >= ?"]
        params: list[Any] = [cid, float(start_ts)]
        if tid > 0:
            clauses.append("thread_id = ?")
            params.append(tid)
        if sender_id is not None and int(sender_id) > 0:
            clauses.append("sender_id = ?")
            params.append(int(sender_id))
        if end_ts is not None:
            clauses.append("ts < ?")
            params.append(float(end_ts))
        params.append(lim)
        rcur = await rc.execute(
            f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY ts DESC, msg_id DESC LIMIT ?",
            params,
        )
        rows = [dict(r) for r in await rcur.fetchall()]
        rows.reverse()
        return min_ts, max_ts, rows

    async def get_local_recent_messages(
        self,
        chat_id: int,
        *,
        limit: int = 1000,
        thread_id: int = 0,
        sender_id: Optional[int] = None,
        offset_id: int = 0,
        min_id: int = 0,
    ) -> tuple[Optional[float], int, list[dict[str, Any]]]:
        """Fast lock-free local SQLite lookup for `period='recent'` (`chat_recent` fast-path).
        Returns (latest_ts, total_local_count, chronological_rows)."""
        cid = int(chat_id)
        tid = int(thread_id or 0)
        lim = max(1, min(15000, int(limit or 200)))
        rc = self.ro_conn
        b_clauses = ["chat_id = ?"]
        b_params: list[Any] = [cid]
        if tid > 0:
            b_clauses.append("thread_id = ?")
            b_params.append(tid)
        cur_b = await rc.execute(
            f"SELECT MAX(ts) AS max_ts, COUNT(*) AS cnt FROM messages WHERE {' AND '.join(b_clauses)}",
            b_params,
        )
        brow = await cur_b.fetchone()
        if not brow or not int(brow["cnt"] or 0):
            return None, 0, []
        max_ts = float(brow["max_ts"]) if brow["max_ts"] is not None else None
        total_cnt = int(brow["cnt"] or 0)
        clauses = list(b_clauses)
        params: list[Any] = list(b_params)
        if sender_id is not None and int(sender_id) > 0:
            clauses.append("sender_id = ?")
            params.append(int(sender_id))
        if int(offset_id or 0) > 0:
            clauses.append("msg_id < ?")
            params.append(int(offset_id))
        if int(min_id or 0) > 0:
            clauses.append("msg_id > ?")
            params.append(int(min_id))
        params.append(lim)
        rcur = await rc.execute(
            f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY msg_id DESC LIMIT ?",
            params,
        )
        rows = [dict(r) for r in await rcur.fetchall()]
        rows.reverse()
        return max_ts, total_cnt, rows

    async def get_chat_senders_cache(self, chat_id: int) -> dict[int, tuple[str, str]]:
        """Pre-seed (sender_name, sender_username) cache for a chat to skip redundant Telethon get_sender RPCs."""
        cur = await self.ro_conn.execute(
            "SELECT sender_id, sender_name, sender_username FROM messages "
            "WHERE chat_id = ? AND sender_id > 0 AND sender_name != '' "
            "GROUP BY sender_id",
            (int(chat_id),),
        )
        out: dict[int, tuple[str, str]] = {}
        for r in await cur.fetchall():
            out[int(r["sender_id"])] = (str(r["sender_name"] or ""), str(r["sender_username"] or ""))
        return out

    async def mark_owner_manual(self, chat_id: int, msg_id: int, ts: Optional[float] = None) -> None:
        """Remember that a message from Slavik's account was typed by Embro by hand, not by the bot."""
        if self.conn is None:
            return
        async with self._write_lock:
            await self.conn.execute(
                "INSERT OR IGNORE INTO owner_manual_msgs(chat_id, msg_id, ts) VALUES (?, ?, ?)",
                (int(chat_id), int(msg_id), float(ts or time.time())),
            )
            await self.conn.commit()

    async def get_owner_manual_ids(self, chat_id: int, limit: int = 5000) -> set[int]:
        if self.conn is None:
            return set()
        cur = await self.ro_conn.execute(
            "SELECT msg_id FROM owner_manual_msgs WHERE chat_id = ? ORDER BY msg_id DESC LIMIT ?", (int(chat_id), int(limit))
        )
        return {int(r[0]) for r in await cur.fetchall()}

    async def get_message_by_id(self, chat_id: int, msg_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_messages_by_ids(self, chat_id: int, msg_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Batch-fetch stored messages by IDs for hydrating out-of-window reply targets."""
        ids = list(dict.fromkeys(int(i) for i in (msg_ids or []) if int(i) > 0))[:40]
        if not ids:
            return {}
        ph = ",".join("?" for _ in ids)
        cur = await self.ro_conn.execute(
            f"SELECT * FROM messages WHERE chat_id = ? AND msg_id IN ({ph})",
            [int(chat_id), *ids],
        )
        return {int(r["msg_id"]): dict(r) for r in await cur.fetchall()}

    async def get_recent_bot_interactions(
        self, chat_id: int, limit: int = 6, thread_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Return Slavik's recent replies in this chat (optionally thread-scoped), enriched with trigger msg context."""
        lim = max(1, min(15, int(limit or 6)))
        if thread_id is not None and int(thread_id) > 0:
            cur = await self.ro_conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND is_bot = 1 AND thread_id = ? ORDER BY ts DESC LIMIT ?",
                (int(chat_id), int(thread_id), lim),
            )
        else:
            cur = await self.ro_conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND is_bot = 1 ORDER BY ts DESC LIMIT ?",
                (int(chat_id), lim),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        if not rows:
            return []
        rows.reverse()
        rids = [int(r["reply_to_msg_id"]) for r in rows if r.get("reply_to_msg_id")]
        parents = await self.get_messages_by_ids(chat_id, rids) if rids else {}
        out: list[dict[str, Any]] = []
        for r in rows:
            rid = int(r["reply_to_msg_id"]) if r.get("reply_to_msg_id") else 0
            p_row = parents.get(rid) if rid else None
            item = dict(r)
            if p_row:
                item["trigger_msg_id"] = int(p_row["msg_id"])
                item["trigger_sender"] = str(p_row.get("sender_name") or "")
                item["trigger_text"] = str(p_row.get("text") or "")
                item["trigger_media_desc"] = str(p_row.get("media_desc") or "")
            elif rid:
                item["trigger_msg_id"] = rid
            out.append(item)
        return out

    async def count_messages_since(self, chat_id: int, after_msg_id: int) -> int:
        cur = await self.ro_conn.execute(
            "SELECT count(*) AS cnt FROM messages WHERE chat_id = ? AND msg_id > ?",
            (int(chat_id), int(after_msg_id or 0)),
        )
        row = await cur.fetchone()
        return int(row["cnt"] or 0) if row else 0

    async def update_message_media_desc(self, chat_id: int, msg_id: int, media_desc: str) -> None:
        desc = (media_desc or "").strip()[:700]
        if not desc:
            return
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE messages SET media_desc=? WHERE chat_id=? AND msg_id=?",
                (desc, int(chat_id), int(msg_id)),
            )
            await self.conn.commit()

    async def get_vault_desc_by_msg_id(self, chat_id: int, source_msg_id: int) -> str:
        cur = await self.ro_conn.execute(
            "SELECT vision_desc FROM media_vault WHERE chat_id=? AND source_msg_id=? AND vision_desc != '' ORDER BY id DESC LIMIT 1",
            (int(chat_id), int(source_msg_id)),
        )
        row = await cur.fetchone()
        return str(row["vision_desc"] or "").strip() if row else ""

    async def get_media_descs_map(self, chat_id: int, msg_ids: list[int]) -> dict[int, str]:
        """Batch-fetch cached vision descriptions for live Telegram messages."""
        ids = [int(i) for i in (msg_ids or []) if int(i) > 0]
        if not ids:
            return {}
        out: dict[int, str] = {}
        for i in range(0, len(ids), 400):
            chunk = ids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            cur = await self.ro_conn.execute(
                f"SELECT msg_id, media_desc FROM messages WHERE chat_id = ? AND media_desc != '' AND msg_id IN ({ph})",
                [chat_id, *chunk],
            )
            for row in await cur.fetchall():
                out[int(row["msg_id"])] = str(row["media_desc"] or "")
        return out

    async def update_message_buttons(self, chat_id: int, msg_id: int, buttons_json: str) -> bool:
        """Persist refreshed inline/reply keyboard buttons for an existing message."""
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE messages SET buttons_json = ? WHERE chat_id = ? AND msg_id = ?",
                (buttons_json or "", int(chat_id), int(msg_id)),
            )
            await self.conn.commit()
            return (cur.rowcount or 0) > 0

    async def update_message_text(
        self, chat_id: int, msg_id: int, text: str, *, buttons_json: Optional[str] = None, edit_ts: float | None = None
    ) -> bool:
        """Apply a Telegram edit to the stored copy and invalidate/sync its hybrid search index."""
        new_text = text or ""
        async with self._vec_lock:
            async with self._write_lock:
                from .memory_engine.schema import source_revision
                stamp = time.time() if edit_ts is None else float(edit_ts)
                cur = await self.conn.execute(
                    """UPDATE messages SET text=?, buttons_json=COALESCE(?,buttons_json),
                           content_rev=content_rev+(text<>?), edit_ts=?
                       WHERE chat_id=? AND msg_id=? AND edit_ts<=?
                         AND (text<>? OR buttons_json<>COALESCE(?,buttons_json) OR edit_ts<?)
                       RETURNING content_rev""",
                    (new_text, buttons_json, new_text, stamp, chat_id, msg_id, stamp, new_text, buttons_json, stamp),
                )
                updated = await cur.fetchone() is not None
                if updated:
                    await source_revision(self.conn, chat_id, msg_id, stamp, "edited")
                    vcur = await self.conn.execute(
                        "SELECT id, author FROM vec_index WHERE chat_id = ? AND kind = 'msg' AND ref_id = ?",
                        (int(chat_id), int(msg_id)),
                    )
                    vrow = await vcur.fetchone()
                    if vrow:
                        vid = int(vrow["id"])
                        mcur = await self.conn.execute(
                            "SELECT media_desc FROM messages WHERE chat_id = ? AND msg_id = ?",
                            (int(chat_id), int(msg_id)),
                        )
                        mrow = await mcur.fetchone()
                        body = re.sub(
                            r"\s+", " ", f"{new_text} {(mrow['media_desc'] if mrow else '') or ''}"
                        ).strip()[:900]
                        await self.conn.execute(
                            "UPDATE vec_index SET text = ?, vec = NULL, dim = 0 WHERE id = ?",
                            (body, vid),
                        )
                        await self.conn.execute("DELETE FROM vec_fts WHERE rowid = ?", (vid,))
                        if len(body) >= 4:
                            await self.conn.execute(
                                "INSERT INTO vec_fts(rowid, text, author, vec_id, chat_id, kind) VALUES(?, ?, ?, ?, ?, 'msg')",
                                (
                                    vid,
                                    body.replace("ё", "е").replace("Ё", "Е"),
                                    str(vrow["author"] or "")[:64].replace("ё", "е").replace("Ё", "Е"),
                                    vid,
                                    int(chat_id),
                                ),
                            )
                await self.conn.commit()
                if updated and (store := getattr(self, "skill_store", None)):
                    store.invalidate_sources()
                return updated

    async def _delete_vec_by_query_locked(self, where_sql: str, params: list[Any]) -> int:
        cur = await self.conn.execute(f"SELECT id FROM vec_index WHERE {where_sql}", params)
        vids = [int(r["id"]) for r in await cur.fetchall()]
        if not vids:
            return 0
        for i in range(0, len(vids), 400):
            chunk = vids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            await self.conn.execute(f"DELETE FROM vec_fts WHERE rowid IN ({ph})", chunk)
            await self.conn.execute(f"DELETE FROM vec_index WHERE id IN ({ph})", chunk)
        self._vec_global_rev += 1
        return len(vids)

    async def _delete_vec_by_query(self, where_sql: str, params: list[Any], *, commit: bool = False) -> int:
        async with self._vec_lock:
            async with self._write_lock:
                n = await self._delete_vec_by_query_locked(where_sql, params)
                if commit:
                    await self.conn.commit()
                return n

    async def delete_messages_by_ids(self, chat_id: int, msg_ids: list[int]) -> int:
        ids = [int(i) for i in (msg_ids or []) if int(i) > 0]
        if not ids:
            return 0
        deleted = 0
        async with self._vec_lock:
            async with self._write_lock:
                from .memory_engine.schema import source_revision
                for mid in ids:
                    await source_revision(self.conn, chat_id, mid, time.time(), "erased")
                await self.flight.erase_locked(chat_id, ids)
                for i in range(0, len(ids), 400):
                    chunk = ids[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    cur = await self.conn.execute(
                        f"DELETE FROM messages WHERE chat_id = ? AND msg_id IN ({ph})",
                        [chat_id, *chunk],
                    )
                    deleted += int(cur.rowcount or 0)
                    await self._delete_vec_by_query_locked(
                        f"chat_id = ? AND kind = 'msg' AND ref_id IN ({ph})",
                        [int(chat_id), *chunk],
                    )
                await self.conn.commit()
                if store := getattr(self, "skill_store", None):
                    store.invalidate_sources()
        return deleted

    async def get_recent_bot_messages(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT msg_id, reply_to_msg_id, text, ts FROM messages WHERE chat_id = ? AND is_bot = 1 ORDER BY msg_id DESC LIMIT ?",
            (chat_id, max(1, min(20, int(limit)))),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def count_chat_context(self, chat_id: int) -> dict[str, Any]:
        """What /славик reset would erase: archived messages (count + time span) and the rolling summary."""
        cur = await self.ro_conn.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts) FROM messages WHERE chat_id = ?", (chat_id,)
        )
        n, ts_min, ts_max = await cur.fetchone()
        cur = await self.ro_conn.execute(
            "SELECT LENGTH(rolling_summary) FROM chat_summaries WHERE chat_id = ?", (chat_id,)
        )
        row = await cur.fetchone()
        return {
            "messages": int(n or 0),
            "ts_min": float(ts_min or 0.0),
            "ts_max": float(ts_max or 0.0),
            "summary_chars": int((row[0] if row else 0) or 0),
        }

    async def export_chat_context(self, chat_id: int) -> Optional[Path]:
        """Dump the rows clear_chat_context() deletes (messages + chat_summaries) to a private 0600 gzipped JSON
        next to the DB off the event loop (atomic write), so an accidental reset can be restored."""
        import gzip
        import os

        cur = await self.bg_ro_conn.execute("SELECT * FROM messages WHERE chat_id = ? ORDER BY msg_id", (chat_id,))
        cols = [d[0] for d in cur.description]
        msgs = [dict(zip(cols, r)) for r in await cur.fetchall()]
        cur = await self.bg_ro_conn.execute("SELECT * FROM chat_summaries WHERE chat_id = ?", (chat_id,))
        scols = [d[0] for d in cur.description]
        sums = [dict(zip(scols, r)) for r in await cur.fetchall()]
        if not msgs and not sums:
            return None
        out_dir = self.path.parent / "backups" / "chat_resets"
        out = out_dir / f"chat_{chat_id}_{int(time.time())}.json.gz"
        payload = {"chat_id": chat_id, "exported_at": time.time(), "messages": msgs, "chat_summaries": sums}

        def _write_backup() -> Path:
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(out_dir, 0o700)
            except OSError:
                pass
            compressed = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            tmp = out_dir / f".{out.name}.{os.getpid()}.tmp"
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(compressed)
                os.replace(str(tmp), str(out))
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return out

        return await asyncio.to_thread(_write_backup)

    async def clear_chat_context(self, chat_id: int) -> None:
        async with self._vec_lock:
            async with self._write_lock:
                await self.conn.execute(
                    """INSERT INTO memory_source_state(chat_id,msg_id,content_rev,speaker_user_id,thread_id,availability,updated_at)
                       SELECT chat_id,msg_id,content_rev,sender_id,thread_id,'erased',? FROM messages WHERE chat_id=?
                       ON CONFLICT(chat_id,msg_id) DO UPDATE SET availability='erased',updated_at=excluded.updated_at""",
                    (time.time(), chat_id),
                )
                await self.conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
                await self.conn.execute("DELETE FROM chat_summaries WHERE chat_id = ?", (chat_id,))
                if chat_id:
                    await self.flight.erase_visual_forms_locked(chat_id)
                await self.conn.execute("DELETE FROM emotion_state WHERE chat_id=?", (chat_id,))
                await self.conn.execute(
                    "DELETE FROM settings WHERE key IN (?, ?, ?)",
                    (f"chat_day_arcs_{int(chat_id)}", f"chat_week_arcs_{int(chat_id)}", f"day_week_done_{int(chat_id)}"),
                )
                for k in list(self.scene_heat):
                    if k[0] == chat_id:
                        del self.scene_heat[k]
                for k in list(self.scene_personas):
                    if k[0] == chat_id:
                        del self.scene_personas[k]
                await self._delete_vec_by_query_locked("chat_id = ? AND kind = 'msg'", [int(chat_id)])
                await self.conn.commit()

    # ---- Summaries & Pulse ----
    async def get_summary(self, chat_id: int) -> dict[str, Any]:
        cur = await self.ro_conn.execute("SELECT * FROM chat_summaries WHERE chat_id = ?", (chat_id,))
        row = await cur.fetchone()
        if row:
            return dict(row)
        return {
            "chat_id": chat_id, "rolling_summary": "", "last_summarized_msg_id": 0,
            "daily_pulse": "", "pulse_date": "", "updated_at": 0.0,
        }

    async def save_summary(
        self,
        chat_id: int,
        rolling_summary: Optional[str] = None,
        last_summarized_msg_id: Optional[int] = None,
        daily_pulse: Optional[str] = None,
        pulse_date: Optional[str] = None,
    ) -> None:
        # Atomic partial upsert: preserves concurrent updates to unspecified columns
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO chat_summaries(chat_id, rolling_summary, last_summarized_msg_id, daily_pulse, pulse_date, updated_at)
                VALUES(?, COALESCE(?, ''), COALESCE(?, 0), COALESCE(?, ''), COALESCE(?, ''), ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    rolling_summary=COALESCE(?, chat_summaries.rolling_summary),
                    last_summarized_msg_id=COALESCE(?, chat_summaries.last_summarized_msg_id),
                    daily_pulse=COALESCE(?, chat_summaries.daily_pulse),
                    pulse_date=COALESCE(?, chat_summaries.pulse_date),
                    updated_at=?
                """,
                (
                    chat_id,
                    rolling_summary, last_summarized_msg_id, daily_pulse, pulse_date, now,
                    rolling_summary, last_summarized_msg_id, daily_pulse, pulse_date, now,
                ),
            )
            await self.conn.commit()

    async def get_user_recent_messages(self, chat_id: int, user_id: int, limit: int = 40) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND sender_id = ? ORDER BY ts DESC LIMIT ?",
            (chat_id, user_id, limit),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows
