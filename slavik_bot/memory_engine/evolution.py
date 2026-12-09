"""Controlled Self-Evolution & Experiential Learning Layer (v12.3.0).

Design principles:
- NEVER mutates `SLAVIK_SELF_CORE` (immutable identity bedrock).
- NO external "director" rewriting Slavik: updates happen ONLY via Slavik's own voluntary
  `remember(family='self_evolution', ...)` or verified nightly `dream.py` reflection.
- Sparse updates only: cap active entries per chat (8) and global (6), auto-cooling stale
  low-salience items so prompt stays lean and never drifts or bloats.
- Full version trail (`version_num`, `prev_statement`, `evidence_ref`) + rollback via
  `memory_change(ref='E-id', op='archive'|'supersede')` and Web Panel API.
- Privacy/isolation gate: chat-specific discoveries stay in `scope_chat_id = chat_id`;
  global evolution entries require public SFW Slavik chat or explicit owner global scope.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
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


def _ro_conn(db: Any) -> Any:
    return getattr(db, "ro_conn", None) or getattr(db, "conn", None)


def _norm_topic(topic: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", str(topic or "").strip().lower().replace("ё", "е")).strip()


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
) -> dict[str, Any]:
    """Sparse, versioned upsert into `self_evolution` with automatic cooling when cap is exceeded."""
    if db is None or getattr(db, "conn", None) is None:
        return {"ok": False, "error": "db_unavailable"}
    await ensure_evolution_table(db)

    t_clean = str(topic or "").strip()[:80]
    s_clean = str(statement or "").strip()[:280]
    if not s_clean:
        return {"ok": False, "error": "empty_statement"}
    if not t_clean:
        # Derive concise topic from first 5 words of statement
        t_clean = " ".join(s_clean.split()[:5])[:60]
    t_key = _norm_topic(t_clean)
    cat = str(category or "view").strip().lower()
    if cat not in VALID_EVOLUTION_CATEGORIES:
        cat = "view"
    orig = str(origin or "self").strip().lower()
    if orig not in ("self", "dream", "finding"):
        orig = "self"
    scid = int(scope_chat_id)
    sal = max(1, min(10, int(salience or 6)))
    ev_ref = str(evidence_ref or "").strip()[:120]
    now = time.time()

    async def _do() -> dict[str, Any]:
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
                # Identical statement -> no-op sparse refresh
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
        # Auto-cool oldest lowest-salience active items if above cap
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
                return await _do()
        return await _do()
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
    """List active (or all) `self_evolution` entries scoped to `chat_id` (+ optional global scope=0)."""
    if db is None or _ro_conn(db) is None:
        return []
    await ensure_evolution_table(db)
    cid = int(chat_id)
    scopes = [cid, 0] if (include_global and cid != 0) else [cid]
    ph = ",".join("?" for _ in scopes)
    try:
        if status == "all":
            cur = await _ro_conn(db).execute(
                f"""SELECT * FROM self_evolution
                    WHERE scope_chat_id IN ({ph})
                    ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, salience DESC, updated_at DESC
                    LIMIT ?""",
                (*scopes, max(1, min(50, int(limit)))),
            )
        else:
            cur = await _ro_conn(db).execute(
                f"""SELECT * FROM self_evolution
                    WHERE scope_chat_id IN ({ph}) AND status = ?
                    ORDER BY CASE WHEN scope_chat_id = ? THEN 0 ELSE 1 END, salience DESC, updated_at DESC
                    LIMIT ?""",
                (*scopes, str(status), cid, max(1, min(50, int(limit)))),
            )
        return [dict(r) for r in await cur.fetchall()]
    except Exception as e:
        log.debug("list_evolution_entries skipped chat=%s: %s", cid, e)
        return []


async def open_evolution_entry(db: Any, chat_id: int, ref: str) -> dict[str, Any]:
    """Open `E-<id>` entry for `memory_open`."""
    m = re.fullmatch(r"\s*E-?(\d+)\s*", str(ref or ""), flags=re.I)
    if not m:
        return {"ok": False, "error": "invalid_evolution_ref"}
    eid = int(m.group(1))
    if db is None or _ro_conn(db) is None:
        return {"ok": False, "error": "db_unavailable"}
    await ensure_evolution_table(db)
    try:
        cur = await _ro_conn(db).execute(
            "SELECT * FROM self_evolution WHERE id = ? AND scope_chat_id IN (0, ?)",
            (eid, int(chat_id)),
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
    """Update (`supersede`) or roll back (`archive`/`delete`) an `E-<id>` self-evolution entry."""
    m = re.fullmatch(r"\s*E-?(\d+)\s*", str(ref or ""), flags=re.I)
    if not m:
        return {"ok": False, "error": "invalid_evolution_ref"}
    eid = int(m.group(1))
    if db is None or getattr(db, "conn", None) is None:
        return {"ok": False, "error": "db_unavailable"}
    await ensure_evolution_table(db)
    cid = int(chat_id)
    now = time.time()

    async def _do() -> dict[str, Any]:
        cur = await db.conn.execute("SELECT * FROM self_evolution WHERE id = ?", (eid,))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": f"Запись E-{eid} не найдена"}
        d = dict(row)
        sc = int(d.get("scope_chat_id") or 0)
        if sc != 0 and sc != cid and not is_owner:
            return {"ok": False, "error": "forbidden", "detail": "Чужая чат-запись self_evolution"}
        if sc == 0 and not is_owner and op in ("delete", "archive", "retract", "remove"):
            return {"ok": False, "error": "forbidden", "detail": "Глобальную запись self_evolution может архивировать только Owner"}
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
                return await _do()
        return await _do()
    except Exception as e:
        return {"ok": False, "error": str(e)[:140]}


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


async def migrate_self_notes_to_evolution(db: Any) -> dict[str, int]:
    """Idempotently unify legacy `self_note_*` lore rows into `self_evolution` (single source of truth).

    Preserves `prev_statement` trajectory from 'Раньше думал:' while keeping legacy `self_*` canon lore untouched.
    """
    if db is None or getattr(db, "conn", None) is None or not hasattr(db, "list_lore"):
        return {"scanned": 0, "migrated": 0, "skipped": 0}
    await ensure_evolution_table(db)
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
                    lock = getattr(db, "_write_lock", None)
                    if lock is not None:
                        async with lock:
                            await db.conn.execute(
                                "UPDATE self_evolution SET prev_statement=?, version_num=MAX(version_num, 2) WHERE id=? AND prev_statement=''",
                                (prev_part, int(res["id"])),
                            )
                            await db.conn.commit()
                    else:
                        await db.conn.execute(
                            "UPDATE self_evolution SET prev_statement=?, version_num=MAX(version_num, 2) WHERE id=? AND prev_statement=''",
                            (prev_part, int(res["id"])),
                        )
                        await db.conn.commit()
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
    await ensure_evolution_table(db)
    scopes = [int(chat_id), 0] if int(chat_id or 0) != 0 else [0]
    ph = ",".join("?" for _ in scopes)
    try:
        cur = await _ro_conn(db).execute(
            f"""SELECT id, scope_chat_id, category, topic, statement, prev_statement, evidence_ref, updated_at
                FROM self_evolution
                WHERE scope_chat_id IN ({ph}) AND status = 'active'
                  AND category IN ('curiosity', 'taste', 'view', 'pet_peeve')
                ORDER BY CASE WHEN category = 'curiosity' THEN 0 WHEN category = 'taste' THEN 1 ELSE 2 END,
                         salience DESC, updated_at DESC
                LIMIT ?""",
            (*scopes, max(1, min(12, int(limit or 4)))),
        )
        return [dict(r) for r in await cur.fetchall()]
    except Exception:
        return []
