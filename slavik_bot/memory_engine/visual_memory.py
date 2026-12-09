"""Voluntary Personal Visual & Sticker Memory (v13 — Personality 2.0).

Clean separation of concerns:
- Physical bytes / Telegram doc_ids / OCR / art lineage stay in their existing technical owners
  (`stickers`, `saved_gifs`, `media_vault`, `media_ocr_index`, `art_generations`, `visual_entities`).
- Slavik's personal meaning (WHY an image/sticker/art mattered, WHO it belongs to, WHAT inside joke
  it carries) lives in `memory_items` (versioned, FTS-indexed, `forget_me`-safe).
- Narrow link table `memory_media_links` connects `memory_items.id` <-> technical media keys
  (one physical sticker can have completely different meanings in different chats without leaking!).
- Durable `sent_media_log` replaces process-local `_SENT_MSG_TO_DOC` so late reactions after restarts
  always reconnect to the exact delivered sticker, GIF, vault item, or generated art.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional, Sequence

log = logging.getLogger("slavik.visual_memory")

VALID_MEDIA_SOURCES: frozenset[str] = frozenset({
    "sticker",
    "gif",
    "vault",
    "chat_msg",
    "art_gen",
    "visual_entity",
})

VALID_MEDIA_ROLES: frozenset[str] = frozenset({
    "subject",
    "favorite",
    "source_ref",
    "delivered_art",
    "reaction_sticker",
})


def parse_media_ref(raw_ref: str, *, default_chat_id: int = 0) -> Optional[dict[str, str]]:
    """Parse a compact typed visual ref string into {media_source, media_key, role_in_memory}.

    Accepted forms:
      - `sticker:5974157066145631727` or `sticker:doc:5974157066145631727`
      - `gif:6012545797369895049`
      - `vault:4231` or `V-4231`
      - `art:30341` or `art:-1001000001516:30341`
      - `msg:30265` or `msg:-1001000001516:30265` or `#30265`
      - `entity:amber_archivist` or `visual_entity:amber_archivist`
    Optional `@role` suffix (e.g. `sticker:123@favorite`, `msg:30265@source_ref`).
    """
    s = str(raw_ref or "").strip()
    if not s:
        return None
    role = "subject"
    if "@" in s:
        base, r_part = s.rsplit("@", 1)
        r_clean = r_part.strip().lower()
        if r_clean in VALID_MEDIA_ROLES:
            role = r_clean
            s = base.strip()
    if not s:
        return None

    m_hash = re.fullmatch(r"#(\d{1,12})", s)
    if m_hash:
        cid = int(default_chat_id or 0)
        return {
            "media_source": "chat_msg",
            "media_key": f"msg:{cid}:{int(m_hash.group(1))}",
            "role_in_memory": role,
        }

    m_v = re.fullmatch(r"V-?(\d{1,12})", s, flags=re.I)
    if m_v:
        return {
            "media_source": "vault",
            "media_key": f"vault:{int(m_v.group(1))}",
            "role_in_memory": role,
        }

    if ":" not in s:
        return None
    head, tail = s.split(":", 1)
    h = head.strip().lower()
    t = tail.strip()
    if not t:
        return None

    if h in ("sticker", "st"):
        doc_s = re.sub(r"^doc:", "", t, flags=re.I).strip()
        if not doc_s.isdigit():
            return None
        return {
            "media_source": "sticker",
            "media_key": f"doc:{int(doc_s)}",
            "role_in_memory": ("favorite" if role == "subject" else role),
        }
    if h == "gif":
        doc_s = re.sub(r"^doc:", "", t, flags=re.I).strip()
        if not doc_s.isdigit():
            return None
        return {
            "media_source": "gif",
            "media_key": f"doc:{int(doc_s)}",
            "role_in_memory": role,
        }
    if h in ("vault", "media", "media_vault"):
        vid_s = re.sub(r"^vault:", "", t, flags=re.I).strip()
        if not vid_s.isdigit():
            return None
        return {
            "media_source": "vault",
            "media_key": f"vault:{int(vid_s)}",
            "role_in_memory": role,
        }
    if h in ("art", "art_gen"):
        parts = [p.strip().lstrip("#") for p in t.split(":") if p.strip()]
        if len(parts) == 1 and parts[0].isdigit():
            cid, mid = int(default_chat_id or 0), int(parts[0])
        elif len(parts) == 2 and parts[0].lstrip("-").isdigit() and parts[1].isdigit():
            cid, mid = int(parts[0]), int(parts[1])
        else:
            return None
        return {
            "media_source": "art_gen",
            "media_key": f"art:{cid}:{mid}",
            "role_in_memory": ("delivered_art" if role == "subject" else role),
        }
    if h in ("msg", "chat_msg"):
        parts = [p.strip().lstrip("#") for p in t.split(":") if p.strip()]
        if len(parts) == 1 and parts[0].isdigit():
            cid, mid = int(default_chat_id or 0), int(parts[0])
        elif len(parts) == 2 and parts[0].lstrip("-").isdigit() and parts[1].isdigit():
            cid, mid = int(parts[0]), int(parts[1])
        else:
            return None
        return {
            "media_source": "chat_msg",
            "media_key": f"msg:{cid}:{mid}",
            "role_in_memory": role,
        }
    if h in ("entity", "visual_entity", "ent"):
        slug = re.sub(r"[^a-zA-Z0-9_\-]", "", t)[:64]
        if not slug:
            return None
        return {
            "media_source": "visual_entity",
            "media_key": f"ent:{slug.lower()}",
            "role_in_memory": role,
        }
    return None


def refs_require_local_scope(parsed_refs: Sequence[dict[str, str]]) -> bool:
    """Privacy rule: any link to a chat message, chat vault file, or chat art forces chat-local memory scope!"""
    for pr in parsed_refs or ():
        if str(pr.get("media_source") or "") in ("chat_msg", "vault", "art_gen"):
            return True
    return False


async def link_memory_media(
    engine: Any,
    *,
    item_version_id: int,
    scope_chat_id: int,
    refs: Sequence[str],
    default_chat_id: Optional[int] = None,
    replace_existing: bool = False,
) -> list[dict[str, str]]:
    """Persist typed media links for `item_version_id`; returns accepted links."""
    await engine.ensure_schema()
    iid = int(item_version_id or 0)
    if iid <= 0:
        return []
    scid = int(scope_chat_id)
    def_cid = int(default_chat_id if default_chat_id is not None else scid)
    parsed: list[dict[str, str]] = []
    for raw in list(refs or ())[:10]:
        pr = parse_media_ref(str(raw), default_chat_id=def_cid)
        if pr is not None:
            parsed.append(pr)
    if not parsed and not replace_existing:
        return []

    now = time.time()
    async with engine.db._write_lock:
        if replace_existing:
            await engine.conn.execute("DELETE FROM memory_media_links WHERE item_version_id = ?", (iid,))
        for pr in parsed:
            await engine.conn.execute(
                """INSERT OR IGNORE INTO memory_media_links(
                       item_version_id, scope_chat_id, media_source, media_key, role_in_memory, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?)""",
                (iid, scid, pr["media_source"], pr["media_key"], pr["role_in_memory"], now),
            )
        await engine.conn.commit()
    return parsed


async def get_media_links_for_items(
    engine: Any,
    item_ids: Sequence[int],
    *,
    allowed_chat_ids: Optional[Sequence[int]] = None,
) -> dict[int, list[dict[str, Any]]]:
    """Batch-load typed media links for memory item IDs (strictly respecting scope isolation)."""
    ids = [int(i) for i in (item_ids or ()) if int(i or 0) > 0]
    if not ids:
        return {}
    await engine.ensure_schema()
    ph = ",".join("?" for _ in ids)
    params: list[Any] = list(ids)
    scope_sql = ""
    if allowed_chat_ids is not None:
        sc = sorted({int(c) for c in allowed_chat_ids})
        if sc:
            scope_sql = f" AND scope_chat_id IN ({','.join('?' for _ in sc)})"
            params.extend(sc)
    cur = await engine.ro_conn.execute(
        f"""SELECT id, item_version_id, scope_chat_id, media_source, media_key, role_in_memory, created_at
            FROM memory_media_links
            WHERE item_version_id IN ({ph}){scope_sql}
            ORDER BY id ASC""",
        params,
    )
    out: dict[int, list[dict[str, Any]]] = {}
    for r in await cur.fetchall():
        d = dict(r)
        out.setdefault(int(d["item_version_id"]), []).append(d)
    return out


async def list_personal_visual_memories(
    engine: Any,
    chat_id: int,
    *,
    query: str = "",
    user_id: int = 0,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Retrieve Slavik's voluntary personal visual/sticker memories visible in `chat_id` (+ global scope=0)."""
    await engine.ensure_schema()
    cid = int(chat_id)
    uid = int(user_id or 0)
    lim = max(1, min(30, int(limit or 12)))
    scopes = [cid, 0] if cid != 0 else [0]
    ph = ",".join("?" for _ in scopes)
    # Fast index-only precheck on memory_media_links (~0.05ms when empty; avoids scanning 1,400+ memory_items!)
    c_ids = await engine.ro_conn.execute(
        f"SELECT DISTINCT item_version_id FROM memory_media_links WHERE scope_chat_id IN ({ph}) LIMIT 120",
        scopes,
    )
    cand_ids = [int(r["item_version_id"]) for r in await c_ids.fetchall()]
    if not cand_ids:
        return []
    ph_ci = ",".join("?" for _ in cand_ids)
    cur = await engine.ro_conn.execute(
        f"""SELECT m.id, m.scope_chat_id, m.family, m.kind, m.subject_user_id,
                   m.statement, m.associative_cues, m.salience, m.version_num, m.authored_at
            FROM memory_items m
            WHERE m.id IN ({ph_ci})
              AND m.status IN ('active', 'cooling') AND m.superseded_by_id IS NULL
              AND m.scope_chat_id IN ({ph})
            ORDER BY CASE WHEN m.scope_chat_id = ? THEN 0 ELSE 1 END, m.salience DESC, m.modified_at DESC
            LIMIT 60""",
        (*cand_ids, *scopes, cid),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return []
    links_map = await get_media_links_for_items(engine, [int(r["id"]) for r in rows], allowed_chat_ids=scopes)
    q_toks = [t.lower().replace("ё", "е") for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{3,}", str(query or ""))][:8]

    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        iid = int(r["id"])
        mlinks = links_map.get(iid) or []
        if not mlinks:
            continue
        r["media_links"] = [
            {"source": ml["media_source"], "key": ml["media_key"], "role": ml["role_in_memory"]}
            for ml in mlinks
        ]
        sc = float(r.get("salience") or 5) * 0.2
        if uid > 0 and int(r.get("subject_user_id") or 0) == uid:
            sc += 3.0
        if q_toks:
            hay = (
                f"{r.get('statement','')} {r.get('associative_cues','')} "
                + " ".join(f"{ml['media_source']} {ml['media_key']} {ml['role_in_memory']}" for ml in mlinks)
            ).lower().replace("ё", "е")
            hits = sum(1 for tk in q_toks if tk in hay)
            if hits == 0 and not (uid > 0 and int(r.get("subject_user_id") or 0) == uid):
                continue
            sc += hits * 2.5
        scored.append((sc, r))
    scored.sort(key=lambda kv: (-kv[0], -int(kv[1]["id"])))
    return [r for _, r in scored[:lim]]


async def list_favorite_sticker_doc_ids(engine: Any, chat_id: int) -> set[int]:
    """Return doc_ids of stickers personally remembered by Slavik in this chat or globally (0 cross-chat leakage)."""
    await engine.ensure_schema()
    cid = int(chat_id)
    scopes = [cid, 0] if cid != 0 else [0]
    ph = ",".join("?" for _ in scopes)
    try:
        cur = await engine.ro_conn.execute(
            f"""SELECT DISTINCT ml.media_key
                FROM memory_media_links ml
                JOIN memory_items m ON m.id = ml.item_version_id
                WHERE ml.media_source = 'sticker'
                  AND ml.scope_chat_id IN ({ph})
                  AND m.status IN ('active', 'cooling') AND m.superseded_by_id IS NULL""",
            scopes,
        )
        out: set[int] = set()
        for r in await cur.fetchall():
            mk = str(r["media_key"] or "")
            if mk.startswith("doc:") and mk[4:].isdigit():
                out.add(int(mk[4:]))
        return out
    except Exception:
        return set()


async def record_sent_media(
    engine_or_db: Any,
    *,
    chat_id: int,
    msg_id: int,
    media_source: str,
    media_key: str,
    turn_id: str = "",
) -> None:
    """Persist durable (chat_id, msg_id) -> media object link so late reactions survive restarts."""
    if engine_or_db is None or int(msg_id or 0) <= 0 or not media_key:
        return
    if hasattr(engine_or_db, "ensure_schema"):
        await engine_or_db.ensure_schema()
        conn = engine_or_db.conn
        lock = getattr(getattr(engine_or_db, "db", None), "_write_lock", None)
    else:
        conn = getattr(engine_or_db, "conn", None)
        lock = getattr(engine_or_db, "_write_lock", None)
    if conn is None:
        return
    now = time.time()
    try:
        async def _write() -> None:
            await conn.execute(
                """INSERT OR REPLACE INTO sent_media_log(chat_id, msg_id, media_source, media_key, turn_id, created_at)
                   VALUES(?, ?, ?, ?, ?, ?)""",
                (int(chat_id), int(msg_id), str(media_source)[:24], str(media_key)[:80], str(turn_id or "")[:40], now),
            )
            await conn.execute("DELETE FROM sent_media_log WHERE created_at < ?", (now - 60 * 86400.0,))
            await conn.commit()

        if lock is not None:
            async with lock:
                await _write()
        else:
            await _write()
    except Exception as e:
        log.debug("record_sent_media skipped chat=%s msg=%s: %s", chat_id, msg_id, e)


async def lookup_sent_media(engine: Any, chat_id: int, msg_id: int) -> Optional[dict[str, Any]]:
    """Lookup a sent sticker/GIF/vault/art object by (chat_id, msg_id) across restarts."""
    if engine is None or int(msg_id or 0) <= 0:
        return None
    await engine.ensure_schema()
    try:
        cur = await engine.ro_conn.execute(
            "SELECT chat_id, msg_id, media_source, media_key, turn_id, created_at FROM sent_media_log WHERE chat_id = ? AND msg_id = ? LIMIT 1",
            (int(chat_id), int(msg_id)),
        )
        r = await cur.fetchone()
        return dict(r) if r else None
    except Exception:
        return None
