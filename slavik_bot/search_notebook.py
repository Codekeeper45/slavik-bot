"""Search 2.0 & Search Working Memory Sliding Window (v12.3.0).

Architectural goals (zero full-chat DB dump!):
1. Phonetic Russian <-> English nickname matching (`phonetic_lat`, `phonetic_match_score`)
   with strict anti-collision invariants (`Вика!=Виктор`, `Марина!=Мария`, `Ника!=Никита`).
2. Lightweight per-chat `chat_people_directory` (~50 KB per chat) unifying ALL distinct senders
   from local messages, `entity_aliases`, `portrait_details`, parenthetical memory nicknames,
   and newly discovered authors from search results / reply chains.
3. Native Telegram server-side search primitives (`GetSearchResultsCalendarRequest`,
   `GetSearchCountersRequest`, batched `reply_to` parent chain hydration, day-cluster timelines).
4. Cross-turn Search Working Memory (`search_findings` ring buffer): keeps recent investigation
   digests in `dyn_ctx` (0% KV-cache impact!), allows instant `memory_open(ref='F-id')` recall
   without re-querying Telegram, and feeds nightly `dream.py` for experiential learning.
"""
from __future__ import annotations

import json
import logging
import weakref
import re
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Optional, Sequence

log = logging.getLogger("slavik.search_notebook")
TZ_LOCAL = timezone(timedelta(hours=5))

# TTL cache so bootstrapping distinct senders/aliases runs at most once per 120s per chat
_PEOPLE_SYNC_TS: dict[int, float] = {}
_PEOPLE_SYNC_TTL = 120.0

_HONORIFIC_RE = re.compile(r"\b(?:mister|мистер|мистера|мистеру|мистером|мистере|mr\.?|мр\.?)\b", flags=re.I)
_HONORIFIC_MS_RE = re.compile(r"\b(?:miss|мисс|ms\.?|мс\.?)\b", flags=re.I)
_PAREN_ALIAS_RE = re.compile(
    r"([A-Za-zА-Яа-яЁё0-9_.\-]{2,28}(?:\s+[A-Za-zА-Яа-яЁё0-9_.\-]{2,20})?)\s*\(\s*([A-Za-zА-Яа-яЁё0-9_.\-\s]{3,32})\s*\)"
)


def _squeeze_rep(s: str) -> str:
    return re.sub(r"(.)\1+", r"\1", s)


def phonetic_lat(text: str) -> str:
    """Collapse Cyrillic/English spellings to a shared phonetic Latin skeleton.

    Examples:
      'MR Dealer'     -> 'mrdiler'
      'МрДилер'       -> 'mrdiler'
      'Мистер Диллер' -> 'mrdiler'
      'DeepSeek'      -> 'dipsik'
      'Дипсик'        -> 'dipsik'
      'Qwen'          -> 'kven'
      'Квен'          -> 'kven'
      'Flash'         -> 'flesh' / 'flash' (handled with vowel normalization)
    """
    from .memory import _clean_unicode_name, ru_to_lat

    s = _clean_unicode_name(str(text or "")).strip().lower().lstrip("@")
    if not s:
        return ""
    # Normalize common honorifics before collapsing spaces
    s = _HONORIFIC_RE.sub(" mr ", s)
    s = _HONORIFIC_MS_RE.sub(" ms ", s)
    # Transliterate any Cyrillic into Latin first
    lat = ru_to_lat(s)
    lat = re.sub(r"[^a-z0-9]+", "", lat)
    if not lat:
        return ""
    # Apply deterministic English-to-Russian-phonetic digraph collapses (BEFORE w->v so aw/ow/ew match!)
    lat = lat.replace("eau", "o").replace("ough", "o").replace("ight", "ait")
    lat = lat.replace("dzh", "j").replace("dj", "j")
    lat = lat.replace("ph", "f").replace("ck", "k").replace("qu", "kv").replace("q", "k")
    lat = re.sub(r"c(?=[eiy])", "s", lat)
    lat = lat.replace("c", "k")
    lat = lat.replace("ea", "i").replace("ee", "i").replace("ie", "i").replace("ey", "i").replace("ei", "i")
    lat = lat.replace("oo", "u").replace("ou", "u").replace("ew", "u")
    lat = lat.replace("au", "o").replace("aw", "o").replace("ow", "o")
    lat = lat.replace("w", "v").replace("x", "ks")
    lat = lat.replace("y", "i")
    # Russian 'э' -> 'e' vs English 'a' in loanwords like Flash/Флэш is handled via token variant below
    return _squeeze_rep(lat)


def _add_diphthong_alt(out: set[str], raw_str: str, base_key: str) -> None:
    """Bridge RU '-оу' ('Родлоу' -> 'rodlu') with EN '-aw'/'-ow' ('rodlaw' -> 'rodlo')."""
    if len(base_key) < 4:
        return
    low = str(raw_str or "").lower()
    if ("оу" in low or "ou" in low) and base_key.endswith("u"):
        out.add(base_key[:-1] + "o")
    elif ("оу" in low or "ou" in low) and "u" in base_key:
        out.add(base_key.replace("u", "o"))


def local_media_filter_ok(media_filter: str, media_type: str = "", text: str = "") -> bool:
    """Match local SQLite message rows against `chat_search(media_filter=...)` when TG server search is unavailable."""
    mf = str(media_filter or "all").strip().lower()
    if mf in ("", "all"):
        return True
    mt = str(media_type or "").strip().lower()
    if mf == "url":
        return bool(re.search(r"https?://|t\.me/|www\.", str(text or ""), flags=re.I)) or "webpage" in mt
    if mf == "photo":
        return any(k in mt for k in ("photo", "фото", "картинк"))
    if mf == "document":
        if any(bad in mt for bad in ("video/", "audio/", "image/gif", "tgsticker", "стикер", "гифк", "кружок")):
            return False
        return any(k in mt for k in ("document", "файл", "pdf", "doc", "zip"))
    if mf == "voice":
        return any(k in mt for k in ("voice", "голосо"))
    if mf == "video":
        return any(k in mt for k in ("video", "видео", "кружок"))
    return mf in mt


