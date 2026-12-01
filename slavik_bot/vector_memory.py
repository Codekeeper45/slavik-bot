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

log = logging.getLogger("slavik.vector")
TZ_LOCAL = timezone(timedelta(hours=5))

EMBED_DIM = 768
MAX_VEC_CANDIDATES_SCAN = 15000


def _vec_to_blob(vec: list[float], dim: int = EMBED_DIM) -> bytes:
    arr = np.asarray(vec[:dim], dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if norm > 1e-8:
        arr = arr / norm
    return arr.astype(np.float16).tobytes()


def _safe_fts_query(query: str) -> str:
    """Convert arbitrary user query into safe FTS5 OR prefix query (never throws syntax errors)."""
    toks = [t for t in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}", (query or "").lower())][:12]
    if not toks:
        return ""
    return " OR ".join(f'"{t}"*' for t in toks)


class HybridVectorMemory:
    """Unified per-chat hybrid search across chat messages, canonical MemoryEngine items, and media_vault."""

    def __init__(self, db: Database, llm: LLMClient):
        self.db = db
        self.llm = llm
        self._index_lock = asyncio.Lock()

    async def index_items(
        self,
        items: list[dict[str, Any]],
        *,
        compute_embeddings: bool = True,
    ) -> int:
        """Index a batch of items: {chat_id, thread_id, kind, ref_id, ts, author, text}.
        Each item is stored in vec_index + vec_fts (FTS5) with L2-normalized float16 embedding."""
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
        for idx, it in enumerate(clean):
            cur = await self.db.conn.execute(
                "SELECT text, author, thread_id, vec FROM vec_index WHERE chat_id = ? AND kind = ? AND ref_id = ?",
                (it["chat_id"], it["kind"], it["ref_id"]),
            )
            ex = await cur.fetchone()
            if ex is not None and str(ex["text"] or "") == it["text"] and ex["vec"] is not None:
                if str(ex["author"] or "") == it["author"] and int(ex["thread_id"] or 0) == it["thread_id"]:
                    skip_upsert.add(idx)
                continue
            need_embed_idx.append(idx)

        blobs: list[Optional[bytes]] = [None] * len(clean)
        if compute_embeddings and need_embed_idx and self.llm.settings.opencode_go_api_key:
            # Embed only new/changed items in batches of 32
            for i in range(0, len(need_embed_idx), 32):
                sub_idxs = need_embed_idx[i : i + 32]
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
        async with self._index_lock:
            if self.db.conn is None:
                return 0
            for idx, (it, blob) in enumerate(zip(clean, blobs)):
                if idx in skip_upsert:
                    continue
                vid = await self.db.upsert_vec_item(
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
            if self.db.conn is not None:
                await self.db.conn.commit()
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
    ) -> None:
        body = f"{text or ''} {media_desc or ''}".strip()
        if len(body) < 4:
            # Purge any prior indexed text when a message is edited down to a short token like "ok"
            await self.db._delete_vec_by_query(
                "chat_id = ? AND kind = 'msg' AND ref_id = ?", [int(chat_id), int(msg_id)], commit=True
            )
            return
        await self.index_items([{
            "chat_id": chat_id,
            "thread_id": thread_id,
            "kind": "msg",
            "ref_id": msg_id,
            "ts": ts or time.time(),
            "author": author,
            "text": body,
        }])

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
                cur_m = await self.db.conn.execute(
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
    ) -> None:
        if not item_id or not (statement or "").strip():
            return
        await self.index_items([{
            "chat_id": int(chat_id),
            "thread_id": 0,
            "kind": "memory_item",
            "ref_id": int(item_id),
            "ts": float(authored_at or time.time()),
            "author": f"{family}/{kind}",
            "text": f"{statement} {associative_cues}".strip(),
        }])

    async def delete_memory_items(self, item_ids: list[int]) -> None:
        ids = [int(x) for x in item_ids if int(x) > 0]
        if not ids or self.db.conn is None:
            return
        ph = ",".join("?" for _ in ids)
        await self.db._delete_vec_by_query(f"kind = 'memory_item' AND ref_id IN ({ph})", ids, commit=True)

    async def semantic_search_memory_items(
        self,
        scope_chat_ids: list[int],
        query: str,
        *,
        eligible_ids: Optional[set[int]] = None,
        limit: int = 16,
    ) -> list[tuple[int, float]]:
        """Fast multi-scope semantic vector similarity over canonical `memory_items` (0 LLM rerank)."""
        q = (query or "").strip()
        if not q or not scope_chat_ids or not self.llm.settings.opencode_go_api_key or self.db.conn is None:
            return []
        try:
            q_vecs = await self.llm.embed_texts([q], dimensions=EMBED_DIM)
            if not q_vecs or not q_vecs[0]:
                return []
            qv = np.asarray(q_vecs[0][:EMBED_DIM], dtype=np.float32)
            qn = float(np.linalg.norm(qv))
            if qn <= 1e-8:
                return []
            qv = qv / qn
            ph = ",".join("?" for _ in scope_chat_ids)
            cur = await self.db.conn.execute(
                f"SELECT ref_id, vec FROM vec_index WHERE kind = 'memory_item' AND chat_id IN ({ph}) AND vec IS NOT NULL",
                [int(x) for x in scope_chat_ids],
            )
            rows = await cur.fetchall()
            valid = [
                (int(r["ref_id"]), r["vec"])
                for r in rows
                if r["vec"] and len(r["vec"]) == EMBED_DIM * 2 and (eligible_ids is None or int(r["ref_id"]) in eligible_ids)
            ]
            if not valid:
                return []
            mat = np.frombuffer(b"".join(v for _, v in valid), dtype=np.float16).reshape(len(valid), EMBED_DIM).astype(np.float32)
            sims = mat @ qv
            top_k = min(limit, len(valid))
            top_idx = np.argpartition(sims, -top_k)[-top_k:]
            top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
            return [(valid[int(i)][0], float(sims[int(i)])) for i in top_idx if float(sims[int(i)]) > 0.25]
        except Exception as e:
            log.debug("semantic_search_memory_items skipped: %s", e)
            return []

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

        # 2. Dense vector leg via gemini-embedding-2 (strictly chat_id scoped)
        vec_rows: list[tuple[dict[str, Any], float]] = []
        if self.llm.settings.opencode_go_api_key:
            try:
                q_vecs = await self.llm.embed_texts([q], dimensions=EMBED_DIM)
                if q_vecs and q_vecs[0]:
                    qv = np.asarray(q_vecs[0][:EMBED_DIM], dtype=np.float32)
                    qn = float(np.linalg.norm(qv))
                    if qn > 1e-8:
                        qv = qv / qn
                        cand_rows = await self.db.load_vec_candidates(
                            chat_id, kinds=kinds, thread_id=thread_id,
                            start_ts=start_ts, end_ts=end_ts, limit=MAX_VEC_CANDIDATES_SCAN,
                        )
                        valid_rows = [r for r in cand_rows if r.get("vec") and len(r["vec"]) == EMBED_DIM * 2]
                        if valid_rows:
                            mat = np.frombuffer(b"".join(r["vec"] for r in valid_rows), dtype=np.float16).reshape(len(valid_rows), EMBED_DIM).astype(np.float32)
                            sims = mat @ qv
                            top_k = min(40, len(valid_rows))
                            top_idx = np.argpartition(sims, -top_k)[-top_k:]
                            top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
                            for idx in top_idx:
                                vec_rows.append((valid_rows[int(idx)], float(sims[int(idx)])))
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
            return {"hits": [], "meta": {"ms": int((time.monotonic() - t0) * 1000), "bm25": 0, "vec": 0, "reranked": False}}

        ranked_ids = sorted(rrf_scores, key=lambda i: rrf_scores[i], reverse=True)[:24]
        candidates = [by_id[i] for i in ranked_ids]

        # 4. Calibrated reranking with gemini-decision-1!
        reranked = False
        decision_probs: dict[int, float] = {}
        if use_rerank and len(candidates) > 1 and self.llm.settings.opencode_go_api_key:
            try:
                chunk_strs = []
                for r in candidates:
                    tm = datetime.fromtimestamp(float(r.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if r.get("ts") else ""
                    prefix = f"[#{r['ref_id']} {tm}]" if r["kind"] == "msg" else f"[{r['kind']} #{r['ref_id']}]"
                    chunk_strs.append(f"{prefix} {r.get('author','')}: {r.get('text','')}")
                fb_vm: list[str] = []
                try:
                    c_row = await self.db.get_chat(chat_id) or {}
                    a_m = c_row.get("aux_model_override") or await self.db.get_setting("aux_model", self.llm.settings.default_aux_model)
                    m_m = c_row.get("model_override") or await self.db.get_setting("chat_model", self.llm.settings.default_chat_model)
                    for x in (a_m, m_m):
                        if x and x not in fb_vm:
                            fb_vm.append(str(x))
                except Exception:
                    pass
                scored, _ = await self.llm.score_chat_chunks(
                    chunk_strs, q, model="gemini-decision-1", batch_size=12, fallback_models=fb_vm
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

        return {
            "hits": hits,
            "meta": {
                "ms": int((time.monotonic() - t0) * 1000),
                "bm25": len(bm25_rows),
                "vec": len(vec_rows),
                "reranked": reranked,
            },
        }
