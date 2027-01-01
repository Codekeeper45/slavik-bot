"""Hybrid Semantic & Lexical Memory Index (Our #1 + Claude #2):
Combines SQLite FTS5 (BM25) + opencode-go/gemini-embedding-2 (Matryoshka 768d float16 vectors) +
Reciprocal Rank Fusion (RRF) + opencode-go/gemini-decision-1 calibrated reranking.
Strictly filtered by chat_id (and optional forum thread_id) inside SQL so cross-chat leaks are impossible.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import numpy as np

from .db import Database
from .llm import LLMClient
from .telemetry import emit_event

log = logging.getLogger("slavik.vector")
TZ_LOCAL = timezone(timedelta(hours=5))

EMBED_DIM = 768
MAX_VEC_CANDIDATES_SCAN = 15000
_QUERY_CACHE_TTL_SEC = 3600.0
_QUERY_CACHE_MAX = 1024
_MSG_EMBED_MIN_CHARS = 28
_MSG_EMBED_MIN_WORDS = 4
_URL_ONLY_RE = re.compile(r"https?://\S+|@\w+", re.I)
_LAUGH_NOISE_RE = re.compile(r"^(?:[ахпэ]+х[ахпэ]+|ха+|ах+|лол|кек|ок|окей|да|нет|ну|пон|ага|угу|спс|пасиб|ля|бля+|хз|жиза|база|окак|норм|го|хд|xd)$", re.I)


def is_worth_msg_embedding(text: str) -> bool:
    """Gate raw chat `msg` Gemini embeddings: keep 100% FTS5 locally, skip low-signal short chatter."""
    cleaned = _URL_ONLY_RE.sub(" ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) < _MSG_EMBED_MIN_CHARS:
        return False
    words = [w for w in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}", cleaned) if not _LAUGH_NOISE_RE.match(w)]
    return len(words) >= _MSG_EMBED_MIN_WORDS


def _vec_to_blob(vec: list[float], dim: int = EMBED_DIM) -> Optional[bytes]:
    if not vec or len(vec) < dim:
        return None
    arr = np.asarray(vec[:dim], dtype=np.float32)
    if arr.shape != (dim,) or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 1e-8:
        return None
    arr = arr / norm
    return arr.astype(np.float16).tobytes()


def _safe_fts_query(query: str) -> str:
    """Convert arbitrary user query into safe FTS5 OR prefix query with ё->е normalization."""
    low = (query or "").lower().replace("ё", "е")
    toks = [t for t in re.findall(r"[a-zA-Zа-яА-Я0-9]{2,}", low)][:12]
    if not toks:
        return ""
    return " OR ".join(f'"{t}"*' for t in toks)


class HybridVectorMemory:
    """Unified per-chat hybrid search across chat messages, canonical MemoryEngine items, and media_vault."""

    def __init__(self, db: Database, llm: LLMClient, *, enable_micro_batch: bool = False, batch_delay_sec: float = 30.0):
        self.db = db
        self.llm = llm
        self._index_lock = asyncio.Lock()
        self._query_embed_cache: dict[str, tuple[float, np.ndarray]] = {}
        self._query_embed_inflight: dict[str, asyncio.Future] = {}
        # Micro-batching buffer: FTS5 writes immediately, embeddings flush in batches up to 48 every ~30s
        # (collapses single-item HTTP calls into batched calls, cutting Gemini Embedding 2 RPM by ~90%!)
        self._enable_micro_batch: bool = bool(enable_micro_batch)
        self._batch_delay_sec: float = max(0.05, float(batch_delay_sec))
        self._pending_embed_batch: dict[tuple[int, str, int], dict[str, Any]] = {}
        self._batch_flush_task: Optional[asyncio.Task] = None
        self._flush_lock = asyncio.Lock()
        # v38.5 (P1.1): Resident float16 vec_index RAM matrix cache (LRU up to 8 chats, eliminates 15k BLOB SQLite scans)
        self._chat_vec_cache: dict[int, dict[str, Any]] = {}
        self._chat_vec_locks: dict[int, asyncio.Lock] = {}

    async def get_query_vector(self, query: str) -> Optional[np.ndarray]:
        """Public shared query-embedding lookup (single cached embedding per turn across recall/lore/media)."""
        return await self._get_query_vector(query)

    def _invalidate_chat_vec_cache(self, chat_id: Optional[int] = None) -> None:
        if chat_id is None:
            self._chat_vec_cache.clear()
        else:
            self._chat_vec_cache.pop(int(chat_id), None)

    async def _get_chat_vec_matrix(self, chat_id: int) -> Optional[dict[str, Any]]:
        cid = int(chat_id)
        db_g_rev = int(getattr(self.db, "_vec_global_rev", 0))
        db_c_rev = int(getattr(self.db, "_vec_chat_revs", {}).get(cid, 0))
        entry = self._chat_vec_cache.get(cid)
        if entry is not None and entry["global_rev"] == db_g_rev and entry["chat_rev"] == db_c_rev:
            entry["last_used"] = time.monotonic()
            return entry
        lk = self._chat_vec_locks.setdefault(cid, asyncio.Lock())
        async with lk:
            db_g_rev = int(getattr(self.db, "_vec_global_rev", 0))
            db_c_rev = int(getattr(self.db, "_vec_chat_revs", {}).get(cid, 0))
            entry = self._chat_vec_cache.get(cid)
            if entry is not None and entry["global_rev"] == db_g_rev and entry["chat_rev"] == db_c_rev:
                entry["last_used"] = time.monotonic()
                return entry
            if not hasattr(self.db, "load_vec_matrix_rows"):
                return None
            raw_rows = await self.db.load_vec_matrix_rows(cid, limit=MAX_VEC_CANDIDATES_SCAN)

            def _build_entry() -> dict[str, Any]:
                valid = [r for r in raw_rows if r[4] and len(r[4]) == EMBED_DIM * 2]
                if not valid:
                    return {
                        "ids": np.zeros(0, dtype=np.int64),
                        "kinds": [],
                        "thread_ids": np.zeros(0, dtype=np.int64),
                        "ts": np.zeros(0, dtype=np.float64),
                        "mat": np.zeros((0, EMBED_DIM), dtype=np.float16),
                        "id_to_pos": {},
                        "global_rev": db_g_rev,
                        "chat_rev": db_c_rev,
                        "last_used": time.monotonic(),
                    }
                ids_arr = np.array([r[0] for r in valid], dtype=np.int64)
                kinds_list = [r[1] for r in valid]
                tids_arr = np.array([r[2] for r in valid], dtype=np.int64)
                ts_arr = np.array([r[3] for r in valid], dtype=np.float64)
                mat = np.frombuffer(
                    b"".join(r[4] for r in valid), dtype=np.float16
                ).reshape(len(valid), EMBED_DIM).copy()
                return {
                    "ids": ids_arr,
                    "kinds": kinds_list,
                    "thread_ids": tids_arr,
                    "ts": ts_arr,
                    "mat": mat,
                    "id_to_pos": {int(vid): idx for idx, vid in enumerate(ids_arr.tolist())},
                    "global_rev": db_g_rev,
                    "chat_rev": db_c_rev,
                    "last_used": time.monotonic(),
                }

            built = await asyncio.to_thread(_build_entry)
            if len(self._chat_vec_cache) >= 8 and cid not in self._chat_vec_cache:
                oldest_cid = min(self._chat_vec_cache.items(), key=lambda kv: kv[1].get("last_used", 0.0))[0]
                self._chat_vec_cache.pop(oldest_cid, None)
            self._chat_vec_cache[cid] = built
            return built

    def _patch_chat_vec_cache_batch(self, upserted_rows: list[tuple[int, int, str, int, float, Optional[bytes]]]) -> None:
        """Incrementally append/update resident chat vec matrices after index_items() so next search hits RAM without SQLite rescan."""
        if not upserted_rows or not self._chat_vec_cache:
            return
        by_chat: dict[int, list[tuple[int, str, int, float, bytes]]] = {}
        for cid, vid, kind, tid, ts, blob in upserted_rows:
            if cid in self._chat_vec_cache and blob and len(blob) == EMBED_DIM * 2:
                by_chat.setdefault(cid, []).append((vid, kind, tid, ts, blob))
        for cid, rows_c in by_chat.items():
            entry = self._chat_vec_cache.get(cid)
            if entry is None:
                continue
            db_g_rev = int(getattr(self.db, "_vec_global_rev", 0))
            if entry["global_rev"] != db_g_rev:
                self._chat_vec_cache.pop(cid, None)
                continue
            app_ids: list[int] = []
            app_kinds: list[str] = []
            app_tids: list[int] = []
            app_ts: list[float] = []
            app_blobs: list[bytes] = []
            id_to_pos: dict[int, int] = entry["id_to_pos"]
            for vid, kind, tid, ts, blob in rows_c:
                pos = id_to_pos.get(vid)
                if pos is not None:
                    entry["kinds"][pos] = kind
                    entry["thread_ids"][pos] = tid
                    entry["ts"][pos] = ts
                    entry["mat"][pos] = np.frombuffer(blob, dtype=np.float16)
                else:
                    app_ids.append(vid)
                    app_kinds.append(kind)
                    app_tids.append(tid)
                    app_ts.append(ts)
                    app_blobs.append(blob)
            if app_ids:
                base_n = int(entry["ids"].shape[0])
                new_ids = np.array(app_ids, dtype=np.int64)
                new_tids = np.array(app_tids, dtype=np.int64)
                new_ts = np.array(app_ts, dtype=np.float64)
                new_mat = np.frombuffer(b"".join(app_blobs), dtype=np.float16).reshape(len(app_ids), EMBED_DIM)
                entry["ids"] = np.concatenate([entry["ids"], new_ids]) if base_n else new_ids
                entry["kinds"].extend(app_kinds)
                entry["thread_ids"] = np.concatenate([entry["thread_ids"], new_tids]) if base_n else new_tids
                entry["ts"] = np.concatenate([entry["ts"], new_ts]) if base_n else new_ts
                entry["mat"] = np.vstack([entry["mat"], new_mat]) if base_n else new_mat.copy()
                for off, vid in enumerate(app_ids):
                    id_to_pos[vid] = base_n + off
            entry["chat_rev"] = int(getattr(self.db, "_vec_chat_revs", {}).get(cid, entry["chat_rev"]))
            entry["last_used"] = time.monotonic()

    async def flush_pending_embeds(self) -> int:
        """Immediately flush all queued micro-batched items through `embed_texts` (serialized so stop() drains cleanly)."""
        async with self._flush_lock:
            if not self._pending_embed_batch:
                return 0
            batch = list(self._pending_embed_batch.values())
            self._pending_embed_batch.clear()
            if not batch:
                return 0
            try:
                return await self.index_items(batch, compute_embeddings=True)
            except Exception as e:
                log.warning("Micro-batch embed flush failed (%d items): %s", len(batch), e)
                return 0

    def _schedule_micro_batch_flush(self) -> None:
        if self._batch_flush_task is not None and not self._batch_flush_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _delayed_flush() -> None:
            try:
                await asyncio.sleep(self._batch_delay_sec)
                while self._pending_embed_batch:
                    await self.flush_pending_embeds()
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log.debug("Micro-batch delayed flush error: %s", e)

        self._batch_flush_task = loop.create_task(_delayed_flush())

    async def enqueue_item(self, item: dict[str, Any], *, immediate: bool = False) -> None:
        """Public micro-batched enqueue for single vault/gif/sticker/memory/msg items."""
        await self._enqueue_single_item(item, immediate=immediate)

    async def _enqueue_single_item(self, item: dict[str, Any], *, immediate: bool = False) -> None:
        kind_s = str(item.get("kind") or "msg")[:20]
        if kind_s == "msg" and not is_worth_msg_embedding(str(item.get("text") or "")):
            # Short/noisy chat line: index locally in FTS5 at 0 API cost; skip Gemini Embedding 2 call!
            await self.index_items([item], compute_embeddings=False)
            return
        if immediate or not self._enable_micro_batch:
            await self.index_items([item], compute_embeddings=True)
            return
        # 1. Instant local FTS5 indexing (0 HTTP RTT!)
        await self.index_items([item], compute_embeddings=False)
        # 2. Coalesce embedding into micro-batch (deduplicated by (chat_id, kind, ref_id))
        key = (int(item.get("chat_id") or 0), kind_s, int(item.get("ref_id") or 0))
        self._pending_embed_batch[key] = dict(item)
        if len(self._pending_embed_batch) >= 48:
            await self.flush_pending_embeds()
        else:
            self._schedule_micro_batch_flush()

    async def _get_query_vector(self, q: str) -> Optional[np.ndarray]:
        """Cached (1h/1024 LRU) + in-flight-coalesced normalized float32 query embedding."""
        norm_q = re.sub(r"[^\w\s]", " ", (q or "").lower().replace("ё", "е"))
        key = re.sub(r"\s+", " ", norm_q).strip()[:240]
        if len(key) < 4:
            return None
        now = time.monotonic()
        cached = self._query_embed_cache.get(key)
        if cached is not None and (now - cached[0]) < _QUERY_CACHE_TTL_SEC:
            return cached[1]
        inflight = self._query_embed_inflight.get(key)
        if inflight is not None:
            try:
                return await asyncio.shield(inflight)
            except Exception:
                return None
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._query_embed_inflight[key] = fut
        try:
            q_vecs = await self.llm.embed_texts([q], dimensions=EMBED_DIM)
            qv: Optional[np.ndarray] = None
            if q_vecs and q_vecs[0] and len(q_vecs[0]) >= EMBED_DIM:
                arr = np.asarray(q_vecs[0][:EMBED_DIM], dtype=np.float32)
                qn = float(np.linalg.norm(arr)) if np.all(np.isfinite(arr)) else 0.0
                if np.isfinite(qn) and qn > 1e-8:
                    qv = arr / qn
            if qv is not None:
                if len(self._query_embed_cache) >= _QUERY_CACHE_MAX:
                    oldest_k = min(self._query_embed_cache.items(), key=lambda x: x[1][0])[0]
                    self._query_embed_cache.pop(oldest_k, None)
                self._query_embed_cache[key] = (time.monotonic(), qv)
            if not fut.done():
                fut.set_result(qv)
            return qv
        except Exception:
            if not fut.done():
                fut.set_result(None)
            return None
        finally:
            # A cancelling caller must release coalesced readers as well.
            if not fut.done():
                fut.set_result(None)
            self._query_embed_inflight.pop(key, None)

    async def index_items(
        self,
        items: list[dict[str, Any]],
        *,
        compute_embeddings: bool = True,
    ) -> int:
        """Index a batch of items: {chat_id, thread_id, kind, ref_id, ts, author, text}.
        Each item is stored in vec_index + vec_fts (FTS5) with L2-normalized float16 embedding."""
        t0_idx = time.monotonic()
        clean: list[dict[str, Any]] = []
        for it in items:
            txt = re.sub(r"\s+", " ", str(it.get("text") or "")).strip()
            if len(txt) < 4:
                continue
            clean.append({
                "chat_id": int(it.get("chat_id") or 0),
                "thread_id": int(it.get("thread_id") or 0),
                "kind": str(it.get("kind") or "msg")[:20],
                "ref_id": int(it.get("ref_id") or 0),
                "ts": float(it.get("ts") or time.time()),
                "author": str(it.get("author") or "")[:64],
                "text": txt[:900],
            })
        if not clean:
            return 0

        if self.db.conn is None:
            return 0
        # Skip redundant re-embedding & DB writes when (chat_id, kind, ref_id) text + vector are already up to date
        need_embed_idx: list[int] = []
        skip_upsert: set[int] = set()
        rconn = getattr(self.db, "ro_conn", None) or self.db.conn
        for idx, it in enumerate(clean):
            cur = await rconn.execute(
                "SELECT text, author, thread_id, vec FROM vec_index WHERE chat_id = ? AND kind = ? AND ref_id = ?",
                (it["chat_id"], it["kind"], it["ref_id"]),
            )
            ex = await cur.fetchone()
            has_valid_vec = bool(ex is not None and ex["vec"] is not None and len(ex["vec"]) == EMBED_DIM * 2)
            if ex is not None and str(ex["text"] or "") == it["text"] and has_valid_vec:
                if str(ex["author"] or "") == it["author"] and int(ex["thread_id"] or 0) == it["thread_id"]:
                    skip_upsert.add(idx)
                continue
            if it["kind"] == "msg" and not is_worth_msg_embedding(it["text"]):
                # Still upsert into FTS5 locally, just skip Gemini vector call for short noise lines
                if ex is not None and str(ex["text"] or "") == it["text"]:
                    skip_upsert.add(idx)
                continue
            need_embed_idx.append(idx)

        blobs: list[Optional[bytes]] = [None] * len(clean)
        if compute_embeddings and need_embed_idx and self.llm.settings.opencode_go_api_key:
            # Embed only new/changed worthwhile items in batches of 48
            for i in range(0, len(need_embed_idx), 48):
                sub_idxs = need_embed_idx[i : i + 48]
                texts = [
                    f"{clean[k]['author']}: {clean[k]['text']}" if clean[k]["author"] else clean[k]["text"]
                    for k in sub_idxs
                ]
                try:
                    vecs = await self.llm.embed_texts(texts, dimensions=EMBED_DIM)
                    for k_idx, v in zip(sub_idxs, vecs):
                        if v:
                            blobs[k_idx] = _vec_to_blob(v, dim=EMBED_DIM)
                except Exception as e:
                    log.debug("Embedding batch failed (FTS5 still indexed): %s", e)

        saved = 0
        upserted_for_cache: list[tuple[int, int, str, int, float, Optional[bytes]]] = []
        async with self._index_lock:
            if self.db.conn is None:
                return 0
            async with self.db._vec_lock:
                async with self.db._write_lock:
                    if self.db.conn is None:
                        return 0
                    for idx, (it, blob) in enumerate(zip(clean, blobs)):
                        if idx in skip_upsert:
                            continue
                        vid = await self.db._upsert_vec_item_locked(
                            chat_id=it["chat_id"],
                            thread_id=it["thread_id"],
                            kind=it["kind"],
                            ref_id=it["ref_id"],
                            ts=it["ts"],
                            author=it["author"],
                            text=it["text"],
                            vec_blob=blob,
                            dim=EMBED_DIM if blob else 0,
                            commit=False,
                        )
                        if vid:
                            saved += 1
                            upserted_for_cache.append((int(it["chat_id"]), int(vid), str(it["kind"]), int(it["thread_id"]), float(it["ts"]), blob))
                    await self.db.conn.commit()
        if upserted_for_cache:
            try:
                self._patch_chat_vec_cache_batch(upserted_for_cache)
            except Exception:
                self._invalidate_chat_vec_cache()
        if saved > 0 or len(clean) >= 5:
            embedded_cnt = sum(1 for b in blobs if b is not None)
            emit_event(
                "vector_index",
                chat_id=int(clean[0]["chat_id"]) if clean else None,
                ok=True,
                echo_info=False,
                data={
                    "batch": len(clean),
                    "saved": saved,
                    "skipped_unchanged": len(skip_upsert),
                    "embedded": embedded_cnt,
                    "kinds": sorted({c["kind"] for c in clean}),
                    "ms": int((time.monotonic() - t0_idx) * 1000),
                },
            )
        return saved

    async def index_single_message(
        self,
        *,
        chat_id: int,
        msg_id: int,
        author: str,
        text: str,
        media_desc: str = "",
        ts: Optional[float] = None,
        thread_id: int = 0,
        immediate: bool = False,
    ) -> None:
        body = f"{text or ''} {media_desc or ''}".strip()
        if len(body) < 4:
            # Purge any prior indexed text when a message is edited down to a short token like "ok"
            self._pending_embed_batch.pop((int(chat_id), "msg", int(msg_id)), None)
            await self.db._delete_vec_by_query(
                "chat_id = ? AND kind = 'msg' AND ref_id = ?", [int(chat_id), int(msg_id)], commit=True
            )
            return
        await self._enqueue_single_item(
            {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "kind": "msg",
                "ref_id": msg_id,
                "ts": ts or time.time(),
                "author": author,
                "text": body,
            },
            immediate=immediate,
        )

    async def sync_chat_index(self, chat_id: int, *, limit_msgs: int = 1500) -> dict[str, int]:
        """Backfill-index unindexed chat messages, active canonical memory_items, and media_vault for chat_id."""
        missing_msgs = await self.db.list_unindexed_messages(chat_id, limit=limit_msgs)
        n_msg = await self.index_items([
            {
                "chat_id": chat_id,
                "thread_id": int(m.get("thread_id") or 0),
                "kind": "msg",
                "ref_id": int(m["msg_id"]),
                "ts": float(m.get("ts") or 0),
                "author": m.get("sender_name") or "",
                "text": f"{m.get('text') or ''} {m.get('media_desc') or ''}".strip(),
            }
            for m in missing_msgs
        ])

        n_mem = 0
        if self.db.conn is not None:
            try:
                cur_m = await self.db.bg_ro_conn.execute(
                    """SELECT id, scope_chat_id, family, kind, statement, associative_cues, authored_at
                       FROM memory_items
                       WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
                       ORDER BY id DESC LIMIT 400""",
                    (int(chat_id),),
                )
                m_rows = [dict(r) for r in await cur_m.fetchall()]
                n_mem = await self.index_items([
                    {
                        "chat_id": int(r["scope_chat_id"]),
                        "thread_id": 0,
                        "kind": "memory_item",
                        "ref_id": int(r["id"]),
                        "ts": float(r.get("authored_at") or 0),
                        "author": f"{r.get('family','')}/{r.get('kind','')}",
                        "text": f"{r.get('statement','')} {r.get('associative_cues','')}".strip(),
                    }
                    for r in m_rows
                ])
            except Exception as me:
                log.debug("memory_items vec sync skipped chat=%s: %s", chat_id, me)

        vault = await self.db.list_media_vault(limit=150, chat_id=chat_id)
        n_v = await self.index_items([
            {
                "chat_id": chat_id,
                "thread_id": 0,
                "kind": "vault",
                "ref_id": int(v["id"]),
                "ts": float(v.get("created_at") or 0),
                "author": f"сейф #{v['id']} [{v.get('media_kind','')}]",
                "text": f"{v.get('title','')} {v.get('tags','')} {v.get('vision_desc','')} {v.get('note','')}".strip(),
            }
            for v in vault if int(v.get("chat_id") or 0) == int(chat_id)
        ])
        return {"messages": n_msg, "memory_items": n_mem, "vault": n_v}

    async def index_memory_item(
        self,
        *,
        chat_id: int,
        item_id: int,
        family: str,
        kind: str,
        statement: str,
        associative_cues: str = "",
        authored_at: Optional[float] = None,
        immediate: bool = False,
    ) -> None:
        if not item_id or not (statement or "").strip():
            return
        await self._enqueue_single_item(
            {
                "chat_id": int(chat_id),
                "thread_id": 0,
                "kind": "memory_item",
                "ref_id": int(item_id),
                "ts": float(authored_at or time.time()),
                "author": f"{family}/{kind}",
                "text": f"{statement} {associative_cues}".strip(),
            },
            immediate=immediate,
        )

    async def delete_memory_items(self, item_ids: list[int]) -> None:
        ids = [int(x) for x in item_ids if int(x) > 0]
        if not ids or self.db.conn is None:
            return
        ph = ",".join("?" for _ in ids)
        await self.db._delete_vec_by_query(f"kind = 'memory_item' AND ref_id IN ({ph})", ids, commit=True)

    async def hybrid_search(
        self,
        chat_id: int,
        query: str,
        *,
        kinds: Optional[list[str]] = None,
        thread_id: Optional[int] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        limit: int = 12,
        use_rerank: bool = True,
        use_vector: bool = True,
    ) -> dict[str, Any]:
        """Hybrid BM25 (FTS5) + gemini-embedding-2 cosine + RRF + gemini-decision-1 reranker."""
        t0 = time.monotonic()
        q = (query or "").strip()
        if not q:
            return {"hits": [], "meta": {"ms": 0}}

        # 1. FTS5 BM25 leg (strictly chat_id scoped)
        fts_q = _safe_fts_query(q)
        bm25_rows = (
            await self.db.fts_search_vec(
                chat_id, fts_q, kinds=kinds, thread_id=thread_id,
                start_ts=start_ts, end_ts=end_ts, limit=40,
            )
            if fts_q else []
        )

        # 2. Dense vector leg via gemini-embedding-2 (strictly chat_id scoped; RAM float16 matrix cache!)
        vec_rows: list[tuple[dict[str, Any], float]] = []
        if use_vector and self.llm.settings.opencode_go_api_key:
            try:
                qv = await self._get_query_vector(q)
                if qv is not None:
                    mat_entry = await self._get_chat_vec_matrix(chat_id)
                    if mat_entry is not None:
                        def _topk_cosine_ram() -> list[tuple[int, float]]:
                            ids_arr = mat_entry["ids"]
                            n_tot = int(ids_arr.shape[0])
                            if n_tot == 0:
                                return []
                            mask = np.ones(n_tot, dtype=bool)
                            if kinds:
                                k_set = set(kinds)
                                mask &= np.fromiter((k in k_set for k in mat_entry["kinds"]), dtype=bool, count=n_tot)
                            if thread_id is not None and int(thread_id) > 0:
                                _global_kinds = ("memory_item", "vault", "lore", "experience")
                                _gk_mask = np.fromiter((k in _global_kinds for k in mat_entry["kinds"]), dtype=bool, count=n_tot)
                                mask &= ((mat_entry["thread_ids"] == int(thread_id)) | _gk_mask)
                            if start_ts is not None:
                                mask &= (mat_entry["ts"] >= float(start_ts))
                            if end_ts is not None:
                                mask &= (mat_entry["ts"] < float(end_ts))
                            sel_idx = np.flatnonzero(mask)
                            n_sel = int(sel_idx.shape[0])
                            if n_sel == 0:
                                return []
                            sub_mat = mat_entry["mat"][sel_idx].astype(np.float32)
                            sims = sub_mat @ qv
                            sims = np.where(np.isfinite(sims), sims, -1.0)
                            top_k = min(40, n_sel)
                            top_loc = np.argpartition(sims, -top_k)[-top_k:]
                            top_loc = top_loc[np.argsort(sims[top_loc])[::-1]]
                            return [(int(ids_arr[int(sel_idx[int(p)])]), float(sims[int(p)])) for p in top_loc]

                        top_pairs = await asyncio.to_thread(_topk_cosine_ram)
                    else:
                        raw_vecs = await self.db.load_vec_vectors_only(
                            chat_id, kinds=kinds, thread_id=thread_id,
                            start_ts=start_ts, end_ts=end_ts, limit=MAX_VEC_CANDIDATES_SCAN,
                        )

                        def _topk_cosine() -> list[tuple[int, float]]:
                            valid = [(vid, vb) for vid, vb in raw_vecs if vb and len(vb) == EMBED_DIM * 2]
                            if not valid:
                                return []
                            mat = np.frombuffer(
                                b"".join(vb for _, vb in valid), dtype=np.float16
                            ).reshape(len(valid), EMBED_DIM).astype(np.float32)
                            sims = mat @ qv
                            sims = np.where(np.isfinite(sims), sims, -1.0)
                            top_k = min(40, len(valid))
                            top_idx = np.argpartition(sims, -top_k)[-top_k:]
                            top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
                            return [(valid[int(idx)][0], float(sims[int(idx)])) for idx in top_idx]

                        top_pairs = await asyncio.to_thread(_topk_cosine)
                    if top_pairs:
                        hydrated = await self.db.get_vec_items_by_ids([vid for vid, _ in top_pairs])
                        for vid, sim in top_pairs:
                            row_h = hydrated.get(vid)
                            if row_h is not None:
                                vec_rows.append((row_h, sim))
            except Exception as e:
                log.debug("Vector leg skipped (BM25 still active): %s", e)

        # 3. Reciprocal Rank Fusion (RRF, k=60)
        by_id: dict[int, dict[str, Any]] = {}
        rrf_scores: dict[int, float] = {}
        cos_scores: dict[int, float] = {}
        for rank, r in enumerate(bm25_rows, 1):
            vid = int(r["id"])
            by_id[vid] = r
            rrf_scores[vid] = rrf_scores.get(vid, 0.0) + 1.0 / (60.0 + rank)
        for rank, (r, sim) in enumerate(vec_rows, 1):
            vid = int(r["id"])
            by_id[vid] = r
            cos_scores[vid] = sim
            rrf_scores[vid] = rrf_scores.get(vid, 0.0) + 1.25 / (60.0 + rank)

        if not by_id:
            ms_zero = int((time.monotonic() - t0) * 1000)
            emit_event(
                "vector_search",
                chat_id=int(chat_id),
                ok=True,
                echo_info=False,
                data={
                    "query": q[:240],
                    "kinds": kinds or ["all"],
                    "thread_id": thread_id,
                    "bm25": 0,
                    "vec": 0,
                    "reranked": False,
                    "top_hits": [],
                    "ms": ms_zero,
                },
            )
            return {"hits": [], "meta": {"ms": ms_zero, "bm25": 0, "vec": 0, "reranked": False}}

        ranked_ids = sorted(rrf_scores, key=lambda i: rrf_scores[i], reverse=True)[:24]
        candidates = [by_id[i] for i in ranked_ids]

        # 4. Calibrated reranking with Decision API (`scaledown/classify-1` in NSFW chats; `gemini-decision-1` + fallback elsewhere)
        reranked = False
        decision_probs: dict[int, float] = {}
        if use_rerank and len(candidates) > 1 and (
            self.llm.settings.google_genai_api_keys
            or self.llm.settings.opencode_go_api_key
            or self.llm.settings.openrouter_api_key
        ):
            try:
                chunk_strs = []
                for r in candidates:
                    tm = datetime.fromtimestamp(float(r.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if r.get("ts") else ""
                    prefix = f"[#{r['ref_id']} {tm}]" if r["kind"] == "msg" else f"[{r['kind']} #{r['ref_id']}]"
                    chunk_strs.append(f"{prefix} {r.get('author','')}: {r.get('text','')}")
                fb_vm: list[str] = []
                allow_nsfw_vm = False
                try:
                    c_row = await self.db.get_chat(chat_id) or {}
                    allow_nsfw_vm = bool(c_row.get("allow_nsfw", 0))
                    a_m = c_row.get("aux_model_override") or await self.db.get_setting("aux_model", self.llm.settings.default_aux_model)
                    m_m = c_row.get("model_override") or await self.db.get_setting("chat_model", self.llm.settings.default_chat_model)
                    for x in (a_m, m_m):
                        if x and x not in fb_vm:
                            fb_vm.append(str(x))
                except Exception:
                    pass
                scored, _ = await self.llm.score_chat_chunks(
                    chunk_strs, q, model="gemini-decision-2", batch_size=12, fallback_models=fb_vm, allow_nsfw=allow_nsfw_vm
                )
                for c_idx, prob in scored:
                    decision_probs[int(candidates[c_idx]["id"])] = prob
                candidates.sort(
                    key=lambda r: (decision_probs.get(int(r["id"]), 0.0) * 0.75 + rrf_scores.get(int(r["id"]), 0.0) * 10.0),
                    reverse=True,
                )
                reranked = True
            except Exception as e:
                log.debug("Decision rerank skipped: %s", e)

        hits = []
        for r in candidates[:limit]:
            vid = int(r["id"])
            tm = datetime.fromtimestamp(float(r.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if r.get("ts") else ""
            hits.append({
                "kind": r["kind"],
                "ref_id": int(r["ref_id"]),
                "thread_id": int(r.get("thread_id") or 0),
                "date_local": tm,
                "author": r.get("author") or "",
                "text": (r.get("text") or "")[:360],
                "cosine": round(cos_scores.get(vid, 0.0), 4),
                "decision_p": round(decision_probs.get(vid, 0.0), 4) if reranked else None,
            })

        ms_total = int((time.monotonic() - t0) * 1000)
        emit_event(
            "vector_search",
            chat_id=int(chat_id),
            ok=True,
            echo_info=False,
            data={
                "query": q[:240],
                "kinds": kinds or ["all"],
                "thread_id": thread_id,
                "bm25": len(bm25_rows),
                "vec": len(vec_rows),
                "reranked": reranked,
                "hits_count": len(hits),
                "top_hits": [
                    {
                        "kind": h["kind"],
                        "ref_id": h["ref_id"],
                        "cosine": h["cosine"],
                        "decision_p": h["decision_p"],
                        "text": str(h["text"] or "")[:100],
                    }
                    for h in hits[:6]
                ],
                "ms": ms_total,
            },
        )
        return {
            "hits": hits,
            "meta": {
                "ms": ms_total,
                "bm25": len(bm25_rows),
                "vec": len(vec_rows),
                "reranked": reranked,
            },
        }