def _phonetic_variants(raw: str) -> set[str]:
    """Return full + token-level phonetic keys (min length 4 for standalone tokens to prevent short collisions)."""
    from .memory import _split_ident_tokens

    out: set[str] = set()
    full = phonetic_lat(raw)
    if len(full) >= 3:
        out.add(full)
        _add_diphthong_alt(out, raw, full)
        # Also strip trailing Russian case endings on Cyrillic inputs (e.g. 'МрДилера' -> 'mrdilera' -> 'mrdiler')
        if re.search(r"[а-яё]", str(raw or "").lower()) and len(full) >= 5:
            for suf in ("a", "u", "e", "i", "om", "em", "ov", "ev"):
                if full.endswith(suf) and len(full) - len(suf) >= 4:
                    out.add(full[: -len(suf)])
        # Strip trailing digits (e.g. 'dealer99' -> 'diler')
        nodig = re.sub(r"\d+$", "", full)
        if len(nodig) >= 4:
            out.add(nodig)
    # Multi-word / CamelCase tokens
    toks = _split_ident_tokens(raw)
    if len(toks) >= 2:
        for tk in toks:
            pt = phonetic_lat(tk)
            if len(pt) >= 4 and pt not in ("mister", "user", "chat", "admin", "real", "official"):
                out.add(pt)
                if re.search(r"[а-яё]", tk.lower()) and len(pt) >= 5:
                    for suf in ("a", "u", "e", "i", "om", "em"):
                        if pt.endswith(suf) and len(pt) - len(suf) >= 4:
                            out.add(pt[: -len(suf)])
        # Also normalize honorific + last token ('мистер дилер' -> 'mrdiler')
        joined_ph = phonetic_lat(" ".join(toks))
        if len(joined_ph) >= 4:
            out.add(joined_ph)
    return out


def phonetic_match_score(query: str, display_name: str, username: str = "") -> float:
    """Score Russian<->English phonetic similarity (0.0..0.93) while strictly preventing false collisions.

    Anti-collision invariants:
      - 'Вика' vs 'Виктор' -> 0.0
      - 'Ника' vs 'Никита' -> 0.0
      - 'Марина' vs 'Мария' -> 0.0
      - 'МрДилер' / 'Мр Дилер' / 'Мистер Дилер' / 'Дилер' vs 'MR Dealer' (@Mystadealer) -> >= 0.88
    """
    q_full = phonetic_lat(query)
    if len(q_full) < 3:
        return 0.0
    dn_full = phonetic_lat(display_name)
    un_full = phonetic_lat(username)

    if un_full and q_full == un_full:
        return 0.93
    if dn_full and q_full == dn_full:
        return 0.92

    q_vars = _phonetic_variants(query)
    c_vars = _phonetic_variants(display_name) | _phonetic_variants(username)
    if not q_vars or not c_vars:
        return 0.0

    # 1. Exact phonetic match on full string or meaningful (>=4 char) token
    #    (e.g. 'МрДилера' -> 'mrdiler' == 'mrdiler', 'Дилер' -> 'diler' in {'mrdiler', 'diler'})
    overlap = q_vars & c_vars
    if overlap:
        longest = max(len(x) for x in overlap)
        if longest >= 5:
            return 0.91
        if longest >= 4:
            # Guard against 4-char prefix collision when one side has a completely different full name of same root
            # Only allow 4-char match when it equals the full phonetic query or a whole display-name token!
            if q_full in overlap or (dn_full and dn_full in overlap) or (un_full and un_full in overlap):
                return 0.88
            return 0.84

    # 2. Substring match on username / long compound handle (e.g. 'diler' inside 'mistadiler' for @Mystadealer!)
    if un_full and len(q_full) >= 5 and q_full in un_full:
        return 0.85
    for qv in q_vars:
        if len(qv) >= 5 and un_full and un_full.endswith(qv):
            return 0.86

    # 3. High-ratio phonetic fuzzy match (strict >= 0.86 on >= 6-char phonetic skeletons so
    #    'marina'/'maria' (0.83) and 'vika'/'viktor' (0.67) stay cleanly below threshold!)
    best = 0.0
    for qv in q_vars:
        if len(qv) < 5:
            continue
        for cv in c_vars:
            if len(cv) < 5:
                continue
            sim = SequenceMatcher(None, qv, cv).ratio()
            if len(qv) >= 6 and len(cv) >= 6 and sim >= 0.86:
                best = max(best, round(sim * 0.90, 4))
    return round(best, 4)


# ---------------------------------------------------------------------------
# Idempotent DDL helper (so standalone DB tests work even without MemoryEngine)
# ---------------------------------------------------------------------------

_NOTEBOOK_DDL = """
CREATE TABLE IF NOT EXISTS chat_people_directory (
    chat_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    username     TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    prev_names   TEXT NOT NULL DEFAULT '[]',
    last_seen_ts REAL NOT NULL DEFAULT 0.0,
    msg_count    INTEGER NOT NULL DEFAULT 0,
    updated_at   REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_people_dir_chat ON chat_people_directory(chat_id, last_seen_ts DESC);

CREATE TABLE IF NOT EXISTS search_findings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id        INTEGER NOT NULL,
    thread_id      INTEGER NOT NULL DEFAULT 0,
    tool_name      TEXT NOT NULL,
    query_summary  TEXT NOT NULL,
    compact_digest TEXT NOT NULL,
    full_payload   TEXT NOT NULL,
    msg_ids_json   TEXT NOT NULL DEFAULT '[]',
    people_json    TEXT NOT NULL DEFAULT '[]',
    promoted       INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_search_findings_chat ON search_findings(chat_id, created_at DESC);
"""

_TABLES_READY_DBS = weakref.WeakSet()


async def ensure_search_tables(db: Any) -> None:
    if db is None or getattr(db, "conn", None) is None:
        return
    db_id = db.conn
    if db_id in _TABLES_READY_DBS:
        return
    lock = getattr(db, "_write_lock", None)
    if lock is not None:
        async with lock:
            if db_id in _TABLES_READY_DBS:
                return
            await db.conn.executescript(_NOTEBOOK_DDL)
            await db.conn.commit()
            _TABLES_READY_DBS.add(db_id)
    else:
        await db.conn.executescript(_NOTEBOOK_DDL)
        await db.conn.commit()
        _TABLES_READY_DBS.add(db_id)


def _ro_conn(db: Any) -> Any:
    return getattr(db, "ro_conn", None) or getattr(db, "conn", None)


def _merge_str_list(old_json: str, new_items: Sequence[str], *, cap: int = 16) -> list[str]:
    try:
        cur = json.loads(old_json or "[]")
        if not isinstance(cur, list):
            cur = []
    except Exception:
        cur = []
    seen = {str(x).strip().lower() for x in cur if str(x).strip()}
    out = [str(x).strip() for x in cur if str(x).strip()]
    for item in (new_items or ()):
        s = str(item or "").strip()
        if not s or len(s) < 2 or len(s) > 48:
            continue
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out[-cap:]


