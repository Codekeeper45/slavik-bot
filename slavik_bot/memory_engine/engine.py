"""Single-Authority Cognitive Memory 3.0 Engine (L0–L3 + System 1 + System 2 + Graph + Policy).

All memory reads/writes/edits/supersedes/forgets from the bot, commands, tools, and Admin Panel 2.0
MUST pass through `MemoryEngine` — zero shadow copies, zero drift.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from .equations import (
    AuthorityTier,
    EDGE_WEIGHTS,
    GraphEdge,
    GraphHit,
    SlotCandidate,
    admit_candidate,
    assign_tier,
    beta_evidence_score,
    bounded_max_path_beam,
    compute_chat_overlap,
    compute_heat,
    conformal_p_value,
    next_situation_stage,
    rrf_rank_key,
    select_slot_winner,
)
from .local_dense import LocalStaticDenseIndex
from .schema import MEMORY3_DDL

log = logging.getLogger("slavik.memory3")

_TOKEN_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}")
_DEFAULT_POLICY: dict[str, Any] = {
    "mode": "pro",  # legacy | lite | pro | ultra
    "l1_char_budget": 1200,
    "l2_char_budget": 700,
    "l3_portrait_char_budget": 550,
    "l3_culture_char_budget": 1100,
    "l2_index_char_budget": 1200,
    "open_loops_char_budget": 350,
    "alpha": 0.005,
    "system1_deadline_ms": 50,
    "snapshot_interval_hours": 6,
    "enable_graph": False,
    "enable_local_dense": False,
    # Strided 50-message dialogue sliding window (KV-cache friendly!)
    "dialogue_window_size": 50,
    "dialogue_window_stride": 16,
    "dialogue_window_char_budget": 42000,
    # Overlap-gated cross-chat federation (strictly non-DM, bilateral, non-transitive)
    "federation_mode": "auto_overlap",  # isolated | manual_only | auto_overlap
    "federation_min_shared": 3,
    "federation_min_active_each": 3,
    "federation_min_overlap": 0.50,
    "federation_min_jaccard": 0.15,
    "federation_window_days": 60,
    "federation_max_peers": 6,
}

# Representative Russian & mixed held-out null queries for Eq. 1 conformal calibration (M=999 derived deterministically)
_NULL_QUERY_SEED_PHRASES: tuple[str, ...] = (
    "квазар небула телескоп",
    "антарктида пингвин ледник",
    "гидропоника орхидея теплица",
    "синхрофазотрон ускоритель мюон",
    "рецепт баклажаны пармезан",
    "мадагаскар баобаб саванна",
    "виолончель арпеджио партитура",
    "палеонтология аммонит юрский",
    "карбюратор жиклёр цилиндр",
    "оригами журавлик бумага",
    "фьорды норвегия паром",
    "керамика глазурь обжиг",
    "астролябия секстант навигация",
    "типографика кернинг лигатура",
    "спектроскопия дифракция призма",
    "микология лисички опята",
    "эсперанто грамматика словарь",
    "каллиграфия тушь перо",
    "гляциология морена фирн",
    "аэродинамика закрылки элерон",
    "нумизматика тетрадрахма монета",
    "пчеловодство прополис соты",
    "аквариумистика фильтр креветки",
    "спелеология сталактит пещера",
    "витраж свинец пайка",
    "альпинизм карабин страховка",
    "бонсай фикус обрезка",
    "термодинамика энтропия энтальпия",
    "кристаллография решётка симметрия",
    "тектоника литосфера субдукция",
)


def _norm_alias(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower().replace("ё", "е").lstrip("@"))


def _scope_token(chat_id: int) -> str:
    cid = int(chat_id)
    return f"scope_chat_{abs(cid)}_{'n' if cid < 0 else 'p'}"


def _fts_content_terms(query: str, max_terms: int = 10) -> list[str]:
    low = (query or "").lower().replace("ё", "е")
    toks = _TOKEN_RE.findall(low)
    seen: list[str] = []
    for t in toks:
        if len(t) < 2 or t in seen:
            continue
        seen.append(t)
        if len(seen) >= max_terms:
            break
    return seen


def _build_scoped_fts_match(chat_id: int, query: str) -> str:
    return _build_multi_scope_fts_match([int(chat_id)], query)


def _build_multi_scope_fts_match(chat_ids: Sequence[int], query: str) -> str:
    terms = _fts_content_terms(query)
    if not terms:
        return ""
    uniq_scopes = list(dict.fromkeys(_scope_token(int(c)) for c in chat_ids))
    if not uniq_scopes:
        return ""
    scope_expr = (
        f"scope:{uniq_scopes[0]}"
        if len(uniq_scopes) == 1
        else f"scope:({' OR '.join(uniq_scopes)})"
    )
    or_terms = " OR ".join(f'"{t}"*' for t in terms)
    return f"{scope_expr} AND ({or_terms})"


class VersionConflictError(RuntimeError):
    """Raised when optimistic concurrency `expected_version` fails (mapped to HTTP 409 Conflict)."""

    def __init__(self, message: str, *, current_item: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.current_item = current_item or {}


@dataclass
class System1Result:
    chat_id: int
    query: str
    mode: str
    elapsed_ms: float
    timed_out: bool = False
    facts_situations: list[dict[str, Any]] = field(default_factory=list)
    portraits: list[dict[str, Any]] = field(default_factory=list)
    open_loops: list[dict[str, Any]] = field(default_factory=list)
    graph_pointers: list[dict[str, Any]] = field(default_factory=list)
    stable_world_block: str = ""
    rendered_dynamic_block: str = ""
    trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "query": self.query,
            "mode": self.mode,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "timed_out": self.timed_out,
            "counts": {
                "facts_situations": len(self.facts_situations),
                "portraits": len(self.portraits),
                "open_loops": len(self.open_loops),
                "graph_pointers": len(self.graph_pointers),
            },
            "facts_situations": self.facts_situations,
            "portraits": self.portraits,
            "open_loops": self.open_loops,
            "graph_pointers": self.graph_pointers,
            "trace": self.trace,
        }


class MemoryEngine:
    """Single-Authority Cognitive Memory 3.0 engine over Slavik's existing SQLite database."""

    def __init__(self, db: Any, *, local_dense: Optional[LocalStaticDenseIndex] = None) -> None:
        self.db = db
        self.local_dense = local_dense or LocalStaticDenseIndex()
        self._corpus_revs: dict[int, int] = {}
        self._null_cache: dict[tuple[str, str], tuple[int, list[float]]] = {}
        self._schema_ready = False

    @property
    def conn(self):
        return self.db.conn

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self.db._write_lock:
            await self.conn.executescript(MEMORY3_DDL)
            # Safe idempotent migration for pre-federation memory_items tables
            cur_cols = await self.conn.execute("PRAGMA table_info(memory_items)")
            cols = {str(r["name"]) for r in await cur_cols.fetchall()}
            if "origin_chat_id" not in cols:
                await self.conn.execute(
                    "ALTER TABLE memory_items ADD COLUMN origin_chat_id INTEGER NOT NULL DEFAULT 0"
                )
                await self.conn.execute(
                    "UPDATE memory_items SET origin_chat_id = scope_chat_id WHERE origin_chat_id = 0"
                )
            if "share_scope" not in cols:
                await self.conn.execute(
                    "ALTER TABLE memory_items ADD COLUMN share_scope TEXT NOT NULL DEFAULT 'federated'"
                )
            await self.conn.commit()
        self._schema_ready = True

    def _bump_corpus_rev(self, chat_id: int) -> int:
        cid = int(chat_id)
        rev = self._corpus_revs.get(cid, 0) + 1
        self._corpus_revs[cid] = rev
        self.local_dense.invalidate_chat(cid)
        return rev

    # ==========================================================================
    # Policy (Inheritable: global scope=0 -> per-chat override)
    # ==========================================================================

    async def get_effective_policy(self, chat_id: int) -> dict[str, Any]:
        await self.ensure_schema()
        eff = dict(_DEFAULT_POLICY)
        sources: dict[str, str] = {k: "default" for k in _DEFAULT_POLICY}
        for scope, lbl in ((0, "global"), (int(chat_id), f"chat:{int(chat_id)}")):
            if scope == int(chat_id) and int(chat_id) == 0 and lbl != "global":
                continue
            cur = await self.conn.execute(
                "SELECT mode, config_json, policy_ver, updated_at FROM memory_policy WHERE scope_chat_id = ?",
                (scope,),
            )
            row = await cur.fetchone()
            if not row:
                continue
            if row["mode"]:
                eff["mode"] = str(row["mode"])
                sources["mode"] = lbl
            try:
                cfg = json.loads(row["config_json"] or "{}")
            except Exception:
                cfg = {}
            for k, v in cfg.items():
                if k in _DEFAULT_POLICY:
                    eff[k] = v
                    sources[k] = lbl
        # Derive graph/dense defaults cleanly from mode unless explicitly overridden
        if eff["mode"] == "ultra":
            if sources.get("enable_graph") == "default":
                eff["enable_graph"] = True
            if sources.get("enable_local_dense") == "default":
                eff["enable_local_dense"] = True
        elif eff["mode"] in ("lite", "legacy"):
            eff["enable_graph"] = False
            eff["enable_local_dense"] = False
        return {"effective": eff, "sources": sources, "scope_chat_id": int(chat_id)}

    async def set_policy(self, scope_chat_id: int, *, mode: Optional[str] = None, patch: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        await self.ensure_schema()
        now = time.time()
        async with self.db._write_lock:
            cur = await self.conn.execute(
                "SELECT mode, config_json, policy_ver FROM memory_policy WHERE scope_chat_id = ?",
                (int(scope_chat_id),),
            )
            row = await cur.fetchone()
            cur_mode = (row["mode"] if row else "pro") or "pro"
            cur_cfg = json.loads(row["config_json"] or "{}") if row else {}
            ver = (int(row["policy_ver"]) + 1) if row else 1
            if mode is not None:
                if mode not in ("legacy", "lite", "pro", "ultra"):
                    raise ValueError(f"Invalid memory mode: {mode}")
                cur_mode = mode
            if patch:
                for k, v in patch.items():
                    if k in _DEFAULT_POLICY and k != "mode":
                        cur_cfg[k] = v
            await self.conn.execute(
                """INSERT INTO memory_policy(scope_chat_id, mode, config_json, policy_ver, updated_at)
                   VALUES(?, ?, ?, ?, ?)
                   ON CONFLICT(scope_chat_id) DO UPDATE SET
                     mode=excluded.mode, config_json=excluded.config_json,
                     policy_ver=excluded.policy_ver, updated_at=excluded.updated_at""",
                (int(scope_chat_id), cur_mode, json.dumps(cur_cfg, ensure_ascii=False), ver, now),
            )
            await self.conn.commit()
        return await self.get_effective_policy(int(scope_chat_id))

    # ==========================================================================
    # Core Canonical Writes, Eq. 4 Authority Lattice & Atomic Supersession
    # ==========================================================================

    async def _sync_fts_row(self, item_id: int) -> None:
        """Keep `memory_fts_v3` strictly synchronized with active `memory_items` (called inside write lock)."""
        await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
        cur = await self.conn.execute("SELECT * FROM memory_items WHERE id = ?", (int(item_id),))
        row = await cur.fetchone()
        if not row or row["status"] not in ("active", "cooling"):
            return
        cid = int(row["scope_chat_id"] or 0)
        # Collect entity aliases associated with item's people
        aliases_parts: list[str] = []
        if row["subject_user_id"]:
            c_al = await self.conn.execute(
                "SELECT display, alias_norm FROM entity_aliases WHERE chat_id = ? AND user_id = ? AND (valid_to IS NULL OR valid_to > ?)",
                (cid, int(row["subject_user_id"]), time.time()),
            )
            for ar in await c_al.fetchall():
                aliases_parts.append(str(ar["display"] or ar["alias_norm"] or ""))
        if row["family"] == "situation":
            c_sd = await self.conn.execute("SELECT title FROM situation_details WHERE item_version_id = ?", (int(item_id),))
            sd = await c_sd.fetchone()
            if sd and sd["title"]:
                aliases_parts.append(str(sd["title"]))
        elif row["family"] == "portrait":
            c_pd = await self.conn.execute("SELECT display_name, username FROM portrait_details WHERE item_version_id = ?", (int(item_id),))
            pd = await c_pd.fetchone()
            if pd:
                aliases_parts.extend([str(pd["display_name"] or ""), str(pd["username"] or "")])
        alias_str = " ".join(p for p in aliases_parts if p).strip()
        await self.conn.execute(
            "INSERT INTO memory_fts_v3(scope, entity_aliases, body, associative_cues, item_id) VALUES(?, ?, ?, ?, ?)",
            (
                _scope_token(cid),
                alias_str,
                str(row["statement"] or ""),
                str(row["associative_cues"] or ""),
                int(item_id),
            ),
        )

    async def upsert_memory_item(
        self,
        *,
        chat_id: int,
        family: str,
        statement: str,
        kind: str = "fact",
        subject_user_id: int = 0,
        speaker_user_id: int = 0,
        mentioned_user_ids: Sequence[int] = (),
        slot_key: str = "",
        associative_cues: Sequence[str] = (),
        provenance: str = "inferred",
        authority_tier: int = int(AuthorityTier.INFERRED_OR_JOKE),
        salience: int = 5,
        pinned: bool = False,
        authored_at: Optional[float] = None,
        valid_from: Optional[float] = None,
        source_msg_id: int = 0,
        source_event_key: str = "",
        snippet: str = "",
        title: str = "",
        portrait_meta: Optional[dict[str, Any]] = None,
        parent_version_ids: Sequence[int] = (),
        legacy_ref: Optional[str] = None,
        expected_version: Optional[int] = None,
        origin_chat_id: Optional[int] = None,
        share_scope: str = "federated",
    ) -> dict[str, Any]:
        """Single-authority write with Eq. 4 authority/slot protection & atomic supersession."""
        await self.ensure_schema()
        now = time.time()
        eff_authored = float(authored_at if authored_at is not None else now)
        eff_valid_from = float(valid_from if valid_from is not None else eff_authored)
        cid = int(chat_id)
        sub_uid = int(subject_user_id or 0)
        spk_uid = int(speaker_user_id or 0)
        a_tier = max(0, min(4, int(authority_tier)))
        # Multi-speaker attribution guard: self authority (2/3) ONLY applies when speaker == subject!
        if a_tier in (2, 3) and sub_uid > 0 and spk_uid > 0 and spk_uid != sub_uid:
            a_tier = int(AuthorityTier.PEER_ASSERTION)
            if provenance in ("self_confirmed", "self_asserted"):
                provenance = "peer_report"

        # Deduplicate up to 8 cue phrases
        clean_cues = " | ".join(list(dict.fromkeys(str(c).strip()[:64] for c in associative_cues if str(c).strip()))[:8])
        ev_key = source_event_key or (
            f"msg:{cid}:{source_msg_id}:{spk_uid}" if source_msg_id else f"ev:{uuid.uuid4().hex[:12]}"
        )

        async with self.db._write_lock:
            # Privacy fence check INSIDE write transaction: refuse writing pre-cutoff data for erased users!
            check_uids = {u for u in [sub_uid, spk_uid, *(int(x) for x in mentioned_user_ids)] if u > 0}
            for u in check_uids:
                cur_f = await self.conn.execute(
                    "SELECT MAX(cutoff_ts) AS mx FROM memory_erasure_fences WHERE user_id = ? AND chat_id IN (0, ?)",
                    (u, cid),
                )
                frow = await cur_f.fetchone()
                if frow and frow["mx"] is not None and eff_authored <= float(frow["mx"]):
                    return {"ok": False, "rejected": "erasure_fence", "user_id": u}

            if legacy_ref:
                cur_lg = await self.conn.execute("SELECT id, version_num, status FROM memory_items WHERE legacy_ref = ?", (legacy_ref,))
                ex_lg = await cur_lg.fetchone()
                if ex_lg:
                    return {"ok": True, "id": int(ex_lg["id"]), "version_num": int(ex_lg["version_num"]), "deduped": True}

            # Slot conflict & Eq. 4 authority resolution (atomic inside write lock!)
            incumbent = None
            if slot_key:
                cur_inc = await self.conn.execute(
                    "SELECT * FROM memory_items WHERE scope_chat_id = ? AND subject_user_id = ? AND slot_key = ? AND status = 'active' LIMIT 1",
                    (cid, sub_uid, slot_key),
                )
                incumbent = await cur_inc.fetchone()
                if incumbent is not None:
                    if expected_version is not None and int(incumbent["version_num"]) != int(expected_version):
                        raise VersionConflictError(
                            f"stale_ref: expected version {expected_version}, got {incumbent['version_num']}",
                            current_item=dict(incumbent),
                        )
                    # Count deduplicated evidence for incumbent at its tier
                    c_ev = await self.conn.execute(
                        "SELECT SUM(CASE WHEN polarity > 0 THEN 1 ELSE 0 END) AS p, SUM(CASE WHEN polarity < 0 THEN 1 ELSE 0 END) AS n "
                        "FROM memory_evidence WHERE item_version_id = ? AND authority_tier = ?",
                        (int(incumbent["id"]), int(incumbent["authority_tier"])),
                    )
                    ev_row = await c_ev.fetchone()
                    inc_cand = SlotCandidate(
                        version_id=int(incumbent["id"]),
                        authority_tier=int(incumbent["authority_tier"]),
                        t_effective=float(incumbent["valid_from"]),
                        o_source=int(incumbent["id"]),
                        n_pos=max(1, int((ev_row["p"] if ev_row else 1) or 1)),
                        n_neg=int((ev_row["n"] if ev_row else 0) or 0),
                    )
                    new_cand = SlotCandidate(
                        version_id=int(incumbent["id"]) + 1,
                        authority_tier=a_tier,
                        t_effective=eff_valid_from,
                        o_source=int(source_msg_id or 0) or (int(incumbent["id"]) + 1),
                        n_pos=1,
                        n_neg=0,
                    )
                    winner = select_slot_winner([inc_cand, new_cand])
                    if winner is not None and winner.version_id == inc_cand.version_id:
                        # New claim loses Eq. 4 (e.g. joke or peer cannot overwrite self_confirmed!): store as shadow!
                        status_new = "shadow"
                        series_id = str(incumbent["series_id"])
                        ver_num = int(incumbent["version_num"]) + 1
                    else:
                        status_new = "active"
                        series_id = str(incumbent["series_id"])
                        ver_num = int(incumbent["version_num"]) + 1
                else:
                    status_new = "active"
                    series_id = f"{family}:{cid}:{sub_uid}:{slot_key}"
                    ver_num = 1
            else:
                status_new = "active"
                series_id = f"{family}:{cid}:{uuid.uuid4().hex[:10]}"
                ver_num = 1

            _, _, _, conf_val = beta_evidence_score(a_tier, 1, 0)

            # If replacing incumbent actively, supersede incumbent FIRST so partial unique slot index stays clean!
            if incumbent is not None and status_new == "active":
                await self.conn.execute(
                    "UPDATE memory_items SET status = 'superseded', valid_to = ?, modified_at = ? WHERE id = ?",
                    (eff_valid_from, now, int(incumbent["id"])),
                )
                await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(incumbent["id"]),))

            eff_origin_cid = int(origin_chat_id) if origin_chat_id is not None else cid
            eff_share_scope = "local" if (str(share_scope or "").lower() == "local" or cid > 0) else "federated"

            cur_ins = await self.conn.execute(
                """INSERT INTO memory_items(
                     series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope, family, kind, subject_user_id, slot_key,
                     statement, associative_cues, provenance, authority_tier, status, superseded_by_id,
                     confidence, salience, pinned, authored_at, valid_from, valid_to, recorded_at,
                     modified_at, last_confirmed_at, last_verified_use_at, verified_use_count, version_num, legacy_ref
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,NULL,?,?,?,?,0,?,?)""",
                (
                    series_id, cid, eff_origin_cid, ("global" if cid == 0 else "chat"), eff_share_scope,
                    family, kind, sub_uid, slot_key,
                    statement.strip()[:1200], clean_cues, provenance, a_tier, status_new,
                    round(conf_val, 4), max(1, min(10, int(salience))), 1 if pinned else 0,
                    eff_authored, eff_valid_from, now, now, now, eff_authored, ver_num, legacy_ref,
                ),
            )
            new_id = int(cur_ins.lastrowid or 0)

            if incumbent is not None and status_new == "active":
                await self.conn.execute(
                    "UPDATE memory_items SET superseded_by_id = ? WHERE id = ?",
                    (new_id, int(incumbent["id"])),
                )
                # Link same_series edge automatically (zero LLM!)
                await self.conn.execute(
                    """INSERT OR IGNORE INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, created_at)
                       VALUES(?, ?, ?, 'same_series', 'directed', ?, 'slot_supersession', ?)""",
                    (cid, new_id, int(incumbent["id"]), EDGE_WEIGHTS["same_series"], now),
                )

            # Record evidence
            await self.conn.execute(
                """INSERT OR IGNORE INTO memory_evidence(
                     item_version_id, chat_id, msg_id, content_rev, speaker_user_id, polarity, authority_tier, source_event_key, snippet, created_at
                   ) VALUES(?, ?, ?, 1, ?, 1, ?, ?, ?, ?)""",
                (new_id, cid, int(source_msg_id or 0), spk_uid, a_tier, ev_key, (snippet or statement)[:240], now),
            )

            # Record multi-speaker people roles for full forget_me safety
            if sub_uid > 0:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'subject')",
                    (new_id, sub_uid),
                )
            if spk_uid > 0:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'speaker')",
                    (new_id, spk_uid),
                )
            for muid in mentioned_user_ids:
                if int(muid) > 0:
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'mentioned')",
                        (new_id, int(muid)),
                    )

            # Typed detail rows
            if family == "situation":
                await self.conn.execute(
                    """INSERT OR REPLACE INTO situation_details(item_version_id, title, stage, heat, last_obs_at, last_use_at, open_topic_key)
                       VALUES(?, ?, 'active', 1.0, ?, ?, ?)""",
                    (new_id, (title or statement[:80]).strip()[:120], eff_authored, eff_authored, slot_key),
                )
            elif family == "portrait" and portrait_meta:
                await self.conn.execute(
                    """INSERT OR REPLACE INTO portrait_details(item_version_id, display_name, username, respect, trust, friction, debate_style, dynamic_note)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        new_id,
                        str(portrait_meta.get("display_name") or "")[:80],
                        str(portrait_meta.get("username") or "").lstrip("@")[:64],
                        max(-10, min(10, int(portrait_meta.get("respect") or 0))),
                        max(-10, min(10, int(portrait_meta.get("trust") or 0))),
                        max(0, min(10, int(portrait_meta.get("friction") or 0))),
                        str(portrait_meta.get("debate_style") or "")[:200],
                        str(portrait_meta.get("dynamic_note") or "")[:240],
                    ),
                )

            # Bidirectional derivations + zero-LLM explicit_reference edges
            for pid in parent_version_ids:
                pid_i = int(pid)
                if pid_i > 0 and pid_i != new_id:
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO memory_derivations(parent_version_id, derived_version_id, kind, created_at) VALUES(?, ?, 'derived_from', ?)",
                        (pid_i, new_id, now),
                    )
                    await self.conn.execute(
                        """INSERT OR IGNORE INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, created_at)
                           VALUES(?, ?, ?, 'explicit_reference', 'directed', ?, 'derivation', ?)""",
                        (cid, new_id, pid_i, EDGE_WEIGHTS["explicit_reference"], now),
                    )
                    await self.conn.execute(
                        """INSERT OR IGNORE INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, created_at)
                           VALUES(?, ?, ?, 'verified_relation', 'directed', ?, 'derivation_fwd', ?)""",
                        (cid, pid_i, new_id, EDGE_WEIGHTS["verified_relation"], now),
                    )

            await self._sync_fts_row(new_id)
            await self.conn.commit()
            self._bump_corpus_rev(cid)

        return {
            "ok": True,
            "id": new_id,
            "series_id": series_id,
            "version_num": ver_num,
            "status": status_new,
            "authority_tier": a_tier,
            "superseded_id": int(incumbent["id"]) if (incumbent is not None and status_new == "active") else None,
        }

    async def change_item(
        self,
        *,
        item_id: int,
        op: str,
        expected_version: Optional[int] = None,
        statement: str = "",
        associative_cues: Optional[Sequence[str]] = None,
        source_msg_id: int = 0,
        actor_user_id: int = 0,
        authority_tier: int = int(AuthorityTier.ADMIN_POLICY),
        reason: str = "",
        expected_chat_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Exact-version mutation (`pin`, `unpin`, `supersede`, `archive`) with 409 Conflict & scope/authority guards."""
        await self.ensure_schema()
        now = time.time()
        op_l = str(op or "").strip().lower()
        async with self.db._write_lock:
            cur = await self.conn.execute("SELECT * FROM memory_items WHERE id = ?", (int(item_id),))
            row = await cur.fetchone()
            if not row:
                raise KeyError(f"Memory item #{item_id} not found")
            if str(row["status"]) in ("erased", "quarantined"):
                raise KeyError(f"Memory item #{item_id} unavailable")
            cid = int(row["scope_chat_id"])
            # Reject fenced/erased items BEFORE expected_version check so stale 409 never leaks erased text!
            cur_f = await self.conn.execute(
                """SELECT 1 FROM memory_item_people p
                   JOIN memory_erasure_fences f ON f.user_id = p.user_id AND f.chat_id IN (0, ?)
                   WHERE p.item_version_id = ? AND ? <= f.cutoff_ts LIMIT 1""",
                (cid, int(item_id), float(row["authored_at"])),
            )
            if await cur_f.fetchone():
                raise KeyError(f"Memory item #{item_id} unavailable (erased)")
            if expected_chat_id is not None and cid != int(expected_chat_id):
                raise PermissionError(f"Cross-chat mutation blocked: item #{item_id} belongs to chat {cid}")
            sub_uid = int(row["subject_user_id"] or 0)
            eff_tier = int(authority_tier)
            if eff_tier in (2, 3) and sub_uid > 0 and int(actor_user_id or 0) > 0 and int(actor_user_id) != sub_uid:
                eff_tier = int(AuthorityTier.PEER_ASSERTION)
            if eff_tier < int(row["authority_tier"]) and eff_tier < int(AuthorityTier.ADMIN_POLICY):
                raise PermissionError(
                    f"Authority tier {eff_tier} cannot mutate item #{item_id} (tier {row['authority_tier']})"
                )
            if expected_version is not None and int(row["version_num"]) != int(expected_version):
                raise VersionConflictError(
                    f"stale_ref: expected version {expected_version}, got {row['version_num']}",
                    current_item=dict(row),
                )
            if op_l in ("pin", "unpin"):
                new_pin = 1 if op_l == "pin" else 0
                new_ver = int(row["version_num"]) + 1
                await self.conn.execute(
                    "UPDATE memory_items SET pinned = ?, version_num = ?, modified_at = ? WHERE id = ?",
                    (new_pin, new_ver, now, int(item_id)),
                )
                await self.conn.commit()
                self._bump_corpus_rev(cid)
                return {"ok": True, "id": int(item_id), "pinned": bool(new_pin), "version_num": new_ver}
            if op_l == "archive":
                new_ver = int(row["version_num"]) + 1
                await self.conn.execute(
                    "UPDATE memory_items SET status = 'archived', version_num = ?, modified_at = ? WHERE id = ?",
                    (new_ver, now, int(item_id)),
                )
                await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
                if row["family"] == "situation":
                    await self.conn.execute("UPDATE situation_details SET stage = 'archived' WHERE item_version_id = ?", (int(item_id),))
                await self.conn.commit()
                self._bump_corpus_rev(cid)
                return {"ok": True, "id": int(item_id), "status": "archived", "version_num": new_ver}
            if op_l != "supersede":
                raise ValueError(f"Unsupported op: {op}")
            if not statement.strip():
                raise ValueError("supersede requires non-empty statement")

            # Mark old version superseded & insert exact replacement preserving authored_at unless newer
            new_ver = int(row["version_num"]) + 1
            cues_str = (
                " | ".join(str(c).strip()[:64] for c in associative_cues if str(c).strip())
                if associative_cues is not None
                else str(row["associative_cues"] or "")
            )
            await self.conn.execute(
                "UPDATE memory_items SET status = 'superseded', valid_to = ?, modified_at = ? WHERE id = ?",
                (now, now, int(item_id)),
            )
            await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
            row_origin = int(row["origin_chat_id"]) if "origin_chat_id" in row.keys() and row["origin_chat_id"] else cid
            row_share = str(row["share_scope"]) if "share_scope" in row.keys() and row["share_scope"] else "federated"
            cur_n = await self.conn.execute(
                """INSERT INTO memory_items(
                     series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope, family, kind, subject_user_id, slot_key,
                     statement, associative_cues, provenance, authority_tier, status, superseded_by_id,
                     confidence, salience, pinned, authored_at, valid_from, valid_to, recorded_at,
                     modified_at, last_confirmed_at, last_verified_use_at, verified_use_count, version_num
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,NULL,?,?,?,?,?,?)""",
                (
                    row["series_id"], cid, row_origin, row["visibility_scope"], row_share, row["family"], row["kind"],
                    int(row["subject_user_id"]), row["slot_key"], statement.strip()[:1200], cues_str,
                    "admin_policy" if eff_tier >= 4 else ("self_confirmed" if eff_tier >= 3 else "peer_report"),
                    int(eff_tier), "active", 0.9, int(row["salience"]), int(row["pinned"]),
                    float(row["authored_at"]), now, now, now, now, float(row["last_verified_use_at"]),
                    int(row["verified_use_count"]), new_ver,
                ),
            )
            new_id = int(cur_n.lastrowid or 0)
            await self.conn.execute("UPDATE memory_items SET superseded_by_id = ? WHERE id = ?", (new_id, int(item_id)))
            await self.conn.execute(
                """INSERT OR IGNORE INTO memory_evidence(
                     item_version_id, chat_id, msg_id, content_rev, speaker_user_id, polarity, authority_tier, source_event_key, snippet, created_at
                   ) VALUES(?, ?, ?, 1, ?, 1, ?, ?, ?, ?)""",
                (new_id, cid, int(source_msg_id or 0), int(actor_user_id or 0), int(eff_tier), f"sup:{item_id}->{new_id}", (reason or statement)[:240], now),
            )
            # Copy people linkage & mark downstream derived items as needing refresh
            await self.conn.execute(
                "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) "
                "SELECT ?, user_id, role FROM memory_item_people WHERE item_version_id = ?",
                (new_id, int(item_id)),
            )
            if int(actor_user_id or 0) > 0:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'speaker')",
                    (new_id, int(actor_user_id)),
                )
            cur_der = await self.conn.execute(
                "SELECT derived_version_id FROM memory_derivations WHERE parent_version_id = ?",
                (int(item_id),),
            )
            stale_derived = [int(r["derived_version_id"]) for r in await cur_der.fetchall()]
            await self._sync_fts_row(new_id)
            await self.conn.commit()
            self._bump_corpus_rev(cid)
            return {
                "ok": True,
                "old_id": int(item_id),
                "new_id": new_id,
                "version_num": new_ver,
                "stale_derived_ids": stale_derived,
            }

    # ==========================================================================
    # Eq. 5 — Cross-Chat Overlap Federation & Cache-Preserving 50-Msg Window
    # ==========================================================================

    @staticmethod
    def _canonical_pair(chat_a: int, chat_b: int) -> tuple[int, int]:
        a, b = int(chat_a), int(chat_b)
        return (a, b) if a < b else (b, a)

    async def _get_active_human_sets(
        self,
        *,
        window_days: int = 60,
        min_msgs: int = 2,
        bot_self_id: int = 0,
    ) -> tuple[dict[int, dict[str, Any]], dict[int, set[int]]]:
        """Return (eligible_group_chats_by_id, active_human_user_ids_by_chat).
        Strictly excludes DMs (chat_id > 0 or chat_type == 'dm'), disabled chats, bots, and anonymous admins.
        """
        await self.ensure_schema()
        cur_c = await self.conn.execute(
            "SELECT chat_id, title, chat_type, enabled FROM chats WHERE chat_id < 0 AND COALESCE(chat_type, 'group') != 'dm'"
        )
        chats_meta: dict[int, dict[str, Any]] = {}
        for r in await cur_c.fetchall():
            cid = int(r["chat_id"])
            chats_meta[cid] = {
                "chat_id": cid,
                "title": str(r["title"] or f"chat_{cid}"),
                "chat_type": str(r["chat_type"] or "group"),
                "enabled": bool(r["enabled"]),
            }

        cutoff_ts = time.time() - max(1, int(window_days)) * 86400.0
        active_by_chat: dict[int, set[int]] = {cid: set() for cid in chats_meta}
        cur_m = await self.conn.execute(
            """SELECT chat_id, sender_id, COUNT(*) AS cnt
               FROM messages
               WHERE chat_id < 0 AND is_bot = 0 AND sender_id > 0 AND ts >= ?
               GROUP BY chat_id, sender_id
               HAVING COUNT(*) >= ?""",
            (cutoff_ts, max(1, int(min_msgs))),
        )
        for r in await cur_m.fetchall():
            cid = int(r["chat_id"])
            uid = int(r["sender_id"])
            if bot_self_id and uid == int(bot_self_id):
                continue
            if cid in active_by_chat:
                active_by_chat[cid].add(uid)
        return chats_meta, active_by_chat

    async def recompute_chat_federation(self, *, bot_self_id: int = 0) -> dict[str, Any]:
        """Recompute pairwise Eq. 5 overlap metrics across all non-DM group chats.
        Preserves admin 'linked' and 'blocked' overrides; updates or expires 'auto' links as the 60d window moves.
        """
        await self.ensure_schema()
        pol = (await self.get_effective_policy(0))["effective"]
        win_days = int(pol.get("federation_window_days", 60))
        min_sh = int(pol.get("federation_min_shared", 3))
        min_each = int(pol.get("federation_min_active_each", 3))
        min_ov = float(pol.get("federation_min_overlap", 0.50))
        min_jac = float(pol.get("federation_min_jaccard", 0.15))

        chats_meta, active_by_chat = await self._get_active_human_sets(
            window_days=win_days, min_msgs=2, bot_self_id=bot_self_id
        )
        # Load per-chat effective federation policies upfront (bilateral strictest thresholds win!)
        policies_by_chat: dict[int, dict[str, Any]] = {}
        modes: dict[int, str] = {}
        for cid in chats_meta:
            p_c = (await self.get_effective_policy(cid))["effective"]
            policies_by_chat[cid] = p_c
            modes[cid] = str(p_c.get("federation_mode") or "auto_overlap")

        cids = sorted(chats_meta.keys())
        now = time.time()
        auto_qualified = 0
        expired_auto = 0

        async with self.db._write_lock:
            cur_ex = await self.conn.execute("SELECT chat_a, chat_b, status, origin FROM chat_federation_links")
            existing = {(int(r["chat_a"]), int(r["chat_b"])): dict(r) for r in await cur_ex.fetchall()}
            seen_pairs: set[tuple[int, int]] = set()

            for i in range(len(cids)):
                for j in range(i + 1, len(cids)):
                    ca, cb = self._canonical_pair(cids[i], cids[j])
                    seen_pairs.add((ca, cb))
                    ua, ub = active_by_chat.get(ca, set()), active_by_chat.get(cb, set())
                    pa, pb = policies_by_chat.get(ca, pol), policies_by_chat.get(cb, pol)
                    m = compute_chat_overlap(
                        ua, ub,
                        min_shared=max(int(pa.get("federation_min_shared", min_sh)), int(pb.get("federation_min_shared", min_sh))),
                        min_active_each=max(int(pa.get("federation_min_active_each", min_each)), int(pb.get("federation_min_active_each", min_each))),
                        min_overlap=max(float(pa.get("federation_min_overlap", min_ov)), float(pb.get("federation_min_overlap", min_ov))),
                        min_jaccard=max(float(pa.get("federation_min_jaccard", min_jac)), float(pb.get("federation_min_jaccard", min_jac))),
                    )
                    shared_ids = sorted(ua & ub)[:50]
                    ex = existing.get((ca, cb))
                    both_enabled_auto = (
                        chats_meta[ca]["enabled"]
                        and chats_meta[cb]["enabled"]
                        and modes.get(ca) == "auto_overlap"
                        and modes.get(cb) == "auto_overlap"
                    )
                    if ex and ex["status"] in ("linked", "blocked"):
                        # Keep admin override status, refresh live overlap stats for visibility
                        await self.conn.execute(
                            """UPDATE chat_federation_links
                               SET overlap_ratio = ?, jaccard = ?, shared_users = ?, shared_user_ids_json = ?, updated_at = ?
                               WHERE chat_a = ? AND chat_b = ?""",
                            (m.overlap_ratio, m.jaccard, m.shared_count, json.dumps(shared_ids), now, ca, cb),
                        )
                    elif m.qualified and both_enabled_auto:
                        auto_qualified += 1
                        await self.conn.execute(
                            """INSERT INTO chat_federation_links(
                                 chat_a, chat_b, status, overlap_ratio, jaccard, shared_users, shared_user_ids_json, origin, updated_at
                               ) VALUES(?, ?, 'auto', ?, ?, ?, ?, 'auto_overlap', ?)
                               ON CONFLICT(chat_a, chat_b) DO UPDATE SET
                                 status='auto', overlap_ratio=excluded.overlap_ratio, jaccard=excluded.jaccard,
                                 shared_users=excluded.shared_users, shared_user_ids_json=excluded.shared_user_ids_json,
                                 origin='auto_overlap', updated_at=excluded.updated_at""",
                            (ca, cb, m.overlap_ratio, m.jaccard, m.shared_count, json.dumps(shared_ids), now),
                        )
                    elif ex and ex["status"] == "auto":
                        # Expired auto link (e.g. 60-day window shifted or chat switched mode/disabled)
                        await self.conn.execute(
                            "DELETE FROM chat_federation_links WHERE chat_a = ? AND chat_b = ? AND status = 'auto'",
                            (ca, cb),
                        )
                        expired_auto += 1

            # Also expire any orphaned 'auto' links whose chats were removed
            for (ca, cb), ex in existing.items():
                if ex["status"] == "auto" and (ca, cb) not in seen_pairs:
                    await self.conn.execute(
                        "DELETE FROM chat_federation_links WHERE chat_a = ? AND chat_b = ? AND status = 'auto'",
                        (ca, cb),
                    )
                    expired_auto += 1
            await self.conn.commit()
        return {
            "ok": True,
            "chats_scanned": len(cids),
            "auto_qualified": auto_qualified,
            "expired_auto": expired_auto,
        }

    async def set_federation_link(self, chat_a: int, chat_b: int, status: str) -> dict[str, Any]:
        """Admin explicit override for a non-DM chat pair: linked | blocked | auto (clears manual override & recomputes)."""
        await self.ensure_schema()
        st = str(status or "").strip().lower()
        if st not in ("linked", "blocked", "auto"):
            raise ValueError(f"Invalid federation link status: {status}")
        ca, cb = self._canonical_pair(chat_a, chat_b)
        if ca == cb or ca >= 0 or cb >= 0:
            raise ValueError("Federation is only allowed between two distinct non-DM group chats (chat_id < 0)")

        now = time.time()
        pol = (await self.get_effective_policy(0))["effective"]
        _, active_by_chat = await self._get_active_human_sets(window_days=int(pol.get("federation_window_days", 60)))
        ua, ub = active_by_chat.get(ca, set()), active_by_chat.get(cb, set())
        m = compute_chat_overlap(
            ua, ub,
            min_shared=int(pol.get("federation_min_shared", 3)),
            min_active_each=int(pol.get("federation_min_active_each", 3)),
            min_overlap=float(pol.get("federation_min_overlap", 0.50)),
            min_jaccard=float(pol.get("federation_min_jaccard", 0.15)),
        )
        shared_ids = sorted(ua & ub)[:50]
        if st == "auto":
            async with self.db._write_lock:
                await self.conn.execute("DELETE FROM chat_federation_links WHERE chat_a = ? AND chat_b = ?", (ca, cb))
                await self.conn.commit()
            # Recompute strictly OUTSIDE _write_lock to prevent asyncio.Lock re-entry deadlock!
            await self.recompute_chat_federation()
            return {"ok": True, "chat_a": ca, "chat_b": cb, "status": "auto", "qualified": m.qualified}

        async with self.db._write_lock:
            await self.conn.execute(
                """INSERT INTO chat_federation_links(
                     chat_a, chat_b, status, overlap_ratio, jaccard, shared_users, shared_user_ids_json, origin, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, 'admin', ?)
                   ON CONFLICT(chat_a, chat_b) DO UPDATE SET
                     status=excluded.status, overlap_ratio=excluded.overlap_ratio, jaccard=excluded.jaccard,
                     shared_users=excluded.shared_users, shared_user_ids_json=excluded.shared_user_ids_json,
                     origin='admin', updated_at=excluded.updated_at""",
                (ca, cb, st, m.overlap_ratio, m.jaccard, m.shared_count, json.dumps(shared_ids), now),
            )
            await self.conn.commit()
        return {
            "ok": True,
            "chat_a": ca,
            "chat_b": cb,
            "status": st,
            "overlap_ratio": m.overlap_ratio,
            "jaccard": m.jaccard,
            "shared_users": m.shared_count,
        }

    async def get_federated_peers(self, chat_id: int) -> list[dict[str, Any]]:
        """Return strictly verified 1-hop federated peers for `chat_id`.
        Bilateral precedence invariants:
          1. DMs (chat_id >= 0 or chat_type == 'dm') NEVER federate -> [].
          2. `isolated` on EITHER endpoint vetoes ALL links (even 'linked').
          3. `blocked` link vetoes ALL federation for that pair.
          4. `manual_only` on EITHER endpoint vetoes 'auto' links (only explicit 'linked' allowed).
        """
        await self.ensure_schema()
        cid = int(chat_id)
        if cid >= 0:
            return []
        cur_self = await self.conn.execute("SELECT chat_id, chat_type, enabled FROM chats WHERE chat_id = ?", (cid,))
        self_row = await cur_self.fetchone()
        if self_row and str(self_row["chat_type"] or "group") == "dm":
            return []
        pol_self = (await self.get_effective_policy(cid))["effective"]
        mode_self = str(pol_self.get("federation_mode") or "auto_overlap")
        if mode_self == "isolated":
            return []
        max_peers = max(1, min(12, int(pol_self.get("federation_max_peers", 6))))

        cur_l = await self.conn.execute(
            """SELECT chat_a, chat_b, status, overlap_ratio, jaccard, shared_users, origin
               FROM chat_federation_links
               WHERE (chat_a = ? OR chat_b = ?) AND status IN ('auto', 'linked')""",
            (cid, cid),
        )
        rows = [dict(r) for r in await cur_l.fetchall()]
        if not rows:
            return []

        peers: list[dict[str, Any]] = []
        for r in rows:
            peer_id = int(r["chat_b"]) if int(r["chat_a"]) == cid else int(r["chat_a"])
            if peer_id >= 0:
                continue
            cur_p = await self.conn.execute("SELECT chat_id, title, chat_type, enabled FROM chats WHERE chat_id = ?", (peer_id,))
            prow = await cur_p.fetchone()
            if not prow or str(prow["chat_type"] or "group") == "dm":
                continue
            pol_peer = (await self.get_effective_policy(peer_id))["effective"]
            mode_peer = str(pol_peer.get("federation_mode") or "auto_overlap")
            # Bilateral veto: either isolated -> deny!
            if mode_peer == "isolated":
                continue
            # Bilateral manual_only veto: auto link requires BOTH sides in auto_overlap + enabled!
            if r["status"] == "auto":
                if mode_self != "auto_overlap" or mode_peer != "auto_overlap":
                    continue
                if not prow["enabled"] or (self_row and not self_row["enabled"]):
                    continue
            peers.append({
                "chat_id": peer_id,
                "title": str(prow["title"] or f"chat_{peer_id}"),
                "status": str(r["status"]),
                "overlap_ratio": float(r["overlap_ratio"] or 0.0),
                "jaccard": float(r["jaccard"] or 0.0),
                "shared_users": int(r["shared_users"] or 0),
                "origin": str(r["origin"] or "auto_overlap"),
            })
        peers.sort(key=lambda p: (0 if p["status"] == "linked" else 1, -p["overlap_ratio"], -p["shared_users"], p["chat_id"]))
        return peers[:max_peers]

    async def list_federation_overview(self, chat_id: int) -> dict[str, Any]:
        """Full inspection matrix for Admin Panel 2.0: active peers + candidate sibling chats with live Eq. 5 metrics."""
        await self.ensure_schema()
        cid = int(chat_id)
        pol = (await self.get_effective_policy(cid))["effective"]
        win_days = int(pol.get("federation_window_days", 60))
        min_sh = int(pol.get("federation_min_shared", 3))
        min_each = int(pol.get("federation_min_active_each", 3))
        min_ov = float(pol.get("federation_min_overlap", 0.50))
        min_jac = float(pol.get("federation_min_jaccard", 0.15))

        chats_meta, active_by_chat = await self._get_active_human_sets(window_days=win_days, min_msgs=2)
        active_peers = await self.get_federated_peers(cid)
        active_peer_ids = {p["chat_id"] for p in active_peers}

        cur_l = await self.conn.execute(
            "SELECT chat_a, chat_b, status, origin, updated_at FROM chat_federation_links WHERE chat_a = ? OR chat_b = ?",
            (cid, cid),
        )
        link_map: dict[int, dict[str, Any]] = {}
        for r in await cur_l.fetchall():
            pid = int(r["chat_b"]) if int(r["chat_a"]) == cid else int(r["chat_a"])
            link_map[pid] = dict(r)

        ua = active_by_chat.get(cid, set())
        candidates: list[dict[str, Any]] = []
        for other_id, meta in sorted(chats_meta.items()):
            if other_id == cid:
                continue
            ub = active_by_chat.get(other_id, set())
            m = compute_chat_overlap(
                ua, ub,
                min_shared=min_sh,
                min_active_each=min_each,
                min_overlap=min_ov,
                min_jaccard=min_jac,
            )
            lk = link_map.get(other_id)
            pol_o = (await self.get_effective_policy(other_id))["effective"]
            candidates.append({
                "chat_id": other_id,
                "title": meta["title"],
                "enabled": meta["enabled"],
                "peer_mode": str(pol_o.get("federation_mode") or "auto_overlap"),
                "active_humans_self": len(ua),
                "active_humans_peer": len(ub),
                "shared_users": m.shared_count,
                "overlap_ratio": m.overlap_ratio,
                "jaccard": m.jaccard,
                "auto_qualified": m.qualified,
                "auto_reason": m.reason,
                "link_status": lk["status"] if lk else "none",
                "link_origin": lk["origin"] if lk else "",
                "effective_federated": other_id in active_peer_ids,
            })
        candidates.sort(key=lambda x: (0 if x["effective_federated"] else 1, -x["shared_users"], -x["overlap_ratio"], x["chat_id"]))
        return {
            "chat_id": cid,
            "is_dm": cid >= 0,
            "federation_mode": str(pol.get("federation_mode") or "auto_overlap"),
            "active_humans_self": len(ua),
            "active_peers": active_peers,
            "candidates": candidates,
        }

    async def resolve_sliding_window(
        self,
        *,
        chat_id: int,
        thread_id: int = 0,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Cache-preserving strided dialogue sliding window (default 50 messages, stride 16 -> 50..66).

        Atomically selects messages and computes `earlier_count` from the SAME snapshot (never ID subtraction!).
        Persists a monotonic `anchor_msg_id` so consecutive turns simply append to the dialogue prefix
        (keeping bytes 100% identical across `stride` messages before advancing cleanly to the last `W` messages).
        Strictly zero DB writes when `dry_run=True`.
        """
        await self.ensure_schema()
        cid = int(chat_id)
        tid = int(thread_id or 0)
        pol = (await self.get_effective_policy(cid))["effective"]
        win_size = max(10, min(150, int(pol.get("dialogue_window_size", 50))))
        stride = max(0, min(40, int(pol.get("dialogue_window_stride", 16))))
        char_budget = max(12000, min(120000, int(pol.get("dialogue_window_char_budget", 42000))))
        fetch_lim = win_size + stride + 20

        cur_a = await self.conn.execute(
            "SELECT anchor_msg_id, window_size FROM chat_window_state WHERE chat_id = ? AND thread_id = ?",
            (cid, tid),
        )
        st_row = await cur_a.fetchone()
        saved_anchor = int(st_row["anchor_msg_id"]) if st_row else 0
        saved_wsize = int(st_row["window_size"]) if st_row else win_size

        # Fetch latest (W + S + margin) messages chronologically in one query
        if tid > 0:
            cur_m = await self.conn.execute(
                """SELECT * FROM messages WHERE chat_id = ? AND COALESCE(thread_id, 0) = ?
                   ORDER BY msg_id DESC LIMIT ?""",
                (cid, tid, fetch_lim),
            )
        else:
            cur_m = await self.conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? ORDER BY msg_id DESC LIMIT ?",
                (cid, fetch_lim),
            )
        latest_desc = [dict(r) for r in await cur_m.fetchall()]
        latest_asc = list(reversed(latest_desc))

        if not latest_asc:
            return {
                "messages": [],
                "anchor_msg_id": 0,
                "first_msg_id": 0,
                "last_msg_id": 0,
                "window_count": 0,
                "earlier_count": 0,
                "window_size": win_size,
                "stride": stride,
                "char_budget": char_budget,
                "advanced": False,
            }

        # Filter by saved anchor if valid and policy window_size unchanged
        anchored_msgs = (
            [m for m in latest_asc if int(m.get("msg_id") or 0) >= saved_anchor]
            if (saved_anchor > 0 and saved_wsize == win_size)
            else []
        )

        # Estimate rendered footprint with deterministic per-message cap (1200 chars/msg)
        def _est_chars(ms: list[dict[str, Any]]) -> int:
            return sum(min(1200, len(str(m.get("text") or "")) + len(str(m.get("media_desc") or "")) + 72) for m in ms)

        advanced = False
        if anchored_msgs and len(anchored_msgs) <= (win_size + stride) and _est_chars(anchored_msgs) <= char_budget:
            # Anchor holds! Prefix stays byte-stable for KV-cache reuse!
            # Make sure we still have at least win_size messages if the chat has enough history
            if len(anchored_msgs) >= min(win_size, len(latest_asc)):
                window_msgs = anchored_msgs
                new_anchor = saved_anchor
            else:
                window_msgs = latest_asc[-win_size:]
                new_anchor = int(window_msgs[0]["msg_id"])
                advanced = (new_anchor != saved_anchor)
        else:
            # Advance anchor cleanly to the last `win_size` messages (or fewer if char_budget exceeded)
            window_msgs = latest_asc[-win_size:]
            while len(window_msgs) > 12 and _est_chars(window_msgs) > char_budget:
                window_msgs = window_msgs[1:]
            new_anchor = int(window_msgs[0]["msg_id"])
            advanced = (new_anchor != saved_anchor)

        first_id = int(window_msgs[0]["msg_id"])
        last_id = int(window_msgs[-1]["msg_id"])

        # Exact earlier message count from DB (NEVER subtract msg_ids!)
        if tid > 0:
            cur_ec = await self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ? AND COALESCE(thread_id, 0) = ? AND msg_id < ?",
                (cid, tid, first_id),
            )
        else:
            cur_ec = await self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ? AND msg_id < ?",
                (cid, first_id),
            )
        ec_row = await cur_ec.fetchone()
        earlier_count = int(ec_row["cnt"] if ec_row else 0)

        if not dry_run and (advanced or not st_row):
            async with self.db._write_lock:
                await self.conn.execute(
                    """INSERT INTO chat_window_state(chat_id, thread_id, anchor_msg_id, window_size, updated_at)
                       VALUES(?, ?, ?, ?, ?)
                       ON CONFLICT(chat_id, thread_id) DO UPDATE SET
                         anchor_msg_id=excluded.anchor_msg_id, window_size=excluded.window_size, updated_at=excluded.updated_at""",
                    (cid, tid, new_anchor, win_size, time.time()),
                )
                await self.conn.commit()

        return {
            "messages": window_msgs,
            "anchor_msg_id": new_anchor,
            "first_msg_id": first_id,
            "last_msg_id": last_id,
            "window_count": len(window_msgs),
            "earlier_count": earlier_count,
            "window_size": win_size,
            "stride": stride,
            "char_budget": char_budget,
            "advanced": advanced,
        }

    # ==========================================================================
    # Eq. 1 Calibration & System 1 Local Fast Recall (0 Network RTT)
    # ==========================================================================

    async def _get_or_build_null_maxima(
        self,
        chat_id: int,
        lane: str,
        *,
        scope_chat_ids: Optional[Sequence[int]] = None,
    ) -> list[float]:
        cid = int(chat_id)
        scopes = tuple(sorted({int(c) for c in (scope_chat_ids or [cid])}))
        scope_key = "|".join(_scope_token(c) for c in scopes)
        rev_sig = sum(self._corpus_revs.get(c, 0) * (idx + 1) for idx, c in enumerate(scopes))
        cached = self._null_cache.get((scope_key, lane))
        if cached and cached[0] == rev_sig:
            return cached[1]

        maxima: list[float] = []
        if lane == "lexical":
            # Evaluate held-out no-answer queries over the EXACT SAME scope union (post-federation calibration!)
            raw_scores: list[float] = []
            for nq in _NULL_QUERY_SEED_PHRASES:
                m_q = _build_multi_scope_fts_match(scopes, nq)
                if not m_q:
                    raw_scores.append(0.0)
                    continue
                try:
                    cur = await self.conn.execute(
                        """SELECT (-bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0)) AS s
                           FROM memory_fts_v3
                           WHERE memory_fts_v3 MATCH ?
                           ORDER BY bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0)
                           LIMIT 1""",
                        (m_q,),
                    )
                    r = await cur.fetchone()
                    raw_scores.append(float(r["s"]) if r and r["s"] is not None else 0.0)
                except Exception:
                    raw_scores.append(0.0)
            if raw_scores:
                reps = (999 // len(raw_scores)) + 1
                maxima = sorted((raw_scores * reps)[:999])
            else:
                maxima = [0.0] * 999
        elif lane == "dense":
            raw_scores = []
            for nq in _NULL_QUERY_SEED_PHRASES:
                best_d = 0.0
                for sc in scopes:
                    hits = self.local_dense.score_chat(sc, nq, top_k=1)
                    if hits and hits[0][1] > best_d:
                        best_d = hits[0][1]
                raw_scores.append(best_d)
            if raw_scores:
                reps = (999 // len(raw_scores)) + 1
                maxima = sorted((raw_scores * reps)[:999])
            else:
                maxima = [0.0] * 999
        self._null_cache[(scope_key, lane)] = (rev_sig, maxima)
        return maxima

    async def _ensure_local_dense_built(self, chat_id: int) -> None:
        cid = int(chat_id)
        rev = self._corpus_revs.get(cid, 0)
        cached = self.local_dense.get_cached(cid)
        if cached and cached[0] == rev:
            return
        cur = await self.conn.execute(
            """SELECT id, statement, associative_cues FROM memory_items
               WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
               ORDER BY authored_at DESC LIMIT 2500""",
            (cid,),
        )
        rows = [(int(r["id"]), f"{r['statement']} {r['associative_cues'] or ''}") for r in await cur.fetchall()]
        self.local_dense.build_chat_matrix(cid, rev, rows)

    async def _load_eligible_items_map(
        self,
        chat_id: int,
        *,
        peer_chat_ids: Sequence[int] = (),
    ) -> dict[int, dict[str, Any]]:
        """SQL-baked eligibility predicate across local chat + 1-hop federated peers.
        Enforces:
          - Local items: all active/cooling non-superseded items in `chat_id`
          - Federated peer items: ONLY share_scope='federated' AND origin_chat_id=scope_chat_id (NO 2-hop bleed!)
            AND family IN ('atomic', 'situation', 'portrait')
          - Bilateral erasure fences: blocks if user erased in global (0), source chat, OR target chat!
        """
        cid = int(chat_id)
        peers = [int(p) for p in peer_chat_ids if int(p) < 0 and int(p) != cid]
        if not peers:
            cur = await self.conn.execute(
                """SELECT m.*
                   FROM memory_items m
                   WHERE m.scope_chat_id = ?
                     AND m.status IN ('active', 'cooling')
                     AND m.superseded_by_id IS NULL
                     AND NOT EXISTS (
                         SELECT 1
                         FROM memory_item_people p
                         JOIN memory_erasure_fences f
                           ON f.user_id = p.user_id AND f.chat_id IN (0, m.scope_chat_id)
                         WHERE p.item_version_id = m.id
                           AND m.authored_at <= f.cutoff_ts
                     )""",
                (cid,),
            )
            return {int(r["id"]): dict(r) for r in await cur.fetchall()}

        ph = ",".join("?" for _ in peers)
        cur = await self.conn.execute(
            f"""SELECT m.*
                FROM memory_items m
                WHERE m.status IN ('active', 'cooling')
                  AND m.superseded_by_id IS NULL
                  AND (
                      m.scope_chat_id = ?
                      OR (
                          m.scope_chat_id IN ({ph})
                          AND COALESCE(m.origin_chat_id, m.scope_chat_id) = m.scope_chat_id
                          AND COALESCE(m.share_scope, 'federated') = 'federated'
                          AND m.family IN ('atomic', 'situation', 'portrait')
                      )
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM memory_item_people p
                      JOIN memory_erasure_fences f
                        ON f.user_id = p.user_id AND f.chat_id IN (0, m.scope_chat_id, ?)
                      WHERE p.item_version_id = m.id
                        AND m.authored_at <= f.cutoff_ts
                  )""",
            (cid, *peers, cid),
        )
        return {int(r["id"]): dict(r) for r in await cur.fetchall()}

    async def recall_system1(
        self,
        *,
        chat_id: int,
        query: str,
        sender_id: int = 0,
        thread_id: int = 0,
        mode_override: Optional[str] = None,
        dry_run: bool = False,
    ) -> System1Result:
        """Fast local-only System 1 recall (0 network RTT, target p95 <= 50ms).

        Implements:
          - 3 independent channels: facts/situations, portraits, open_loops (honest [] on each!)
          - Indexed `scope:chat_X` FTS5 BM25F (aliases:6, body:3, cues:1)
          - Eq. 1 conformal p-value admission (`p <= 0.005`) + post-admission RRF & HOT/WARM/COLD tiering
          - Optional Eq. 2 bounded 2-hop Max-Path Beam & pure-NumPy local dense when mode='ultra'
          - Cache-stable `stable_world_block` from `memory_snapshots` (NO volatile heat inside bytes!)
        """
        t0 = time.monotonic()
        await self.ensure_schema()
        cid = int(chat_id)
        pol_wrap = await self.get_effective_policy(cid)
        pol = dict(pol_wrap["effective"])
        mode = str(mode_override or pol["mode"] or "pro")
        alpha = float(pol.get("alpha", 0.005))

        # Resolve active 1-hop federated peer chats (bilateral & non-DM verified!)
        fed_peers = await self.get_federated_peers(cid)
        peer_ids = [int(p["chat_id"]) for p in fed_peers]
        peer_titles = {int(p["chat_id"]): str(p["title"]) for p in fed_peers}
        allowed_scopes = [cid, *peer_ids]

        eligible_map = await self._load_eligible_items_map(cid, peer_chat_ids=peer_ids)
        eligible_ids = set(eligible_map.keys())

        # Resolve exact entity aliases mentioned in query across local + federated scopes
        q_low = _norm_alias(query)
        mentioned_uids: set[int] = set()
        if sender_id:
            mentioned_uids.add(int(sender_id))
        ph_sc = ",".join("?" for _ in allowed_scopes)
        cur_al = await self.conn.execute(
            f"SELECT alias_norm, user_id FROM entity_aliases WHERE chat_id IN ({ph_sc}) AND (valid_to IS NULL OR valid_to > ?)",
            (*allowed_scopes, time.time()),
        )
        for ar in await cur_al.fetchall():
            an = str(ar["alias_norm"] or "")
            if len(an) >= 2 and an in q_low:
                mentioned_uids.add(int(ar["user_id"]))

        # --- Channel 1: Facts & Situations (Multi-scope FTS5 + optional Local Dense + Post-Federation Eq. 1) ---
        lex_hits: list[tuple[int, float]] = []
        fts_match = _build_multi_scope_fts_match(allowed_scopes, query)
        if fts_match and eligible_ids:
            try:
                cur_fts = await self.conn.execute(
                    """SELECT item_id, (-bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0)) AS score
                       FROM memory_fts_v3
                       WHERE memory_fts_v3 MATCH ?
                       ORDER BY bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0), item_id ASC
                       LIMIT 48""",
                    (fts_match,),
                )
                for r in await cur_fts.fetchall():
                    iid = int(r["item_id"])
                    if iid in eligible_ids:
                        lex_hits.append((iid, float(r["score"])))
            except Exception as e:
                log.debug("FTS5 v3 search error: %s", e)

        dense_hits: list[tuple[int, float]] = []
        use_dense = (mode == "ultra") or bool(pol.get("enable_local_dense"))
        if use_dense and eligible_ids:
            dense_merged: list[tuple[int, float]] = []
            for sc in allowed_scopes:
                await self._ensure_local_dense_built(sc)
                dense_merged.extend(self.local_dense.score_chat(sc, query, eligible_ids=eligible_ids, top_k=24))
            dense_merged.sort(key=lambda x: (-x[1], x[0]))
            dense_hits = dense_merged[:24]

        null_lex = await self._get_or_build_null_maxima(cid, "lexical", scope_chat_ids=allowed_scopes)
        null_dense = await self._get_or_build_null_maxima(cid, "dense", scope_chat_ids=allowed_scopes) if use_dense else []

        lex_by_id = {iid: (rank, sc) for rank, (iid, sc) in enumerate(lex_hits, 1)}
        dense_by_id = {iid: (rank, sc) for rank, (iid, sc) in enumerate(dense_hits, 1)}
        cand_ids = list(dict.fromkeys([iid for iid, _ in lex_hits] + [iid for iid, _ in dense_hits]))

        admitted_facts: list[dict[str, Any]] = []
        rejected_trace: list[dict[str, Any]] = []
        for iid in cand_ids:
            row = eligible_map.get(iid)
            if not row or row["family"] not in ("atomic", "situation", "experience"):
                continue
            r_l, s_l = lex_by_id.get(iid, (None, None))
            r_d, s_d = dense_by_id.get(iid, (None, None))
            p_l = conformal_p_value(s_l, null_lex) if s_l is not None else 1.0
            p_d = conformal_p_value(s_d, null_dense) if (use_dense and s_d is not None) else 1.0
            sk = str(row.get("slot_key") or "").lower()
            exact_hit = bool(sk and len(sk) >= 3 and sk in q_low and (int(row["subject_user_id"]) in mentioned_uids or int(row["subject_user_id"]) == 0))
            ok_adm = admit_candidate(eligible=True, exact_hit=exact_hit, p_lex=p_l, p_dense=p_d, alpha=alpha)
            if not ok_adm:
                rejected_trace.append({
                    "id": iid, "family": row["family"], "p_lex": round(p_l, 4), "p_dense": round(p_d, 4),
                    "reason": "below_conformal_gate",
                })
                continue
            rkey = rrf_rank_key(
                exact_hit=exact_hit, rank_lex=r_l, p_lex=p_l, rank_dense=r_d, p_dense=p_d, alpha=alpha
            )
            src_cid = int(row["scope_chat_id"])
            is_fed = src_cid != cid
            admitted_facts.append({
                "id": iid,
                "series_id": row["series_id"],
                "family": row["family"],
                "kind": row["kind"],
                "subject_user_id": int(row["subject_user_id"]),
                "statement": row["statement"],
                "provenance": row["provenance"],
                "authority_tier": int(row["authority_tier"]),
                "pinned": bool(row["pinned"]),
                "verified_use_count": int(row["verified_use_count"]),
                "salience": int(row["salience"]),
                "authored_at": float(row["authored_at"]),
                "source_chat_id": src_cid,
                "source_chat_title": peer_titles.get(src_cid, "") if is_fed else "",
                "is_federated": is_fed,
                "exact_hit": exact_hit,
                "rank_lex": r_l,
                "score_lex": round(s_l, 4) if s_l is not None else None,
                "p_lex": round(p_l, 4),
                "rank_dense": r_d,
                "score_dense": round(s_d, 4) if s_d is not None else None,
                "p_dense": round(p_d, 4),
                "rrf_key": rkey,
            })

        # Local chat truth ALWAYS has tie-break priority over federated sibling memories!
        admitted_facts.sort(key=lambda x: (-x["rrf_key"][0], 1 if x["is_federated"] else 0, -x["rrf_key"][1], x["id"]))
        for pos, item in enumerate(admitted_facts, 1):
            item["tier"] = assign_tier(
                rank_pos=pos,
                pinned=item["pinned"],
                verified_uses=item["verified_use_count"],
                salience=item["salience"],
            )
        admitted_facts = admitted_facts[:10]

        # --- Channel 2: Portraits (local portrait always wins; federated portrait only as fallback!) ---
        portraits_by_uid: dict[int, dict[str, Any]] = {}
        if mentioned_uids:
            for iid, row in eligible_map.items():
                if row["family"] == "portrait" and int(row["subject_user_id"]) in mentioned_uids:
                    uid_p = int(row["subject_user_id"])
                    src_cid = int(row["scope_chat_id"])
                    is_fed = src_cid != cid
                    existing_p = portraits_by_uid.get(uid_p)
                    if existing_p is not None and not existing_p.get("is_federated") and is_fed:
                        continue  # Local portrait strictly beats federated portrait!
                    c_pd = await self.conn.execute("SELECT * FROM portrait_details WHERE item_version_id = ?", (iid,))
                    pd = dict(await c_pd.fetchone() or {})
                    portraits_by_uid[uid_p] = {
                        "id": iid,
                        "user_id": uid_p,
                        "statement": row["statement"],
                        "is_federated": is_fed,
                        "source_chat_title": peer_titles.get(src_cid, "") if is_fed else "",
                        **pd,
                    }
        portraits_out = sorted(
            portraits_by_uid.values(),
            key=lambda x: (0 if x["user_id"] == int(sender_id) else 1, 1 if x.get("is_federated") else 0, -x["id"]),
        )[:4]

        # --- Channel 3: Open Loops / Promises (STRICTLY local to THIS chat — never spam sibling chats!) ---
        open_loops_out: list[dict[str, Any]] = []
        for iid, row in eligible_map.items():
            if int(row["scope_chat_id"]) == cid and row["kind"] == "open_loop" and row["status"] == "active":
                open_loops_out.append({
                    "id": iid,
                    "statement": row["statement"],
                    "subject_user_id": int(row["subject_user_id"]),
                    "authored_at": float(row["authored_at"]),
                })
        open_loops_out.sort(key=lambda x: -x["authored_at"])
        open_loops_out = open_loops_out[:4]

        # --- Optional Eq. 2 Associative Graph Expansion (mode='ultra' AND admitted anchors exist!) ---
        graph_pointers: list[dict[str, Any]] = []
        use_graph = (mode == "ultra") or bool(pol.get("enable_graph"))
        if use_graph and admitted_facts:
            seed_ids = [x["id"] for x in admitted_facts[:8]]
            cur_ed = await self.conn.execute(
                """SELECT id, src_version, dst_version, edge_type, direction, weight
                   FROM memory_edges
                   WHERE chat_id = ? AND active = 1 AND suppressed_by_admin = 0""",
                (cid,),
            )
            outgoing: dict[int, list[GraphEdge]] = {}
            for er in await cur_ed.fetchall():
                s_id, d_id = int(er["src_version"]), int(er["dst_version"])
                if s_id not in eligible_ids or d_id not in eligible_ids:
                    continue
                et = str(er["edge_type"])
                w = float(er["weight"] or EDGE_WEIGHTS.get(et, 0.25))
                eid = int(er["id"])
                outgoing.setdefault(s_id, []).append(GraphEdge(s_id, d_id, et, w, eid))
                if er["direction"] == "symmetric" or et in ("cooccurrence", "co_occurs", "contrasts", "same_series", "shared_specific_entity"):
                    outgoing.setdefault(d_id, []).append(GraphEdge(d_id, s_id, et, w, eid))
            full_deg = {u: len({e.dst for e in es}) for u, es in outgoing.items()}
            ghits = bounded_max_path_beam(seed_ids, outgoing, full_deg)
            for gh in ghits[:8]:
                row_g = eligible_map.get(gh.node_id)
                if not row_g:
                    continue
                graph_pointers.append({
                    "id": gh.node_id,
                    "family": row_g["family"],
                    "role": gh.role,
                    "activation": gh.activation,
                    "depth": gh.depth,
                    "path": list(gh.path),
                    "edge_types": list(gh.edge_types),
                    "preview": row_g["statement"][:140] if gh.role == "fact_candidate" else row_g["statement"][:70],
                })

        # --- Cache-Stable World Snapshot (L3 Culture + L2 Situation Navigation Index, NO volatile heat!) ---
        stable_world_block = ""
        if mode in ("pro", "ultra"):
            cur_sn = await self.conn.execute(
                "SELECT world_text FROM memory_snapshots WHERE chat_id = ?",
                (cid,),
            )
            sn = await cur_sn.fetchone()
            if sn and sn["world_text"]:
                stable_world_block = str(sn["world_text"])

        # --- Render Dynamic Block within policy char budgets ---
        dyn_sections: list[str] = []
        if portraits_out:
            p_lines = []
            used_p = 0
            cap_p = int(pol.get("l3_portrait_char_budget", 550))
            for p in portraits_out:
                nm = p.get("display_name") or f"id={p['user_id']}"
                fed_tag = f" [из чата «{p['source_chat_title']}»]" if p.get("is_federated") and p.get("source_chat_title") else ""
                ln = f"• {nm}{fed_tag}: {p['statement'][:220]}"
                if used_p + len(ln) > cap_p and p_lines:
                    break
                p_lines.append(ln)
                used_p += len(ln)
            if p_lines:
                dyn_sections.append("### ПОРТРЕТЫ СОБЕСЕДНИКОВ (L3)\n" + "\n".join(p_lines))

        if admitted_facts:
            f_lines = []
            used_f = 0
            cap_f = int(pol.get("l1_char_budget", 1200)) + int(pol.get("l2_char_budget", 700))
            for it in admitted_facts:
                fed_tag = f" · из чата «{it['source_chat_title']}»" if it.get("is_federated") and it.get("source_chat_title") else ""
                if it["tier"] == "HOT":
                    ln = f"• [#{it['id']} {it['family']}/{it['provenance']}{fed_tag}] {it['statement'][:240]}"
                elif it["tier"] == "WARM":
                    ln = f"• [#{it['id']}{fed_tag}] {it['statement'][:120]}"
                else:
                    continue
                if used_f + len(ln) > cap_f and f_lines:
                    break
                f_lines.append(ln)
                used_f += len(ln)
            if f_lines:
                dyn_sections.append("### РЕЛЕВАНТНАЯ ПАМЯТЬ (L1/L2, System 1)\n" + "\n".join(f_lines))

        if open_loops_out:
            o_lines = [f"• [#{o['id']}] {o['statement'][:100]}" for o in open_loops_out[:3]]
            dyn_sections.append("### ОТКРЫТЫЕ ВЕТКИ И ОБЕЩАНИЯ\n" + "\n".join(o_lines))

        if graph_pointers:
            g_lines = [
                f"• [#{g['id']} via {'→'.join(g['edge_types'])} A={g['activation']:.2f}] {g['preview']}"
                for g in graph_pointers[:4]
            ]
            dyn_sections.append("### АССОЦИАТИВНЫЕ СВЯЗИ (memory_open для деталей)\n" + "\n".join(g_lines))

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        return System1Result(
            chat_id=cid,
            query=query,
            mode=mode,
            elapsed_ms=elapsed_ms,
            timed_out=False,
            facts_situations=admitted_facts,
            portraits=portraits_out,
            open_loops=open_loops_out,
            graph_pointers=graph_pointers,
            stable_world_block=stable_world_block,
            rendered_dynamic_block="\n\n".join(dyn_sections),
            trace={
                "dry_run": dry_run,
                "eligible_count": len(eligible_ids),
                "lex_candidates": len(lex_hits),
                "dense_candidates": len(dense_hits),
                "admitted_count": len(admitted_facts),
                "rejected_sample": rejected_trace[:12],
                "encoder_id": self.local_dense.encoder_id if use_dense else None,
                "alpha": alpha,
                "graph_enabled": use_graph,
                "dense_enabled": use_dense,
                "federated_peers": fed_peers,
            },
        )

    # ==========================================================================
    # Progressive Drill-Down (memory_open) & Verified-Use Feedback
    # ==========================================================================

    async def memory_open(self, *, chat_id: int, ref: str, view: str = "summary") -> dict[str, Any]:
        """Lossless progressive drill-down: summary | sources | versions | related.
        Always re-checks bilateral federation & erasure fences + reports honest source_expired / edited / erased!
        """
        await self.ensure_schema()
        cid = int(chat_id)
        m_id = int(re.sub(r"[^0-9]", "", str(ref or "")) or 0)
        if not m_id:
            return {"ok": False, "error": f"Некорректный ref: {ref}"}
        fed_peers = await self.get_federated_peers(cid)
        peer_ids = {int(p["chat_id"]) for p in fed_peers}
        allowed_scopes = [0, cid, *sorted(peer_ids)]
        ph_sc = ",".join("?" for _ in allowed_scopes)
        cur = await self.conn.execute(f"SELECT * FROM memory_items WHERE id = ? AND scope_chat_id IN ({ph_sc})", (m_id, *allowed_scopes))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": "Запись не найдена в этом чате"}
        d = dict(row)
        item_cid = int(d["scope_chat_id"])
        # Federated access guard: peer item MUST be share_scope='federated' and natively originated in that peer!
        if item_cid not in (0, cid):
            if str(d.get("share_scope") or "federated") != "federated":
                return {"ok": False, "error": "Запись локальна для другого чата"}
            if int(d.get("origin_chat_id") or item_cid) != item_cid:
                return {"ok": False, "error": "Запись недоступна по правилу 1-hop федерации"}
            if str(d.get("family") or "") not in ("atomic", "situation", "portrait"):
                return {"ok": False, "error": "Этот слой памяти не передаётся между чатами"}
        # Re-check bilateral erasure fences (global 0 + source chat + requesting chat)!
        cur_f = await self.conn.execute(
            """SELECT 1 FROM memory_item_people p
               JOIN memory_erasure_fences f ON f.user_id = p.user_id AND f.chat_id IN (0, ?, ?)
               WHERE p.item_version_id = ? AND ? <= f.cutoff_ts LIMIT 1""",
            (cid, item_cid, m_id, float(d["authored_at"])),
        )
        if await cur_f.fetchone():
            return {"ok": False, "status": "erased", "error": "Запись недоступна (удалена по запросу приватности)"}

        v = str(view or "summary").lower()
        out: dict[str, Any] = {
            "ok": True,
            "id": m_id,
            "series_id": d["series_id"],
            "family": d["family"],
            "kind": d["kind"],
            "status": d["status"],
            "version_num": int(d["version_num"]),
            "authority_tier": int(d["authority_tier"]),
            "provenance": d["provenance"],
            "statement": d["statement"],
            "associative_cues": d["associative_cues"],
            "authored_at": d["authored_at"],
            "valid_from": d["valid_from"],
            "valid_to": d["valid_to"],
            "pinned": bool(d["pinned"]),
        }
        if v in ("sources", "summary"):
            c_ev = await self.conn.execute(
                "SELECT msg_id, speaker_user_id, polarity, authority_tier, snippet, created_at FROM memory_evidence WHERE item_version_id = ? ORDER BY id ASC",
                (m_id,),
            )
            sources = []
            for er in await c_ev.fetchall():
                mid = int(er["msg_id"] or 0)
                avail = "available"
                if mid > 0:
                    c_ms = await self.conn.execute(
                        "SELECT text FROM messages WHERE chat_id = ? AND msg_id = ?",
                        (item_cid or cid, mid),
                    )
                    mrow = await c_ms.fetchone()
                    if not mrow:
                        avail = "source_expired"
                sources.append({**dict(er), "availability": avail})
            out["sources"] = sources
        if v == "versions":
            fed_filter = (
                "AND COALESCE(m.share_scope, 'federated') = 'federated' AND COALESCE(m.origin_chat_id, m.scope_chat_id) = m.scope_chat_id"
                if item_cid not in (0, cid)
                else ""
            )
            c_vs = await self.conn.execute(
                f"""SELECT m.id, m.version_num, m.status, m.authority_tier, m.provenance, m.statement, m.valid_from, m.valid_to, m.recorded_at
                    FROM memory_items m
                    WHERE m.series_id = ? AND m.scope_chat_id = ?
                      AND m.status NOT IN ('erased', 'quarantined') {fed_filter}
                      AND NOT EXISTS (
                          SELECT 1 FROM memory_item_people p
                          JOIN memory_erasure_fences f ON f.user_id = p.user_id AND f.chat_id IN (0, ?, ?)
                          WHERE p.item_version_id = m.id AND m.authored_at <= f.cutoff_ts
                      )
                    ORDER BY m.version_num DESC LIMIT 20""",
                (d["series_id"], item_cid, cid, item_cid),
            )
            out["versions"] = [dict(r) for r in await c_vs.fetchall()]
        if v == "related":
            c_ed = await self.conn.execute(
                """SELECT e.id, e.src_version, e.dst_version, e.edge_type, e.weight, e.basis,
                          m.id AS target_id, m.family, m.statement
                   FROM memory_edges e
                   JOIN memory_items m ON m.id = CASE WHEN e.src_version = ? THEN e.dst_version ELSE e.src_version END
                   WHERE e.chat_id = ? AND e.active = 1 AND e.suppressed_by_admin = 0
                     AND (e.src_version = ? OR e.dst_version = ?)
                     AND m.status IN ('active', 'cooling')
                   LIMIT 16""",
                (m_id, cid, m_id, m_id),
            )
            out["related"] = [dict(r) for r in await c_ed.fetchall()]
        return out

    async def record_verified_use(self, *, turn_id: str, item_version_id: int, use_kind: str = "delivered_reference") -> bool:
        """Credit verified use ONCE per (turn_id, item_version_id, use_kind) — refreshes Eq. 3 use clock ONLY."""
        await self.ensure_schema()
        now = time.time()
        async with self.db._write_lock:
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO memory_verified_uses(turn_id, item_version_id, use_kind, created_at) VALUES(?, ?, ?, ?)",
                (str(turn_id), int(item_version_id), str(use_kind), now),
            )
            if (cur.rowcount or 0) <= 0:
                return False
            await self.conn.execute(
                "UPDATE memory_items SET verified_use_count = verified_use_count + 1, last_verified_use_at = ? WHERE id = ?",
                (now, int(item_version_id)),
            )
            await self.conn.execute(
                "UPDATE situation_details SET last_use_at = ? WHERE item_version_id = ?",
                (now, int(item_version_id)),
            )
            await self.conn.commit()
        return True

    # ==========================================================================
    # v6.0 Artifact Versioning (surgical edits of charts/images/PDFs/HTML/video)
    # ==========================================================================

    async def record_artifact_version(
        self,
        *,
        chat_id: int,
        artifact_key: str,
        file_path: str,
        recipe_code: str = "",
        msg_id: int = 0,
        meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        await self.ensure_schema()
        cid = int(chat_id)
        key = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(artifact_key or "artifact").strip())[:64] or "artifact"
        now = time.time()
        async with self.db._write_lock:
            cur_v = await self.conn.execute(
                "SELECT COALESCE(MAX(version_num), 0) AS mv FROM artifact_versions WHERE chat_id = ? AND artifact_key = ?",
                (cid, key),
            )
            row_v = await cur_v.fetchone()
            vnum = int(row_v["mv"] if row_v else 0) + 1
            cur = await self.conn.execute(
                """INSERT INTO artifact_versions(chat_id, msg_id, artifact_key, version_num, file_path, recipe_code, meta_json, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cid,
                    int(msg_id or 0),
                    key,
                    vnum,
                    str(file_path)[:300],
                    str(recipe_code or "")[:24000],
                    json.dumps(meta or {}, ensure_ascii=False)[:2000],
                    now,
                ),
            )
            await self.conn.commit()
            aid = int(cur.lastrowid or 0)
        return {"ok": True, "id": aid, "artifact_key": key, "version_num": vnum, "file_path": str(file_path)}

    async def list_artifact_versions(
        self, chat_id: int, *, artifact_key: str = "", limit: int = 20, include_owner_only: bool = True
    ) -> list[dict[str, Any]]:
        await self.ensure_schema()
        cid = int(chat_id)
        lim = max(1, min(100, int(limit)))
        if artifact_key.strip():
            cur = await self.conn.execute(
                "SELECT id, chat_id, msg_id, artifact_key, version_num, file_path, meta_json, created_at "
                "FROM artifact_versions WHERE chat_id = ? AND artifact_key = ? ORDER BY version_num DESC LIMIT ?",
                (cid, artifact_key.strip(), lim * 2),
            )
        else:
            cur = await self.conn.execute(
                "SELECT id, chat_id, msg_id, artifact_key, version_num, file_path, meta_json, created_at "
                "FROM artifact_versions WHERE chat_id = ? ORDER BY created_at DESC LIMIT ?",
                (cid, lim * 2),
            )
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
            except Exception:
                d["meta"] = {}
            if not include_owner_only and bool(d["meta"].get("owner_only")):
                continue
            out.append(d)
            if len(out) >= lim:
                break
        return out

    async def get_artifact_version(
        self, chat_id: int, key_or_id: Any, *, include_owner_only: bool = True
    ) -> Optional[dict[str, Any]]:
        await self.ensure_schema()
        cid = int(chat_id)
        raw = str(key_or_id or "").strip()
        if raw.isdigit():
            cur = await self.conn.execute(
                "SELECT * FROM artifact_versions WHERE chat_id = ? AND id = ?",
                (cid, int(raw)),
            )
            row = await cur.fetchone()
            rows = [row] if row else []
        else:
            cur = await self.conn.execute(
                "SELECT * FROM artifact_versions WHERE chat_id = ? AND artifact_key = ? ORDER BY version_num DESC LIMIT 10",
                (cid, raw),
            )
            rows = list(await cur.fetchall())
        for row in rows:
            d = dict(row)
            try:
                d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
            except Exception:
                d["meta"] = {}
            if not include_owner_only and bool(d["meta"].get("owner_only")):
                continue
            return d
        return None

    async def consolidate_chat_system2(self, chat_id: int) -> dict[str, Any]:
        """Zero-LLM System 2 consolidation:
          1. Recomputes Eq. 3 situation heat/hysteresis & publishes cache-stable world snapshot.
          2. Synthesizes zero-LLM `shared_specific_entity` associative edges between active items
             sharing a participant or specific cue — strictly honoring `suppressed_by_admin = 1`!
        """
        await self.ensure_schema()
        cid = int(chat_id)
        snap = await self.publish_world_snapshot(cid, force=False)
        now = time.time()
        edges_added = 0

        async with self.db._write_lock:
            cur = await self.conn.execute(
                """SELECT id, family, subject_user_id, associative_cues
                   FROM memory_items
                   WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
                     AND family IN ('atomic', 'situation', 'experience')
                   ORDER BY authored_at DESC LIMIT 160""",
                (cid,),
            )
            rows = [dict(r) for r in await cur.fetchall()]
            # Group by subject_user_id (>0) and by rare cues (appearing in 2..6 items to avoid hub creation!)
            by_uid: dict[int, list[int]] = {}
            by_cue: dict[str, list[int]] = {}
            for r in rows:
                iid = int(r["id"])
                suid = int(r["subject_user_id"] or 0)
                if suid > 0:
                    by_uid.setdefault(suid, []).append(iid)
                for c in str(r["associative_cues"] or "").split("|"):
                    cn = _norm_alias(c)
                    if len(cn) >= 4:
                        by_cue.setdefault(cn, []).append(iid)

            candidate_pairs: list[tuple[int, int, str, str]] = []
            for suid, iids in by_uid.items():
                if 2 <= len(iids) <= 8:
                    for a, b in zip(iids[:6], iids[1:6]):
                        if a != b:
                            candidate_pairs.append((min(a, b), max(a, b), "shared_specific_entity", f"subject_uid:{suid}"))
            for cue, iids in by_cue.items():
                if 2 <= len(iids) <= 5:
                    for a, b in zip(iids[:5], iids[1:5]):
                        if a != b:
                            candidate_pairs.append((min(a, b), max(a, b), "shared_specific_entity", f"cue:{cue[:40]}"))

            # INSERT OR IGNORE preserves UNIQUE(chat_id, src_version, dst_version, edge_type) AND NEVER overrides suppressed_by_admin=1!
            for s_id, d_id, etype, basis in candidate_pairs[:80]:
                cur_in = await self.conn.execute(
                    """INSERT OR IGNORE INTO memory_edges(
                         chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at
                       ) VALUES(?, ?, ?, ?, 'symmetric', ?, ?, 1, 0, ?)""",
                    (cid, s_id, d_id, etype, EDGE_WEIGHTS.get(etype, 0.60), basis, now),
                )
                if (cur_in.rowcount or 0) > 0:
                    edges_added += 1
            await self.conn.commit()
        return {"ok": True, "chat_id": cid, "edges_added": edges_added, "snapshot": snap}

    # ==========================================================================
    # System 2: Eq. 3 Heat & Snapshot Publisher + Full forget_me Cascade + Migration
    # ==========================================================================

    async def publish_world_snapshot(self, chat_id: int, *, force: bool = False) -> dict[str, Any]:
        """Recompute Eq. 3 heat/stages for L2 Situations and publish byte-stable L3 Culture + L2 Index snapshot.
        IMPORTANT: volatile heat numbers NEVER enter cached snapshot bytes; hash only changes when IDs/text change!
        """
        await self.ensure_schema()
        cid = int(chat_id)
        now = time.time()
        now_days = now / 86400.0

        async with self.db._write_lock:
            # 1. Refresh Eq. 3 heat & hysteresis transitions on all situations in this chat
            cur_s = await self.conn.execute(
                """SELECT m.id, m.statement, m.verified_use_count, m.status, s.title, s.stage, s.last_obs_at, s.last_use_at
                   FROM memory_items m
                   JOIN situation_details s ON s.item_version_id = m.id
                   WHERE m.scope_chat_id = ? AND m.family = 'situation' AND m.superseded_by_id IS NULL
                     AND m.status NOT IN ('erased', 'quarantined', 'superseded')""",
                (cid,),
            )
            active_sits: list[tuple[float, int, str, str]] = []
            for r in await cur_s.fetchall():
                h = compute_heat(
                    now_days=now_days,
                    last_obs_days=float(r["last_obs_at"]) / 86400.0,
                    last_use_days=float(r["last_use_at"]) / 86400.0,
                    verified_uses=int(r["verified_use_count"] or 0),
                    kind="situation",
                )
                new_st = next_situation_stage(str(r["stage"]), h)
                await self.conn.execute(
                    "UPDATE situation_details SET heat = ?, stage = ? WHERE item_version_id = ?",
                    (round(h, 4), new_st, int(r["id"])),
                )
                if new_st != str(r["status"]):
                    await self.conn.execute(
                        "UPDATE memory_items SET status = ? WHERE id = ?",
                        (new_st, int(r["id"])),
                    )
                    await self._sync_fts_row(int(r["id"]))
                if new_st in ("active", "cooling"):
                    active_sits.append((h, int(r["id"]), str(r["title"]), str(r["statement"])))

            # Select top 8 by heat, then sort DETERMINISTICALLY by id for prefix-cache stability!
            active_sits.sort(key=lambda x: (-x[0], x[1]))
            chosen_sits = sorted(active_sits[:8], key=lambda x: x[1])

            # 2. Load active L3 Culture Card items (deterministic order by id)
            cur_c = await self.conn.execute(
                """SELECT id, statement FROM memory_items
                   WHERE scope_chat_id = ? AND family = 'culture' AND status = 'active' AND superseded_by_id IS NULL
                   ORDER BY pinned DESC, id ASC LIMIT 8""",
                (cid,),
            )
            culture_rows = [dict(r) for r in await cur_c.fetchall()]

            parts: list[str] = []
            included_ids: list[int] = []
            if culture_rows:
                c_lines = []
                used_c = 0
                for cr in culture_rows:
                    ln = f"• [#{cr['id']}] {cr['statement'][:180]}"
                    if used_c + len(ln) > 1100 and c_lines:
                        break
                    c_lines.append(ln)
                    included_ids.append(int(cr["id"]))
                    used_c += len(ln)
                parts.append("Культура чата (L3):\n" + "\n".join(c_lines))

            if chosen_sits:
                s_lines = []
                used_s = 0
                for _h, sid, stitle, sstmt in chosen_sits:
                    ln = f"• S-{sid} · {stitle[:60]} · {sstmt[:95]}"
                    if used_s + len(ln) > 1200 and s_lines:
                        break
                    s_lines.append(ln)
                    included_ids.append(sid)
                    used_s += len(ln)
                parts.append("Активные ситуации (L2 Index — открой через memory_open):\n" + "\n".join(s_lines))

            world_text = "\n\n".join(parts)
            new_hash = hashlib.sha256(world_text.encode("utf-8")).hexdigest()[:16]

            cur_old = await self.conn.execute("SELECT snapshot_ver, content_hash FROM memory_snapshots WHERE chat_id = ?", (cid,))
            old = await cur_old.fetchone()
            if old and old["content_hash"] == new_hash and not force:
                await self.conn.commit()
                return {"ok": True, "changed": False, "snapshot_ver": int(old["snapshot_ver"]), "content_hash": new_hash}

            ver = (int(old["snapshot_ver"]) + 1) if old else 1
            await self.conn.execute(
                """INSERT INTO memory_snapshots(chat_id, snapshot_ver, content_hash, world_text, included_ids, published_at)
                   VALUES(?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                     snapshot_ver=excluded.snapshot_ver, content_hash=excluded.content_hash,
                     world_text=excluded.world_text, included_ids=excluded.included_ids, published_at=excluded.published_at""",
                (cid, ver, new_hash, world_text, json.dumps(included_ids), now),
            )
            await self.conn.commit()
        return {"ok": True, "changed": True, "snapshot_ver": ver, "content_hash": new_hash, "included_count": len(included_ids)}

    async def forget_user(self, *, chat_id: int, user_id: int, all_chats: bool = False) -> dict[str, Any]:
        """Full Memory 3.0 `forget_me` cascade:
        1. Bumps (global_epoch, chat_epoch) pair + writes durable `memory_erasure_fences`
        2. Immediately closes personal L1/portraits/aliases/edges/FTS
        3. Quarantines shared multi-person L2/L3 items referencing the user
        4. Invalidates chat world snapshot & dense cache
        5. Returns structured receipt!
        """
        await self.ensure_schema()
        now = time.time()
        uid = int(user_id)
        cid = 0 if all_chats else int(chat_id)
        # First invoke legacy forget_user_in_chat to bump memory_epochs & clear legacy rows atomically
        leg = await self.db.forget_user_in_chat(chat_id, uid, all_chats=all_chats)
        g_ep, c_ep = await self.db.get_memory_epoch(chat_id, uid)

        async with self.db._write_lock:
            scope_sql = "" if all_chats else "AND m.scope_chat_id = ?"
            params = (uid,) if all_chats else (uid, cid)
            cur_aff = await self.conn.execute(
                f"""SELECT DISTINCT m.id, m.scope_chat_id, m.family, m.subject_user_id
                    FROM memory_items m
                    LEFT JOIN memory_item_people p ON p.item_version_id = m.id
                    WHERE (m.subject_user_id = ? OR p.user_id = ?) {scope_sql}""",
                (uid, *params),
            )
            affected = [dict(r) for r in await cur_aff.fetchall()]
            erased_cnt = 0
            quarantined_cnt = 0
            touched_chats: set[int] = set()
            for r in affected:
                iid = int(r["id"])
                rcid = int(r["scope_chat_id"])
                touched_chats.add(rcid)
                if r["family"] in ("situation", "culture") and int(r["subject_user_id"]) != uid:
                    await self.conn.execute(
                        "UPDATE memory_items SET status = 'quarantined', modified_at = ? WHERE id = ?",
                        (now, iid),
                    )
                    quarantined_cnt += 1
                else:
                    await self.conn.execute(
                        "UPDATE memory_items SET status = 'erased', modified_at = ? WHERE id = ?",
                        (now, iid),
                    )
                    erased_cnt += 1
                await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (iid,))
                await self.conn.execute(
                    "UPDATE memory_edges SET active = 0 WHERE src_version = ? OR dst_version = ?",
                    (iid, iid),
                )

            if all_chats:
                await self.conn.execute("DELETE FROM entity_aliases WHERE user_id = ?", (uid,))
            else:
                await self.conn.execute("DELETE FROM entity_aliases WHERE chat_id = ? AND user_id = ?", (cid, uid))

            receipt = {
                "user_id": uid,
                "scope_chat_id": cid,
                "all_chats": all_chats,
                "cutoff_ts": now,
                "epochs": {"global": g_ep, "chat": c_ep},
                "erased_items": erased_cnt,
                "quarantined_shared_items": quarantined_cnt,
                "legacy_facts_deleted": int(leg.get("facts_deleted") or 0),
            }
            await self.conn.execute(
                """INSERT INTO memory_erasure_fences(chat_id, user_id, global_epoch, chat_epoch, cutoff_ts, receipt_json, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (cid, uid, g_ep, c_ep, now, json.dumps(receipt, ensure_ascii=False), now),
            )
            # Atomically invalidate cached world snapshots INSIDE the erasure transaction (crash-safe!)
            inv_chats = sorted(touched_chats | ({int(chat_id)} if not all_chats else set()))
            if inv_chats:
                ph_inv = ",".join("?" for _ in inv_chats)
                await self.conn.execute(f"DELETE FROM memory_snapshots WHERE chat_id IN ({ph_inv})", inv_chats)
            await self.conn.commit()

        for tc in touched_chats | ({int(chat_id)} if not all_chats else set()):
            self._bump_corpus_rev(tc)
            await self.publish_world_snapshot(tc, force=True)
        return receipt

    async def migrate_legacy_chat(self, chat_id: int) -> dict[str, int]:
        """Idempotent per-chat backfill from legacy dossier_facts, person_portraits, memory_palace & experience_journal."""
        await self.ensure_schema()
        cid = int(chat_id)
        counts = {"facts": 0, "portraits": 0, "palace": 0, "experiences": 0}

        # 1. dossier_facts -> L1 atomic
        cur_f = await self.conn.execute(
            "SELECT id, user_id, fact, updated_at FROM dossier_facts WHERE chat_id = ?",
            (cid,),
        )
        for r in await cur_f.fetchall():
            res = await self.upsert_memory_item(
                chat_id=cid,
                family="atomic",
                kind="fact",
                subject_user_id=int(r["user_id"] or 0),
                statement=str(r["fact"] or ""),
                provenance="legacy_unknown",
                authority_tier=int(AuthorityTier.PEER_ASSERTION),
                authored_at=float(r["updated_at"] or time.time()),
                legacy_ref=f"dossier_fact:{r['id']}",
            )
            if res.get("ok") and not res.get("deduped"):
                counts["facts"] += 1

        # 2. person_portraits -> L3 portrait + entity_aliases
        cur_p = await self.conn.execute(
            "SELECT * FROM person_portraits WHERE chat_id = ?",
            (cid,),
        )
        for r in await cur_p.fetchall():
            d = dict(r)
            uid = int(d["user_id"] or 0)
            res = await self.upsert_memory_item(
                chat_id=cid,
                family="portrait",
                kind="portrait",
                subject_user_id=uid,
                slot_key=f"portrait_{uid}",
                statement=str(d.get("portrait") or d.get("dynamic_note") or d.get("display_name") or "участник"),
                provenance="inferred",
                authority_tier=int(AuthorityTier.PEER_ASSERTION),
                authored_at=float(d.get("updated_at") or time.time()),
                portrait_meta=d,
                legacy_ref=f"portrait:{cid}:{uid}",
            )
            if uid > 0:
                for alias_raw in (d.get("display_name"), d.get("username")):
                    an = _norm_alias(str(alias_raw or ""))
                    if len(an) >= 2:
                        await self.conn.execute(
                            "INSERT OR IGNORE INTO entity_aliases(chat_id, alias_norm, display, user_id, valid_from, confidence) VALUES(?, ?, ?, ?, ?, 0.9)",
                            (cid, an, str(alias_raw or "")[:64], uid, time.time()),
                        )
                await self.conn.commit()
            if res.get("ok") and not res.get("deduped"):
                counts["portraits"] += 1

        # 3. memory_palace -> L1 open_loops / memes / events OR L2 situations
        cur_mp = await self.conn.execute(
            "SELECT * FROM memory_palace WHERE chat_id = ?",
            (cid,),
        )
        for r in await cur_mp.fetchall():
            d = dict(r)
            hall = str(d.get("hall") or "facts")
            fam = "situation" if hall == "events" and int(d.get("salience") or 5) >= 7 else "atomic"
            kind = "open_loop" if hall == "open_loops" else ("situation" if fam == "situation" else hall)
            cues = [x.strip() for x in str(d.get("keywords") or "").split() if len(x.strip()) >= 2][:8]
            res = await self.upsert_memory_item(
                chat_id=cid,
                family=fam,
                kind=kind,
                statement=str(d.get("quote") or ""),
                associative_cues=cues,
                provenance="legacy_unknown",
                authority_tier=int(AuthorityTier.PEER_ASSERTION),
                salience=int(d.get("salience") or 5),
                authored_at=float(d.get("created_at") or time.time()),
                title=str(d.get("room") or "")[:64] if fam == "situation" else "",
                legacy_ref=f"palace:{d['id']}",
            )
            if res.get("ok") and not res.get("deduped"):
                counts["palace"] += 1

        # 4. experience_journal -> experience family
        cur_e = await self.conn.execute(
            "SELECT * FROM experience_journal WHERE chat_id = ? AND active = 1",
            (cid,),
        )
        for r in await cur_e.fetchall():
            d = dict(r)
            stmt = f"{d.get('lesson', '')}" + (f" (ситуация: {d.get('situation', '')})" if d.get("situation") else "")
            res = await self.upsert_memory_item(
                chat_id=cid,
                family="experience",
                kind=str(d.get("episode_type") or "insight"),
                statement=stmt.strip(),
                provenance="inferred",
                authority_tier=int(AuthorityTier.PEER_ASSERTION),
                salience=int(d.get("salience") or 7),
                authored_at=float(d.get("created_at") or time.time()),
                legacy_ref=f"exp:{d['id']}",
            )
            if res.get("ok") and not res.get("deduped"):
                counts["experiences"] += 1

        await self.publish_world_snapshot(cid, force=True)
        return counts

    async def build_defrag_plan(self, chat_id: int) -> dict[str, Any]:
        """Dry-run memory-defrag analyzer: finds duplicate statements, cooling/archivable situations & stale items."""
        await self.ensure_schema()
        cid = int(chat_id)
        cur = await self.conn.execute(
            "SELECT id, family, statement, status, authored_at FROM memory_items WHERE scope_chat_id = ? AND status IN ('active', 'cooling') ORDER BY id ASC",
            (cid,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        seen_norm: dict[str, int] = {}
        duplicates: list[dict[str, Any]] = []
        for r in rows:
            norm = re.sub(r"\W+", " ", str(r["statement"] or "").lower()).strip()
            if norm in seen_norm:
                duplicates.append({"keep_id": seen_norm[norm], "duplicate_id": r["id"], "statement": r["statement"][:100]})
            else:
                seen_norm[norm] = int(r["id"])
        return {
            "chat_id": cid,
            "total_active": len(rows),
            "duplicates": duplicates[:30],
        }

    # ==========================================================================
    # Jobs, Exports & Verified Online Backups (Admin Panel 2.0 Screen 5)
    # ==========================================================================

    async def create_and_run_job(self, *, chat_id: int, job_type: str) -> dict[str, Any]:
        await self.ensure_schema()
        jid = f"job_{uuid.uuid4().hex[:10]}"
        now = time.time()
        async with self.db._write_lock:
            await self.conn.execute(
                "INSERT INTO memory_jobs(id, chat_id, job_type, status, progress_pct, detail, result_json, created_at, updated_at) VALUES(?, ?, ?, 'running', 10, ?, '{}', ?, ?)",
                (jid, int(chat_id), str(job_type), f"Started {job_type}", now, now),
            )
            await self.conn.commit()
        try:
            res: dict[str, Any] = {}
            if job_type == "migrate_chat":
                res = await self.migrate_legacy_chat(int(chat_id))
            elif job_type == "publish_snapshot":
                res = await self.publish_world_snapshot(int(chat_id), force=True)
            elif job_type == "defrag_plan":
                res = await self.build_defrag_plan(int(chat_id))
            elif job_type == "recompute_federation":
                res = await self.recompute_chat_federation()
            elif job_type == "consolidate_system2":
                res = await self.consolidate_chat_system2(int(chat_id))
            elif job_type == "reindex_fts":
                cur = await self.conn.execute("SELECT id FROM memory_items WHERE scope_chat_id = ?", (int(chat_id),))
                ids = [int(r["id"]) for r in await cur.fetchall()]
                async with self.db._write_lock:
                    for iid in ids:
                        await self._sync_fts_row(iid)
                    await self.conn.commit()
                self._bump_corpus_rev(int(chat_id))
                res = {"reindexed": len(ids)}
            else:
                res = {"note": f"No-op job type: {job_type}"}
            async with self.db._write_lock:
                await self.conn.execute(
                    "UPDATE memory_jobs SET status='completed', progress_pct=100, detail='Done', result_json=?, updated_at=? WHERE id=?",
                    (json.dumps(res, ensure_ascii=False), time.time(), jid),
                )
                await self.conn.commit()
            return {"ok": True, "id": jid, "status": "completed", "result": res}
        except Exception as e:
            async with self.db._write_lock:
                await self.conn.execute(
                    "UPDATE memory_jobs SET status='failed', detail=?, updated_at=? WHERE id=?",
                    (str(e)[:300], time.time(), jid),
                )
                await self.conn.commit()
            return {"ok": False, "id": jid, "status": "failed", "error": str(e)}

    async def export_chat_memory(self, chat_id: int, *, fmt: str = "json") -> dict[str, Any]:
        await self.ensure_schema()
        cid = int(chat_id)
        cur_i = await self.conn.execute(
            "SELECT * FROM memory_items WHERE scope_chat_id = ? AND status NOT IN ('erased', 'quarantined') ORDER BY family, id ASC",
            (cid,),
        )
        items = [dict(r) for r in await cur_i.fetchall()]
        cur_e = await self.conn.execute(
            "SELECT * FROM memory_edges WHERE chat_id = ? AND active = 1 ORDER BY id ASC",
            (cid,),
        )
        edges = [dict(r) for r in await cur_e.fetchall()]
        if fmt == "markdown":
            lines = [f"# Slavik Memory Export — chat `{cid}`", f"Items: {len(items)} · Edges: {len(edges)}", ""]
            for it in items:
                lines.append(f"- **[#{it['id']} {it['family']}/{it['status']} tier={it['authority_tier']}]** {it['statement']}")
            return {"format": "markdown", "content": "\n".join(lines)}
        return {"format": "json", "chat_id": cid, "items": items, "edges": edges}

    def verified_online_backup(self, dest_dir: Path) -> dict[str, Any]:
        """WAL-safe online SQLite backup + integrity_check verification."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        bak_path = dest_dir / f"slavik_backup_{int(time.time())}.db"
        src = sqlite3.connect(f"file:{self.db.path}?mode=ro", uri=True)
        dst = sqlite3.connect(str(bak_path))
        try:
            src.backup(dst)
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
            src.close()
        return {
            "ok": integrity == "ok",
            "path": str(bak_path),
            "size_bytes": bak_path.stat().st_size,
            "integrity_check": integrity,
        }
