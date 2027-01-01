"""Database layer: DbVectors."""
from __future__ import annotations

from .db_base import Any, Optional, re
from .db_core import DbCore


class DbVectors(DbCore):
    # ---- v3: Hybrid Vector + FTS5 Memory Index ----
    async def _upsert_vec_item_locked(
        self,
        *,
        chat_id: int,
        thread_id: int,
        kind: str,
        ref_id: int,
        ts: float,
        author: str,
        text: str,
        vec_blob: Optional[bytes],
        dim: int,
        commit: bool = True,
    ) -> int:
        if self.conn is None:
            return 0
        clean_author = author[:64]
        clean_text = text[:900]
        # Tombstone & stale-edit guard: never resurrect deleted msgs/erased items or clobber newer edited text!
        if kind == "msg":
            ex_cur = await self.conn.execute(
                "SELECT text, media_desc FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1",
                (int(chat_id), int(ref_id)),
            )
            ex_m = await ex_cur.fetchone()
            if ex_m is None:
                return 0
            cur_body = re.sub(
                r"\s+", " ", f"{ex_m['text'] or ''} {ex_m['media_desc'] or ''}"
            ).strip()[:900]
            if cur_body and clean_text != cur_body and cur_body not in clean_text:
                return 0
        elif kind == "memory_item":
            ex_cur = await self.conn.execute(
                "SELECT 1 FROM memory_items WHERE id = ? AND scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL LIMIT 1",
                (int(ref_id), int(chat_id)),
            )
            if (await ex_cur.fetchone()) is None:
                return 0
        cur = await self.conn.execute(
            """
            INSERT INTO vec_index(chat_id, thread_id, kind, ref_id, ts, author, text, vec, dim)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, kind, ref_id) DO UPDATE SET
                thread_id=excluded.thread_id, ts=excluded.ts, author=excluded.author,
                text=excluded.text,
                vec=CASE
                    WHEN excluded.vec IS NOT NULL THEN excluded.vec
                    WHEN excluded.text != vec_index.text THEN NULL
                    ELSE vec_index.vec
                END,
                dim=CASE
                    WHEN excluded.dim > 0 THEN excluded.dim
                    WHEN excluded.text != vec_index.text THEN 0
                    ELSE vec_index.dim
                END
            """,
            (int(chat_id), int(thread_id), kind, int(ref_id), float(ts), clean_author, clean_text, vec_blob, int(dim)),
        )
        row_cur = await self.conn.execute(
            "SELECT id FROM vec_index WHERE chat_id = ? AND kind = ? AND ref_id = ?",
            (int(chat_id), kind, int(ref_id)),
        )
        row = await row_cur.fetchone()
        vid = int(row["id"]) if row else int(cur.lastrowid or 0)
        fts_text = clean_text.replace("ё", "е").replace("Ё", "Е")
        fts_author = clean_author.replace("ё", "е").replace("Ё", "Е")
        await self.conn.execute("DELETE FROM vec_fts WHERE rowid = ?", (vid,))
        await self.conn.execute(
            "INSERT INTO vec_fts(rowid, text, author, vec_id, chat_id, kind) VALUES(?, ?, ?, ?, ?, ?)",
            (vid, fts_text, fts_author, vid, int(chat_id), kind),
        )
        self._vec_chat_revs[int(chat_id)] = self._vec_chat_revs.get(int(chat_id), 0) + 1
        if commit:
            await self.conn.commit()
        return vid

    async def upsert_vec_item(
        self,
        *,
        chat_id: int,
        thread_id: int,
        kind: str,
        ref_id: int,
        ts: float,
        author: str,
        text: str,
        vec_blob: Optional[bytes],
        dim: int,
        commit: bool = True,
    ) -> int:
        if self.conn is None:
            return 0
        async with self._vec_lock:
            async with self._write_lock:
                return await self._upsert_vec_item_locked(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    kind=kind,
                    ref_id=ref_id,
                    ts=ts,
                    author=author,
                    text=text,
                    vec_blob=vec_blob,
                    dim=dim,
                    commit=commit,
                )

    async def list_unindexed_messages(self, chat_id: int, limit: int = 1500) -> list[dict[str, Any]]:
        cur = await self.bg_ro_conn.execute(
            """
            SELECT m.* FROM messages m
            LEFT JOIN vec_index v ON v.chat_id = m.chat_id AND v.kind = 'msg' AND v.ref_id = m.msg_id
            WHERE m.chat_id = ? AND (v.id IS NULL OR v.vec IS NULL)
              AND (length(trim(m.text)) >= 4 OR length(trim(m.media_desc)) >= 4)
            ORDER BY m.ts DESC LIMIT ?
            """,
            (int(chat_id), int(limit)),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def fts_search_vec(
        self,
        chat_id: int,
        fts_query: str,
        *,
        kinds: Optional[list[str]] = None,
        thread_id: Optional[int] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        # The index covers every chat. Pick this chat's rows by the narrow (chat_id, kind, ts) index first: reading each
        # match's own row, vector included, took 200-260 ms a call on the live database, six calls a turn.
        params: list[Any] = [fts_query, int(chat_id)]
        mine = ["SELECT id FROM vec_index WHERE chat_id = ?"]
        if kinds:
            mine.append(f"AND kind IN ({','.join('?' for _ in kinds)})")
            params.extend(kinds)
        if start_ts is not None:
            mine.append("AND ts >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            mine.append("AND ts < ?")
            params.append(float(end_ts))
        topic = ("", "")
        if thread_id is not None and int(thread_id) > 0:
            topic = ("JOIN vec_index t ON t.id = vec_fts.rowid",
                     "AND (t.thread_id = ? OR t.kind IN ('memory_item', 'vault', 'lore', 'experience'))")
            params.append(int(thread_id))
        params.append(int(limit))
        sql = [
            "SELECT v.id, v.chat_id, v.thread_id, v.kind, v.ref_id, v.ts, v.author, v.text, f.rank",
            f"FROM (SELECT vec_fts.rowid AS rid, bm25(vec_fts) AS rank FROM vec_fts {topic[0]}",
            f"WHERE vec_fts MATCH ? AND +vec_fts.rowid IN ({' '.join(mine)}) {topic[1]}",
            "ORDER BY rank, rid LIMIT ?) f JOIN vec_index v ON v.id = f.rid ORDER BY f.rank, f.rid",
        ]
        try:
            rc = self.ro_conn or self.conn
            cur = await rc.execute(" ".join(sql), params)
            return [dict(r) for r in await cur.fetchall()]
        except Exception:
            return []

    async def load_vec_candidates(
        self,
        chat_id: int,
        *,
        kinds: Optional[list[str]] = None,
        thread_id: Optional[int] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        limit: int = 15000,
    ) -> list[dict[str, Any]]:
        sql = ["SELECT id, chat_id, thread_id, kind, ref_id, ts, author, text, vec FROM vec_index WHERE chat_id = ? AND vec IS NOT NULL"]
        params: list[Any] = [int(chat_id)]
        if kinds:
            ph = ",".join("?" for _ in kinds)
            sql.append(f"AND kind IN ({ph})")
            params.extend(kinds)
        if thread_id is not None and int(thread_id) > 0:
            sql.append("AND (thread_id = ? OR kind IN ('memory_item', 'vault', 'lore', 'experience'))")
            params.append(int(thread_id))
        if start_ts is not None:
            sql.append("AND ts >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            sql.append("AND ts < ?")
            params.append(float(end_ts))
        sql.append("ORDER BY ts DESC LIMIT ?")
        params.append(int(limit))
        rc = self.bg_ro_conn or self.conn
        cur = await rc.execute(" ".join(sql), params)
        return [dict(r) for r in await cur.fetchall()]

    async def load_vec_vectors_only(
        self,
        chat_id: int,
        *,
        kinds: Optional[list[str]] = None,
        thread_id: Optional[int] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        limit: int = 15000,
    ) -> list[tuple[int, bytes]]:
        """Lean projection fetching ONLY (id, vec) blobs to avoid loading 45 MB of text before cosine top-K."""
        sql = ["SELECT id, vec FROM vec_index WHERE chat_id = ? AND vec IS NOT NULL"]
        params: list[Any] = [int(chat_id)]
        if kinds:
            ph = ",".join("?" for _ in kinds)
            sql.append(f"AND kind IN ({ph})")
            params.extend(kinds)
        if thread_id is not None and int(thread_id) > 0:
            sql.append("AND (thread_id = ? OR kind IN ('memory_item', 'vault', 'lore', 'experience'))")
            params.append(int(thread_id))
        if start_ts is not None:
            sql.append("AND ts >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            sql.append("AND ts < ?")
            params.append(float(end_ts))
        sql.append("ORDER BY ts DESC LIMIT ?")
        params.append(int(limit))
        rc = self.bg_ro_conn or self.conn
        cur = await rc.execute(" ".join(sql), params)
        return [(int(r["id"]), r["vec"]) for r in await cur.fetchall()]

    async def load_vec_matrix_rows(
        self,
        chat_id: int,
        *,
        limit: int = 15000,
    ) -> list[tuple[int, str, int, float, bytes]]:
        """Bulk-load compact metadata + vec blobs once per chat for VectorMemory's resident RAM float16 matrix."""
        rc = self.bg_ro_conn or self.conn
        cur = await rc.execute(
            "SELECT id, kind, thread_id, ts, vec FROM vec_index WHERE chat_id = ? AND vec IS NOT NULL ORDER BY ts DESC LIMIT ?",
            (int(chat_id), int(limit)),
        )
        return [
            (int(r["id"]), str(r["kind"] or ""), int(r["thread_id"] or 0), float(r["ts"] or 0.0), r["vec"])
            for r in await cur.fetchall()
        ]

    async def get_vec_items_by_ids(self, ids: list[int]) -> dict[int, dict[str, Any]]:
        clean_ids = [int(x) for x in ids if int(x) > 0]
        rc = self.ro_conn or self.conn
        if not clean_ids or rc is None:
            return {}
        ph = ",".join("?" for _ in clean_ids)
        cur = await rc.execute(
            f"SELECT id, chat_id, thread_id, kind, ref_id, ts, author, text FROM vec_index WHERE id IN ({ph})",
            clean_ids,
        )
        return {int(r["id"]): dict(r) for r in await cur.fetchall()}

    async def get_vector_stats(self) -> dict[str, Any]:
        rc = self.ro_conn or self.conn
        cur = await rc.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN vec IS NOT NULL THEN 1 ELSE 0 END) AS with_vec, COUNT(DISTINCT chat_id) AS chats FROM vec_index"
        )
        r = dict(await cur.fetchone() or {})
        cur_sc = await rc.execute("SELECT COUNT(*) AS cnt FROM media_safety_cache")
        r["safety_cache"] = int((await cur_sc.fetchone())["cnt"])
        return r