async def upsert_person(
    db: Any,
    chat_id: int,
    user_id: int,
    display_name: str = "",
    username: str = "",
    *,
    aliases: Optional[Sequence[str]] = None,
    last_seen_ts: float = 0.0,
    msg_count: int = 0,
) -> None:
    """Lightweight upsert into `chat_people_directory` (~50KB/chat, zero full-chat dump)."""
    if db is None or getattr(db, "conn", None) is None or int(user_id or 0) <= 0:
        return
    await ensure_search_tables(db)
    cid = int(chat_id)
    uid = int(user_id)
    dname = str(display_name or "").strip()[:80]
    uname = str(username or "").strip().lstrip("@")[:64]
    now = time.time()
    eff_ts = float(last_seen_ts or now)

    async def _do() -> None:
        cur = await db.conn.execute(
            "SELECT display_name, username, aliases_json, prev_names, last_seen_ts, msg_count "
            "FROM chat_people_directory WHERE chat_id=? AND user_id=?",
            (cid, uid),
        )
        row = await cur.fetchone()
        if row:
            old_dn = str(row["display_name"] or "")
            old_un = str(row["username"] or "")
            new_dn = dname or old_dn
            new_un = uname or old_un
            prev_extra = [old_dn] if (old_dn and new_dn and old_dn.lower() != new_dn.lower()) else []
            prev_list = _merge_str_list(str(row["prev_names"] or "[]"), prev_extra, cap=8)
            al_list = _merge_str_list(str(row["aliases_json"] or "[]"), list(aliases or ()), cap=16)
            best_ts = max(float(row["last_seen_ts"] or 0.0), eff_ts)
            best_cnt = max(int(row["msg_count"] or 0), int(msg_count or 0))
            await db.conn.execute(
                """UPDATE chat_people_directory
                   SET display_name=?, username=?, aliases_json=?, prev_names=?,
                       last_seen_ts=?, msg_count=?, updated_at=?
                   WHERE chat_id=? AND user_id=?""",
                (new_dn, new_un, json.dumps(al_list, ensure_ascii=False), json.dumps(prev_list, ensure_ascii=False), best_ts, best_cnt, now, cid, uid),
            )
        else:
            al_list = _merge_str_list("[]", list(aliases or ()), cap=16)
            await db.conn.execute(
                """INSERT INTO chat_people_directory
                   (chat_id, user_id, display_name, username, aliases_json, prev_names, last_seen_ts, msg_count, updated_at)
                   VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?)""",
                (cid, uid, dname, uname, json.dumps(al_list, ensure_ascii=False), eff_ts, int(msg_count or 0), now),
            )
        await db.conn.commit()

    lock = getattr(db, "_write_lock", None)
    try:
        if lock is not None:
            async with lock:
                await _do()
        else:
            await _do()
    except Exception as e:
        log.debug("upsert_person skipped chat=%s uid=%s: %s", cid, uid, e)


async def sync_people_directory_from_db(db: Any, chat_id: int, *, force: bool = False) -> int:
    """Populate `chat_people_directory` from ALL distinct local messages, `entity_aliases`,
    `portrait_details`, and parenthetical nicknames inside `memory_items` (cached per chat for 120s)."""
    if db is None or getattr(db, "conn", None) is None:
        return 0
    cid = int(chat_id)
    now = time.time()
    if not force and (now - _PEOPLE_SYNC_TS.get(cid, 0.0)) < _PEOPLE_SYNC_TTL:
        return 0
    _PEOPLE_SYNC_TS[cid] = now
    await ensure_search_tables(db)
    ro = _ro_conn(db)
    merged: dict[int, dict[str, Any]] = {}

    def _add(uid: int, dn: str = "", un: str = "", al: Optional[Sequence[str]] = None, ts: float = 0.0, cnt: int = 0) -> None:
        if uid <= 0:
            return
        cur = merged.setdefault(uid, {"dn": "", "un": "", "aliases": [], "ts": 0.0, "cnt": 0})
        if dn and (not cur["dn"] or ts >= cur["ts"]):
            cur["dn"] = dn.strip()[:80]
        if un and (not cur["un"] or ts >= cur["ts"]):
            cur["un"] = un.strip().lstrip("@")[:64]
        if ts > cur["ts"]:
            cur["ts"] = ts
        if cnt > cur["cnt"]:
            cur["cnt"] = cnt
        for a in (al or ()):
            s = str(a or "").strip()
            if s and len(s) >= 2 and s not in cur["aliases"]:
                cur["aliases"].append(s[:48])

    # 1. ALL distinct senders in local messages table for this chat (NOT just last 300!)
    try:
        cur = await ro.execute(
            """SELECT sender_id, sender_name, sender_username, MAX(ts) AS max_ts, COUNT(*) AS cnt
               FROM messages
               WHERE chat_id = ? AND sender_id > 0
               GROUP BY sender_id""",
            (cid,),
        )
        for r in await cur.fetchall():
            _add(
                int(r["sender_id"]),
                dn=str(r["sender_name"] or ""),
                un=str(r["sender_username"] or ""),
                ts=float(r["max_ts"] or 0.0),
                cnt=int(r["cnt"] or 0),
            )
    except Exception:
        pass

    # 2. All entity_aliases for this chat
    try:
        cur_a = await ro.execute(
            """SELECT user_id, display, alias_norm FROM entity_aliases
               WHERE chat_id = ? AND user_id > 0 AND (valid_to IS NULL OR valid_to > ?)""",
            (cid, now),
        )
        for r in await cur_a.fetchall():
            _add(int(r["user_id"]), dn=str(r["display"] or ""), al=[str(r["alias_norm"] or ""), str(r["display"] or "")])
    except Exception:
        pass

    # 3. Active portraits + memory_items associative_cues & parenthetical nicknames ("MR Dealer (Мистер Диллер)")
    try:
        cur_p = await ro.execute(
            """SELECT m.subject_user_id AS uid, m.statement, m.associative_cues,
                      COALESCE(p.display_name, '') AS dn, COALESCE(p.username, '') AS un
               FROM memory_items m
               LEFT JOIN portrait_details p ON p.item_version_id = m.id
               WHERE m.scope_chat_id = ? AND m.status = 'active' AND m.superseded_by_id IS NULL
               LIMIT 400""",
            (cid,),
        )
        rows_p = await cur_p.fetchall()
        # First pass: direct subject_user_id items
        name_to_uid: dict[str, int] = {}
        for uid, info in merged.items():
            if info["dn"]:
                name_to_uid[info["dn"].lower()] = uid
            if info["un"]:
                name_to_uid[info["un"].lower()] = uid
        for r in rows_p:
            uid = int(r["uid"] or 0)
            dn = str(r["dn"] or "").strip()
            un = str(r["un"] or "").strip().lstrip("@")
            cues_raw = str(r["associative_cues"] or "")
            stmt = str(r["statement"] or "")
            al_list: list[str] = []
            if cues_raw.startswith("["):
                try:
                    for c_it in json.loads(cues_raw):
                        if isinstance(c_it, str) and 2 <= len(c_it.strip()) <= 40:
                            al_list.append(c_it.strip())
                except Exception:
                    pass
            if uid > 0:
                _add(uid, dn=dn, un=un, al=al_list)
                if dn:
                    name_to_uid[dn.lower()] = uid
                if un:
                    name_to_uid[un.lower()] = uid
            # Extract parenthetical nicknames like "MR Dealer (Мистер Диллер)" or "Мистер Диллер (MR Dealer)"
            for m_par in _PAREN_ALIAS_RE.finditer(stmt):
                left, right = m_par.group(1).strip(), m_par.group(2).strip()
                if len(right) < 3 or len(left) < 2:
                    continue
                target_u = uid if uid > 0 else (name_to_uid.get(left.lower()) or name_to_uid.get(right.lower()) or 0)
                if target_u > 0:
                    _add(target_u, al=[left, right])
    except Exception:
        pass

    if not merged:
        return 0

    async def _flush() -> None:
        for uid, info in merged.items():
            cur_ex = await db.conn.execute(
                "SELECT display_name, username, aliases_json, prev_names, last_seen_ts, msg_count "
                "FROM chat_people_directory WHERE chat_id=? AND user_id=?",
                (cid, uid),
            )
            ex = await cur_ex.fetchone()
            if ex:
                new_dn = info["dn"] or str(ex["display_name"] or "")
                new_un = info["un"] or str(ex["username"] or "")
                al_m = _merge_str_list(str(ex["aliases_json"] or "[]"), info["aliases"], cap=16)
                prev_extra = [str(ex["display_name"] or "")] if (ex["display_name"] and new_dn and str(ex["display_name"]).lower() != new_dn.lower()) else []
                prev_m = _merge_str_list(str(ex["prev_names"] or "[]"), prev_extra, cap=8)
                await db.conn.execute(
                    """UPDATE chat_people_directory
                       SET display_name=?, username=?, aliases_json=?, prev_names=?,
                           last_seen_ts=?, msg_count=?, updated_at=?
                       WHERE chat_id=? AND user_id=?""",
                    (
                        new_dn, new_un,
                        json.dumps(al_m, ensure_ascii=False),
                        json.dumps(prev_m, ensure_ascii=False),
                        max(float(ex["last_seen_ts"] or 0.0), float(info["ts"] or 0.0)),
                        max(int(ex["msg_count"] or 0), int(info["cnt"] or 0)),
                        now, cid, uid,
                    ),
                )
            else:
                await db.conn.execute(
                    """INSERT INTO chat_people_directory
                       (chat_id, user_id, display_name, username, aliases_json, prev_names, last_seen_ts, msg_count, updated_at)
                       VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?)""",
                    (
                        cid, uid, info["dn"], info["un"],
                        json.dumps(info["aliases"][:16], ensure_ascii=False),
                        float(info["ts"] or 0.0), int(info["cnt"] or 0), now,
                    ),
                )
        await db.conn.commit()

    lock = getattr(db, "_write_lock", None)
    try:
        if lock is not None:
            async with lock:
                await _flush()
        else:
            await _flush()
    except Exception as e:
        log.debug("sync_people_directory_from_db skipped chat=%s: %s", cid, e)
    return len(merged)


