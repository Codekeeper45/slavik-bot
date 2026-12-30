"""Controlled Self-Evolution & Experiential Learning Layer (v13 — Unified into `memory_items(family='self')`).

Design principles:
- NEVER mutates `SLAVIK_SELF_CORE` (immutable identity bedrock).
- NO external "director" rewriting Slavik: updates happen ONLY via Slavik's own voluntary
  `remember(family='self_evolution', ...)`, verified nightly `dream.py`, or batched `afterthought.py`.
- Single source of truth (v13): stores active/versioned autobiographical entries directly in
  `memory_items(family='self')` with real `superseded` history rows, `memory_evidence`, `memory_fts_v3`
  indexing, and unified IDs (`E-<id>` == `M-<id>`, zero ID collisions, compatible with `memory_media_links`).
  Falls back gracefully to the legacy `self_evolution` table only when `memory_items` has not been
  initialized (e.g., bare `Database` unit tests).
- Sparse updates only: cap active entries per chat (8) and global (6), auto-cooling stale
  low-salience items so prompt stays lean and never drifts or bloats.
- Full version trail (`version_num`, `prev_statement`, `evidence_ref`) + rollback via
  `memory_change(ref='E-id', op='archive'|'supersede')` and Web Panel API.
- Privacy/isolation gate: chat-specific discoveries stay in `scope_chat_id = chat_id` (`share_scope='local'`);
  global evolution entries require public SFW Slavik chat or explicit owner global scope.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import timedelta, timezone
from typing import Any, Optional, Sequence

log = logging.getLogger("slavik.evolution")
TZ_LOCAL = timezone(timedelta(hours=5))

VALID_EVOLUTION_CATEGORIES: frozenset[str] = frozenset({
    "view",           # пересмотренный или сформированный взгляд на тему
    "habit",          # прижившаяся локальная привычка/интонация в чате
    "community_note", # знание о комьюнити, ключевых людях и истории чата из расследований
    "lesson",         # практический вывод из прожитого опыта/ошибок
    "taste",          # субъективный вкус/предпочтение, сформированное в общении
    "pet_peeve",      # личная зацепка — что слегка раздражает или задевает без токсичности
    "curiosity",      # личная читательская/наблюдательская зарубка из веба, видео или чата
})

_EVOLUTION_DDL = """
CREATE TABLE IF NOT EXISTS self_evolution (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_chat_id  INTEGER NOT NULL DEFAULT 0,
    category       TEXT NOT NULL DEFAULT 'view',
    topic          TEXT NOT NULL,
    statement      TEXT NOT NULL,
    prev_statement TEXT NOT NULL DEFAULT '',
    evidence_ref   TEXT NOT NULL DEFAULT '',
    origin         TEXT NOT NULL DEFAULT 'self',
    version_num    INTEGER NOT NULL DEFAULT 1,
    salience       INTEGER NOT NULL DEFAULT 5,
    status         TEXT NOT NULL DEFAULT 'active',
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_self_evo_scope
    ON self_evolution(scope_chat_id, status, salience DESC, updated_at DESC);
"""

_EVO_READY_DBS: set[int] = set()
_MEM_ITEMS_READY_DBS: set[int] = set()


def _ro_conn(db: Any) -> Any:
    return getattr(db, "ro_conn", None) or getattr(db, "conn", None)


def _norm_topic(topic: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", str(topic or "").strip().lower().replace("ё", "е")).strip()


def _scope_token(chat_id: int) -> str:
    cid = int(chat_id)
    return f"scope_chat_{abs(cid)}_{'n' if cid < 0 else 'p'}"


def _norm_fts_text(s: str) -> str:
    return str(s or "").replace("ё", "е").replace("Ё", "Е")


def _pack_self_cues(topic: str, evidence_ref: str = "", origin: str = "self") -> str:
    parts = [str(topic or "").replace("|", "/").strip()[:80]]
    ev = str(evidence_ref or "").replace("|", "/").strip()[:120]
    if ev:
        parts.append(f"ref:{ev}")
    orig = str(origin or "self").replace("|", "/").strip()[:32]
    if orig:
        parts.append(f"origin:{orig}")
    return " | ".join(p for p in parts if p)


def _unpack_self_cues(cues: str, slot_key: str = "") -> tuple[str, str, str]:
    topic = ""
    evidence_ref = ""
    origin = "self"
    parts = [p.strip() for p in str(cues or "").split("|") if p.strip()]
    for idx, p in enumerate(parts):
        if p.startswith("ref:"):
            evidence_ref = p[4:].strip()
        elif p.startswith("origin:"):
            origin = p[7:].strip() or "self"
        elif idx == 0 and not topic:
            topic = p
    if not topic:
        sk = str(slot_key or "")
        topic = sk[5:].strip() if sk.startswith("self:") else sk
    return topic, evidence_ref, origin


def _row_to_evo_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    topic, ev_ref, orig = _unpack_self_cues(
        str(d.get("associative_cues") or ""),
        str(d.get("slot_key") or ""),
    )
    eid = int(d.get("id") or 0)
    return {
        "id": eid,
        "ref": f"E-{eid}",
        "scope_chat_id": int(d.get("scope_chat_id") or 0),
        "category": str(d.get("kind") or "view"),
        "topic": topic,
        "statement": str(d.get("statement") or ""),
        "prev_statement": str(d.get("prev_statement") or ""),
        "evidence_ref": ev_ref,
        "origin": orig,
        "version_num": int(d.get("version_num") or 1),
        "salience": int(d.get("salience") or 5),
        "status": str(d.get("status") or "active"),
        "created_at": float(d.get("authored_at") or d.get("recorded_at") or 0.0),
        "updated_at": float(d.get("modified_at") or d.get("recorded_at") or 0.0),
    }


async def _has_memory_items(db: Any) -> bool:
    conn = _ro_conn(db) or getattr(db, "conn", None)
    if db is None or conn is None:
        return False
    db_id = id(getattr(db, "conn", conn))
    if db_id in _MEM_ITEMS_READY_DBS:
        return True
    try:
        cur = await conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_items' LIMIT 1"
        )
        ok = (await cur.fetchone()) is not None
        if ok:
            _MEM_ITEMS_READY_DBS.add(db_id)
        return ok
    except Exception:
        return False


async def _upsert_self_fts(conn: Any, item_id: int, scope_chat_id: int, topic: str, statement: str, category: str) -> None:
    try:
        await conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
        await conn.execute(
            "INSERT INTO memory_fts_v3(scope, entity_aliases, body, associative_cues, item_id) VALUES (?, ?, ?, ?, ?)",
            (
                _scope_token(scope_chat_id),
                _norm_fts_text(topic),
                _norm_fts_text(statement),
                _norm_fts_text(f"{topic} {category}".strip()),
                int(item_id),
            ),
        )
    except Exception:
        pass


async def _delete_self_fts(conn: Any, item_id: int) -> None:
    try:
        await conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
    except Exception:
        pass


async def _insert_self_evidence(
    conn: Any,
    item_id: int,
    scope_chat_id: int,
    *,
    evidence_ref: str,
    origin: str,
    authority_tier: int,
    now: float,
) -> None:
    try:
        from .schema import source_revision
        m_mid = re.search(r"#(\d+)", str(evidence_ref or ""))
        msg_id = int(m_mid.group(1)) if m_mid else 0
        ev_key = f"self:{origin}:{evidence_ref or uuid.uuid4().hex[:10]}:{int(now * 1000)}"[:160]
        await conn.execute(
            """INSERT OR IGNORE INTO memory_evidence
               (item_version_id, chat_id, msg_id, content_rev, speaker_user_id, polarity,
                authority_tier, source_event_key, snippet, created_at)
               VALUES (?, ?, ?, ?, 0, 1, ?, ?, ?, ?)""",
            (int(item_id), int(scope_chat_id), msg_id, await source_revision(conn, scope_chat_id, msg_id, now),
             int(authority_tier), ev_key, str(evidence_ref or origin)[:180], now),
        )
    except Exception:
        pass


async def ensure_evolution_table(db: Any) -> None:
    if db is None or getattr(db, "conn", None) is None:
        return
    db_id = id(db.conn)
    if db_id in _EVO_READY_DBS:
        return
    lock = getattr(db, "_write_lock", None)
    if lock is not None:
        async with lock:
            if db_id in _EVO_READY_DBS:
                return
            await db.conn.executescript(_EVOLUTION_DDL)
            await db.conn.commit()
            _EVO_READY_DBS.add(db_id)
    else:
        await db.conn.executescript(_EVOLUTION_DDL)
        await db.conn.commit()
        _EVO_READY_DBS.add(db_id)


async def upsert_evolution_entry(
    db: Any,
    *,
    scope_chat_id: int,
    topic: str,
    statement: str,
    category: str = "view",
    evidence_ref: str = "",
    origin: str = "self",
    salience: int = 6,
    max_active_per_scope: int = 8,
    legacy_ref: Optional[str] = None,
) -> dict[str, Any]:
    """Sparse, versioned upsert into `memory_items(family='self')` (with legacy fallback)."""
    if db is None or getattr(db, "conn", None) is None:
        return {"ok": False, "error": "db_unavailable"}

    # Preserve migration, correction and forgetting. Automatic personality edits can be paused independently.
    if not legacy_ref and hasattr(db, "get_setting") and await db.get_setting("self_growth_enabled", "1") == "0":
        return {"ok": False, "error": "self_growth_paused", "detail": "Изменения характера отключены"}
    t_clean = str(topic or "").strip()[:80]
    s_clean = str(statement or "").strip()[:280]
    if not s_clean:
        return {"ok": False, "error": "empty_statement"}
    if not t_clean:
        t_clean = " ".join(s_clean.split()[:5])[:60]
    t_key = _norm_topic(t_clean)
    cat = str(category or "view").strip().lower()
    if cat not in VALID_EVOLUTION_CATEGORIES:
        cat = "view"
    orig = str(origin or "self").strip().lower()
    if orig not in ("self", "dream", "finding", "afterthought"):
        orig = "self"
    scid = int(scope_chat_id)
    sal = max(1, min(10, int(salience or 6)))
    ev_ref = str(evidence_ref or "").strip()[:120]
    now = time.time()

    if await _has_memory_items(db):
        slot_key = f"self:{t_key}"[:120]
        series_id = f"self:{scid}:{t_key}"[:120]
        vis_scope = "global" if scid == 0 else "chat"
        sh_scope = "federated" if scid == 0 else "local"
        prov = "self_confirmed" if orig in ("self", "finding", "afterthought") else "inferred"
        auth_tier = 3 if orig in ("self", "finding", "afterthought") else 2

        async def _do_mem() -> dict[str, Any]:
            cur = await db.conn.execute(
                """SELECT id, series_id, kind, statement, associative_cues, version_num, salience,
                          authored_at, valid_from, recorded_at, provenance, authority_tier
                   FROM memory_items
                   WHERE scope_chat_id = ? AND family = 'self' AND slot_key = ? AND status = 'active'
                   LIMIT 1""",
                (scid, slot_key),
            )
            existing = await cur.fetchone()
            if existing:
                ex_id = int(existing["id"])
                old_stmt = str(existing["statement"] or "").strip()
                old_ver = int(existing["version_num"] or 1)
                _, old_ev, _ = _unpack_self_cues(str(existing["associative_cues"] or ""), slot_key)
                if old_stmt == s_clean:
                    await db.conn.execute(
                        """UPDATE memory_items
                           SET modified_at = ?, last_confirmed_at = ?, salience = MAX(salience, ?)
                           WHERE id = ?""",
                        (now, now, sal, ex_id),
                    )
                    await db.conn.commit()
                    return {
                        "ok": True,
                        "id": ex_id,
                        "ref": f"E-{ex_id}",
                        "version": old_ver,
                        "op": "unchanged",
                    }
                # Stable head ID: archive the previous version as a real `superseded` history row!
                await db.conn.execute(
                    """INSERT INTO memory_items
                       (series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope,
                        family, kind, subject_user_id, slot_key, statement, associative_cues,
                        provenance, authority_tier, status, superseded_by_id, confidence, salience, pinned,
                        authored_at, valid_from, valid_to, recorded_at, modified_at, last_confirmed_at,
                        last_verified_use_at, verified_use_count, version_num)
                       VALUES (?, ?, ?, ?, ?, 'self', ?, 0, '', ?, ?, ?, ?, 'superseded', ?, 0.7, ?, 0,
                               ?, ?, ?, ?, ?, ?, 0.0, 0, ?)""",
                    (
                        str(existing["series_id"] or series_id),
                        scid,
                        scid,
                        vis_scope,
                        sh_scope,
                        str(existing["kind"] or cat),
                        old_stmt[:280],
                        str(existing["associative_cues"] or ""),
                        str(existing["provenance"] or prov),
                        int(existing["authority_tier"] or auth_tier),
                        ex_id,
                        int(existing["salience"] or sal),
                        float(existing["authored_at"] or now),
                        float(existing["valid_from"] or now),
                        now,
                        float(existing["recorded_at"] or now),
                        now,
                        now,
                        old_ver,
                    ),
                )
                new_ver = old_ver + 1
                merged_ev = ev_ref or old_ev
                cues_s = _pack_self_cues(t_clean, merged_ev, orig)
                await db.conn.execute(
                    """UPDATE memory_items
                       SET kind = ?, statement = ?, associative_cues = ?, provenance = ?, authority_tier = ?,
                           version_num = ?, salience = ?, modified_at = ?, last_confirmed_at = ?
                       WHERE id = ?""",
                    (cat, s_clean, cues_s, prov, auth_tier, new_ver, sal, now, now, ex_id),
                )
                await _upsert_self_fts(db.conn, ex_id, scid, t_clean, s_clean, cat)
                await _insert_self_evidence(
                    db.conn, ex_id, scid,
                    evidence_ref=merged_ev, origin=orig, authority_tier=auth_tier, now=now,
                )
                await db.conn.commit()
                return {
                    "ok": True,
                    "id": ex_id,
                    "ref": f"E-{ex_id}",
                    "version": new_ver,
                    "prev_statement": old_stmt[:200],
                    "op": "evolved",
                }

            cur_mx = await db.conn.execute(
                "SELECT COALESCE(MAX(version_num), 0) AS mx FROM memory_items WHERE series_id = ? AND scope_chat_id = ?",
                (series_id, scid),
            )
            mx_row = await cur_mx.fetchone()
            start_ver = int((mx_row["mx"] if mx_row else 0) or 0) + 1
            cues_s = _pack_self_cues(t_clean, ev_ref, orig)
            cur_i = await db.conn.execute(
                """INSERT INTO memory_items
                   (series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope,
                    family, kind, subject_user_id, slot_key, statement, associative_cues,
                    provenance, authority_tier, status, superseded_by_id, confidence, salience, pinned,
                    authored_at, valid_from, valid_to, recorded_at, modified_at, last_confirmed_at,
                    last_verified_use_at, verified_use_count, version_num, legacy_ref)
                   VALUES (?, ?, ?, ?, ?, 'self', ?, 0, ?, ?, ?, ?, ?, 'active', NULL, 0.78, ?, 0,
                           ?, ?, NULL, ?, ?, ?, 0.0, 0, ?, ?)""",
                (
                    series_id,
                    scid,
                    scid,
                    vis_scope,
                    sh_scope,
                    cat,
                    slot_key,
                    s_clean,
                    cues_s,
                    prov,
                    auth_tier,
                    sal,
                    now,
                    now,
                    now,
                    now,
                    now,
                    start_ver,
                    legacy_ref,
                ),
            )
            new_id = int(cur_i.lastrowid or 0)
            await _upsert_self_fts(db.conn, new_id, scid, t_clean, s_clean, cat)
            await _insert_self_evidence(
                db.conn, new_id, scid,
                evidence_ref=ev_ref, origin=orig, authority_tier=auth_tier, now=now,
            )
            # Auto-cool oldest lowest-salience active items if above cap
            cap = max(3, int(max_active_per_scope))
            await db.conn.execute(
                """UPDATE memory_items
                   SET status = 'cooling', modified_at = ?
                   WHERE scope_chat_id = ? AND family = 'self' AND status = 'active'
                     AND id NOT IN (
                         SELECT id FROM memory_items
                         WHERE scope_chat_id = ? AND family = 'self' AND status = 'active'
                         ORDER BY salience DESC, modified_at DESC LIMIT ?
                     )""",
                (now, scid, scid, cap),
            )
            await db.conn.commit()
            return {"ok": True, "id": new_id, "ref": f"E-{new_id}", "version": start_ver, "op": "created"}

        lock = getattr(db, "_write_lock", None)
        try:
            if lock is not None:
                async with lock:
                    return await _do_mem()
            return await _do_mem()
        except Exception as e:
            log.warning("upsert_evolution_entry(memory_items) failed scope=%s: %s", scid, e)
            return {"ok": False, "error": str(e)[:140]}

    # Legacy standalone fallback (when `memory_items` table is absent)
    await ensure_evolution_table(db)

    async def _do_legacy() -> dict[str, Any]:
        cur = await db.conn.execute(
            """SELECT id, topic, statement, prev_statement, evidence_ref, version_num, salience
               FROM self_evolution
               WHERE scope_chat_id = ? AND status = 'active'""",
            (scid,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        existing = next((r for r in rows if _norm_topic(r.get("topic") or "") == t_key), None)
        if existing:
            old_stmt = str(existing.get("statement") or "").strip()
            if old_stmt == s_clean:
                await db.conn.execute(
                    "UPDATE self_evolution SET updated_at=?, salience=MAX(salience, ?) WHERE id=?",
                    (now, sal, int(existing["id"])),
                )
                await db.conn.commit()
                return {
                    "ok": True,
                    "id": int(existing["id"]),
                    "ref": f"E-{int(existing['id'])}",
                    "version": int(existing.get("version_num") or 1),
                    "op": "unchanged",
                }
            new_ver = int(existing.get("version_num") or 1) + 1
            merged_ev = ev_ref or str(existing.get("evidence_ref") or "")
            await db.conn.execute(
                """UPDATE self_evolution
                   SET category=?, topic=?, statement=?, prev_statement=?, evidence_ref=?,
                       origin=?, version_num=?, salience=?, updated_at=?
                   WHERE id=?""",
                (cat, t_clean, s_clean, old_stmt[:240], merged_ev[:120], orig, new_ver, sal, now, int(existing["id"])),
            )
            await db.conn.commit()
            return {
                "ok": True,
                "id": int(existing["id"]),
                "ref": f"E-{int(existing['id'])}",
                "version": new_ver,
                "prev_statement": old_stmt[:200],
                "op": "evolved",
            }

        cur_i = await db.conn.execute(
            """INSERT INTO self_evolution
               (scope_chat_id, category, topic, statement, prev_statement, evidence_ref,
                origin, version_num, salience, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, '', ?, ?, 1, ?, 'active', ?, ?)""",
            (scid, cat, t_clean, s_clean, ev_ref, orig, sal, now, now),
        )
        new_id = int(cur_i.lastrowid or 0)
        cap = max(3, int(max_active_per_scope))
        await db.conn.execute(
            """UPDATE self_evolution SET status = 'cooled', updated_at = ?
               WHERE scope_chat_id = ? AND status = 'active'
                 AND id NOT IN (
                     SELECT id FROM self_evolution
                     WHERE scope_chat_id = ? AND status = 'active'
                     ORDER BY salience DESC, updated_at DESC LIMIT ?
                 )""",
            (now, scid, scid, cap),
        )
        await db.conn.commit()
        return {"ok": True, "id": new_id, "ref": f"E-{new_id}", "version": 1, "op": "created"}

    lock = getattr(db, "_write_lock", None)
    try:
        if lock is not None:
            async with lock:
                return await _do_legacy()
        return await _do_legacy()
    except Exception as e:
        log.warning("upsert_evolution_entry failed scope=%s: %s", scid, e)
        return {"ok": False, "error": str(e)[:140]}


async def list_evolution_entries(
    db: Any,
    chat_id: int,
    *,
    include_global: bool = True,
    status: str = "active",
    limit: int = 10,
) -> list[dict[str, Any]]:
    """List active (or all) `family='self'` autobiographical entries scoped to `chat_id` (+ optional global scope=0)."""
    if db is None or _ro_conn(db) is None:
        return []
    cid = int(chat_id)
    scopes = [cid, 0] if (include_global and cid != 0) else [cid]
    ph = ",".join("?" for _ in scopes)
    lim = max(1, min(50, int(limit)))

    if await _has_memory_items(db):
        try:
            prev_sub = (
                "(SELECT p.statement FROM memory_items p "
                " WHERE p.superseded_by_id = m.id ORDER BY p.version_num DESC, p.id DESC LIMIT 1) AS prev_statement"
            )
            if status == "all":
                cur = await _ro_conn(db).execute(
                    f"""SELECT m.*, {prev_sub}
                        FROM memory_items m
                        WHERE m.scope_chat_id IN ({ph}) AND m.family = 'self'
                          AND m.status NOT IN ('superseded', 'erased', 'quarantined')
                        ORDER BY CASE WHEN m.status='active' THEN 0 ELSE 1 END, m.salience DESC, m.modified_at DESC
                        LIMIT ?""",
                    (*scopes, lim),
                )
            elif status in ("cooled", "cooling"):
                cur = await _ro_conn(db).execute(
                    f"""SELECT m.*, {prev_sub}
                        FROM memory_items m
                        WHERE m.scope_chat_id IN ({ph}) AND m.family = 'self'
                          AND m.status IN ('cooling', 'cooled')
                        ORDER BY CASE WHEN m.scope_chat_id = ? THEN 0 ELSE 1 END, m.salience DESC, m.modified_at DESC
                        LIMIT ?""",
                    (*scopes, cid, lim),
                )
            else:
                cur = await _ro_conn(db).execute(
                    f"""SELECT m.*, {prev_sub}
                        FROM memory_items m
                        WHERE m.scope_chat_id IN ({ph}) AND m.family = 'self' AND m.status = ?
                        ORDER BY CASE WHEN m.scope_chat_id = ? THEN 0 ELSE 1 END, m.salience DESC, m.modified_at DESC
                        LIMIT ?""",
                    (*scopes, str(status), cid, lim),
                )
            return [_row_to_evo_dict(r) for r in await cur.fetchall()]
        except Exception as e:
            log.debug("list_evolution_entries(memory_items) skipped chat=%s: %s", cid, e)
            return []

    await ensure_evolution_table(db)
    try:
        if status == "all":
            cur = await _ro_conn(db).execute(
                f"""SELECT * FROM self_evolution
                    WHERE scope_chat_id IN ({ph})
                    ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, salience DESC, updated_at DESC
                    LIMIT ?""",
                (*scopes, lim),
            )
        else:
            cur = await _ro_conn(db).execute(
                f"""SELECT * FROM self_evolution
                    WHERE scope_chat_id IN ({ph}) AND status = ?
                    ORDER BY CASE WHEN scope_chat_id = ? THEN 0 ELSE 1 END, salience DESC, updated_at DESC
                    LIMIT ?""",
                (*scopes, str(status), cid, lim),
            )
        return [dict(r) for r in await cur.fetchall()]
    except Exception as e:
        log.debug("list_evolution_entries skipped chat=%s: %s", cid, e)
        return []


async def open_evolution_entry(db: Any, chat_id: int, ref: str) -> dict[str, Any]:
    """Open `E-<id>` entry for `memory_open` (reads `memory_items(family='self')` first, with legacy fallback)."""
    m = re.fullmatch(r"\s*E-?(\d+)\s*", str(ref or ""), flags=re.I)
    if not m:
        return {"ok": False, "error": "invalid_evolution_ref"}
    eid = int(m.group(1))
    if db is None or _ro_conn(db) is None:
        return {"ok": False, "error": "db_unavailable"}
    cid = int(chat_id)

    if await _has_memory_items(db):
        try:
            cur = await _ro_conn(db).execute(
                """SELECT m.*,
                          (SELECT p.statement FROM memory_items p
                           WHERE p.superseded_by_id = m.id ORDER BY p.version_num DESC, p.id DESC LIMIT 1) AS prev_statement
                   FROM memory_items m
                   WHERE m.id = ? AND m.family = 'self' AND m.scope_chat_id IN (0, ?)""",
                (eid, cid),
            )
            row = await cur.fetchone()
            if row:
                d = _row_to_evo_dict(row)
                d["ok"] = True
                # Hydrate linked visual/sticker media if present
                try:
                    c_ml = await _ro_conn(db).execute(
                        """SELECT media_source, media_key, role_in_memory, scope_chat_id
                           FROM memory_media_links
                           WHERE item_version_id = ?
                             AND scope_chat_id IN (0, ?)
                           ORDER BY id ASC LIMIT 8""",
                        (eid, cid),
                    )
                    ml = [
                        {"source": str(r["media_source"]), "key": str(r["media_key"]), "role": str(r["role_in_memory"])}
                        for r in await c_ml.fetchall()
                    ]
                    if ml:
                        d["media_links"] = ml
                except Exception:
                    pass
                return d
        except Exception as e:
            return {"ok": False, "error": str(e)[:140]}

    # Legacy fallback for standalone DBs or unmigrated E-ids
    await ensure_evolution_table(db)
    try:
        cur = await _ro_conn(db).execute(
            "SELECT * FROM self_evolution WHERE id = ? AND scope_chat_id IN (0, ?)",
            (eid, cid),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": f"Запись опыта E-{eid} не найдена"}
        d = dict(row)
        d["ok"] = True
        d["ref"] = f"E-{eid}"
        return d
    except Exception as e:
        return {"ok": False, "error": str(e)[:140]}


async def change_evolution_entry(
    db: Any,
    *,
    chat_id: int,
    ref: str,
    op: str,
    statement: str = "",
    is_owner: bool = False,
) -> dict[str, Any]:
    """Update (`supersede`) or roll back (`archive`/`delete`/`restore`) an `E-<id>` self-evolution entry."""
    m = re.fullmatch(r"\s*E-?(\d+)\s*", str(ref or ""), flags=re.I)
    if not m:
        return {"ok": False, "error": "invalid_evolution_ref"}
    eid = int(m.group(1))
    if db is None or getattr(db, "conn", None) is None:
        return {"ok": False, "error": "db_unavailable"}
    cid = int(chat_id)
    now = time.time()

    if await _has_memory_items(db):
        async def _do_mem() -> dict[str, Any]:
            cur = await db.conn.execute(
                "SELECT * FROM memory_items WHERE id = ? AND family = 'self'",
                (eid,),
            )
            row = await cur.fetchone()
            if not row:
                return {"_not_in_mem": True}
            d = dict(row)
            sc = int(d.get("scope_chat_id") or 0)
            if sc != 0 and sc != cid and not is_owner:
                return {"ok": False, "error": "forbidden", "detail": "Чужая чат-запись self_evolution"}
            if sc == 0 and not is_owner and op in ("delete", "archive", "retract", "remove"):
                return {"ok": False, "error": "forbidden", "detail": "Глобальную запись self_evolution может архивировать только Embro"}
            if op in ("archive", "delete", "retract", "remove"):
                await db.conn.execute(
                    "UPDATE memory_items SET status = 'archived', modified_at = ? WHERE id = ?",
                    (now, eid),
                )
                await _delete_self_fts(db.conn, eid)
                await db.conn.commit()
                return {"ok": True, "ref": f"E-{eid}", "op": "archived"}
            if op in ("restore", "unarchive"):
                # Ensure no active slot conflict before restoring
                sk = str(d.get("slot_key") or "")
                if sk:
                    await db.conn.execute(
                        """UPDATE memory_items SET status = 'cooling', modified_at = ?
                           WHERE scope_chat_id = ? AND family = 'self' AND slot_key = ?
                             AND status = 'active' AND id != ?""",
                        (now, sc, sk, eid),
                    )
                await db.conn.execute(
                    "UPDATE memory_items SET status = 'active', modified_at = ? WHERE id = ?",
                    (now, eid),
                )
                topic, _, _ = _unpack_self_cues(str(d.get("associative_cues") or ""), sk)
                await _upsert_self_fts(db.conn, eid, sc, topic, str(d.get("statement") or ""), str(d.get("kind") or "view"))
                await db.conn.commit()
                return {"ok": True, "ref": f"E-{eid}", "op": "restored"}
            new_s = str(statement or "").strip()[:280]
            if not new_s:
                return {"ok": False, "error": "Нужен непустой statement для обновления E-записи"}
            old_s = str(d.get("statement") or "").strip()
            old_ver = int(d.get("version_num") or 1)
            new_ver = old_ver + 1
            # Snapshot old version as superseded row
            await db.conn.execute(
                """INSERT INTO memory_items
                   (series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope,
                    family, kind, subject_user_id, slot_key, statement, associative_cues,
                    provenance, authority_tier, status, superseded_by_id, confidence, salience, pinned,
                    authored_at, valid_from, valid_to, recorded_at, modified_at, last_confirmed_at,
                    last_verified_use_at, verified_use_count, version_num)
                   VALUES (?, ?, ?, ?, ?, 'self', ?, 0, '', ?, ?, ?, ?, 'superseded', ?, 0.7, ?, 0,
                           ?, ?, ?, ?, ?, ?, 0.0, 0, ?)""",
                (
                    str(d.get("series_id") or f"self:{sc}:{eid}"),
                    sc,
                    sc,
                    str(d.get("visibility_scope") or ("global" if sc == 0 else "chat")),
                    str(d.get("share_scope") or ("federated" if sc == 0 else "local")),
                    str(d.get("kind") or "view"),
                    old_s[:280],
                    str(d.get("associative_cues") or ""),
                    str(d.get("provenance") or "self_confirmed"),
                    int(d.get("authority_tier") or 3),
                    eid,
                    int(d.get("salience") or 6),
                    float(d.get("authored_at") or now),
                    float(d.get("valid_from") or now),
                    now,
                    float(d.get("recorded_at") or now),
                    now,
                    now,
                    old_ver,
                ),
            )
            await db.conn.execute(
                """UPDATE memory_items
                   SET statement = ?, version_num = ?, status = 'active', modified_at = ?, last_confirmed_at = ?
                   WHERE id = ?""",
                (new_s, new_ver, now, now, eid),
            )
            topic, _, _ = _unpack_self_cues(str(d.get("associative_cues") or ""), str(d.get("slot_key") or ""))
            await _upsert_self_fts(db.conn, eid, sc, topic, new_s, str(d.get("kind") or "view"))
            await db.conn.commit()
            return {"ok": True, "ref": f"E-{eid}", "op": "superseded", "version": new_ver, "prev_statement": old_s[:180]}

        lock = getattr(db, "_write_lock", None)
        try:
            res_m = await (_do_mem() if lock is None else _run_locked(lock, _do_mem))
            if not res_m.get("_not_in_mem"):
                return res_m
        except Exception as e:
            return {"ok": False, "error": str(e)[:140]}

    # Legacy fallback
    await ensure_evolution_table(db)

    async def _do_legacy() -> dict[str, Any]:
        cur = await db.conn.execute("SELECT * FROM self_evolution WHERE id = ?", (eid,))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": f"Запись E-{eid} не найдена"}
        d = dict(row)
        sc = int(d.get("scope_chat_id") or 0)
        if sc != 0 and sc != cid and not is_owner:
            return {"ok": False, "error": "forbidden", "detail": "Чужая чат-запись self_evolution"}
        if sc == 0 and not is_owner and op in ("delete", "archive", "retract", "remove"):
            return {"ok": False, "error": "forbidden", "detail": "Глобальную запись self_evolution может архивировать только Embro"}
        if op in ("archive", "delete", "retract", "remove"):
            await db.conn.execute(
                "UPDATE self_evolution SET status = 'archived', updated_at = ? WHERE id = ?",
                (now, eid),
            )
            await db.conn.commit()
            return {"ok": True, "ref": f"E-{eid}", "op": "archived"}
        if op in ("restore", "unarchive"):
            await db.conn.execute(
                "UPDATE self_evolution SET status = 'active', updated_at = ? WHERE id = ?",
                (now, eid),
            )
            await db.conn.commit()
            return {"ok": True, "ref": f"E-{eid}", "op": "restored"}
        new_s = str(statement or "").strip()[:280]
        if not new_s:
            return {"ok": False, "error": "Нужен непустой statement для обновления E-записи"}
        old_s = str(d.get("statement") or "").strip()
        new_ver = int(d.get("version_num") or 1) + 1
        await db.conn.execute(
            """UPDATE self_evolution
               SET statement=?, prev_statement=?, version_num=?, status='active', updated_at=?
               WHERE id=?""",
            (new_s, old_s[:240], new_ver, now, eid),
        )
        await db.conn.commit()
        return {"ok": True, "ref": f"E-{eid}", "op": "superseded", "version": new_ver, "prev_statement": old_s[:180]}

    lock = getattr(db, "_write_lock", None)
    try:
        if lock is not None:
            async with lock:
                return await _do_legacy()
        return await _do_legacy()
    except Exception as e:
        return {"ok": False, "error": str(e)[:140]}


async def _run_locked(lock: Any, coro_fn: Any) -> Any:
    async with lock:
        return await coro_fn()


async def search_self_entries(db: Any, chat_id: int, query: str, *, limit: int = 2) -> list[dict[str, Any]]:
    """Self-memory the 8 December way: only what fits the conversation, shaped as `О СЕБЕ` lore rows.

    Full-text search over active `memory_items(family='self')` of this chat and the global scope (0).
    """
    lim = max(0, min(6, int(limit)))
    if lim == 0 or db is None or _ro_conn(db) is None or not await _has_memory_items(db):
        return []
    from .engine import _build_multi_scope_fts_match

    match = _build_multi_scope_fts_match([int(chat_id), 0], str(query or "")[:400])
    if not match:
        return []
    try:
        cur = await _ro_conn(db).execute(
            """SELECT m.* FROM memory_fts_v3 f JOIN memory_items m ON m.id = f.item_id
               WHERE memory_fts_v3 MATCH ? AND m.scope_chat_id IN (0, ?) AND m.family = 'self' AND m.status = 'active'
                 AND m.superseded_by_id IS NULL
               ORDER BY rank LIMIT ?""",
            (match, int(chat_id), lim),
        )
        rows = await cur.fetchall()
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for r in rows or ():
        e = _row_to_evo_dict(r)
        stmt = str(e.get("statement") or "").replace("\n", " ").strip()
        if stmt:
            out.append({"slug": f"self_mem_{int(e.get('id') or 0)}", "title": str(e.get("topic") or "").strip()[:75], "content": stmt})
    return out


def format_self_evolution_block(entries: Sequence[dict[str, Any]], *, max_chars: int = 720) -> str:
    """Render compact unified autobiographical trajectory for `dyn_ctx` (0% KV-cache impact, never overwrites core)."""
    if not entries:
        return ""
    lines: list[str] = []
    used = 0
    for e in entries:
        eid = int(e.get("id") or 0)
        cat = str(e.get("category") or "view")
        ver = int(e.get("version_num") or 1)
        topic = str(e.get("topic") or "").strip()[:42]
        stmt = str(e.get("statement") or "").replace("\n", " ").strip()[:145]
        prev = str(e.get("prev_statement") or "").strip()
        ver_tag = f" v{ver}" if ver > 1 else ""
        shift = f" (раньше: {prev[:65]})" if prev else ""
        line = f"• [E-{eid} {cat}{ver_tag}] {topic}: {stmt}{shift}"
        if used + len(line) + 1 > max_chars and lines:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


async def _attach_migrated_prev_statement(db: Any, head_id: int, prev_part: str) -> None:
    """Attach a real `superseded` v1 history row when migrating an entry that already carries `prev_statement`."""
    if not prev_part or not head_id:
        return
    now = time.time()
    if await _has_memory_items(db):
        async def _do_m() -> None:
            cur = await db.conn.execute("SELECT * FROM memory_items WHERE id = ? AND family = 'self'", (int(head_id),))
            row = await cur.fetchone()
            if not row:
                return
            c_ex = await db.conn.execute("SELECT 1 FROM memory_items WHERE superseded_by_id = ? LIMIT 1", (int(head_id),))
            if await c_ex.fetchone():
                return
            d = dict(row)
            await db.conn.execute(
                """INSERT INTO memory_items
                   (series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope,
                    family, kind, subject_user_id, slot_key, statement, associative_cues,
                    provenance, authority_tier, status, superseded_by_id, confidence, salience, pinned,
                    authored_at, valid_from, valid_to, recorded_at, modified_at, last_confirmed_at,
                    last_verified_use_at, verified_use_count, version_num)
                   VALUES (?, ?, ?, ?, ?, 'self', ?, 0, '', ?, ?, ?, ?, 'superseded', ?, 0.7, ?, 0,
                           ?, ?, ?, ?, ?, ?, 0.0, 0, 1)""",
                (
                    str(d.get("series_id") or f"self:{d.get('scope_chat_id', 0)}:{head_id}"),
                    int(d.get("scope_chat_id") or 0),
                    int(d.get("origin_chat_id") or 0),
                    str(d.get("visibility_scope") or "chat"),
                    str(d.get("share_scope") or "local"),
                    str(d.get("kind") or "view"),
                    str(prev_part)[:280],
                    str(d.get("associative_cues") or ""),
                    str(d.get("provenance") or "inferred"),
                    int(d.get("authority_tier") or 2),
                    int(head_id),
                    int(d.get("salience") or 6),
                    float(d.get("authored_at") or now),
                    float(d.get("valid_from") or now),
                    now,
                    float(d.get("recorded_at") or now),
                    now,
                    now,
                ),
            )
            await db.conn.execute(
                "UPDATE memory_items SET version_num = MAX(version_num, 2) WHERE id = ?",
                (int(head_id),),
            )
            await db.conn.commit()

        lock = getattr(db, "_write_lock", None)
        if lock is not None:
            async with lock:
                await _do_m()
        else:
            await _do_m()
        return

    # Legacy table update
    lock = getattr(db, "_write_lock", None)
    if lock is not None:
        async with lock:
            await db.conn.execute(
                "UPDATE self_evolution SET prev_statement=?, version_num=MAX(version_num, 2) WHERE id=? AND prev_statement=''",
                (prev_part[:240], int(head_id)),
            )
            await db.conn.commit()
    else:
        await db.conn.execute(
            "UPDATE self_evolution SET prev_statement=?, version_num=MAX(version_num, 2) WHERE id=? AND prev_statement=''",
            (prev_part[:240], int(head_id)),
        )
        await db.conn.commit()


async def migrate_self_evolution_to_memory_items(
    db: Any,
    *,
    skip_ids: Sequence[int] = (),
) -> dict[str, int]:
    """Idempotently migrate legacy `self_evolution` table rows into unified `memory_items(family='self')`."""
    if db is None or getattr(db, "conn", None) is None or not await _has_memory_items(db):
        return {"scanned": 0, "migrated": 0, "skipped": 0}
    try:
        c_tbl = await _ro_conn(db).execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='self_evolution' LIMIT 1"
        )
        if not await c_tbl.fetchone():
            return {"scanned": 0, "migrated": 0, "skipped": 0}
        cur = await _ro_conn(db).execute("SELECT * FROM self_evolution ORDER BY id ASC")
        rows = [dict(r) for r in await cur.fetchall()]
    except Exception:
        return {"scanned": 0, "migrated": 0, "skipped": 0}

    skip_set = {int(x) for x in skip_ids}
    scanned = 0
    migrated = 0
    skipped = 0
    for row in rows:
        scanned += 1
        old_id = int(row.get("id") or 0)
        lref = f"self_evo_legacy:{old_id}"
        if old_id in skip_set or str(row.get("status") or "") == "archived":
            skipped += 1
            continue
        c_ex = await _ro_conn(db).execute(
            "SELECT id FROM memory_items WHERE legacy_ref = ? LIMIT 1",
            (lref,),
        )
        if await c_ex.fetchone():
            skipped += 1
            continue
        scid = int(row.get("scope_chat_id") or 0)
        topic = str(row.get("topic") or "").strip()[:80]
        stmt = str(row.get("statement") or "").strip()[:280]
        if not stmt:
            skipped += 1
            continue
        existing_same = await list_evolution_entries(db, scid, include_global=False, status="all", limit=50)
        tkey = _norm_topic(topic)
        if any(_norm_topic(e.get("topic") or "") == tkey for e in existing_same):
            skipped += 1
            continue
        res = await upsert_evolution_entry(
            db,
            scope_chat_id=scid,
            topic=topic,
            statement=stmt,
            category=str(row.get("category") or "view"),
            evidence_ref=str(row.get("evidence_ref") or ""),
            origin=str(row.get("origin") or "self"),
            salience=int(row.get("salience") or 6),
            max_active_per_scope=12,
            legacy_ref=lref,
        )
        if res.get("ok") and res.get("id"):
            new_id = int(res["id"])
            prev_s = str(row.get("prev_statement") or "").strip()
            if prev_s:
                try:
                    await _attach_migrated_prev_statement(db, new_id, prev_s)
                except Exception:
                    pass
            old_status = str(row.get("status") or "active")
            if old_status in ("cooled", "cooling"):
                try:
                    lock = getattr(db, "_write_lock", None)
                    if lock is not None:
                        async with lock:
                            await db.conn.execute(
                                "UPDATE memory_items SET status = 'cooling' WHERE id = ?",
                                (new_id,),
                            )
                            await db.conn.commit()
                    else:
                        await db.conn.execute(
                            "UPDATE memory_items SET status = 'cooling' WHERE id = ?",
                            (new_id,),
                        )
                        await db.conn.commit()
                except Exception:
                    pass
            migrated += 1
        else:
            skipped += 1
    return {"scanned": scanned, "migrated": migrated, "skipped": skipped}


async def migrate_self_notes_to_evolution(db: Any) -> dict[str, int]:
    """Idempotently unify legacy `self_note_*` lore rows into unified `memory_items(family='self')`."""
    if db is None or getattr(db, "conn", None) is None or not hasattr(db, "list_lore"):
        return {"scanned": 0, "migrated": 0, "skipped": 0}
    try:
        all_lore = await db.list_lore()
    except Exception:
        return {"scanned": 0, "migrated": 0, "skipped": 0}
    scanned = 0
    migrated = 0
    skipped = 0
    for row in all_lore or ():
        slug = str(row.get("slug") or "")
        if not slug.startswith("self_note_"):
            continue
        scanned += 1
        scope_raw = str(row.get("scope") or "global").strip()
        if scope_raw == "global":
            scid = 0
        elif scope_raw.startswith("chat_"):
            try:
                scid = int(scope_raw.split("_", 1)[1])
            except Exception:
                scid = 0
        else:
            scid = 0
        topic = str(row.get("title") or "").strip()[:75]
        content = str(row.get("content") or "").strip()
        if not topic or not content:
            skipped += 1
            continue
        cur_part = content.split(" Раньше думал:")[0].strip()
        prev_part = content.split(" Раньше думал:", 1)[1].strip()[:220] if " Раньше думал:" in content else ""
        m_ref = re.search(r"#(\d+)", cur_part)
        ev_ref = f"#{m_ref.group(1)}" if m_ref else slug
        clean_stmt = re.sub(r"\s*\(сам сказал[^)]*\)\s*$", "", cur_part).strip()[:260]
        if not clean_stmt:
            skipped += 1
            continue
        existing = await list_evolution_entries(db, scid, include_global=False, status="all", limit=50)
        tkey = _norm_topic(topic)
        if any(_norm_topic(e.get("topic") or "") == tkey for e in existing):
            skipped += 1
            continue
        res = await upsert_evolution_entry(
            db,
            scope_chat_id=scid,
            topic=topic,
            statement=clean_stmt,
            category="view",
            evidence_ref=ev_ref,
            origin="dream",
            salience=6,
            max_active_per_scope=10,
        )
        if res.get("ok"):
            if prev_part and res.get("id"):
                try:
                    await _attach_migrated_prev_statement(db, int(res["id"]), prev_part)
                except Exception:
                    pass
            migrated += 1
        else:
            skipped += 1
    return {"scanned": scanned, "migrated": migrated, "skipped": skipped}


async def list_curiosity_bookmarks(db: Any, *, chat_id: int = 0, limit: int = 4) -> list[dict[str, Any]]:
    """Return Slavik's latest genuine curiosity/taste/view evolution notes to feed LivingEngine & associations."""
    if db is None or _ro_conn(db) is None:
        return []
    scopes = [int(chat_id), 0] if int(chat_id or 0) != 0 else [0]
    ph = ",".join("?" for _ in scopes)
    lim = max(1, min(12, int(limit or 4)))

    if await _has_memory_items(db):
        try:
            cur = await _ro_conn(db).execute(
                f"""SELECT m.*,
                           (SELECT p.statement FROM memory_items p
                            WHERE p.superseded_by_id = m.id ORDER BY p.version_num DESC, p.id DESC LIMIT 1) AS prev_statement
                    FROM memory_items m
                    WHERE m.scope_chat_id IN ({ph}) AND m.family = 'self' AND m.status = 'active'
                      AND m.kind IN ('curiosity', 'taste', 'view', 'pet_peeve')
                    ORDER BY CASE WHEN m.kind = 'curiosity' THEN 0 WHEN m.kind = 'taste' THEN 1 ELSE 2 END,
                             m.salience DESC, m.modified_at DESC
                    LIMIT ?""",
                (*scopes, lim),
            )
            return [_row_to_evo_dict(r) for r in await cur.fetchall()]
        except Exception:
            return []

    await ensure_evolution_table(db)
    try:
        cur = await _ro_conn(db).execute(
            f"""SELECT id, scope_chat_id, category, topic, statement, prev_statement, evidence_ref, updated_at
                FROM self_evolution
                WHERE scope_chat_id IN ({ph}) AND status = 'active'
                  AND category IN ('curiosity', 'taste', 'view', 'pet_peeve')
                ORDER BY CASE WHEN category = 'curiosity' THEN 0 WHEN category = 'taste' THEN 1 ELSE 2 END,
                         salience DESC, updated_at DESC
                LIMIT ?""",
            (*scopes, lim),
        )
        return [dict(r) for r in await cur.fetchall()]
    except Exception:
        return []
