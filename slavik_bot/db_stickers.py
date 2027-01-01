"""Database layer: DbStickers."""
from __future__ import annotations

from functools import lru_cache

from .db_base import Any, Optional, json, re, time
from .db_core import DbCore


def _low(text: str) -> str:
    return text.lower().replace("ё", "е")


# Every turn searches the whole library, thousands of rows. The text only changes when a row is edited.
@lru_cache(maxsize=16384)
def _sticker_search_texts(pack_short: str, pack_title: str, alt_emoji: str, desc: str, ocr: str, tags: str) -> tuple[str, str]:
    """(caption on the sticker, everything searchable about it) in lower case."""
    ocr_low = _low(ocr)
    return ocr_low, " ".join([pack_short, pack_title, alt_emoji, _low(desc), ocr_low, _low(tags)]).lower()


@lru_cache(maxsize=8192)
def _gif_search_text(query_hint: str, desc: str, tags: str) -> str:
    return _low(" ".join([query_hint, desc, tags]))


class DbStickers(DbCore):
    # ---- Stickers & Saved GIFs ----
    async def upsert_sticker(
        self,
        doc_id: int,
        access_hash: int,
        file_reference_b64: str,
        pack_short: str,
        pack_title: str,
        alt_emoji: str,
        description: str,
        mood_tags: str,
        mime_type: str = "image/webp",
        approved: int = 1,
        added_by: int = 0,
        preserve_rejected: bool = True,
        preserve_existing_meta: bool = False,
        ocr_text: str = "",
        chat_scope: int = 0,
        vision_done: int = 0,
        set_id: int = 0,
        set_access_hash: int = 0,
    ) -> None:
        approved_expr = (
            "CASE WHEN stickers.approved = 0 THEN 0 ELSE excluded.approved END"
            if preserve_rejected
            else "excluded.approved"
        )
        if preserve_existing_meta:
            ps_expr = (
                "CASE WHEN stickers.pack_short != '' AND stickers.pack_short != 'account_fav' "
                "AND stickers.pack_short NOT GLOB '[0-9]*' AND stickers.pack_short NOT LIKE 'chat_%' "
                "THEN stickers.pack_short "
                "WHEN excluded.pack_short != '' THEN excluded.pack_short ELSE stickers.pack_short END"
            )
            pt_expr = (
                "CASE WHEN stickers.pack_title != '' AND stickers.pack_title NOT IN ('Избранные стикеры', 'Недавние стикеры', 'Избранные аккаунта', 'Стикеры чата') "
                "AND stickers.pack_title NOT GLOB '[0-9]*' "
                "THEN stickers.pack_title "
                "WHEN excluded.pack_title != '' THEN excluded.pack_title ELSE stickers.pack_title END"
            )
            mt_expr = "CASE WHEN stickers.mood_tags != '' AND stickers.vision_done = 1 THEN stickers.mood_tags WHEN excluded.mood_tags != '' THEN excluded.mood_tags ELSE stickers.mood_tags END"
            desc_expr = "CASE WHEN stickers.vision_done = 1 AND excluded.vision_done = 0 AND stickers.description != '' THEN stickers.description WHEN excluded.description != '' THEN excluded.description ELSE stickers.description END"
        else:
            ps_expr = "CASE WHEN excluded.pack_short != '' THEN excluded.pack_short ELSE stickers.pack_short END"
            pt_expr = "CASE WHEN excluded.pack_title != '' THEN excluded.pack_title ELSE stickers.pack_title END"
            mt_expr = "CASE WHEN excluded.mood_tags != '' THEN excluded.mood_tags ELSE stickers.mood_tags END"
            desc_expr = "CASE WHEN excluded.description != '' THEN excluded.description ELSE stickers.description END"
        # Account-wide (chat_scope=0) always wins over chat-scoped so installed packs stay global
        scope_expr = "CASE WHEN stickers.chat_scope = 0 OR excluded.chat_scope = 0 THEN 0 ELSE stickers.chat_scope END"
        async with self._write_lock:
            await self.conn.execute(
                f"""
                INSERT INTO stickers
                (doc_id, access_hash, file_reference_b64, pack_short, pack_title, alt_emoji, description, mood_tags, mime_type, approved, added_by, created_at, ocr_text, chat_scope, vision_done, set_id, set_access_hash)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    access_hash=excluded.access_hash,
                    file_reference_b64=excluded.file_reference_b64,
                    pack_short={ps_expr},
                    pack_title={pt_expr},
                    alt_emoji=CASE WHEN excluded.alt_emoji != '' THEN excluded.alt_emoji ELSE stickers.alt_emoji END,
                    description={desc_expr},
                    mood_tags={mt_expr},
                    mime_type=excluded.mime_type,
                    approved={approved_expr},
                    ocr_text=CASE WHEN excluded.ocr_text != '' THEN excluded.ocr_text ELSE stickers.ocr_text END,
                    chat_scope={scope_expr},
                    vision_done=CASE WHEN excluded.vision_done = 1 THEN 1 ELSE stickers.vision_done END,
                    set_id=CASE WHEN excluded.set_id != 0 THEN excluded.set_id ELSE stickers.set_id END,
                    set_access_hash=CASE WHEN excluded.set_access_hash != 0 THEN excluded.set_access_hash ELSE stickers.set_access_hash END
                """,
                (
                    doc_id, access_hash, file_reference_b64, pack_short, pack_title,
                    alt_emoji, description, mood_tags, mime_type, approved, added_by, time.time(),
                    str(ocr_text or "")[:240], int(chat_scope or 0), int(1 if vision_done else 0),
                    int(set_id or 0), int(set_access_hash or 0),
                ),
            )
            await self.conn.commit()
        self._invalidate_sticker_cache()

    async def list_stickers(
        self,
        approved_only: bool = True,
        *,
        chat_id: Optional[int] = None,
        account_only: bool = False,
    ) -> list[dict[str, Any]]:
        return [dict(r) for r in await self._sticker_rows(approved_only, chat_id=chat_id, account_only=account_only)]

    async def _sticker_rows(
        self,
        approved_only: bool = True,
        *,
        chat_id: Optional[int] = None,
        account_only: bool = False,
    ) -> list[dict[str, Any]]:
        """The cached rows themselves, for reading only."""
        ckey = (bool(approved_only), int(chat_id) if chat_id is not None else None, bool(account_only))
        cached = self._sticker_cache.get(ckey)
        now_m = time.monotonic()
        if cached is not None and (now_m - cached[0]) < 180.0:
            return cached[1]
        async with self._sticker_cache_lock:
            now_m = time.monotonic()
            cached = self._sticker_cache.get(ckey)
            if cached is not None and (now_m - cached[0]) < 180.0:
                return cached[1]
            clauses: list[str] = []
            params: list[Any] = []
            if approved_only:
                clauses.append("approved = 1")
            if account_only:
                clauses.append("chat_scope = 0")
            elif chat_id is not None:
                clauses.append("chat_scope IN (0, ?)")
                params.append(int(chat_id))
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            sql = f"SELECT * FROM stickers{where} ORDER BY vision_done DESC, use_count DESC, created_at DESC"
            cur = await self.ro_conn.execute(sql, params)
            rows_out = [dict(r) for r in await cur.fetchall()]
            if len(self._sticker_cache) >= 64:
                self._sticker_cache.clear()
            self._sticker_cache[ckey] = (time.monotonic(), rows_out)
            return rows_out

    async def get_sticker(self, doc_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM stickers WHERE doc_id = ?", (doc_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def update_sticker_ref(
        self,
        doc_id: int,
        access_hash: int,
        file_reference_b64: str,
        *,
        pack_short: str = "",
        pack_title: str = "",
        set_id: int = 0,
        set_access_hash: int = 0,
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE stickers SET
                    access_hash = ?,
                    file_reference_b64 = ?,
                    pack_short = CASE WHEN ? != '' THEN ? ELSE pack_short END,
                    pack_title = CASE WHEN ? != '' THEN ? ELSE pack_title END,
                    set_id = CASE WHEN ? != 0 THEN ? ELSE set_id END,
                    set_access_hash = CASE WHEN ? != 0 THEN ? ELSE set_access_hash END
                WHERE doc_id = ?
                """,
                (
                    int(access_hash), file_reference_b64,
                    pack_short, pack_short,
                    pack_title, pack_title,
                    int(set_id or 0), int(set_id or 0),
                    int(set_access_hash or 0), int(set_access_hash or 0),
                    int(doc_id),
                ),
            )
            await self.conn.commit()
        self._invalidate_sticker_cache()

    async def record_discovered_sticker_pack(
        self,
        *,
        set_id: int = 0,
        set_access_hash: int = 0,
        short_name: str = "",
        chat_id: int = 0,
        sender_id: int = 0,
        allow_nsfw: bool = False,
        is_owner: bool = False,
        is_link: bool = False,
    ) -> dict[str, Any]:
        """O(1) passive tracker of sticker packs seen in chats; promotes popular / owner / linked packs to 'queued'."""
        sid = int(set_id or 0)
        shash = int(set_access_hash or 0)
        sn = re.sub(r"[^A-Za-z0-9_]", "", str(short_name or "").strip())[:64]
        if sn.isdigit():
            sn = ""
        if not sid and not sn:
            return {"recorded": False}
        pkey = f"id:{sid}" if sid else f"sn:{sn.lower()}"
        now = time.time()
        cid = int(chat_id or 0)
        uid = int(sender_id or 0)
        async with self._write_lock:
            cur = await self.conn.execute(
                "SELECT * FROM discovered_sticker_packs WHERE pack_key = ? OR (? != 0 AND set_id = ?) OR (? != '' AND lower(short_name) = lower(?)) LIMIT 1",
                (pkey, sid, sid, sn, sn),
            )
            existing = await cur.fetchone()
            if existing:
                row = dict(existing)
                pkey = str(row["pack_key"])
                senders = []
                try:
                    senders = [int(x) for x in json.loads(row.get("unique_senders_json") or "[]") if int(x or 0) != 0]
                except Exception:
                    senders = []
                if uid and uid not in senders and len(senders) < 40:
                    senders.append(uid)
                chats = []
                try:
                    chats = [int(x) for x in json.loads(row.get("seen_chats_json") or "[]") if int(x or 0) != 0]
                except Exception:
                    chats = []
                if cid and cid not in chats and len(chats) < 20:
                    chats.append(cid)
                sightings = int(row.get("sightings") or 0) + 1
                eff_sid = sid or int(row.get("set_id") or 0)
                eff_hash = shash or int(row.get("set_access_hash") or 0)
                eff_sn = sn or str(row.get("short_name") or "")
                eff_nsfw = 1 if (int(row.get("allow_nsfw") or 0) or allow_nsfw) else 0
                eff_prio = max(int(row.get("priority") or 0), 10 if is_owner else (5 if is_link else 0))
                cur_status = str(row.get("status") or "seen")
                should_queue = (
                    sightings >= 3
                    or len(senders) >= 2
                    or is_owner
                    or is_link
                )
                # Never re-queue already synced/skipped packs unless explicitly linked/sent by owner >24h later
                if cur_status == "seen" and should_queue:
                    new_status = "queued"
                elif cur_status == "failed" and (now - float(row.get("last_seen_ts") or 0)) > 21600 and should_queue:
                    new_status = "queued"
                else:
                    new_status = cur_status
                # Scope: NSFW packs strictly stay in origin chat; SFW packs seen in 2+ chats or by owner promote to 0 (global)
                eff_scope = int(row.get("chat_scope") or cid)
                if eff_nsfw:
                    eff_scope = eff_scope or cid
                elif is_owner or len(chats) >= 2:
                    eff_scope = 0
                await self.conn.execute(
                    """
                    UPDATE discovered_sticker_packs
                    SET set_id=?, set_access_hash=?, short_name=?, chat_scope=?, seen_chats_json=?,
                        allow_nsfw=?, sightings=?, unique_senders_json=?, priority=?, status=?, last_seen_ts=?
                    WHERE pack_key=?
                    """,
                    (
                        eff_sid, eff_hash, eff_sn, eff_scope, json.dumps(chats),
                        eff_nsfw, sightings, json.dumps(senders), eff_prio, new_status, now, pkey,
                    ),
                )
                await self.conn.commit()
                return {"recorded": True, "pack_key": pkey, "status": new_status, "sightings": sightings}
            else:
                senders = [uid] if uid else []
                chats = [cid] if cid else []
                eff_nsfw = 1 if allow_nsfw else 0
                eff_prio = 10 if is_owner else (5 if is_link else 0)
                new_status = "queued" if (is_owner or is_link) else "seen"
                eff_scope = (0 if (is_owner and not eff_nsfw) else cid)
                await self.conn.execute(
                    """
                    INSERT INTO discovered_sticker_packs
                    (pack_key, set_id, set_access_hash, short_name, title, chat_scope, seen_chats_json,
                     allow_nsfw, sightings, unique_senders_json, priority, status, sticker_count, last_seen_ts, synced_at, error_text)
                    VALUES(?, ?, ?, ?, '', ?, ?, ?, 1, ?, ?, ?, 0, ?, 0, '')
                    """,
                    (
                        pkey, sid, shash, sn, eff_scope, json.dumps(chats),
                        eff_nsfw, json.dumps(senders), eff_prio, new_status, now,
                    ),
                )
                await self.conn.commit()
                return {"recorded": True, "pack_key": pkey, "status": new_status, "sightings": 1}

    async def list_queued_sticker_packs(self, limit: int = 3) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            """
            SELECT * FROM discovered_sticker_packs
            WHERE status = 'queued' AND ((set_id != 0 AND set_access_hash != 0) OR short_name != '')
            ORDER BY priority DESC, sightings DESC, last_seen_ts DESC
            LIMIT ?
            """,
            (max(1, min(20, int(limit or 3))),),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def count_sticker_packs_synced_since(self, since_ts: float) -> int:
        cur = await self.ro_conn.execute(
            "SELECT COUNT(*) FROM discovered_sticker_packs WHERE status = 'synced' AND synced_at >= ?",
            (float(since_ts),),
        )
        row = await cur.fetchone()
        return int(row[0] or 0) if row else 0

    async def mark_discovered_sticker_pack(
        self,
        pack_key: str,
        *,
        status: str,
        set_id: int = 0,
        set_access_hash: int = 0,
        short_name: str = "",
        title: str = "",
        sticker_count: int = 0,
        error_text: str = "",
        synced: bool = False,
    ) -> None:
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE discovered_sticker_packs
                SET status = ?,
                    set_id = CASE WHEN ? != 0 THEN ? ELSE set_id END,
                    set_access_hash = CASE WHEN ? != 0 THEN ? ELSE set_access_hash END,
                    short_name = CASE WHEN ? != '' THEN ? ELSE short_name END,
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    sticker_count = CASE WHEN ? > 0 THEN ? ELSE sticker_count END,
                    error_text = ?,
                    synced_at = CASE WHEN ? THEN ? ELSE synced_at END
                WHERE pack_key = ?
                """,
                (
                    str(status),
                    int(set_id or 0), int(set_id or 0),
                    int(set_access_hash or 0), int(set_access_hash or 0),
                    str(short_name or "")[:64], str(short_name or "")[:64],
                    str(title or "")[:120], str(title or "")[:120],
                    int(sticker_count or 0), int(sticker_count or 0),
                    str(error_text or "")[:240],
                    1 if synced else 0, now,
                    str(pack_key),
                ),
            )
            await self.conn.commit()

    async def list_recent_discovered_packs(self, limit: int = 25) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            """
            SELECT * FROM discovered_sticker_packs
            ORDER BY CASE status WHEN 'synced' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
                     synced_at DESC, sightings DESC, last_seen_ts DESC
            LIMIT ?
            """,
            (max(1, min(100, int(limit or 25))),),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def bump_sticker_use(self, doc_id: int) -> None:
        async with self._write_lock:
            await self.conn.execute("UPDATE stickers SET use_count = use_count + 1 WHERE doc_id = ?", (doc_id,))
            await self.conn.commit()
        self._invalidate_sticker_cache()

    async def bump_sticker_like(self, doc_id: int, delta: int = 1) -> None:
        async with self._write_lock:
            await self.conn.execute("UPDATE stickers SET likes_count = MAX(0, likes_count + ?) WHERE doc_id = ?", (int(delta), int(doc_id)))
            await self.conn.commit()
        self._invalidate_sticker_cache()

    async def update_sticker_meta(
        self,
        doc_id: int,
        description: str,
        mood_tags: str,
        approved: int,
        *,
        ocr_text: Optional[str] = None,
        vision_done: Optional[int] = None,
    ) -> None:
        async with self._write_lock:
            if ocr_text is not None or vision_done is not None:
                await self.conn.execute(
                    """
                    UPDATE stickers
                    SET description = ?, mood_tags = ?, approved = ?,
                        ocr_text = COALESCE(?, ocr_text),
                        vision_done = COALESCE(?, vision_done)
                    WHERE doc_id = ?
                    """,
                    (description, mood_tags, approved, ocr_text, vision_done, doc_id),
                )
            else:
                await self.conn.execute(
                    "UPDATE stickers SET description = ?, mood_tags = ?, approved = ? WHERE doc_id = ?",
                    (description, mood_tags, approved, doc_id),
                )
            await self.conn.commit()
        self._invalidate_sticker_cache()

    async def upsert_saved_gif(
        self,
        doc_id: int,
        access_hash: int,
        file_reference_b64: str,
        *,
        chat_scope: int = 0,
        source: str = "account",
        query_hint: str = "",
        description: str = "",
        mood_tags: str = "",
        mime_type: str = "video/mp4",
        approved: int = 1,
        vision_done: int = 0,
        source_chat_id: int = 0,
        source_msg_id: int = 0,
    ) -> None:
        scope_expr = "CASE WHEN saved_gifs.chat_scope = 0 OR excluded.chat_scope = 0 THEN 0 ELSE saved_gifs.chat_scope END"
        fref_str = str(file_reference_b64 or "")
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                f"""
                INSERT INTO saved_gifs
                (doc_id, access_hash, file_reference_b64, chat_scope, source, query_hint, description, mood_tags, mime_type, approved, vision_done, created_at, source_chat_id, source_msg_id, ref_checked_at, ref_retry_after, ref_fail_count, ref_error_kind)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '')
                ON CONFLICT(doc_id) DO UPDATE SET
                    access_hash=excluded.access_hash,
                    file_reference_b64=CASE WHEN excluded.file_reference_b64 != '' THEN excluded.file_reference_b64 ELSE saved_gifs.file_reference_b64 END,
                    chat_scope={scope_expr},
                    source=CASE WHEN saved_gifs.source = 'account' THEN 'account' ELSE excluded.source END,
                    query_hint=CASE WHEN excluded.query_hint != '' THEN excluded.query_hint ELSE saved_gifs.query_hint END,
                    description=CASE WHEN saved_gifs.vision_done = 1 AND excluded.vision_done = 0 AND saved_gifs.description != '' THEN saved_gifs.description WHEN excluded.description != '' THEN excluded.description ELSE saved_gifs.description END,
                    mood_tags=CASE WHEN excluded.mood_tags != '' THEN excluded.mood_tags ELSE saved_gifs.mood_tags END,
                    mime_type=excluded.mime_type,
                    approved=CASE WHEN saved_gifs.approved = 0 THEN 0 ELSE excluded.approved END,
                    vision_done=CASE WHEN excluded.vision_done = 1 THEN 1 ELSE saved_gifs.vision_done END,
                    source_chat_id=CASE WHEN excluded.source_chat_id != 0 THEN excluded.source_chat_id ELSE saved_gifs.source_chat_id END,
                    source_msg_id=CASE WHEN excluded.source_msg_id != 0 THEN excluded.source_msg_id ELSE saved_gifs.source_msg_id END,
                    ref_checked_at=CASE WHEN excluded.file_reference_b64 != '' THEN excluded.ref_checked_at ELSE saved_gifs.ref_checked_at END,
                    ref_retry_after=CASE WHEN excluded.file_reference_b64 != '' THEN 0 ELSE saved_gifs.ref_retry_after END,
                    ref_fail_count=CASE WHEN excluded.file_reference_b64 != '' THEN 0 ELSE saved_gifs.ref_fail_count END,
                    ref_error_kind=CASE WHEN excluded.file_reference_b64 != '' THEN '' ELSE saved_gifs.ref_error_kind END
                """,
                (
                    int(doc_id), int(access_hash), fref_str, int(chat_scope or 0),
                    str(source or "account")[:24], str(query_hint or "")[:160],
                    str(description or "")[:280], str(mood_tags or "")[:220],
                    str(mime_type or "video/mp4")[:64], int(approved), int(1 if vision_done else 0), now,
                    int(source_chat_id or 0), int(source_msg_id or 0), now if fref_str else 0.0,
                ),
            )
            await self.conn.commit()
        self._invalidate_saved_gifs_cache()

    async def list_saved_gifs(
        self,
        *,
        approved_only: bool = True,
        chat_id: Optional[int] = None,
        include_public_groups: bool = False,
        exclude_cooled: bool = False,
    ) -> list[dict[str, Any]]:
        return [dict(r) for r in await self._saved_gif_rows(
            approved_only=approved_only, chat_id=chat_id,
            include_public_groups=include_public_groups, exclude_cooled=exclude_cooled,
        )]

    async def _saved_gif_rows(
        self,
        *,
        approved_only: bool = True,
        chat_id: Optional[int] = None,
        include_public_groups: bool = False,
        exclude_cooled: bool = False,
    ) -> list[dict[str, Any]]:
        """The cached rows themselves, for reading only."""
        ckey = (bool(approved_only), int(chat_id) if chat_id is not None else None, bool(include_public_groups))
        cached = self._saved_gifs_cache.get(ckey)
        now_m = time.monotonic()
        if cached is not None and (now_m - cached[0]) < 180.0:
            rows_out = cached[1]
        else:
            async with self._saved_gifs_cache_lock:
                now_m = time.monotonic()
                cached = self._saved_gifs_cache.get(ckey)
                if cached is not None and (now_m - cached[0]) < 180.0:
                    rows_out = cached[1]
                else:
                    clauses: list[str] = []
                    params: list[Any] = []
                    if approved_only:
                        clauses.append("approved = 1")
                    if chat_id is not None:
                        if include_public_groups:
                            # Include account-global (0), current chat, and public group GIFs (<0); NEVER leak private DMs (>0)!
                            clauses.append("(chat_scope IN (0, ?) OR chat_scope < 0)")
                            params.append(int(chat_id))
                        else:
                            clauses.append("chat_scope IN (0, ?)")
                            params.append(int(chat_id))
                    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
                    cur = await self.ro_conn.execute(
                        f"SELECT * FROM saved_gifs{where} ORDER BY vision_done DESC, use_count DESC, created_at DESC",
                        params,
                    )
                    rows_out = [dict(r) for r in await cur.fetchall()]
                    if len(self._saved_gifs_cache) >= 64:
                        self._saved_gifs_cache.clear()
                    self._saved_gifs_cache[ckey] = (time.monotonic(), rows_out)
        if exclude_cooled:
            now_t = time.time()
            rows_out = [r for r in rows_out if not r.get("ref_retry_after") or float(r["ref_retry_after"]) <= now_t]
        return rows_out

    async def get_saved_gif(self, doc_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM saved_gifs WHERE doc_id = ?", (int(doc_id),))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def update_saved_gif_ref(self, doc_id: int, access_hash: int, file_reference_b64: str) -> None:
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                """UPDATE saved_gifs
                   SET access_hash = ?, file_reference_b64 = ?,
                       ref_checked_at = ?, ref_retry_after = 0, ref_fail_count = 0, ref_error_kind = ''
                   WHERE doc_id = ?""",
                (int(access_hash), str(file_reference_b64 or ""), now, int(doc_id)),
            )
            await self.conn.commit()
        self._invalidate_saved_gifs_cache()

    async def mark_saved_gif_ref_failure(self, doc_id: int, error_kind: str = "file_reference_expired") -> dict[str, Any]:
        """Cool down a saved GIF whose Telegram file_reference could not be refreshed (30m -> 2h -> 6h).
        `source_gone` never comes back by itself: only the same GIF posted again renews it. Never modifies `approved`."""
        now = time.time()
        backoffs = (1800.0, 7200.0, 21600.0) if error_kind != "source_gone" else (100 * 365 * 86400.0,)
        async with self._write_lock:
            cur = await self.conn.execute("SELECT ref_fail_count FROM saved_gifs WHERE doc_id = ?", (int(doc_id),))
            row = await cur.fetchone()
            prev = int(row["ref_fail_count"] or 0) if row else 0
            fails = prev + 1
            delay = backoffs[min(fails - 1, len(backoffs) - 1)]
            retry_after = now + delay
            await self.conn.execute(
                """UPDATE saved_gifs
                   SET ref_checked_at = ?, ref_retry_after = ?, ref_fail_count = ?, ref_error_kind = ?
                   WHERE doc_id = ?""",
                (now, retry_after, fails, str(error_kind or "file_reference_expired")[:64], int(doc_id)),
            )
            await self.conn.commit()
        self._invalidate_saved_gifs_cache()
        return {"doc_id": int(doc_id), "ref_fail_count": fails, "ref_retry_after": retry_after, "cooldown_sec": int(delay)}

    async def update_saved_gif_meta(
        self,
        doc_id: int,
        description: str,
        mood_tags: str,
        approved: int,
        *,
        vision_done: Optional[int] = None,
    ) -> None:
        async with self._write_lock:
            if vision_done is not None:
                await self.conn.execute(
                    "UPDATE saved_gifs SET description = ?, mood_tags = ?, approved = ?, vision_done = ? WHERE doc_id = ?",
                    (description, mood_tags, approved, int(vision_done), int(doc_id)),
                )
            else:
                await self.conn.execute(
                    "UPDATE saved_gifs SET description = ?, mood_tags = ?, approved = ? WHERE doc_id = ?",
                    (description, mood_tags, approved, int(doc_id)),
                )
            await self.conn.commit()
        self._invalidate_saved_gifs_cache()

    async def bump_saved_gif_use(self, doc_id: int) -> None:
        async with self._write_lock:
            await self.conn.execute("UPDATE saved_gifs SET use_count = use_count + 1 WHERE doc_id = ?", (int(doc_id),))
            await self.conn.commit()
        self._invalidate_saved_gifs_cache()

    async def bump_saved_gif_like(self, doc_id: int, delta: int = 1) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE saved_gifs SET likes_count = MAX(0, likes_count + ?) WHERE doc_id = ?",
                (int(delta), int(doc_id)),
            )
            await self.conn.commit()
        self._invalidate_saved_gifs_cache()

    async def search_saved_gifs(
        self,
        *,
        query: str = "",
        chat_id: Optional[int] = None,
        limit: int = 12,
        recent_doc_ids: Optional[set[int]] = None,
        include_public_groups: bool = False,
    ) -> list[dict[str, Any]]:
        all_rows = await self._saved_gif_rows(
            chat_id=chat_id, include_public_groups=include_public_groups, exclude_cooled=True,
        )
        if not all_rows:
            return []
        q_toks = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{2,}", (query or "").lower().replace("ё", "е"))]
        recent = recent_doc_ids or set()
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in all_rows:
            hay = _gif_search_text(*(str(r.get(k) or "") for k in ("query_hint", "description", "mood_tags")))
            sc = 0.0
            for qt in q_toks:
                if qt[:4] in hay:
                    sc += 3.2 if qt in hay else 1.6
            if q_toks and sc <= 0.0:
                continue
            if int(r.get("vision_done") or 0):
                sc += 0.5
            sc += min(1.0, int(r.get("likes_count") or 0) * 0.25)
            sc -= min(1.2, int(r.get("use_count") or 0) * 0.08)
            if int(r.get("doc_id") or 0) in recent:
                sc -= 4.5
            scored.append((sc, r))
        scored.sort(key=lambda x: (-x[0], int(x[1].get("doc_id") or 0)))
        return [dict(r) for _, r in scored[: max(1, min(30, int(limit or 12)))]]

    async def search_stickers(
        self,
        *,
        query: str = "",
        emoji: str = "",
        pack: str = "",
        chat_id: Optional[int] = None,
        limit: int = 16,
        recent_doc_ids: Optional[set[int]] = None,
    ) -> list[dict[str, Any]]:
        """Fast RAM-cached ranked search across ALL approved account stickers (+ chat-learned stickers for chat_id)."""
        all_rows = await self._sticker_rows(chat_id=chat_id)
        if not all_rows:
            return []
        q_toks = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{2,}", (query or "").lower().replace("ё", "е")) if len(t) >= 2]
        em_clean = (emoji or "").strip()
        pk_clean = (pack or "").strip().lower()
        recent = recent_doc_ids or set()
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in all_rows:
            ocr_low, hay = _sticker_search_texts(
                *(str(r.get(k) or "") for k in ("pack_short", "pack_title", "alt_emoji", "description", "ocr_text", "mood_tags"))
            )
            sc = 0.0
            if pk_clean:
                if pk_clean in str(r.get("pack_short") or "").lower() or pk_clean in str(r.get("pack_title") or "").lower():
                    sc += 8.0
                else:
                    continue
            if em_clean and em_clean in (str(r.get("alt_emoji") or "") + " " + str(r.get("mood_tags") or "")):
                sc += 6.0
            for qt in q_toks:
                if qt[:4] not in hay:
                    continue  # most rows stop here: without its first letters the word cannot match either
                if qt in ocr_low:
                    sc += 4.2  # Exact caption text on sticker is highest signal!
                elif qt in hay:
                    sc += 3.0
                else:
                    sc += 1.5
            if (q_toks or em_clean) and sc <= 0.0 and not pk_clean:
                continue
            if int(r.get("vision_done") or 0):
                sc += 0.6
            r_scope = int(r.get("chat_scope") or 0)
            r_ps = str(r.get("pack_short") or "").strip()
            r_sid = int(r.get("set_id") or 0)
            r_shash = int(r.get("set_access_hash") or 0)
            # Demote legacy unrefreshable zombie chat stickers (numeric pack_short without set_access_hash, >1h old)
            # so they never crowd out live account packs or properly harvested chat packs!
            is_legacy_zombie = bool(
                r_scope != 0
                and not (r_sid != 0 and r_shash != 0)
                and (not r_ps or r_ps.isdigit() or r_ps.startswith("chat_"))
                and (time.time() - float(r.get("created_at") or 0.0)) > 3600.0
            )
            if is_legacy_zombie:
                sc -= 4.5
            elif r_scope != 0 and chat_id is not None and r_scope == int(chat_id):
                sc += 0.4  # Slight local-chat affinity for refreshable stickers popular in this group
            sc += min(1.0, int(r.get("likes_count") or 0) * 0.25)
            # Slight preference for less overused stickers + strong cooldown on recently sent docs
            sc -= min(1.2, int(r.get("use_count") or 0) * 0.08)
            if int(r.get("doc_id") or 0) in recent:
                sc -= 5.0
            scored.append((sc, r))
        scored.sort(key=lambda x: (-x[0], int(x[1].get("doc_id") or 0)))
        return [dict(r) for _, r in scored[: max(1, min(40, int(limit or 16)))]]