async def resolve_chat_person(
    db: Any,
    client: Any,
    chat_id: int,
    target: str,
    *,
    min_score: float = 0.72,
    suggest_floor: float = 0.48,
) -> dict[str, Any]:
    """Unified multi-source person resolver for a single chat (zero full-chat dump!).

    Searches:
      1. `chat_people_directory` (synced from ALL distinct local senders, `entity_aliases`,
         `portrait_details`, and parenthetical memory nicknames — scanned in Python in <2ms!).
      2. Live Telegram `get_participants` with original, `ru_to_lat`, and `phonetic_lat` queries
         + top-120 active participants when needed.
    Returns:
      {"match": (uid, display_name, username, score) | None, "candidates": list[dict]}
    """
    from .memory import name_match_score, ru_to_lat

    t_str = str(target or "").strip()
    if not t_str:
        return {"match": None, "candidates": []}
    cid = int(chat_id)
    if db is not None and getattr(db, "conn", None) is not None:
        await sync_people_directory_from_db(db, cid)

    scored_by_uid: dict[int, tuple[float, str, str, list[str]]] = {}

    def _eval_candidate(uid: int, dn: str, un: str, aliases: Sequence[str] = ()) -> float:
        if uid <= 0:
            return 0.0
        sc = name_match_score(t_str, dn, un)
        for al in aliases:
            a_s = str(al or "").strip()
            if a_s:
                sc = max(sc, name_match_score(t_str, a_s, ""))
        prev = scored_by_uid.get(uid)
        if prev is None or sc > prev[0]:
            scored_by_uid[uid] = (sc, dn or (prev[1] if prev else str(uid)), un or (prev[2] if prev else ""), list(aliases or ()))
        return sc

    # 1. Scan full per-chat people directory in Python (fast: typically 30..600 rows)
    if db is not None and _ro_conn(db) is not None:
        try:
            cur = await _ro_conn(db).execute(
                "SELECT user_id, display_name, username, aliases_json, prev_names FROM chat_people_directory WHERE chat_id=?",
                (cid,),
            )
            for row in await cur.fetchall():
                uid = int(row["user_id"] or 0)
                dn = str(row["display_name"] or "")
                un = str(row["username"] or "")
                al_list: list[str] = []
                for col in ("aliases_json", "prev_names"):
                    try:
                        arr = json.loads(row[col] or "[]")
                        if isinstance(arr, list):
                            al_list.extend(str(x) for x in arr if x)
                    except Exception:
                        pass
                _eval_candidate(uid, dn, un, al_list)
        except Exception as e:
            log.debug("people_directory scan skipped chat=%s: %s", cid, e)

    best_sc = max((v[0] for v in scored_by_uid.values()), default=0.0)

    # 2. Live Telegram participants search if not yet a strong hit
    if best_sc < 0.86 and client is not None and hasattr(client, "get_participants"):
        q_strip = t_str.lstrip("@")
        search_qs: list[str] = []
        for sq in (q_strip, ru_to_lat(q_strip), phonetic_lat(q_strip)):
            sq_c = str(sq or "").strip()
            if sq_c and len(sq_c) >= 2 and sq_c not in search_qs:
                search_qs.append(sq_c)
        # Also try the longest word token (e.g. "Мр Дилер" -> "Дилер" / "diler")
        toks_q = [x for x in re.split(r"[\s_\-.]+", q_strip) if len(x) >= 3]
        if len(toks_q) >= 2:
            longest_tk = max(toks_q, key=len)
            for sq in (longest_tk, ru_to_lat(longest_tk)):
                if sq and sq not in search_qs:
                    search_qs.append(sq)
        try:
            for sq in search_qs[:4]:
                parts = await client.get_participants(cid, search=sq, limit=15)
                for u in (parts or ()):
                    uid_u = int(getattr(u, "id", 0) or 0)
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    un_u = str(getattr(u, "username", "") or "")
                    sc_u = _eval_candidate(uid_u, fn, un_u)
                    if sc_u >= min_score and db is not None:
                        await upsert_person(db, cid, uid_u, fn, un_u)
            best_sc = max((v[0] for v in scored_by_uid.values()), default=0.0)
            if best_sc < 0.80:
                parts_all = await client.get_participants(cid, limit=120)
                for u in (parts_all or ()):
                    uid_u = int(getattr(u, "id", 0) or 0)
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    un_u = str(getattr(u, "username", "") or "")
                    _eval_candidate(uid_u, fn, un_u)
        except Exception:
            pass

    ranked = sorted(
        ((sc, uid, dn, un, als) for uid, (sc, dn, un, als) in scored_by_uid.items() if sc >= suggest_floor),
        key=lambda x: (-x[0], x[1]),
    )
    match = None
    if ranked and ranked[0][0] >= min_score and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
        sc0, uid0, dn0, un0, _ = ranked[0]
        match = (uid0, dn0, un0, sc0)
        # If query looks like a meaningful nickname/spelling different from display_name, learn the alias!
        if db is not None and len(t_str) >= 3 and t_str.lower() != dn0.lower() and t_str.lstrip("@").lower() != un0.lower():
            await upsert_person(db, cid, uid0, dn0, un0, aliases=[t_str])

    candidates = [
        {"user_id": uid, "name": dn, "username": un, "score": round(sc, 3)}
        for sc, uid, dn, un, _ in ranked[:5]
    ]
    return {"match": match, "candidates": candidates}


