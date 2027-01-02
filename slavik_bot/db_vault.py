"""Database layer: DbVault."""
from __future__ import annotations

from .db_base import (
    Any,
    Optional,
    Path,
    _db_ru_to_lat,
    _escape_like,
    is_bot_generated_media_item,
    is_bot_generated_message,
    re,
    time,
)
from .db_messages import DbMessages


class DbVault(DbMessages):
    # ---- Universal Per-Chat Visual Gallery (Media Vault) ----
    async def save_media_item(
        self,
        chat_id: int,
        source_msg_id: int,
        media_kind: str,
        title: str,
        tags: str,
        note: str,
        vision_desc: str,
        file_path: str,
        mime_type: str,
        added_by: int = 0,
        *,
        dhash: str = "",
        source_kind: str = "manual",
        sender_name: str = "",
    ) -> int:
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO media_vault(
                    chat_id, source_msg_id, media_kind, title, tags, note, vision_desc,
                    file_path, mime_type, added_by, created_at, dhash, source_kind, sender_name
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id, source_msg_id, media_kind, title[:160], tags[:300], note[:400], vision_desc[:600],
                    file_path, mime_type, added_by, time.time(), (dhash or "")[:32], (source_kind or "manual")[:24], (sender_name or "")[:64],
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def find_media_by_dhash(self, chat_id: int, dhash: str, max_hamming: int = 4) -> Optional[dict[str, Any]]:
        if not dhash or len(dhash) != 16:
            return None
        cur = await self.ro_conn.execute(
            "SELECT * FROM media_vault WHERE chat_id = ? AND length(dhash) = 16 ORDER BY id DESC LIMIT 400",
            (int(chat_id),),
        )
        try:
            dh_int = int(dhash, 16)
        except ValueError:
            return None
        for r in await cur.fetchall():
            try:
                if (dh_int ^ int(r["dhash"], 16)).bit_count() <= max_hamming:
                    return dict(r)
            except ValueError:
                continue
        return None

    # ---- Per-Chat Visual Deduplication Index (v43) ----
    async def record_chat_visual(
        self,
        chat_id: int,
        *,
        msg_id: int = 0,
        thread_id: int = 0,
        sender_id: int = 0,
        is_bot: bool = False,
        sha256: str = "",
        dhash: str = "",
        canonical_url: str = "",
        work_url: str = "",
        author: str = "",
    ) -> int:
        sha = (sha256 or "").strip().lower()[:64]
        dh = (dhash or "").strip().lower()[:32]
        curl = (canonical_url or "").strip()[:500]
        wurl = (work_url or "").strip()[:500]
        if not (sha or dh or curl or wurl):
            return 0
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO chat_visual_index(
                    chat_id, msg_id, thread_id, sender_id, is_bot,
                    sha256, dhash, canonical_url, work_url, author, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(chat_id), int(msg_id or 0), int(thread_id or 0),
                    int(sender_id or 0), int(bool(is_bot)),
                    sha, dh, curl, wurl, (author or "").strip()[:120], now,
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def check_chat_visual_duplicate(
        self,
        chat_id: int,
        *,
        sha256: str = "",
        dhash: str = "",
        canonical_url: str = "",
        work_url: str = "",
        max_hamming: int = 5,
    ) -> Optional[dict[str, Any]]:
        """Check whether an image was already posted in this chat (by chatters OR bot) via exact SHA-256,
        exact canonical/work URL, or perceptual dHash across BOTH `chat_visual_index` and `media_vault`."""
        cid = int(chat_id)
        sha = (sha256 or "").strip().lower()
        dh = (dhash or "").strip().lower()
        curl = (canonical_url or "").strip()
        wurl = (work_url or "").strip()
        ro = self.ro_conn

        if sha:
            cur = await ro.execute(
                "SELECT msg_id, is_bot, author, work_url, canonical_url, created_at FROM chat_visual_index "
                "WHERE chat_id = ? AND sha256 = ? ORDER BY id DESC LIMIT 1",
                (cid, sha),
            )
            row = await cur.fetchone()
            if row:
                return {
                    "matched": True, "match_kind": "sha256", "hamming": 0,
                    "msg_id": int(row["msg_id"] or 0), "is_bot": bool(row["is_bot"]),
                    "author": str(row["author"] or ""), "work_url": str(row["work_url"] or row["canonical_url"] or ""),
                }

        for u_cand in (curl, wurl):
            if not u_cand:
                continue
            cur = await ro.execute(
                "SELECT msg_id, is_bot, author, work_url, canonical_url, created_at FROM chat_visual_index "
                "WHERE chat_id = ? AND (canonical_url = ? OR work_url = ?) ORDER BY id DESC LIMIT 1",
                (cid, u_cand, u_cand),
            )
            row = await cur.fetchone()
            if row:
                return {
                    "matched": True, "match_kind": "url", "hamming": 0,
                    "msg_id": int(row["msg_id"] or 0), "is_bot": bool(row["is_bot"]),
                    "author": str(row["author"] or ""), "work_url": str(row["work_url"] or row["canonical_url"] or ""),
                }

        if dh and len(dh) == 16:
            try:
                dh_int = int(dh, 16)
            except ValueError:
                dh_int = None
            if dh_int is not None:
                best: Optional[dict[str, Any]] = None
                cur = await ro.execute(
                    "SELECT msg_id, is_bot, dhash, author, work_url, canonical_url FROM chat_visual_index "
                    "WHERE chat_id = ? AND length(dhash) = 16 ORDER BY id DESC LIMIT 1500",
                    (cid,),
                )
                for r in await cur.fetchall():
                    try:
                        dist = (dh_int ^ int(r["dhash"], 16)).bit_count()
                    except ValueError:
                        continue
                    if dist <= max_hamming and (best is None or dist < best["hamming"]):
                        best = {
                            "matched": True, "match_kind": "dhash", "hamming": dist,
                            "msg_id": int(r["msg_id"] or 0), "is_bot": bool(r["is_bot"]),
                            "author": str(r["author"] or ""), "work_url": str(r["work_url"] or r["canonical_url"] or ""),
                        }
                        if dist == 0:
                            return best
                cur_v = await ro.execute(
                    "SELECT source_msg_id, dhash, source_kind, sender_name, note FROM media_vault "
                    "WHERE chat_id = ? AND length(dhash) = 16 ORDER BY id DESC LIMIT 600",
                    (cid,),
                )
                for r in await cur_v.fetchall():
                    try:
                        dist = (dh_int ^ int(r["dhash"], 16)).bit_count()
                    except ValueError:
                        continue
                    if dist <= max_hamming and (best is None or dist < best["hamming"]):
                        best = {
                            "matched": True, "match_kind": "dhash", "hamming": dist,
                            "msg_id": int(r["source_msg_id"] or 0),
                            "is_bot": str(r["source_kind"] or "") == "generated",
                            "author": str(r["sender_name"] or ""), "work_url": "",
                        }
                        if dist == 0:
                            return best
                if best is not None:
                    return best
        return None

    async def check_chat_urls_seen(self, chat_id: int, urls: list[str]) -> dict[str, dict[str, Any]]:
        """Batch-check which canonical/work URLs were already posted in this chat (zero download cost)."""
        clean = list(dict.fromkeys(str(u or "").strip() for u in urls if str(u or "").strip()))
        if not clean:
            return {}
        cid = int(chat_id)
        out: dict[str, dict[str, Any]] = {}
        ro = self.ro_conn
        for i in range(0, len(clean), 60):
            chunk = clean[i:i + 60]
            ph = ",".join("?" for _ in chunk)
            cur = await ro.execute(
                f"SELECT msg_id, is_bot, canonical_url, work_url, author FROM chat_visual_index "
                f"WHERE chat_id = ? AND (canonical_url IN ({ph}) OR work_url IN ({ph})) ORDER BY id DESC",
                [cid, *chunk, *chunk],
            )
            for r in await cur.fetchall():
                info = {
                    "msg_id": int(r["msg_id"] or 0),
                    "is_bot": bool(r["is_bot"]),
                    "author": str(r["author"] or ""),
                }
                for key in (str(r["canonical_url"] or ""), str(r["work_url"] or "")):
                    if key and key in chunk and key not in out:
                        out[key] = info
        return out

    async def count_chat_auto_pack_stickers(self, chat_id: int, pack_short: str) -> int:
        ps = (pack_short or "").strip().lower()
        if not ps:
            return 0
        like = f"%pack:{_escape_like(ps)}%"
        cur = await self.ro_conn.execute(
            "SELECT count(*) AS c FROM media_vault WHERE chat_id = ? AND source_kind = 'auto_sticker' AND lower(tags) LIKE ? ESCAPE '\\'",
            (int(chat_id), like),
        )
        r = await cur.fetchone()
        return int(r["c"]) if r else 0

    async def rotate_chat_auto_gallery(self, chat_id: int, max_auto: int = 120) -> int:
        """Keep per-chat auto-archived gallery bounded without ever deleting manual, generated,
        or retention-pinned items referenced by Slavik's active personal visual memories!"""
        try:
            cur = await self.conn.execute(
                """
                SELECT mv.id, mv.file_path FROM media_vault mv
                WHERE mv.chat_id = ? AND mv.source_kind IN ('auto_photo', 'auto_sticker')
                  AND NOT EXISTS (
                      SELECT 1 FROM memory_media_links ml
                      JOIN memory_items mi ON mi.id = ml.item_version_id
                      WHERE ml.media_source = 'vault'
                        AND ml.media_key = ('vault:' || mv.id)
                        AND mi.status IN ('active', 'cooling')
                        AND mi.superseded_by_id IS NULL
                  )
                ORDER BY mv.use_count DESC, mv.id DESC
                LIMIT -1 OFFSET ?
                """,
                (int(chat_id), max(10, int(max_auto))),
            )
        except Exception:
            cur = await self.conn.execute(
                """
                SELECT id, file_path FROM media_vault
                WHERE chat_id = ? AND source_kind IN ('auto_photo', 'auto_sticker')
                ORDER BY use_count DESC, id DESC
                LIMIT -1 OFFSET ?
                """,
                (int(chat_id), max(10, int(max_auto))),
            )
        old = await cur.fetchall()
        if not old:
            return 0
        ids = [int(r["id"]) for r in old]
        for r in old:
            fp = Path(str(r["file_path"] or ""))
            if fp.is_file():
                try:
                    fp.unlink()
                except OSError:
                    pass
        ph = ",".join("?" for _ in ids)
        async with self._vec_lock:
            async with self._write_lock:
                await self.conn.execute(f"DELETE FROM media_vault WHERE id IN ({ph})", ids)
                await self._delete_vec_by_query_locked(f"kind = 'vault' AND ref_id IN ({ph})", ids)
                await self.conn.commit()
        return len(ids)

    async def list_chat_media_only(
        self, chat_id: int, limit: int = 100, *, exclude_generated: bool = False
    ) -> list[dict[str, Any]]:
        """Strictly return gallery items belonging ONLY to this chat_id (for per-chat gallery UI & ref hunter)."""
        lim = max(1, int(limit))
        if exclude_generated:
            fetch_lim = max(lim * 3, lim + 40)
            cur = await self.ro_conn.execute(
                "SELECT * FROM media_vault WHERE chat_id = ? AND COALESCE(source_kind, 'manual') != 'generated' ORDER BY id DESC LIMIT ?",
                (int(chat_id), fetch_lim),
            )
            out: list[dict[str, Any]] = []
            for r in await cur.fetchall():
                d = dict(r)
                if not is_bot_generated_media_item(d):
                    out.append(d)
                    if len(out) >= lim:
                        break
            return out
        cur = await self.ro_conn.execute(
            "SELECT * FROM media_vault WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (int(chat_id), lim),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def list_media_messages_for_chat(
        self, chat_id: int, limit: int = 120, *, exclude_bot: bool = False
    ) -> list[dict[str, Any]]:
        """Recent messages containing visual media (photos, stickers, GIFs, images) strictly within chat_id."""
        lim = max(1, int(limit))
        fetch_lim = max(lim * 2, lim + 30) if exclude_bot else lim
        cur = await self.ro_conn.execute(
            """
            SELECT msg_id, sender_id, sender_name, sender_username, is_bot, text, media_type, media_desc, ts
            FROM messages
            WHERE chat_id = ? AND media_type IN ('photo', 'фото', 'стикер', 'картинка-файл', 'гифка', 'gif', 'sticker')
            ORDER BY ts DESC LIMIT ?
            """,
            (int(chat_id), fetch_lim),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        if exclude_bot:
            rows = [r for r in rows if not is_bot_generated_message(r)]
        return rows[:lim]

    async def search_media_messages_for_chat(
        self, chat_id: int, query: str, *, limit: int = 40, exclude_bot: bool = False
    ) -> list[dict[str, Any]]:
        """Search historical visual messages in chat_id matching query tokens (grouped stems + Cyrillic->Latin translit)."""
        q = (query or "").strip().lower().replace("ё", "е")
        if not q:
            return []
        _stop = {
            "нарисуй", "сделай", "картинку", "картинка", "реф", "рефер", "референс",
            "образ", "персонаж", "персонажа", "стиле", "для", "как", "что", "или", "это",
        }
        raw_all = re.findall(r"[a-zа-яё0-9]{3,}", q)
        raw_filtered = [w for w in raw_all if w not in _stop] or raw_all
        tok_groups: list[list[str]] = []
        seen_w: set[str] = set()
        for w in raw_filtered[:14]:
            if w in seen_w:
                continue
            seen_w.add(w)
            cands = [w]
            if len(w) >= 6:
                cands.append(w[:-1])
            elif len(w) == 5 and w[-1] in "аяеиоуыюь":
                cands.append(w[:-1])
            lat = _db_ru_to_lat(w)
            if lat and lat != w and len(lat) >= 3:
                cands.append(lat)
                if len(lat) >= 6:
                    cands.append(lat[:-1])
            tok_groups.append(list(dict.fromkeys(tk for tk in cands if len(tk) >= 3)))
        if not tok_groups:
            return []
        cur = await self.ro_conn.execute(
            """
            SELECT msg_id, sender_id, sender_name, sender_username, is_bot, text, media_type, media_desc, ts
            FROM messages
            WHERE chat_id = ? AND media_type IN ('photo', 'фото', 'стикер', 'картинка-файл', 'гифка', 'gif', 'sticker')
            ORDER BY ts DESC LIMIT 2500
            """,
            (int(chat_id),),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        q_lat = _db_ru_to_lat(q)
        scored: list[tuple[float, float, dict[str, Any]]] = []
        for r in rows:
            if exclude_bot and is_bot_generated_message(r):
                continue
            txt_l = str(r.get("text") or "").lower().replace("ё", "е")
            md_l = str(r.get("media_desc") or "").lower().replace("ё", "е")
            sn_l = f"{r.get('sender_name') or ''} {r.get('sender_username') or ''}".lower().replace("ё", "е")
            hay = f"{txt_l} {md_l} {sn_l}"
            sc = 0.0
            if len(q) >= 3 and (q in hay or (q_lat != q and len(q_lat) >= 3 and q_lat in hay)):
                sc += 6.0
            for variants in tok_groups:
                hit = 0.0
                for tk in variants:
                    if tk in txt_l:
                        hit = max(hit, 3.0)
                    elif tk in md_l:
                        hit = max(hit, 2.5)
                    elif tk in sn_l:
                        hit = max(hit, 1.5)
                sc += hit
            if sc > 0.0:
                scored.append((sc, float(r.get("ts") or 0.0), r))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [item[2] for item in scored[: max(1, int(limit))]]

    async def get_media_item(self, media_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM media_vault WHERE id = ?", (media_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    # Visibility rule: an item is visible in chat X if it was saved in X, is global (chat_id=0), or was saved
    # in a GROUP that allows cross-chat sharing. Items saved in DMs never leak into other chats.
    _MV_VISIBLE_SQL = (
        "(mv.chat_id IN (?, 0) OR (COALESCE(c.chat_type, 'group') != 'dm' AND COALESCE(c.cross_chat_visible, 0) = 1))"
    )

    async def get_media_item_for_chat(self, media_id: int, chat_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            f"SELECT mv.* FROM media_vault mv LEFT JOIN chats c ON c.chat_id = mv.chat_id "
            f"WHERE mv.id = ? AND {self._MV_VISIBLE_SQL}",
            (media_id, chat_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_media_vault(self, limit: int = 60, chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        if chat_id is None:
            cur = await self.ro_conn.execute("SELECT * FROM media_vault ORDER BY use_count DESC, id DESC LIMIT ?", (limit,))
        else:
            cur = await self.ro_conn.execute(
                f"SELECT mv.* FROM media_vault mv LEFT JOIN chats c ON c.chat_id = mv.chat_id "
                f"WHERE {self._MV_VISIBLE_SQL} ORDER BY (mv.chat_id = ?) DESC, mv.use_count DESC, mv.id DESC LIMIT ?",
                (chat_id, chat_id, limit),
            )
        return [dict(r) for r in await cur.fetchall()]

    async def search_media_vault(
        self,
        query: str = "",
        limit: int = 20,
        chat_id: Optional[int] = None,
        *,
        exclude_generated: bool = False,
        strict_chat_id: bool = False,
    ) -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        if not q:
            if strict_chat_id and chat_id is not None:
                return await self.list_chat_media_only(chat_id, limit=limit, exclude_generated=exclude_generated)
            items = await self.list_media_vault(limit=(max(limit * 3, limit + 40) if exclude_generated else limit), chat_id=chat_id)
            if exclude_generated:
                items = [r for r in items if not is_bot_generated_media_item(r)][:limit]
            return items
        _mv_stop = {
            "привет", "скинь", "кинь", "сделай", "пожалуйста", "спасибо",
            "это", "этот", "эта", "эти", "как", "что", "чего", "где", "когда",
            "просто", "меня", "тебя", "него", "неё", "очень", "давай", "можно",
            "надо", "нужно", "вообще", "типа", "короче", "кстати", "будет", "было",
            "есть", "нет", "для", "или", "под", "про", "при", "там", "тут", "вот",
            "уже", "еще", "ещё", "тоже", "тебе", "мне", "его", "она", "они", "мы", "вы",
            "нарисуй", "реф", "рефер", "референс", "образ", "персонаж", "персонажа",
        }
        raw_all = re.findall(r"[a-zа-яё0-9]{3,}", q.replace("ё", "е"))
        raw_words = [w for w in raw_all if w not in _mv_stop] or raw_all
        # Deduplicate while preserving order; include Russian inflection stem AND Cyrillic->Latin translit variants!
        tok_groups: list[list[str]] = []
        seen_w: set[str] = set()
        for w in raw_words[:14]:
            if w in seen_w:
                continue
            seen_w.add(w)
            stem = w[:-1] if len(w) >= 6 else (w[:-1] if len(w) in (4, 5) and w[-1] in "аяеиоуыюь" else w)
            variants = [w]
            if len(stem) >= 3 and stem not in variants:
                variants.append(stem)
            lat = _db_ru_to_lat(w)
            if lat and lat != w and len(lat) >= 3:
                variants.append(lat)
                lat_stem = lat[:-1] if len(lat) >= 6 else lat
                if len(lat_stem) >= 4 and lat_stem not in variants:
                    variants.append(lat_stem)
            tok_groups.append(variants)

        gen_sql = " AND COALESCE(mv.source_kind, 'manual') != 'generated'" if exclude_generated else ""
        if chat_id is None:
            cur = await self.ro_conn.execute(
                f"SELECT * FROM media_vault mv WHERE 1=1{gen_sql} ORDER BY use_count DESC, id DESC LIMIT 1000"
            )
        elif strict_chat_id:
            cur = await self.ro_conn.execute(
                f"SELECT * FROM media_vault mv WHERE mv.chat_id IN (?, 0){gen_sql} "
                f"ORDER BY (mv.chat_id = ?) DESC, mv.use_count DESC, mv.id DESC LIMIT 1000",
                (int(chat_id), int(chat_id)),
            )
        else:
            cur = await self.ro_conn.execute(
                f"SELECT mv.* FROM media_vault mv LEFT JOIN chats c ON c.chat_id = mv.chat_id "
                f"WHERE {self._MV_VISIBLE_SQL}{gen_sql} ORDER BY (mv.chat_id = ?) DESC, mv.use_count DESC, mv.id DESC LIMIT 1000",
                (chat_id, chat_id),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        if not rows:
            return []

        q_norm = q.replace("ё", "е")
        q_lat = _db_ru_to_lat(q_norm)
        scored: list[tuple[float, int, int, dict[str, Any]]] = []
        for r in rows:
            if exclude_generated and is_bot_generated_media_item(r):
                continue
            title_l = str(r.get("title") or "").lower().replace("ё", "е")
            tags_l = str(r.get("tags") or "").lower().replace("ё", "е")
            vis_l = str(r.get("vision_desc") or "").lower().replace("ё", "е")
            note_l = str(r.get("note") or "").lower().replace("ё", "е")
            snd_l = str(r.get("sender_name") or "").lower().replace("ё", "е")
            kind_l = str(r.get("media_kind") or "").lower()
            full_hay = f"{title_l} {tags_l} {note_l} {vis_l} {snd_l} {kind_l}"

            score = 0.0
            if len(q_norm) >= 3 and (q_norm in full_hay or (q_lat != q_norm and len(q_lat) >= 3 and q_lat in full_hay)):
                score += 8.0
            matched_toks = 0
            for variants in tok_groups:
                hit = 0.0
                for v in variants:
                    if v in title_l:
                        hit = max(hit, 3.0)
                    if v in tags_l or v in snd_l:
                        hit = max(hit, 2.5)
                    if v in vis_l:
                        hit = max(hit, 2.2)
                    if v in note_l:
                        hit = max(hit, 1.5)
                    if v == kind_l:
                        hit = max(hit, 1.0)
                if hit > 0.0:
                    matched_toks += 1
                    score += hit
            if score <= 0.0:
                continue
            # Multi-token bonus for topical relevance
            if matched_toks >= 2:
                score += matched_toks * 1.2
            if chat_id is not None and int(r.get("chat_id") or 0) == int(chat_id):
                score += 1.0
            score += min(10, int(r.get("use_count") or 0)) * 0.15
            scored.append((score, int(r.get("use_count") or 0), int(r["id"]), r))

        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        return [item[3] for item in scored[:limit]]

    async def update_media_item(self, media_id: int, title: str, tags: str, note: str) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE media_vault SET title = ?, tags = ?, note = ? WHERE id = ?",
                (title, tags, note, media_id),
            )
            await self.conn.commit()

    async def bump_media_use(self, media_id: int) -> None:
        async with self._write_lock:
            await self.conn.execute("UPDATE media_vault SET use_count = use_count + 1 WHERE id = ?", (media_id,))
            await self.conn.commit()

    async def delete_media_item(self, media_id: int) -> Optional[str]:
        row = await self.get_media_item(media_id)
        async with self._vec_lock:
            async with self._write_lock:
                await self.conn.execute("DELETE FROM media_vault WHERE id = ?", (media_id,))
                await self._delete_vec_by_query_locked("kind = 'vault' AND ref_id = ?", [int(media_id)])
                await self.conn.commit()
        return row["file_path"] if row else None

    async def get_chat_vault_stats(self, chat_id: int, *, exclude_auto: bool = False) -> tuple[int, int]:
        """Return (item_count, total_bytes_on_disk) for this chat's media_vault.
        When `exclude_auto=True`, counts only manually saved / generated items so auto-archived
        photos/stickers never block manual saves."""
        if exclude_auto:
            cur = await self.ro_conn.execute(
                "SELECT file_path FROM media_vault WHERE chat_id = ? AND COALESCE(source_kind, 'manual') NOT IN ('auto_photo', 'auto_sticker')",
                (int(chat_id),),
            )
        else:
            cur = await self.ro_conn.execute("SELECT file_path FROM media_vault WHERE chat_id = ?", (int(chat_id),))
        rows = await cur.fetchall()
        total_bytes = 0
        for r in rows:
            fp = Path(str(r["file_path"] or ""))
            if fp.is_file():
                try:
                    total_bytes += fp.stat().st_size
                except OSError:
                    pass
        return len(rows), total_bytes

    async def prune_old_records(self) -> dict[str, int]:
        """Keep audit_log, usage_window, and done agenda_items bounded so SQLite never bloats."""
        now = time.time()
        async with self._write_lock:
            from .work_store import prune_work_locked
            await prune_work_locked(self.conn, now)
            await self.flight.prune_locked()
            c1 = await self.conn.execute("DELETE FROM usage_window WHERE ts < ?", (now - 48 * 3600,))
            c2 = await self.conn.execute(
                "DELETE FROM audit_log WHERE id NOT IN (SELECT id FROM audit_log ORDER BY id DESC LIMIT 5000)"
            )
            c3 = await self.conn.execute(
                "DELETE FROM agenda_items WHERE status != 'pending' AND ping_at < ?", (now - 30 * 86400,)
            )
            await self.conn.execute(
                "DELETE FROM turn_traces WHERE ts<?", (now-180*86400,)
            )
            c4 = await self.conn.execute(
                "DELETE FROM decision_log WHERE ts<?", (now-180*86400,)
            )
            c5 = await self.conn.execute(
                "DELETE FROM chat_feedback WHERE ts<?", (now-180*86400,)
            )
            c6 = await self.conn.execute(
                "DELETE FROM model_usage_log WHERE ts<?", (now-180*86400,)
            )
            await self.conn.execute(
                "DELETE FROM benchmark_snapshots WHERE id NOT IN (SELECT id FROM benchmark_snapshots ORDER BY id DESC LIMIT 3000)"
            )
            await self.conn.execute(
                "DELETE FROM eval_case_results WHERE run_id NOT IN (SELECT id FROM eval_runs ORDER BY id DESC LIMIT 200)"
            )
            await self.conn.execute(
                "DELETE FROM eval_runs WHERE id NOT IN (SELECT id FROM eval_runs ORDER BY id DESC LIMIT 200)"
            )
            await self.conn.commit()
        return {
            "usage_window": int(c1.rowcount or 0),
            "audit_log": int(c2.rowcount or 0),
            "agenda_items": int(c3.rowcount or 0),
            "decision_log": int(c4.rowcount or 0),
            "chat_feedback": int(c5.rowcount or 0),
            "model_usage_log": int(c6.rowcount or 0),
        }