# ---------------------------------------------------------------------------
# Native Telegram Server-Side Timeline, Counters & Reply-Parent Hydration
# ---------------------------------------------------------------------------

async def fetch_telegram_search_overview(
    client: Any,
    chat_id: int,
    *,
    from_user_id: Optional[int] = None,
    media_filter: str = "all",
    thread_id: int = 0,
) -> dict[str, Any]:
    """Use native Telegram `GetSearchCountersRequest` / `GetSearchResultsCalendarRequest` / `SearchRequest(limit=1)`
    to get exact server-side counts and calendar buckets in 1-2 cheap RPCs (zero full-chat dump!)."""
    out: dict[str, Any] = {"server_total": None, "counters": {}, "calendar_days": []}
    if client is None:
        return out
    try:
        from telethon.tl.functions.messages import (
            GetSearchCountersRequest,
            GetSearchResultsCalendarRequest,
            SearchRequest,
        )
        from telethon.tl.types import (
            InputMessagesFilterDocument,
            InputMessagesFilterEmpty,
            InputMessagesFilterPhotos,
            InputMessagesFilterPinned,
            InputMessagesFilterUrl,
            InputMessagesFilterVideo,
            InputMessagesFilterVoice,
        )
    except Exception:
        return out

    filter_map = {
        "all": InputMessagesFilterEmpty(),
        "photo": InputMessagesFilterPhotos(),
        "document": InputMessagesFilterDocument(),
        "voice": InputMessagesFilterVoice(),
        "video": InputMessagesFilterVideo(),
        "url": InputMessagesFilterUrl(),
        "pinned": InputMessagesFilterPinned(),
    }
    tl_f = filter_map.get((media_filter or "all").lower(), InputMessagesFilterEmpty())

    try:
        peer = await client.get_input_entity(chat_id)
    except Exception:
        return out

    # 1. Exact server count for a specific author (or media filter)
    if from_user_id:
        try:
            from_ent = await client.get_input_entity(int(from_user_id))
            sr = await client(SearchRequest(
                peer=peer,
                q="",
                filter=tl_f,
                min_date=None,
                max_date=None,
                offset_id=0,
                add_offset=0,
                limit=1,
                max_id=0,
                min_id=0,
                hash=0,
                from_id=from_ent,
                top_msg_id=(int(thread_id) if int(thread_id or 0) > 0 else None),
            ))
            cnt_v = getattr(sr, "count", None)
            if cnt_v is not None:
                out["server_total"] = int(cnt_v)
            elif hasattr(sr, "messages"):
                out["server_total"] = len(sr.messages or ())
        except Exception as e:
            log.debug("Server author SearchRequest count skipped: %s", e)
    else:
        # Peer-level counters across media types (1 single RPC!)
        try:
            cnts = await client(GetSearchCountersRequest(
                peer=peer,
                filters=[
                    InputMessagesFilterPhotos(),
                    InputMessagesFilterDocument(),
                    InputMessagesFilterUrl(),
                    InputMessagesFilterVideo(),
                    InputMessagesFilterVoice(),
                ],
                top_msg_id=(int(thread_id) if int(thread_id or 0) > 0 else None),
            ))
            lbls = ("photo", "document", "url", "video", "voice")
            for c_obj, lbl in zip(cnts or (), lbls):
                out["counters"][lbl] = int(getattr(c_obj, "count", 0) or 0)
        except Exception as e:
            log.debug("GetSearchCountersRequest skipped: %s", e)

    # 2. Native Telegram calendar buckets (supported for media filters like photo/document/url/video)
    if not from_user_id and (media_filter or "all").lower() in ("photo", "document", "url", "video", "voice"):
        try:
            cal = await client(GetSearchResultsCalendarRequest(
                peer=peer,
                filter=tl_f,
                offset_id=0,
                offset_date=None,
            ))
            periods = getattr(cal, "periods", None) or []
            for p in periods[:24]:
                p_dt = getattr(p, "date", None)
                d_str = p_dt.astimezone(TZ_LOCAL).strftime("%Y-%m-%d") if p_dt else ""
                if d_str:
                    out["calendar_days"].append({
                        "date": d_str,
                        "count": int(getattr(p, "count", 0) or 0),
                        "min_msg_id": int(getattr(p, "min_msg_id", 0) or 0),
                        "max_msg_id": int(getattr(p, "max_msg_id", 0) or 0),
                    })
        except Exception as e:
            log.debug("GetSearchResultsCalendarRequest skipped: %s", e)

    return out


async def hydrate_reply_parents(
    client: Any,
    db: Any,
    chat_id: int,
    hits: list[dict[str, Any]],
    *,
    max_parents: int = 20,
) -> int:
    """Pocket_bitik-inspired batched reply_to parent hydration (max 1 RPC!).

    For each hit carrying `reply_to_id` (not already present in `hits`), fetches the parent message,
    attaches `reply_to_sender`, `reply_to_username`, `reply_to_uid`, `reply_to_snippet`,
    and registers newly discovered parent authors into `chat_people_directory`!
    """
    if not hits or client is None or not hasattr(client, "get_messages"):
        return 0
    by_id = {int(h["msg_id"]): h for h in hits if h.get("msg_id")}
    missing_pids: list[int] = []
    for h in hits:
        pid = int(h.get("reply_to_id") or 0)
        if pid > 0 and pid not in by_id and pid not in missing_pids:
            missing_pids.append(pid)
            if len(missing_pids) >= max_parents:
                break
    # Fill in-batch parents first
    for h in hits:
        pid = int(h.get("reply_to_id") or 0)
        if pid > 0 and pid in by_id and not h.get("reply_to_snippet"):
            p = by_id[pid]
            h["reply_to_sender"] = str(p.get("sender") or "")
            h["reply_to_username"] = str(p.get("username") or "")
            h["reply_to_uid"] = int(p.get("sender_id") or 0)
            h["reply_to_snippet"] = str(p.get("text") or p.get("media_desc") or "").replace("\n", " ").strip()[:130]

    if not missing_pids:
        return 0

    fetched_map: dict[int, dict[str, Any]] = {}
    try:
        msgs = await client.get_messages(int(chat_id), ids=missing_pids)
        if not isinstance(msgs, list):
            msgs = [msgs]
        for m in msgs:
            if m is None or not getattr(m, "id", None):
                continue
            mid = int(m.id)
            sid = int(getattr(m, "sender_id", 0) or 0)
            snd = getattr(m, "sender", None)
            if snd is None and hasattr(m, "get_sender"):
                try:
                    snd = await m.get_sender()
                except Exception:
                    snd = None
            sname = ""
            suname = ""
            if snd is not None:
                sname = f"{getattr(snd, 'first_name', '') or ''} {getattr(snd, 'last_name', '') or ''}".strip() or str(getattr(snd, "title", "") or "")
                suname = str(getattr(snd, "username", "") or "")
            sname = sname or (str(sid) if sid else "Участник")
            snip = str(getattr(m, "raw_text", "") or "").replace("\n", " ").strip()[:140]
            if not snip and getattr(m, "media", None):
                snip = f"[{type(m.media).__name__}]"
            fetched_map[mid] = {"uid": sid, "sender": sname, "username": suname, "snippet": snip}
            if sid > 0 and db is not None:
                await upsert_person(db, int(chat_id), sid, sname, suname)
    except Exception as e:
        log.debug("hydrate_reply_parents failed chat=%s: %s", chat_id, e)
        return 0

    hydrated = 0
    for h in hits:
        pid = int(h.get("reply_to_id") or 0)
        if pid in fetched_map:
            info = fetched_map[pid]
            h["reply_to_sender"] = info["sender"]
            h["reply_to_username"] = info["username"]
            h["reply_to_uid"] = info["uid"]
            h["reply_to_snippet"] = info["snippet"]
            hydrated += 1
    return hydrated


def build_day_clusters(
    hits: Sequence[dict[str, Any]],
    *,
    longpost_min_chars: int = 240,
    max_days: int = 20,
) -> list[dict[str, Any]]:
    """Group search hits chronologically by local date (YYYY-MM-DD) with longpost/media/peak highlights."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for h in hits:
        dl = str(h.get("date_local") or "").strip()
        day_k = dl[:10] if len(dl) >= 10 else "unknown"
        buckets.setdefault(day_k, []).append(h)

    clusters: list[dict[str, Any]] = []
    for day_k in sorted(buckets.keys()):
        rows = sorted(buckets[day_k], key=lambda x: int(x.get("msg_id") or 0))
        longs = [r for r in rows if len(str(r.get("text") or "")) >= longpost_min_chars]
        media_n = sum(1 for r in rows if r.get("media_type"))
        best_sample = max(rows, key=lambda r: (len(str(r.get("text") or "")), 1 if r.get("media_type") else 0))
        clusters.append({
            "date": day_k,
            "count": len(rows),
            "longposts": len(longs),
            "media": media_n,
            "first_id": int(rows[0].get("msg_id") or 0),
            "last_id": int(rows[-1].get("msg_id") or 0),
            "key_ids": [int(r["msg_id"]) for r in (longs[:4] or rows[:3])],
            "highlight_id": int(best_sample.get("msg_id") or 0),
            "highlight_preview": str(best_sample.get("text") or best_sample.get("media_desc") or "").replace("\n", " ").strip()[:130],
        })
    if len(clusters) > max_days:
        # Preserve top-volume / longpost days + earliest and latest days
        scored = sorted(clusters, key=lambda c: (c["longposts"] * 3 + c["count"] + c["media"], c["date"]), reverse=True)
        keep_dates = {clusters[0]["date"], clusters[-1]["date"]} | {c["date"] for c in scored[: max_days - 2]}
        clusters = [c for c in clusters if c["date"] in keep_dates]
    return clusters


def format_day_clusters_block(clusters: Sequence[dict[str, Any]]) -> str:
    if not clusters:
        return ""
    lines = ["📅 КАРТА АКТИВНОСТИ ПО ДАТАМ (кластеры):"]
    for cl in clusters:
        extras = []
        if cl["longposts"]:
            extras.append(f"{cl['longposts']} длиннопост.")
        if cl["media"]:
            extras.append(f"{cl['media']} медиа")
        ex_s = f" ({', '.join(extras)})" if extras else ""
        ids_s = ", ".join(f"#{i}" for i in cl["key_ids"][:4])
        prev = f" — «{cl['highlight_preview'][:95]}»" if cl.get("highlight_preview") else ""
        lines.append(f"• {cl['date']}: {cl['count']} сообщ.{ex_s} [{ids_s}]{prev}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Search Working Memory Sliding Window (`search_findings`)
# ---------------------------------------------------------------------------

async def record_search_finding(
    db: Any,
    *,
    chat_id: int,
    thread_id: int = 0,
    tool_name: str,
    query_summary: str,
    compact_digest: str,
    full_payload: str,
    msg_ids: Optional[Sequence[int]] = None,
    people: Optional[Sequence[str]] = None,
) -> int:
    """Persist a compact search/investigation finding into the chat's Search Working Memory."""
    if db is None or getattr(db, "conn", None) is None:
        return 0
    await ensure_search_tables(db)
    cid = int(chat_id)
    now = time.time()
    q_s = str(query_summary or "").strip()[:200]
    dig = str(compact_digest or "").strip()[:420]
    full = str(full_payload or "").strip()[:18000]
    mids = [int(x) for x in (msg_ids or ()) if int(x or 0) > 0][:60]
    ppl = [str(x).strip()[:48] for x in (people or ()) if str(x).strip()][:12]
    if not dig:
        return 0

    fid = 0

    async def _ins() -> int:
        cur = await db.conn.execute(
            """INSERT INTO search_findings
               (chat_id, thread_id, tool_name, query_summary, compact_digest, full_payload,
                msg_ids_json, people_json, promoted, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
            (
                cid, int(thread_id or 0), str(tool_name or "")[:40], q_s, dig, full,
                json.dumps(mids), json.dumps(ppl, ensure_ascii=False), now,
            ),
        )
        new_id = int(cur.lastrowid or 0)
        # Keep ring buffer compact: prune entries older than 48h or beyond 40 per chat
        cutoff = now - 48 * 3600.0
        await db.conn.execute("DELETE FROM search_findings WHERE chat_id=? AND created_at < ?", (cid, cutoff))
        await db.conn.execute(
            """DELETE FROM search_findings
               WHERE chat_id=? AND id NOT IN (
                   SELECT id FROM search_findings WHERE chat_id=? ORDER BY id DESC LIMIT 40
               )""",
            (cid, cid),
        )
        await db.conn.commit()
        return new_id

    lock = getattr(db, "_write_lock", None)
    try:
        if lock is not None:
            async with lock:
                fid = await _ins()
        else:
            fid = await _ins()
    except Exception as e:
        log.debug("record_search_finding skipped chat=%s: %s", cid, e)
    if fid:
        from .harness import record_call_effect
        record_call_effect("finding", f"F-{fid}")
    return fid


async def list_recent_findings(
    db: Any,
    chat_id: int,
    *,
    max_age_sec: float = 10800.0,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Load recent Search Working Memory items for `dyn_ctx` (fast lock-free `ro_conn` read)."""
    if db is None or _ro_conn(db) is None:
        return []
    await ensure_search_tables(db)
    cutoff = time.time() - max(60.0, float(max_age_sec))
    try:
        cur = await _ro_conn(db).execute(
            """SELECT id, chat_id, thread_id, tool_name, query_summary, compact_digest,
                      msg_ids_json, people_json, promoted, created_at
               FROM search_findings
               WHERE chat_id = ? AND created_at >= ?
               ORDER BY id DESC LIMIT ?""",
            (int(chat_id), cutoff, max(1, min(15, int(limit)))),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows
    except Exception as e:
        log.debug("list_recent_findings skipped chat=%s: %s", chat_id, e)
        return []


async def list_recent_inspected_urls(
    db: Any,
    chat_id: int,
    *,
    max_age_sec: float = 3600.0,
    limit: int = 16,
) -> dict[str, str]:
    """Return `{url: compact_verdict}` for recently inspected web image URLs in this chat (lock-free `ro_conn`)."""
    if db is None or _ro_conn(db) is None:
        return {}
    await ensure_search_tables(db)
    cutoff = time.time() - max(60.0, float(max_age_sec))
    out: dict[str, str] = {}
    try:
        cur = await _ro_conn(db).execute(
            """SELECT compact_digest, full_payload
               FROM search_findings
               WHERE chat_id = ? AND tool_name = 'web_inspect_image' AND created_at >= ?
               ORDER BY id DESC LIMIT ?""",
            (int(chat_id), cutoff, max(1, min(30, int(limit)))),
        )
        rows = await cur.fetchall()
        for r in rows:
            dig = str(r["compact_digest"] or "").strip()[:140]
            body = str(r["full_payload"] or "")
            # When structured `URLs:\n...` header is present, read ONLY the verified URL block
            # so skipped/failed URLs mentioned in the vision body are never falsely tagged as inspected!
            if body.startswith("URLs:\n"):
                url_section = body[len("URLs:\n") :].split("\n\n", 1)[0]
            else:
                url_section = body
            for u in re.findall(r"https?://[^\s<>\"'\]\)]+", url_section):
                uc = u.rstrip(".,;:")
                if uc and uc not in out:
                    out[uc] = dig
                if len(out) >= 60:
                    return out
    except Exception as e:
        log.debug("list_recent_inspected_urls skipped chat=%s: %s", chat_id, e)
    return out


def format_search_notebook_block(findings: Sequence[dict[str, Any]], *, max_chars: int = 1350) -> str:
    """Format compact cross-turn Search Working Memory block for `dyn_ctx` (0% KV-cache hit!)."""
    if not findings:
        return ""
    lines: list[str] = []
    used = 0
    for f in findings:
        fid = int(f.get("id") or 0)
        ts = float(f.get("created_at") or 0.0)
        tm = datetime.fromtimestamp(ts, TZ_LOCAL).strftime("%H:%M") if ts > 0 else ""
        tool = str(f.get("tool_name") or "search")
        qs = str(f.get("query_summary") or "").strip()[:80]
        dig = str(f.get("compact_digest") or "").replace("\n", " ").strip()[:180]
        promo = " [в памяти]" if int(f.get("promoted") or 0) else ""
        line = f"• [F-{fid} {tm} | {tool}: {qs}]{promo} {dig}"
        if used + len(line) + 1 > max_chars and lines:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


async def open_search_finding(db: Any, chat_id: int, ref: str) -> dict[str, Any]:
    """Open full stored payload for `F-<id>` / `find_<id>` via `memory_open` without re-querying Telegram."""
    m = re.fullmatch(r"\s*(?:F-|find[_-]?|#?F)(\d+)\s*", str(ref or ""), flags=re.I)
    if not m:
        return {"ok": False, "error": "invalid_finding_ref"}
    fid = int(m.group(1))
    if db is None or _ro_conn(db) is None:
        return {"ok": False, "error": "db_unavailable"}
    await ensure_search_tables(db)
    try:
        cur = await _ro_conn(db).execute(
            """SELECT id, chat_id, thread_id, tool_name, query_summary, compact_digest,
                      full_payload, msg_ids_json, people_json, promoted, created_at
               FROM search_findings WHERE id = ? AND chat_id = ?""",
            (fid, int(chat_id)),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": f"Находка F-{fid} не найдена в рабочей тетради этого чата"}
        d = dict(row)
        return {
            "ok": True,
            "ref": f"F-{fid}",
            "tool": d["tool_name"],
            "query": d["query_summary"],
            "digest": d["compact_digest"],
            "promoted": bool(d["promoted"]),
            "msg_ids": json.loads(d.get("msg_ids_json") or "[]"),
            "people": json.loads(d.get("people_json") or "[]"),
            "full_text": str(d.get("full_payload") or "")[:9000],
        }
    except Exception as e:
        return {"ok": False, "error": str(e)[:140]}


async def mark_finding_promoted(
    db: Any,
    chat_id: int,
    *,
    finding_id: int = 0,
    msg_id: int = 0,
) -> None:
    """Mark a search finding as promoted to long-term memory when Slavik calls `remember`."""
    if db is None or getattr(db, "conn", None) is None:
        return
    await ensure_search_tables(db)
    cid = int(chat_id)

    async def _upd() -> None:
        if finding_id > 0:
            await db.conn.execute(
                "UPDATE search_findings SET promoted = 1 WHERE id = ? AND chat_id = ?",
                (int(finding_id), cid),
            )
        elif msg_id > 0:
            cur = await db.conn.execute(
                "SELECT id, msg_ids_json FROM search_findings WHERE chat_id = ? AND promoted = 0 ORDER BY id DESC LIMIT 12",
                (cid,),
            )
            for r in await cur.fetchall():
                try:
                    mids = json.loads(r["msg_ids_json"] or "[]")
                    mid_ints = {int(x) for x in (mids if isinstance(mids, list) else ()) if str(x).isdigit()}
                    if int(msg_id) in mid_ints:
                        await db.conn.execute("UPDATE search_findings SET promoted = 1 WHERE id = ?", (int(r["id"]),))
                except Exception:
                    pass
        await db.conn.commit()

    lock = getattr(db, "_write_lock", None)
    try:
        if lock is not None:
            async with lock:
                await _upd()
        else:
            await _upd()
    except Exception:
        pass


async def list_findings_for_dream(db: Any, chat_id: int, *, since_ts: float, limit: int = 12) -> list[dict[str, Any]]:
    """Load the last 24h of Slavik's search/investigation findings so nightly Dream can consolidate them."""
    if db is None or _ro_conn(db) is None:
        return []
    await ensure_search_tables(db)
    try:
        cur = await _ro_conn(db).execute(
            """SELECT id, tool_name, query_summary, compact_digest, msg_ids_json, people_json, promoted, created_at
               FROM search_findings
               WHERE chat_id = ? AND created_at >= ?
               ORDER BY id ASC LIMIT ?""",
            (int(chat_id), float(since_ts), max(1, min(25, int(limit)))),
        )
        return [dict(r) for r in await cur.fetchall()]
    except Exception:
        return []


# Short-lived, per-author continuation of the shared search notebook.
RESEARCH_TOOLS = frozenset({
    "chat_search", "chat_read_context", "chat_ant_search", "get_chat_digest", "chat_read_history",
    "web_search", "web_extract", "web_crawl", "web_research", "fetch_url", "toster_archive", "browser_agent",
    "chat_inspect_image", "web_inspect_image", "reverse_image_search", "find_chat_references", "browser", "python_repl",
})


def _research_scope(ctx):
    cid, actor = int(ctx.chat_id or 0), int(ctx.sender_id or 0)
    if not cid or actor <= 0:
        raise ValueError("Нет чата или автора исследования")
    topic = 0 if cid > 0 or getattr(ctx, "is_dm", False) else int(ctx.thread_id or 0)
    return cid, topic, actor


async def research_history(ctx, ref="", offset=0, query=""):
    import json
    import time

    scope = _research_scope(ctx)
    params = (*scope, time.time() - 48 * 3600)
    sql = "FROM research_steps WHERE chat_id=? AND topic=? AND actor=? AND ts>?"
    runtime = getattr(ctx, "project_runtime", None)
    if runtime and runtime.facts.get("research_refs"):
        for boundary in runtime.facts["research_refs"]:
            sql += " AND (rid!=? OR id<=? OR turn=?)"
            params += (int(boundary["ref"][2:]), boundary["through_step_id"], ctx.turn_id)
    if ref:
        rid = int(ref.removeprefix("R-"))
        sql = "SELECT msg_id, turn, ts, data " + sql + " AND rid=? ORDER BY id LIMIT 13 OFFSET ?"
        params += (rid, max(0, offset))
    else:
        sql = ("SELECT rid, max(id), count(*) AS steps, data " + sql +
               " AND instr(lower(data),lower(?))>0 GROUP BY rid ORDER BY max(id) DESC LIMIT 8")
        params += (query[:120],)
    async with ctx.db.ro_conn.execute(sql, params) as cur:
        items = [dict(r) for r in await cur.fetchall()]
    if not ref:
        return [{"ref": f"R-{r['rid']}", "matches": r["steps"], "last": json.loads(r["data"])["goal"]}
                for r in items]
    return {"ref": ref, "next_offset": offset + 12 if len(items) > 12 else None,
            "steps": [dict(r, data=json.loads(r["data"])) for r in items[:12]]}


async def research_step(ctx, name, args, raw, status, *, ref="", finding=None,
                        kind: str = "", visual_refs: Sequence[str] = (), artifacts: Sequence[str] = ()):
    import json
    import re
    import time
    from .flight import clean, contains_private_payload, fact_text, record
    from .telemetry import current_turn_id

    cid, topic, actor = _research_scope(ctx)
    if kind not in ("", "observation", "hypothesis", "finding", "refutation", "artifact"):
        raise ValueError("Unknown research kind")

    def refs(items):
        return list(dict.fromkeys(v for v in items if isinstance(v, str) and v and
                                  len(v) <= 500 and not contains_private_payload(v)))[:20]

    visual = refs([*visual_refs, *re.findall(r"\bimg#\d+\b", raw)])
    excerpt = fact_text(raw)[:400]
    rid = int(ref.removeprefix("R-")) if ref else (ctx.research_id or ctx.msg_id)
    scope = cid, topic, actor, rid
    now = time.time()
    sources = list(dict.fromkeys(re.findall(r'https?://[^\s"<>\]]+|F-\d+|#\d+|"(?:msg_id|message_id)"\s*:\s*\d+', raw)))
    source_count = len(sources)
    sources = [s[:300] for s in sources[:80]]
    entry = clean(dict(finding=finding, goal=fact_text(ctx.trigger_text or "")[:380], tool=name, status=status,
                       kind=kind, visual_refs=visual, artifacts=refs(artifacts),
                       request={k: fact_text(str(args[k]))[:500] for k in (
                           "query", "queries", "url", "urls", "action", "message_id", "task", "statement",
                           "before_id", "min_id", "offset", "video", "focus", "topic_ids", "date_from",
                           "date_to", "limit", "sender", "period", "deep", "exact", "media_filter",
                           "players", "mode", "message_ids", "before", "after") if k in args},
                       source_count=source_count, sources_clipped=source_count > len(sources),
                       result_chars=len(raw), excerpt_clipped=len(raw) > 400,
                       sources=[s for s in sources if not contains_private_payload(s)], evidence=excerpt))
    if contains_private_payload(json.dumps(entry.get("finding"), ensure_ascii=False)):
        entry["finding"] = None
    async with ctx.db._write_lock:
        async with ctx.db.conn.execute(
            """SELECT data FROM research_steps WHERE chat_id=? AND topic=? AND actor=? AND rid=? AND ts>?""",
            (*scope, now - 48 * 3600),
        ) as cur:
            history = await cur.fetchall()
        if ref and not history:
            raise ValueError("Это исследование недоступно")
        seen = {s for row in history for s in json.loads(row[0])["sources"]}
        entry["new"] = sum(s not in seen for s in entry["sources"])
        cursor = await ctx.db.conn.execute(
            """INSERT INTO research_steps(chat_id,topic,actor,rid,msg_id,turn,ts,data)
               VALUES(?,?,?,?,?,?,?,?)""",
            (*scope, ctx.msg_id, current_turn_id() or "", now, json.dumps(entry, ensure_ascii=False)),
        )
        from .work_sources import context_sources, link
        try:
            origins = list(context_sources(ctx))
            for token in sources:
                if token.startswith(("#", '"msg_id"', '"message_id"')):
                    origins.append((cid, int(token.split(":")[-1].lstrip("#")), 0, 0))
            await link(ctx.db.conn, "research", str(cursor.lastrowid), origins)
            await ctx.db.conn.commit()
        except BaseException:
            await ctx.db.conn.rollback()
            raise
    ctx.research_id = rid
    record("research.step", {"ref": f"R-{rid}", **entry})
    return f"R-{rid} · новых ссылок и ID {entry['new']} из {len(sources)}"


async def research_command(ctx, name, args):
    import json
    from .tool_domains._shared import wrap_untrusted

    if name == "remember":
        if not str(args.get("statement") or "").strip():
            raise ValueError("Укажи заметку для исследования")
        return await research_step(ctx, name, args, "", "completed", ref=args["research_ref"])
    data = await research_history(ctx, args.get("ref", ""), int(args.get("offset") or 0), args.get("query", ""))
    return wrap_untrusted("исследования автора", json.dumps(data, ensure_ascii=False))
