"""Structured modular dossiers and typed relations (ships, friends, OCs, boundaries) inside MemoryEngine.

Design principles:
- Sparse structured sections (`identity`, `appearance`, `character`, `interests`, `boundaries`, `lore`, `custom`):
  only store genuinely observed facts, never empty placeholders.
- Epistemic protection & veto immunity:
  * `admin` > `self_confirmed` / `vetoed_by_target` / `mutual` > `peer_report` / `joke` / `one_sided` > `inferred`.
  * A person's own `boundaries` or `vetoed_by_target` relation CANNOT be overwritten by third-party jokes/trolling;
    only the target themselves or the owner/admin can lift it.
  * Safety-protective `boundaries.minor_flag` from a credible peer report IS stored with `stance="peer_report"`
    until self/admin clarifies.
- Zero-token Telegram display-name signal extraction (`[she/it]`, `#hashtags`, clean short aliases).
- Full `share_scope` parity (`federated` for groups -> readable in shared DMs; `local` for private DM dossiers)
  and complete erasure on `forget_me`.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Optional, Sequence

log = logging.getLogger("slavik.dossiers")

DOSSIER_SECTIONS: tuple[str, ...] = (
    "identity",
    "appearance",
    "character",
    "interests",
    "preferences",
    "boundaries",
    "lore",
    "custom",
)
DOSSIER_ENTITY_KINDS: tuple[str, ...] = ("person", "oc", "canon", "bot")
RELATION_TYPES: tuple[str, ...] = (
    "ship",
    "friend",
    "rival",
    "owner_of",
    "family",
    "ally",
    "meme_pair",
    "teammate",
    "relation",
)
SYMMETRIC_REL_TYPES: frozenset[str] = frozenset({"ship", "friend", "rival", "meme_pair", "teammate"})
RELATION_STATUSES: tuple[str, ...] = (
    "canon",
    "mutual",
    "joke",
    "one_sided",
    "rejected",
    "vetoed_by_target",
    "past",
    "active",
)
FIELD_STANCES: tuple[str, ...] = (
    "admin",
    "self_confirmed",
    "mutual",
    "peer_report",
    "inferred",
    "vetoed_by_target",
)
STANCE_AUTHORITY: dict[str, int] = {
    "inferred": 0,
    "peer_report": 1,
    "one_sided": 1,
    "joke": 1,
    "active": 1,
    "past": 2,
    "rejected": 3,
    "mutual": 3,
    "self_confirmed": 3,
    "vetoed_by_target": 3,
    "canon": 3,
    "admin": 4,
}

_SECTION_LABELS_RU: dict[str, str] = {
    "identity": "Паспорт",
    "appearance": "Внешность",
    "character": "Характер и стиль",
    "interests": "Интересы и мир",
    "preferences": "Предпочтения",
    "boundaries": "Границы и табу",
    "lore": "Лор и мемы",
    "custom": "Особое",
}

_PRONOUN_RE = re.compile(
    r"[\[\(\{]\s*("
    r"(?:she|he|they|it|any|xe|ze|она|он|они|оно)(?:\s*/\s*(?:her|him|them|it|she|he|they|any|её|его|их|ей|ему|оно)){1,3}"
    r")\s*[\]\)\}]",
    re.I,
)
_HASHTAG_RE = re.compile(r"#([A-Za-zА-Яа-яЁё0-9_]{2,40})")
_PAREN_ALIAS_RE = re.compile(r"\(([A-Za-zА-Яа-яЁё0-9_-]{2,24})\)")
_EMOJI_NOISE_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f\u200d]+")
_NON_SLUG_RE = re.compile(r"[^a-zа-яё0-9_]+")

# Minor-safety boundary fields that even a verified peer_report (auth 1..2, NEVER inferred) may record when unset.
# All personal boundaries (no_shipping, no_nsfw, avoid_topics, rules) strictly require self_confirmed (auth>=3) or admin (auth>=4).
_MINOR_SAFETY_BOUNDARY_KEYS: frozenset[str] = frozenset({
    "minor_flag",
    "age_warning",
})
# Legacy alias retained for backward compatibility with existing imports
_PROTECTIVE_BOUNDARY_KEYS: frozenset[str] = _MINOR_SAFETY_BOUNDARY_KEYS


def make_slug(text: str) -> str:
    s = _NON_SLUG_RE.sub("_", str(text or "").strip().lower()).strip("_")
    return s[:48] or "entity"


def make_entity_key(entity_kind: str, *, user_id: int = 0, name_or_slug: str = "") -> str:
    ek = str(entity_kind or "person").strip().lower()
    if ek not in DOSSIER_ENTITY_KINDS:
        ek = "person"
    if ek == "person" and int(user_id or 0) > 0:
        return f"u:{int(user_id)}"
    raw = str(name_or_slug or "").strip()
    if re.fullmatch(r"(?:u:\d+|(?:oc|canon|bot):[a-zа-яё0-9_]+)", raw.lower()):
        return raw.lower()
    return f"{ek}:{make_slug(raw)}"


def extract_nick_signals(raw_display_name: str) -> dict[str, Any]:
    """Zero-token deterministic extraction of pronouns, #hashtags, and clean short aliases from a raw Telegram display name."""
    raw = str(raw_display_name or "").strip()
    if not raw:
        return {"pronouns": "", "tags": [], "aliases": [], "clean_name": ""}
    m_pr = _PRONOUN_RE.search(raw)
    pronouns = re.sub(r"\s+", "", m_pr.group(1)).lower() if m_pr else ""
    tags: list[str] = []
    for m_t in _HASHTAG_RE.finditer(raw):
        tag = "#" + m_t.group(1)
        if tag.lower() not in {t.lower() for t in tags}:
            tags.append(tag)
        if len(tags) >= 6:
            break

    paren_aliases: list[str] = []
    for m_p in _PAREN_ALIAS_RE.finditer(raw):
        cand = m_p.group(1).strip()
        if cand and "/" not in cand and len(cand) >= 2:
            paren_aliases.append(cand)

    # Strip tags, pronouns, emojis, leading dashes/bullets to obtain clean display name & short alias
    cleaned = _HASHTAG_RE.sub(" ", raw)
    cleaned = _PRONOUN_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\[\s*\]", " ", cleaned)
    cleaned = _EMOJI_NOISE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"^[\s—–\-•·✨★☆~]+|[\s—–\-•·✨★☆~]+$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    aliases: list[str] = []
    seen_low: set[str] = set()

    def _add_alias(val: str) -> None:
        v = re.sub(r"\s+", " ", str(val or "")).strip(" -—–.,:;!?\"'()[]")
        if len(v) < 2 or len(v) > 36:
            return
        vl = v.lower()
        if vl in seen_low or vl in ("бот", "bot", "user", "чат", "admin"):
            return
        seen_low.add(vl)
        aliases.append(v)

    if cleaned:
        _add_alias(cleaned)
        no_paren = re.sub(r"\([^)]*\)", " ", cleaned)
        no_paren = re.sub(r"\s+", " ", no_paren).strip()
        if no_paren and no_paren.lower() != cleaned.lower():
            _add_alias(no_paren)
        first_tok = (no_paren or cleaned).split(" ", 1)[0].strip()
        if len(first_tok) >= 3:
            _add_alias(first_tok)
    for pa in paren_aliases:
        _add_alias(pa)

    return {
        "pronouns": pronouns,
        "tags": tags,
        "aliases": aliases[:6],
        "clean_name": cleaned or raw[:48],
    }


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _clean_field_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val
    if isinstance(val, str):
        s = re.sub(r"\s+", " ", val).strip()[:320]
        if not s or s.lower() in ("null", "none", "n/a", "na", "unknown", "...", "-", "—", "–"):
            return None
        return s
    if isinstance(val, (list, tuple, set)):
        out: list[str] = []
        seen: set[str] = set()
        for item in val:
            s = re.sub(r"\s+", " ", str(item or "")).strip()[:140]
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
            if len(out) >= 16:
                break
        return out if out else None
    if isinstance(val, dict):
        sub: dict[str, Any] = {}
        for k, v in list(val.items())[:12]:
            ks = str(k or "").strip()[:48]
            cv = _clean_field_value(v)
            if ks and cv is not None:
                sub[ks] = cv
        return sub if sub else None
    return str(val).strip()[:240] or None


def _merge_list_values(existing: Any, incoming: Any) -> list[str]:
    base = list(existing) if isinstance(existing, list) else ([str(existing)] if existing else [])
    add = list(incoming) if isinstance(incoming, list) else ([str(incoming)] if incoming else [])
    out: list[str] = []
    seen: set[str] = set()
    for item in base + add:
        s = re.sub(r"\s+", " ", str(item or "")).strip()[:140]
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
        if len(out) >= 16:
            break
    return out


def _effective_share_scope(chat_id: int, requested: str = "") -> str:
    req = str(requested or "").strip().lower()
    if req in ("local", "federated"):
        return "local" if int(chat_id) > 0 else req
    return "local" if int(chat_id) > 0 else "federated"


def _canonical_rel_pair(
    src_key: str,
    dst_key: str,
    src_label: str,
    dst_label: str,
    rel_type: str,
) -> tuple[str, str, str, str]:
    """Canonicalize symmetric relation endpoints so (A, B) and (B, A) share one row and one veto lock."""
    sk = str(src_key or "").strip().lower()
    dk = str(dst_key or "").strip().lower()
    sl = str(src_label or "").strip()[:64]
    dl = str(dst_label or "").strip()[:64]
    if rel_type in SYMMETRIC_REL_TYPES and dk < sk:
        return dk, sk, dl, sl
    return sk, dk, sl, dl


async def sync_person_nick_signals(
    engine: Any,
    chat_id: int,
    user_id: int,
    raw_display_name: str,
    username: str = "",
) -> dict[str, Any]:
    """Persist raw display name & zero-token nick signals (`[pronouns]`, `#tags`, short aliases) non-destructively."""
    cid, uid = int(chat_id or 0), int(user_id or 0)
    if not cid or uid <= 0 or not str(raw_display_name or "").strip():
        return {"ok": False}
    await engine.ensure_schema()
    sig = extract_nick_signals(raw_display_name)
    ekey = f"u:{uid}"
    now = time.time()
    share = _effective_share_scope(cid)
    clean_dn = sig["clean_name"] or str(raw_display_name).strip()[:64]

    async with engine.db._write_lock:
        cur = await engine.conn.execute(
            "SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_key = ?",
            (cid, ekey),
        )
        row = await cur.fetchone()
        sections = _safe_json_dict(row["sections_json"]) if row else {}
        fmeta = _safe_json_dict(row["field_meta_json"]) if row else {}
        ident = dict(sections.get("identity") or {})
        changed = False
        if sig["pronouns"] and not ident.get("pronouns"):
            ident["pronouns"] = sig["pronouns"]
            fmeta["identity.pronouns"] = {"authority": 3, "stance": "self_confirmed", "by_uid": uid, "msg_id": 0, "ts": now}
            changed = True
        if sig["tags"]:
            merged_tags = _merge_list_values(ident.get("nick_tags"), sig["tags"])
            if merged_tags != ident.get("nick_tags"):
                ident["nick_tags"] = merged_tags
                prev_nt = fmeta.get("identity.nick_tags") if isinstance(fmeta.get("identity.nick_tags"), dict) else {}
                if int(prev_nt.get("authority") or 0) < 4:
                    fmeta["identity.nick_tags"] = {"authority": 3, "stance": "self_confirmed", "by_uid": uid, "msg_id": 0, "ts": now}
                changed = True
        if ident:
            sections["identity"] = ident
        if row is None:
            if not (changed or sig["pronouns"] or sig["tags"]):
                # Don't create empty dossier rows on casual traffic; still register short aliases below.
                pass
            else:
                await engine.conn.execute(
                    """INSERT INTO entity_dossiers(
                           scope_chat_id, entity_kind, entity_key, user_id, owner_user_id,
                           display_name, raw_display_name, username, visual_entity_slug,
                           share_scope, sections_json, field_meta_json, authority_tier, created_at, updated_at
                       ) VALUES(?, 'person', ?, ?, 0, ?, ?, ?, '', ?, ?, ?, 3, ?, ?)""",
                    (
                        cid,
                        ekey,
                        uid,
                        clean_dn[:64],
                        str(raw_display_name).strip()[:140],
                        str(username or "").lstrip("@")[:64],
                        share,
                        json.dumps(sections, ensure_ascii=False),
                        json.dumps(fmeta, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
        else:
            raw_changed = str(row["raw_display_name"] or "") != str(raw_display_name).strip()[:140]
            if changed or raw_changed:
                await engine.conn.execute(
                    """UPDATE entity_dossiers
                       SET display_name = COALESCE(NULLIF(?, ''), display_name),
                           raw_display_name = ?,
                           username = COALESCE(NULLIF(?, ''), username),
                           sections_json = ?,
                           field_meta_json = ?,
                           updated_at = ?
                       WHERE id = ?""",
                    (
                        clean_dn[:64],
                        str(raw_display_name).strip()[:140],
                        str(username or "").lstrip("@")[:64],
                        json.dumps(sections, ensure_ascii=False),
                        json.dumps(fmeta, ensure_ascii=False),
                        now,
                        int(row["id"]),
                    ),
                )
        await engine.conn.commit()

    # Register short aliases into entity_aliases (zero-token name resolution!)
    if sig["aliases"] and hasattr(engine, "add_alias"):
        for al in sig["aliases"][:4]:
            try:
                await engine.add_alias(cid, uid, al, confidence=0.85)
            except Exception:
                pass
    return {"ok": True, "signals": sig}


async def _is_blocked_by_erasure_or_epoch(
    conn: Any,
    chat_id: int,
    user_ids: Sequence[int],
    *,
    expected_epochs: Optional[dict[int, int]] = None,
    source_ts: float = 0.0,
) -> bool:
    """Check memory_epochs and memory_erasure_fences under write lock so background writes never resurrect forgotten users."""
    uids = [int(u) for u in user_ids if int(u or 0) > 0]
    if not uids:
        return False
    cid = int(chat_id or 0)
    if expected_epochs:
        for u in uids:
            if u not in expected_epochs:
                continue
            exp_val = expected_epochs[u]
            try:
                if isinstance(exp_val, (tuple, list)) and len(exp_val) >= 2:
                    exp_g, exp_c = int(exp_val[0] or 0), int(exp_val[1] or 0)
                    cur = await conn.execute(
                        "SELECT chat_id, epoch FROM memory_epochs WHERE (chat_id = ? OR chat_id = 0) AND user_id = ?",
                        (cid, u),
                    )
                    cur_g, cur_c = 0, 0
                    for er in await cur.fetchall():
                        if int(er["chat_id"] or 0) == 0:
                            cur_g = int(er["epoch"] or 0)
                        else:
                            cur_c = int(er["epoch"] or 0)
                    if cur_g > exp_g or cur_c > exp_c:
                        return True
                else:
                    cur = await conn.execute(
                        "SELECT COALESCE(MAX(epoch), 0) AS ep FROM memory_epochs WHERE (chat_id = ? OR chat_id = 0) AND user_id = ?",
                        (cid, u),
                    )
                    r = await cur.fetchone()
                    cur_ep = int(r["ep"] or 0) if r else 0
                    if cur_ep > int(exp_val):
                        return True
            except Exception:
                pass
    if source_ts and source_ts > 0:
        for u in uids:
            try:
                cur_f = await conn.execute(
                    "SELECT COALESCE(MAX(cutoff_ts), 0.0) AS ft FROM memory_erasure_fences WHERE (chat_id = ? OR chat_id = 0) AND user_id = ?",
                    (cid, u),
                )
                rf = await cur_f.fetchone()
                if rf and float(rf["ft"] or 0.0) >= float(source_ts):
                    return True
            except Exception:
                pass
    return False


async def upsert_dossier_fields(
    engine: Any,
    *,
    chat_id: int,
    entity_kind: str = "person",
    entity_key: str = "",
    user_id: int = 0,
    owner_user_id: int = 0,
    display_name: str = "",
    raw_display_name: str = "",
    username: str = "",
    visual_entity_slug: str = "",
    section: str = "identity",
    fields: Optional[dict[str, Any]] = None,
    sections_patch: Optional[dict[str, dict[str, Any]]] = None,
    stance: str = "peer_report",
    authority_tier: Optional[int] = None,
    actor_uid: int = 0,
    is_admin: bool = False,
    source_msg_id: int = 0,
    share_scope: str = "",
    merge_lists: bool = True,
    expected_epochs: Optional[dict[int, int]] = None,
    source_ts: float = 0.0,
    expected_updated_at: Optional[float] = None,
) -> dict[str, Any]:
    """Create or merge structured dossier fields with epistemic protection and veto immunity."""
    await engine.ensure_schema()
    cid = int(chat_id or 0)
    ek = str(entity_kind or "person").strip().lower()
    if ek not in DOSSIER_ENTITY_KINDS:
        ek = "person"
    uid = int(user_id or 0) if ek == "person" else 0
    # owner_user_id applies ONLY to OCs (never to person/canon/bot dossiers!)
    own_uid = int(owner_user_id or 0) if ek == "oc" else 0
    ekey = str(entity_key or "").strip().lower()
    if not ekey:
        if ek == "oc" and own_uid > 0:
            slug_oc = make_entity_key("oc", name_or_slug=display_name or raw_display_name or "oc").split(":", 1)[-1]
            ekey = f"oc:{own_uid}:{slug_oc}"
        else:
            ekey = make_entity_key(ek, user_id=uid, name_or_slug=display_name or username)
    if ekey.startswith("u:") and uid <= 0:
        try:
            uid = int(ekey.split(":", 1)[1])
            ek = "person"
            own_uid = 0
        except ValueError:
            pass

    req_stance = str(stance or "peer_report").strip().lower()
    if req_stance not in FIELD_STANCES:
        req_stance = "peer_report"

    patch_map: dict[str, dict[str, Any]] = {}
    if isinstance(sections_patch, dict):
        for sec_k, sec_v in sections_patch.items():
            sk = str(sec_k or "").strip().lower()
            if sk in DOSSIER_SECTIONS and isinstance(sec_v, dict):
                patch_map[sk] = dict(sec_v)
    if isinstance(fields, dict) and fields:
        sk = str(section or "identity").strip().lower()
        if sk not in DOSSIER_SECTIONS:
            sk = "custom"
        patch_map.setdefault(sk, {}).update(fields)

    now = time.time()
    share = _effective_share_scope(cid, share_scope)
    nick_sig = extract_nick_signals(raw_display_name or display_name) if (raw_display_name or display_name) else {"pronouns": "", "tags": [], "aliases": [], "clean_name": ""}
    eff_dn = str(display_name or nick_sig["clean_name"] or "").strip()[:64]
    eff_raw = str(raw_display_name or display_name or "").strip()[:140]
    eff_un = str(username or "").lstrip("@").strip()[:64]
    eff_vis = str(visual_entity_slug or "").strip()[:64]

    updated_fields: list[str] = []
    blocked_fields: list[str] = []

    async with engine.db._write_lock:
        if await _is_blocked_by_erasure_or_epoch(
            engine.conn, cid, [uid, own_uid], expected_epochs=expected_epochs, source_ts=source_ts
        ):
            return {
                "ok": False,
                "blocked_by_erasure": True,
                "entity_key": ekey,
                "updated_fields": [],
                "blocked_fields": ["erased_or_stale_epoch"],
            }
        cur = await engine.conn.execute(
            "SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_key = ?",
            (cid, ekey),
        )
        row = await cur.fetchone()
        if row is not None and expected_updated_at is not None:
            cur_upd = float(row["updated_at"] or 0.0)
            if abs(cur_upd - float(expected_updated_at)) > 0.01:
                return {
                    "ok": False,
                    "conflict": True,
                    "current_updated_at": cur_upd,
                    "entity_key": ekey,
                    "updated_fields": [],
                    "blocked_fields": ["stale_version"],
                }
        sections = _safe_json_dict(row["sections_json"]) if row else {}
        fmeta = _safe_json_dict(row["field_meta_json"]) if row else {}
        existing_owner = int(row["owner_user_id"] or 0) if (row and ek == "oc") else own_uid
        if row is not None and str(row["entity_kind"] or "") == "person":
            ek = "person"
            own_uid = 0
            existing_owner = 0

        # Compute authoritative stance & tier STRICTLY on the write boundary from verified identity!
        actor_is_subject = bool(ek == "person" and uid > 0 and int(actor_uid or 0) == uid)
        actor_is_oc_owner = bool(ek == "oc" and existing_owner > 0 and int(actor_uid or 0) == existing_owner)
        if is_admin:
            eff_stance = "admin"
            eff_auth = 4
        elif req_stance == "inferred":
            # Background/auxiliary inference NEVER self-elevates to self_confirmed/admin authority.
            eff_stance = "inferred"
            eff_auth = 0
        elif actor_is_subject or actor_is_oc_owner:
            eff_stance = "vetoed_by_target" if req_stance == "vetoed_by_target" else "self_confirmed"
            eff_auth = 3
        else:
            # Non-owner third party CANNOT self-elevate to self_confirmed/mutual/vetoed_by_target/admin!
            eff_stance = "peer_report"
            eff_auth = min(int(authority_tier) if authority_tier is not None else int(STANCE_AUTHORITY.get(eff_stance, 1)), 2)

        # Auto-attach zero-token pronouns/nick_tags for person dossiers when absent
        if ek == "person" and (nick_sig["pronouns"] or nick_sig["tags"]):
            ident_sec = dict(sections.get("identity") or {})
            if nick_sig["pronouns"] and not ident_sec.get("pronouns"):
                ident_sec["pronouns"] = nick_sig["pronouns"]
                fmeta["identity.pronouns"] = {"authority": 3, "stance": "self_confirmed", "by_uid": uid, "msg_id": int(source_msg_id or 0), "ts": now}
            if nick_sig["tags"] and not ident_sec.get("nick_tags"):
                ident_sec["nick_tags"] = list(nick_sig["tags"])
                fmeta["identity.nick_tags"] = {"authority": 3, "stance": "self_confirmed", "by_uid": uid, "msg_id": int(source_msg_id or 0), "ts": now}
            if ident_sec:
                sections["identity"] = ident_sec

        for sec_k, kv_dict in patch_map.items():
            cur_sec = dict(sections.get(sec_k) or {})
            for raw_fk, raw_fv in kv_dict.items():
                fk = re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9_.-]+", "_", str(raw_fk or "").strip()).strip("_")[:48]
                if not fk:
                    continue
                fq = f"{sec_k}.{fk}"
                prev_m = fmeta.get(fq) if isinstance(fmeta.get(fq), dict) else {}
                prev_auth = int(prev_m.get("authority", -1))
                prev_stance = str(prev_m.get("stance") or "")

                # Epistemic & anti-poisoning protection!
                if not is_admin:
                    if prev_stance == "admin" or prev_auth >= 4:
                        blocked_fields.append(f"{fq}:admin_locked")
                        continue
                    if prev_stance in ("self_confirmed", "vetoed_by_target") and eff_auth < 3:
                        blocked_fields.append(f"{fq}:protected_{prev_stance}")
                        continue
                    if sec_k == "boundaries" and eff_auth < 3:
                        # Background inferred extraction NEVER writes boundaries (prevents hallucinated no_shipping/rules).
                        if eff_stance == "inferred" or eff_auth <= 0:
                            blocked_fields.append(f"{fq}:boundary_blocks_inferred")
                            continue
                        # Verified peer_report (auth 1..2) may ONLY record unset minor-safety warnings, never personal boundaries.
                        if fq in fmeta and cur_sec.get(fk):
                            blocked_fields.append(f"{fq}:boundary_protected")
                            continue
                        if fk not in _MINOR_SAFETY_BOUNDARY_KEYS:
                            blocked_fields.append(f"{fq}:boundary_requires_self_or_admin")
                            continue
                    if sec_k == "preferences" and eff_auth < 3:
                        # Third parties / inferred extraction cannot overwrite self_confirmed/admin/peer preferences;
                        # subject's own newer inferred turn may refine an earlier unconfirmed inferred preference.
                        if fq in fmeta and cur_sec.get(fk):
                            if not (
                                actor_is_subject
                                and eff_stance == "inferred"
                                and prev_stance == "inferred"
                                and prev_auth <= 0
                            ):
                                blocked_fields.append(f"{fq}:preference_protected")
                                continue

                clean_v = _clean_field_value(raw_fv)
                if clean_v is None:
                    # Explicit removal only if caller has >= existing authority
                    if fk in cur_sec and (is_admin or eff_auth >= prev_auth):
                        cur_sec.pop(fk, None)
                        fmeta.pop(fq, None)
                        updated_fields.append(f"-{fq}")
                    continue

                if merge_lists and isinstance(clean_v, list) and isinstance(cur_sec.get(fk), list):
                    clean_v = _merge_list_values(cur_sec.get(fk), clean_v)
                cur_sec[fk] = clean_v
                fmeta[fq] = {
                    "authority": eff_auth,
                    "stance": eff_stance,
                    "by_uid": int(actor_uid or 0),
                    "msg_id": int(source_msg_id or 0),
                    "ts": now,
                }
                updated_fields.append(fq)
            if cur_sec:
                sections[sec_k] = cur_sec
            elif sec_k in sections:
                sections.pop(sec_k, None)

        # If every requested field was blocked, NEVER mutate protected metadata or create an empty shell dossier!
        if patch_map and not updated_fields and blocked_fields and (row is not None or not sections):
            return {
                "ok": False,
                "id": int(row["id"]) if row is not None else 0,
                "entity_key": ekey,
                "entity_kind": ek,
                "display_name": str((row["display_name"] if row is not None else "") or eff_dn or ekey),
                "updated_fields": [],
                "blocked_fields": blocked_fields,
                "sections_count": len(sections),
            }

        # Owner transfer is strictly gated: only admin or existing OC owner can change owner_user_id on an OC!
        safe_new_owner = 0
        if ek == "oc" and own_uid > 0:
            if row is None or existing_owner <= 0 or is_admin or int(actor_uid or 0) == existing_owner:
                safe_new_owner = own_uid

        if row is None:
            cur_ins = await engine.conn.execute(
                """INSERT INTO entity_dossiers(
                       scope_chat_id, entity_kind, entity_key, user_id, owner_user_id,
                       display_name, raw_display_name, username, visual_entity_slug,
                       share_scope, sections_json, field_meta_json, authority_tier, created_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cid,
                    ek,
                    ekey,
                    uid,
                    safe_new_owner,
                    eff_dn or ekey,
                    eff_raw,
                    eff_un,
                    eff_vis,
                    share,
                    json.dumps(sections, ensure_ascii=False),
                    json.dumps(fmeta, ensure_ascii=False),
                    eff_auth,
                    now,
                    now,
                ),
            )
            dossier_id = int(cur_ins.lastrowid or 0)
        else:
            dossier_id = int(row["id"])
            await engine.conn.execute(
                """UPDATE entity_dossiers
                   SET entity_kind = ?,
                       user_id = CASE WHEN ? > 0 THEN ? ELSE user_id END,
                       owner_user_id = CASE WHEN ? > 0 THEN ? ELSE owner_user_id END,
                       display_name = COALESCE(NULLIF(?, ''), display_name),
                       raw_display_name = COALESCE(NULLIF(?, ''), raw_display_name),
                       username = COALESCE(NULLIF(?, ''), username),
                       visual_entity_slug = COALESCE(NULLIF(?, ''), visual_entity_slug),
                       share_scope = ?,
                       sections_json = ?,
                       field_meta_json = ?,
                       authority_tier = MAX(authority_tier, ?),
                       updated_at = ?
                   WHERE id = ?""",
                (
                    ek,
                    uid,
                    uid,
                    safe_new_owner,
                    safe_new_owner,
                    eff_dn,
                    eff_raw,
                    eff_un,
                    eff_vis,
                    str(row["share_scope"] or share) if eff_stance == "inferred" else (share if share_scope else str(row["share_scope"] or share)),
                    json.dumps(sections, ensure_ascii=False),
                    json.dumps(fmeta, ensure_ascii=False),
                    eff_auth,
                    now,
                    dossier_id,
                ),
            )
        await engine.conn.commit()

    # Keep short aliases synced for person dossiers
    if ek == "person" and uid > 0 and nick_sig["aliases"] and hasattr(engine, "add_alias"):
        for al in nick_sig["aliases"][:4]:
            try:
                await engine.add_alias(cid, uid, al, confidence=0.85)
            except Exception:
                pass

    return {
        "ok": bool(updated_fields or not blocked_fields),
        "id": dossier_id,
        "entity_key": ekey,
        "entity_kind": ek,
        "display_name": eff_dn or ekey,
        "updated_fields": updated_fields,
        "blocked_fields": blocked_fields,
        "sections_count": len(sections),
    }


async def remove_dossier_field(
    engine: Any,
    *,
    chat_id: int,
    entity_key: str,
    section: str,
    field_name: str,
    actor_uid: int = 0,
    is_admin: bool = False,
) -> dict[str, Any]:
    await engine.ensure_schema()
    cid = int(chat_id or 0)
    ekey = str(entity_key or "").strip().lower()
    sec = str(section or "").strip().lower()
    fk = str(field_name or "").strip()
    if not ekey or sec not in DOSSIER_SECTIONS or not fk:
        return {"ok": False, "error": "invalid_section_or_field"}

    async with engine.db._write_lock:
        cur = await engine.conn.execute(
            "SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_key = ?",
            (cid, ekey),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": "dossier_not_found"}
        uid = int(row["user_id"] or 0)
        own_uid = int(row["owner_user_id"] or 0)
        is_self = bool(actor_uid > 0 and ((uid > 0 and actor_uid == uid) or (own_uid > 0 and actor_uid == own_uid)))
        eff_auth = 4 if is_admin else (3 if is_self else 1)

        sections = _safe_json_dict(row["sections_json"])
        fmeta = _safe_json_dict(row["field_meta_json"])
        fq = f"{sec}.{fk}"
        prev_m = fmeta.get(fq) if isinstance(fmeta.get(fq), dict) else {}
        prev_auth = int(prev_m.get("authority", 0))
        prev_stance = str(prev_m.get("stance") or "")
        if not is_admin and (prev_auth > eff_auth or prev_stance in ("admin", "vetoed_by_target") and not is_self):
            return {"ok": False, "error": "protected_field", "stance": prev_stance}

        cur_sec = dict(sections.get(sec) or {})
        if fk not in cur_sec:
            return {"ok": False, "error": "field_not_found"}
        cur_sec.pop(fk, None)
        fmeta.pop(fq, None)
        if cur_sec:
            sections[sec] = cur_sec
        else:
            sections.pop(sec, None)
        await engine.conn.execute(
            "UPDATE entity_dossiers SET sections_json = ?, field_meta_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(sections, ensure_ascii=False), json.dumps(fmeta, ensure_ascii=False), time.time(), int(row["id"])),
        )
        await engine.conn.commit()
    return {"ok": True, "entity_key": ekey, "removed": fq}


async def upsert_relation(
    engine: Any,
    *,
    chat_id: int,
    src_key: str,
    dst_key: str,
    src_label: str = "",
    dst_label: str = "",
    rel_type: str = "relation",
    status: str = "active",
    ship_name: str = "",
    note: str = "",
    actor_uid: int = 0,
    is_admin: bool = False,
    source_msg_id: int = 0,
    share_scope: str = "",
    expected_epochs: Optional[dict[int, int]] = None,
    source_ts: float = 0.0,
) -> dict[str, Any]:
    """Upsert a typed relation or ship with strict multi-endpoint target-veto immunity against trolling."""
    await engine.ensure_schema()
    cid = int(chat_id or 0)
    rt = str(rel_type or "relation").strip().lower()
    if rt not in RELATION_TYPES:
        rt = "relation"
    st = str(status or "active").strip().lower()
    if st not in RELATION_STATUSES:
        st = "active"
    sk, dk, sl, dl = _canonical_rel_pair(src_key, dst_key, src_label, dst_label, rt)
    if not sk or not dk or sk == dk:
        return {"ok": False, "error": "invalid_endpoints"}

    act_u = int(actor_uid or 0)
    actor_key = f"u:{act_u}" if act_u > 0 else ""
    actor_is_endpoint = bool(actor_key and actor_key in (sk, dk))
    if st == "rejected" and actor_is_endpoint:
        st = "vetoed_by_target"

    if st == "vetoed_by_target" and not (is_admin or actor_is_endpoint):
        return {
            "ok": False,
            "blocked_by_veto": True,
            "detail": "Поставить вето (`vetoed_by_target`) может только участник связи или владелец.",
        }

    end_uids = [
        int(k.split(":", 1)[1])
        for k in (sk, dk)
        if k.startswith("u:") and k.split(":", 1)[1].isdigit()
    ]
    now = time.time()
    share = _effective_share_scope(cid, share_scope)
    sname = re.sub(r"\s+", " ", str(ship_name or "")).strip()[:64]
    snote = re.sub(r"\s+", " ", str(note or "")).strip()[:240]

    def _parse_veto_uids(row_obj: Any) -> set[int]:
        out_v: set[int] = set()
        if row_obj is None:
            return out_v
        try:
            raw_j = row_obj["vetoed_by_uids_json"]
            arr = json.loads(raw_j) if raw_j else []
            if isinstance(arr, list):
                for x in arr:
                    xi = int(x or 0)
                    if xi > 0:
                        out_v.add(xi)
        except Exception:
            pass
        ex_legacy = int(row_obj["vetoed_by_uid"] or 0)
        if ex_legacy > 0:
            out_v.add(ex_legacy)
        return out_v

    async with engine.db._write_lock:
        if await _is_blocked_by_erasure_or_epoch(
            engine.conn, cid, end_uids, expected_epochs=expected_epochs, source_ts=source_ts
        ):
            return {"ok": False, "blocked_by_erasure": True}
        cur = await engine.conn.execute(
            "SELECT * FROM entity_relations WHERE scope_chat_id = ? AND src_key = ? AND dst_key = ? AND rel_type = ?",
            (cid, sk, dk, rt),
        )
        row = await cur.fetchone()
        if row is not None:
            ex_status = str(row["status"] or "")
            ex_vetoes = _parse_veto_uids(row)
            if ex_status == "vetoed_by_target" and st == "vetoed_by_target":
                if actor_is_endpoint and act_u > 0:
                    ex_vetoes.add(act_u)
                final_vetoes = sorted(ex_vetoes)
                new_veto_uid = final_vetoes[0] if final_vetoes else int(row["vetoed_by_uid"] or 0)
                eff_st = "vetoed_by_target"
            elif ex_status == "vetoed_by_target" and st != "vetoed_by_target":
                if is_admin:
                    ex_vetoes.clear()
                    final_vetoes = []
                    new_veto_uid = 0
                    eff_st = st
                elif actor_is_endpoint and act_u in ex_vetoes:
                    ex_vetoes.discard(act_u)
                    final_vetoes = sorted(ex_vetoes)
                    if final_vetoes:
                        return {
                            "ok": False,
                            "blocked_by_veto": True,
                            "id": int(row["id"]),
                            "status": "vetoed_by_target",
                            "vetoed_by_uids": final_vetoes,
                            "detail": "Второй участник связи сохраняет своё вето.",
                        }
                    new_veto_uid = 0
                    eff_st = st
                elif not ex_vetoes and actor_is_endpoint and st in ("canon", "mutual"):
                    final_vetoes = []
                    new_veto_uid = 0
                    eff_st = st
                else:
                    return {
                        "ok": False,
                        "blocked_by_veto": True,
                        "id": int(row["id"]),
                        "status": ex_status,
                        "vetoed_by_uid": int(row["vetoed_by_uid"] or 0),
                        "vetoed_by_uids": sorted(ex_vetoes),
                        "detail": "Связь защищена вето участника (`vetoed_by_target`); изменить может только сам участник или владелец.",
                    }
            else:
                if st == "vetoed_by_target" and actor_is_endpoint and act_u > 0:
                    ex_vetoes.add(act_u)
                elif st in ("canon", "mutual", "active") and is_admin:
                    ex_vetoes.clear()
                final_vetoes = sorted(ex_vetoes)
                new_veto_uid = final_vetoes[0] if final_vetoes else (act_u if st == "vetoed_by_target" else 0)
                eff_st = st

            await engine.conn.execute(
                """UPDATE entity_relations
                   SET src_label = COALESCE(NULLIF(?, ''), src_label),
                       dst_label = COALESCE(NULLIF(?, ''), dst_label),
                       status = ?,
                       ship_name = COALESCE(NULLIF(?, ''), ship_name),
                       note = COALESCE(NULLIF(?, ''), note),
                       asserted_by_uid = ?,
                       vetoed_by_uid = ?,
                       vetoed_by_uids_json = ?,
                       source_msg_id = CASE WHEN ? > 0 THEN ? ELSE source_msg_id END,
                       updated_at = ?
                   WHERE id = ?""",
                (
                    sl,
                    dl,
                    eff_st,
                    sname,
                    snote,
                    act_u,
                    new_veto_uid,
                    json.dumps(final_vetoes),
                    int(source_msg_id or 0),
                    int(source_msg_id or 0),
                    now,
                    int(row["id"]),
                ),
            )
            rid = int(row["id"])
            st = eff_st
        else:
            final_vetoes = [act_u] if (st == "vetoed_by_target" and act_u > 0 and actor_is_endpoint) else []
            veto_uid = final_vetoes[0] if final_vetoes else (act_u if st == "vetoed_by_target" else 0)
            cur_ins = await engine.conn.execute(
                """INSERT INTO entity_relations(
                       scope_chat_id, src_key, dst_key, src_label, dst_label,
                       rel_type, status, ship_name, note, asserted_by_uid, vetoed_by_uid, vetoed_by_uids_json,
                       source_msg_id, share_scope, created_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cid,
                    sk,
                    dk,
                    sl or sk,
                    dl or dk,
                    rt,
                    st,
                    sname,
                    snote,
                    act_u,
                    veto_uid,
                    json.dumps(final_vetoes),
                    int(source_msg_id or 0),
                    share,
                    now,
                    now,
                ),
            )
            rid = int(cur_ins.lastrowid or 0)
        await engine.conn.commit()

    return {
        "ok": True,
        "id": rid,
        "src_key": sk,
        "dst_key": dk,
        "src_label": sl or sk,
        "dst_label": dl or dk,
        "rel_type": rt,
        "status": st,
        "ship_name": sname,
        "note": snote,
    }


async def delete_relation(engine: Any, *, chat_id: int, rel_id: int) -> dict[str, Any]:
    await engine.ensure_schema()
    async with engine.db._write_lock:
        cur = await engine.conn.execute(
            "DELETE FROM entity_relations WHERE id = ? AND scope_chat_id = ?",
            (int(rel_id), int(chat_id)),
        )
        await engine.conn.commit()
    return {"ok": True, "deleted": int(cur.rowcount or 0)}


def _parse_dossier_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["sections"] = _safe_json_dict(d.pop("sections_json", "{}"))
    d["field_meta"] = _safe_json_dict(d.pop("field_meta_json", "{}"))
    return d


async def get_dossier_360(
    engine: Any,
    chat_id: int,
    *,
    entity_key: str = "",
    user_id: int = 0,
    query: str = "",
    extra_chat_ids: Sequence[int] = (),
    include_slavik_private: bool = True,
) -> Optional[dict[str, Any]]:
    """Fetch complete 360° dossier for a person, OC, canon, or bot (hydrating portraits, facts, aliases, OCs, relations)."""
    await engine.ensure_schema()
    cid = int(chat_id or 0)
    uid = int(user_id or 0)
    ekey = str(entity_key or "").strip().lower()
    if not ekey and uid > 0:
        ekey = f"u:{uid}"

    peer_cids = [int(x) for x in (extra_chat_ids or ()) if int(x) and int(x) != cid]
    ro = engine.ro_conn

    # Resolve by query if entity_key not provided
    row = None
    if ekey:
        cur = await ro.execute(
            "SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_key = ? LIMIT 1",
            (cid, ekey),
        )
        row = await cur.fetchone()
        if row is None and peer_cids:
            ph = ",".join("?" for _ in peer_cids)
            cur = await ro.execute(
                f"SELECT * FROM entity_dossiers WHERE scope_chat_id IN ({ph}) AND entity_key = ? AND share_scope = 'federated' ORDER BY updated_at DESC LIMIT 1",
                (*peer_cids, ekey),
            )
            row = await cur.fetchone()
    elif query.strip():
        ql = query.strip().lower().lstrip("@")
        all_cids = [cid] + peer_cids
        ph = ",".join("?" for _ in all_cids)
        cur = await ro.execute(
            f"""SELECT * FROM entity_dossiers
                WHERE (scope_chat_id = ? OR (scope_chat_id IN ({ph}) AND share_scope = 'federated'))
                  AND (lower(display_name) LIKE ? OR lower(raw_display_name) LIKE ? OR lower(username) = ? OR lower(entity_key) LIKE ?)
                ORDER BY CASE WHEN scope_chat_id = ? THEN 0 ELSE 1 END, updated_at DESC LIMIT 1""",
            (cid, *all_cids, f"%{ql}%", f"%{ql}%", ql, f"%{make_slug(ql)}%", cid),
        )
        row = await cur.fetchone()
        if row is not None:
            ekey = str(row["entity_key"])
            uid = int(row["user_id"] or 0)

    dossier = _parse_dossier_row(row) if row is not None else None
    if dossier is not None and not uid:
        uid = int(dossier.get("user_id") or 0)
    if dossier is not None and not ekey:
        ekey = str(dossier.get("entity_key") or "")

    # Cold-start hydration for person dossiers from existing MemoryEngine portrait + facts + aliases
    portrait = None
    aliases: list[str] = []
    legacy_facts: list[str] = []
    owned_ocs: list[dict[str, Any]] = []
    if uid > 0:
        ekey = ekey or f"u:{uid}"
        portrait = await engine.get_user_portrait(cid, uid)
        if portrait is None and peer_cids:
            for pcid in peer_cids:
                p_fed = await engine.get_user_portrait(pcid, uid)
                if p_fed:
                    portrait = dict(p_fed, is_federated=True)
                    break
        cur_al = await ro.execute(
            "SELECT display, alias_norm FROM entity_aliases WHERE chat_id = ? AND user_id = ? ORDER BY confidence DESC LIMIT 12",
            (cid, uid),
        )
        aliases = [str(r["display"] or r["alias_norm"]) for r in await cur_al.fetchall()]

        cur_f = await ro.execute(
            """SELECT statement, authority_tier FROM memory_items
               WHERE scope_chat_id = ? AND subject_user_id = ? AND family = 'atomic' AND status = 'active'
               ORDER BY pinned DESC, salience DESC, id DESC LIMIT 16""",
            (cid, uid),
        )
        legacy_facts = [str(r["statement"]) for r in await cur_f.fetchall() if str(r["statement"] or "").strip()]

        cur_oc = await ro.execute(
            """SELECT entity_key, display_name, entity_kind, visual_entity_slug, sections_json
               FROM entity_dossiers
               WHERE scope_chat_id = ? AND owner_user_id = ? AND entity_kind = 'oc'
               ORDER BY updated_at DESC LIMIT 20""",
            (cid, uid),
        )
        seen_ocs: set[str] = set()
        for oc_r in await cur_oc.fetchall():
            seen_ocs.add(str(oc_r["entity_key"]))
            oc_s = _safe_json_dict(oc_r["sections_json"])
            owned_ocs.append({
                "entity_key": oc_r["entity_key"],
                "display_name": oc_r["display_name"],
                "visual_entity_slug": oc_r["visual_entity_slug"],
                "summary": str((oc_s.get("identity") or {}).get("role") or (oc_s.get("character") or {}).get("vibe") or (oc_s.get("appearance") or {}).get("summary") or "")[:120],
            })
        if peer_cids:
            ph_oc = ",".join("?" for _ in peer_cids)
            cur_ocf = await ro.execute(
                f"""SELECT entity_key, display_name, entity_kind, visual_entity_slug, sections_json
                    FROM entity_dossiers
                    WHERE scope_chat_id IN ({ph_oc}) AND share_scope = 'federated' AND owner_user_id = ? AND entity_kind = 'oc'
                    ORDER BY updated_at DESC LIMIT 20""",
                (*peer_cids, uid),
            )
            for oc_r in await cur_ocf.fetchall():
                if str(oc_r["entity_key"]) in seen_ocs:
                    continue
                seen_ocs.add(str(oc_r["entity_key"]))
                oc_s = _safe_json_dict(oc_r["sections_json"])
                owned_ocs.append({
                    "entity_key": oc_r["entity_key"],
                    "display_name": oc_r["display_name"],
                    "visual_entity_slug": oc_r["visual_entity_slug"],
                    "summary": str((oc_s.get("identity") or {}).get("role") or (oc_s.get("character") or {}).get("vibe") or (oc_s.get("appearance") or {}).get("summary") or "")[:120],
                    "is_federated": True,
                })

    # Fetch relations where src_key == ekey or dst_key == ekey
    relations: list[dict[str, Any]] = []
    if ekey:
        cur_r = await ro.execute(
            """SELECT * FROM entity_relations
               WHERE scope_chat_id = ? AND (src_key = ? OR dst_key = ?)
               ORDER BY CASE status WHEN 'vetoed_by_target' THEN 0 WHEN 'canon' THEN 1 WHEN 'mutual' THEN 2 ELSE 3 END, updated_at DESC
               LIMIT 25""",
            (cid, ekey, ekey),
        )
        relations = [dict(r) for r in await cur_r.fetchall()]
        if peer_cids:
            seen_rk = {(r["src_key"], r["dst_key"], r["rel_type"]) for r in relations}
            ph = ",".join("?" for _ in peer_cids)
            cur_rf = await ro.execute(
                f"""SELECT * FROM entity_relations
                    WHERE scope_chat_id IN ({ph}) AND share_scope = 'federated' AND (src_key = ? OR dst_key = ?)
                    ORDER BY updated_at DESC LIMIT 15""",
                (*peer_cids, ekey, ekey),
            )
            for rr in await cur_rf.fetchall():
                rk = (rr["src_key"], rr["dst_key"], rr["rel_type"])
                if rk not in seen_rk:
                    seen_rk.add(rk)
                    relations.append(dict(rr, is_federated=True))

    if dossier is None and portrait is None and not legacy_facts and not aliases and not owned_ocs and not relations:
        return None

    out: dict[str, Any] = {
        "entity_key": ekey,
        "entity_kind": (dossier or {}).get("entity_kind") or "person",
        "user_id": uid,
        "owner_user_id": int((dossier or {}).get("owner_user_id") or 0),
        "display_name": (dossier or {}).get("display_name") or (portrait or {}).get("display_name") or ekey,
        "raw_display_name": (dossier or {}).get("raw_display_name") or "",
        "username": (dossier or {}).get("username") or (portrait or {}).get("username") or "",
        "visual_entity_slug": (dossier or {}).get("visual_entity_slug") or "",
        "share_scope": (dossier or {}).get("share_scope") or _effective_share_scope(cid),
        "sections": dict((dossier or {}).get("sections") or {}),
        "field_meta": dict((dossier or {}).get("field_meta") or {}),
        "aliases": aliases,
        "relations": relations,
        "owned_ocs": owned_ocs,
        "legacy_facts": legacy_facts,
    }
    if include_slavik_private and portrait:
        out["slavik_view"] = {
            "portrait": portrait.get("portrait") or "",
            "debate_style": portrait.get("debate_style") or "",
            "dynamic_note": portrait.get("dynamic_note") or "",
            "respect": int(portrait.get("respect") or 0),
            "trust": int(portrait.get("trust") or 0),
            "friction": int(portrait.get("friction") or 0),
            "stage": portrait.get("stage") or "",
        }
    return out


async def list_chat_dossiers(
    engine: Any,
    chat_id: int,
    *,
    entity_kind: str = "",
    include_relations: bool = True,
    extra_chat_ids: Sequence[int] = (),
    limit: int = 40,
    federated_only: bool = False,
    public_view: bool = False,
) -> dict[str, Any]:
    """Compact index of all dossiers (people, OCs, canons, bots), boundaries, and chat relations/ships."""
    await engine.ensure_schema()
    cid = int(chat_id or 0)
    ek_filter = str(entity_kind or "").strip().lower()
    peer_cids = [int(x) for x in (extra_chat_ids or ()) if int(x) and int(x) != cid]
    ro = engine.ro_conn

    items: dict[str, dict[str, Any]] = {}
    source_chat_ids: set[int] = set()
    scope_clause = " AND share_scope = 'federated'" if federated_only else ""

    if ek_filter in DOSSIER_ENTITY_KINDS:
        cur = await ro.execute(
            f"SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_kind = ?{scope_clause} ORDER BY updated_at DESC LIMIT ?",
            (cid, ek_filter, int(limit)),
        )
    else:
        cur = await ro.execute(
            f"SELECT * FROM entity_dossiers WHERE scope_chat_id = ?{scope_clause} ORDER BY updated_at DESC LIMIT ?",
            (cid, int(limit)),
        )
    for r in await cur.fetchall():
        d = _parse_dossier_row(r)
        source_chat_ids.add(int(d.get("scope_chat_id") or cid))
        items[d["entity_key"]] = {
            "entity_key": d["entity_key"],
            "entity_kind": d["entity_kind"],
            "user_id": int(d["user_id"] or 0),
            "owner_user_id": int(d["owner_user_id"] or 0),
            "display_name": d["display_name"],
            "raw_display_name": d["raw_display_name"],
            "username": d["username"],
            "visual_entity_slug": d["visual_entity_slug"],
            "scope_chat_id": int(d.get("scope_chat_id") or cid),
            "sections": d["sections"],
            "filled_sections": [k for k in DOSSIER_SECTIONS if d["sections"].get(k)],
        }

    # Include federated dossiers from shared groups (for DMs / federated groups)
    if peer_cids:
        ph = ",".join("?" for _ in peer_cids)
        sql_f = (
            f"SELECT * FROM entity_dossiers WHERE scope_chat_id IN ({ph}) AND share_scope = 'federated'"
            + (" AND entity_kind = ?" if ek_filter in DOSSIER_ENTITY_KINDS else "")
            + " ORDER BY updated_at DESC LIMIT ?"
        )
        params_f = (*peer_cids, ek_filter, int(limit)) if ek_filter in DOSSIER_ENTITY_KINDS else (*peer_cids, int(limit))
        cur_f = await ro.execute(sql_f, params_f)
        for r in await cur_f.fetchall():
            d = _parse_dossier_row(r)
            if d["entity_key"] not in items:
                src_c = int(d.get("scope_chat_id") or 0)
                if src_c:
                    source_chat_ids.add(src_c)
                items[d["entity_key"]] = {
                    "entity_key": d["entity_key"],
                    "entity_kind": d["entity_kind"],
                    "user_id": int(d["user_id"] or 0),
                    "owner_user_id": int(d["owner_user_id"] or 0),
                    "display_name": d["display_name"],
                    "raw_display_name": d["raw_display_name"],
                    "username": d["username"],
                    "visual_entity_slug": d["visual_entity_slug"],
                    "scope_chat_id": src_c,
                    "sections": d["sections"],
                    "filled_sections": [k for k in DOSSIER_SECTIONS if d["sections"].get(k)],
                    "is_federated": True,
                }

    # Cold-start: also surface people who already have active portraits in this chat even before a dossier row exists
    # Never expose Slavik's private portrait_preview when `public_view=True` or `federated_only=True`!
    if (not ek_filter or ek_filter == "person") and not federated_only:
        cur_p = await ro.execute(
            """SELECT m.subject_user_id, p.display_name, p.username, m.statement
               FROM memory_items m
               LEFT JOIN portrait_details p ON p.item_version_id = m.id
               WHERE m.scope_chat_id = ? AND m.family = 'portrait' AND m.status = 'active'
               ORDER BY m.modified_at DESC LIMIT ?""",
            (cid, int(limit)),
        )
        for pr in await cur_p.fetchall():
            uid_p = int(pr["subject_user_id"] or 0)
            if uid_p <= 0:
                continue
            ek_p = f"u:{uid_p}"
            if ek_p not in items:
                row_p: dict[str, Any] = {
                    "entity_key": ek_p,
                    "entity_kind": "person",
                    "user_id": uid_p,
                    "owner_user_id": 0,
                    "display_name": str(pr["display_name"] or f"id={uid_p}"),
                    "raw_display_name": "",
                    "username": str(pr["username"] or ""),
                    "visual_entity_slug": "",
                    "scope_chat_id": cid,
                    "sections": {},
                    "filled_sections": [],
                }
                if not public_view:
                    row_p["portrait_preview"] = str(pr["statement"] or "")[:120]
                items[ek_p] = row_p

    relations: list[dict[str, Any]] = []
    if include_relations:
        cur_rel = await ro.execute(
            f"""SELECT id, scope_chat_id, src_key, dst_key, src_label, dst_label, rel_type, status, ship_name, note, source_msg_id
               FROM entity_relations
               WHERE scope_chat_id = ?{scope_clause}
               ORDER BY CASE status WHEN 'vetoed_by_target' THEN 0 WHEN 'canon' THEN 1 WHEN 'mutual' THEN 2 ELSE 3 END, updated_at DESC
               LIMIT 60""",
            (cid,),
        )
        for rr in await cur_rel.fetchall():
            rd = dict(rr)
            if int(rd.get("scope_chat_id") or 0):
                source_chat_ids.add(int(rd["scope_chat_id"]))
            relations.append(rd)
        if peer_cids:
            seen_rk = {(r["src_key"], r["dst_key"], r["rel_type"]) for r in relations}
            ph = ",".join("?" for _ in peer_cids)
            cur_rf = await ro.execute(
                f"""SELECT id, scope_chat_id, src_key, dst_key, src_label, dst_label, rel_type, status, ship_name, note, source_msg_id
                    FROM entity_relations
                    WHERE scope_chat_id IN ({ph}) AND share_scope = 'federated'
                    ORDER BY updated_at DESC LIMIT 30""",
                (*peer_cids,),
            )
            for rr in await cur_rf.fetchall():
                rk = (rr["src_key"], rr["dst_key"], rr["rel_type"])
                if rk not in seen_rk:
                    seen_rk.add(rk)
                    rd = dict(rr, is_federated=True)
                    if int(rd.get("scope_chat_id") or 0):
                        source_chat_ids.add(int(rd["scope_chat_id"]))
                    relations.append(rd)
    return {
        "ok": True,
        "chat_id": cid,
        "count": len(items),
        "dossiers": list(items.values())[: int(limit)],
        "relations": relations,
        "source_chat_ids": sorted(source_chat_ids),
    }


def _fmt_boundary_brief(boundaries: dict[str, Any]) -> str:
    if not isinstance(boundaries, dict) or not boundaries:
        return ""
    bits: list[str] = []
    if boundaries.get("minor_flag"):
        bits.append("несовершеннолетний")
    if boundaries.get("no_shipping"):
        bits.append("не шипперить")
    if boundaries.get("no_nsfw"):
        bits.append("без 18+")
    for k in ("preferred_address", "avoid_topics", "rules", "age_warning"):
        v = boundaries.get(k)
        if not v:
            continue
        if isinstance(v, list):
            bits.extend(str(x)[:60] for x in v[:4] if str(x).strip())
        elif isinstance(v, bool):
            bits.append(k)
        else:
            bits.append(str(v)[:80])
    # Any other custom boundary keys
    for k, v in boundaries.items():
        if k in ("minor_flag", "no_shipping", "no_nsfw", "preferred_address", "avoid_topics", "rules", "age_warning") or not v:
            continue
        bits.append(f"{k}={v}" if not isinstance(v, list) else ", ".join(str(x) for x in v[:3]))
    return "; ".join(dict.fromkeys(b for b in bits if b))[:220]


def _fmt_preferences_brief(prefs: dict[str, Any]) -> str:
    if not isinstance(prefs, dict) or not prefs:
        return ""
    label_map = {
        "work_style": "работа",
        "delivery_format": "формат сдачи",
        "translation_format": "перевод",
        "check_rules": "проверка",
        "slavik_look": "образ Славика",
        "art_style": "стиль артов",
        "interaction_style": "подача",
        "reply_format": "формат",
        "voice": "голос",
        "address_as": "обращение",
    }
    work_keys = ("delivery_format", "translation_format", "work_style", "check_rules")
    identity_keys = ("slavik_look", "address_as", "art_style", "interaction_style", "reply_format", "voice")

    def _fmt_entry(k: str, max_val: int) -> str:
        v = prefs.get(k)
        if not v:
            return ""
        lbl = label_map.get(k, k)
        if isinstance(v, list):
            vs = ", ".join(str(x)[:50] for x in v[:4] if str(x).strip())[:max_val]
        else:
            vs = str(v)[:max_val]
        return f"{lbl}: {vs}" if vs else ""

    # Reserve dedicated budget for personal identity/look keys so long work rules never push out `slavik_look`/`address_as`.
    id_bits: list[str] = []
    id_used = 0
    for k in identity_keys:
        if k not in prefs:
            continue
        ent = _fmt_entry(k, 75)
        if ent and (id_used + len(ent) <= 150 or not id_bits):
            id_bits.append(ent)
            id_used += len(ent) + 2

    work_budget = max(140, 380 - id_used)
    work_bits: list[str] = []
    work_used = 0
    for k in work_keys:
        if k not in prefs:
            continue
        ent = _fmt_entry(k, 95)
        if ent and (work_used + len(ent) <= work_budget or not work_bits):
            work_bits.append(ent)
            work_used += len(ent) + 2

    extra_bits: list[str] = []
    rem_budget = max(0, 380 - work_used - id_used)
    for k in prefs:
        if k in work_keys or k in identity_keys:
            continue
        ent = _fmt_entry(k, 75)
        if ent and rem_budget >= len(ent) + 2:
            extra_bits.append(ent)
            rem_budget -= len(ent) + 2
        if len(work_bits) + len(id_bits) + len(extra_bits) >= 7:
            break

    return "; ".join([*work_bits, *id_bits, *extra_bits])[:380]


def format_dossier_compact_segments(
    dossier: Optional[dict[str, Any]],
    relations: Sequence[dict[str, Any]] = (),
    *,
    is_primary: bool = False,
) -> list[str]:
    """Render ultra-compact prompt segments for a participant's dossier (boundaries & active preferences ALWAYS first)."""
    if not dossier and not relations:
        return []
    segs: list[str] = []
    sections = (dossier or {}).get("sections") or {}
    if isinstance(sections, str):
        sections = _safe_json_dict(sections)

    # 1. Boundaries ALWAYS first (highest priority, never dropped!)
    b_str = _fmt_boundary_brief(sections.get("boundaries") or {})
    if b_str:
        segs.append(f"⛔ Границы: {b_str}")

    # 1b. Personal preferences for the active speaker (e.g., how to draw Slavik / preferred art style / reply format)
    if is_primary:
        p_str = _fmt_preferences_brief(sections.get("preferences") or {})
        if p_str:
            segs.append(f"🎯 Предпочтения: {p_str}")

    # 2. Identity compact tags (pronouns, age, role, nick tags)
    ident = sections.get("identity") or {}
    id_bits: list[str] = []
    if ident.get("pronouns"):
        id_bits.append(str(ident["pronouns"]))
    if ident.get("age_note") or ident.get("age_group"):
        id_bits.append(str(ident.get("age_note") or ident.get("age_group"))[:40])
    if ident.get("role"):
        id_bits.append(str(ident["role"])[:48])
    if ident.get("location"):
        id_bits.append(str(ident["location"])[:32])
    if ident.get("nick_tags") and is_primary:
        tags = ident["nick_tags"] if isinstance(ident["nick_tags"], list) else [ident["nick_tags"]]
        id_bits.append(" ".join(str(t) for t in tags[:3]))
    if id_bits:
        segs.append("Паспорт: " + ", ".join(id_bits)[:140])

    # 3. Key relations / ships (always show vetoes and canon ships!)
    if relations:
        rel_bits: list[str] = []
        ek = str((dossier or {}).get("entity_key") or "").lower()
        for r in list(relations)[: (4 if is_primary else 2)]:
            other = r.get("dst_label") if str(r.get("src_key") or "").lower() == ek else r.get("src_label")
            st = str(r.get("status") or "")
            sn = str(r.get("ship_name") or "").strip()
            rt = str(r.get("rel_type") or "")
            tag = f"«{sn}»" if sn else rt
            if st == "vetoed_by_target":
                rel_bits.append(f"⛔ против пары с {other}" + (f" ({sn})" if sn else ""))
            elif st in ("canon", "mutual"):
                rel_bits.append(f"{other} ({tag}: {st})")
            elif is_primary:
                rel_bits.append(f"{other} ({tag}: {st})")
        if rel_bits:
            segs.append("Связи: " + "; ".join(rel_bits)[:180])

    # 4. Compact badge of filled dossier sections so Slavik knows he can call dossier(action='read')
    filled = [k for k in DOSSIER_SECTIONS if sections.get(k)]
    if filled:
        if is_primary:
            app = (sections.get("appearance") or {}).get("summary")
            if app:
                segs.append(f"Образ: {str(app)[:90]}")
            intr = sections.get("interests") or {}
            if intr.get("linked_ocs") or intr.get("pets"):
                extra_i = []
                if intr.get("linked_ocs"):
                    extra_i.append("ОСы: " + (", ".join(intr["linked_ocs"][:3]) if isinstance(intr["linked_ocs"], list) else str(intr["linked_ocs"])[:60]))
                if intr.get("pets"):
                    extra_i.append("питомцы: " + (", ".join(intr["pets"][:3]) if isinstance(intr["pets"], list) else str(intr["pets"])[:50]))
                if extra_i:
                    segs.append("; ".join(extra_i)[:120])
        segs.append(f"Анкета[{','.join(filled)}]")
    return segs


async def format_chat_dossiers_digest_with_meta(
    engine: Any,
    chat_id: int,
    *,
    extra_chat_ids: Sequence[int] = (),
    max_chars: int = 1600,
    federated_only: bool = False,
) -> tuple[str, list[int]]:
    """Compact chat-wide dossier, boundaries & relations digest + provenance `source_chat_ids`."""
    if engine is None:
        return "", []
    try:
        idx = await list_chat_dossiers(
            engine,
            chat_id,
            include_relations=True,
            extra_chat_ids=extra_chat_ids,
            limit=30,
            federated_only=federated_only,
            public_view=federated_only,
        )
    except Exception:
        return "", []
    source_chat_ids = [int(x) for x in (idx.get("source_chat_ids") or ()) if int(x)]
    lines: list[str] = []
    b_lines: list[str] = []
    p_lines: list[str] = []
    for d in idx.get("dossiers") or ():
        secs = d.get("sections") or {}
        if not secs:
            continue
        nm = str(d.get("display_name") or d.get("entity_key") or "?")
        b_s = _fmt_boundary_brief(secs.get("boundaries") or {})
        if b_s:
            b_lines.append(f"• {nm}: ⛔ {b_s}")
        bits: list[str] = []
        ident = secs.get("identity") or {}
        if ident.get("pronouns"):
            bits.append(str(ident["pronouns"]))
        if ident.get("age_note") or ident.get("age_group"):
            bits.append(str(ident.get("age_note") or ident.get("age_group")))
        if ident.get("role"):
            bits.append(str(ident["role"]))
        ch = secs.get("character") or {}
        if ch.get("vibe"):
            bits.append(str(ch["vibe"])[:60])
        intr = secs.get("interests") or {}
        if intr.get("hobbies"):
            hb = ", ".join(intr["hobbies"][:3]) if isinstance(intr["hobbies"], list) else str(intr["hobbies"])[:50]
            bits.append(f"интересы: {hb}")
        p_s = _fmt_preferences_brief(secs.get("preferences") or {})
        if p_s:
            bits.append(f"предпочтения: {p_s[:90]}")
        if bits:
            kind_tag = f"[{d.get('entity_kind')}] " if d.get("entity_kind") != "person" else ""
            p_lines.append(f"• {kind_tag}{nm}: " + "; ".join(bits)[:140])

    if b_lines:
        lines.append("Границы и табу участников (строго учитывать):\n" + "\n".join(b_lines[:12]))
    if p_lines:
        lines.append("Известные анкеты:\n" + "\n".join(p_lines[:12]))
    rels = idx.get("relations") or []
    if rels:
        r_lines: list[str] = []
        for r in rels[:15]:
            sn = f" «{r['ship_name']}»" if r.get("ship_name") else ""
            nt = f" — {r['note'][:70]}" if r.get("note") else ""
            mark = "⛔ " if r.get("status") == "vetoed_by_target" else ""
            r_lines.append(f"• {mark}{r.get('src_label')} × {r.get('dst_label')}{sn} [{r.get('rel_type')}:{r.get('status')}]{nt}")
        lines.append("Известные связи и шипы чата:\n" + "\n".join(r_lines))
    return "\n\n".join(lines)[:max_chars], source_chat_ids


async def format_chat_dossiers_digest(
    engine: Any,
    chat_id: int,
    *,
    extra_chat_ids: Sequence[int] = (),
    max_chars: int = 1600,
    federated_only: bool = False,
) -> str:
    """Compact chat-wide dossier, boundaries & relations digest for Gemini 4 Helium advisor (`style_consult`)."""
    txt, _srcs = await format_chat_dossiers_digest_with_meta(
        engine, chat_id, extra_chat_ids=extra_chat_ids, max_chars=max_chars, federated_only=federated_only
    )
    return txt


async def get_art_dossier_hints(
    engine: Any,
    chat_id: int,
    *,
    names: Sequence[str] = (),
    user_ids: Sequence[int] = (),
) -> tuple[list[str], list[str]]:
    """Fetch appearance/character/boundary notes & linked visual_entity slugs for `ArtPipeline`."""
    if engine is None or (not names and not user_ids):
        return [], []
    await engine.ensure_schema()
    ro = engine.ro_conn
    cid = int(chat_id or 0)
    hints: list[str] = []
    vis_slugs: list[str] = []
    seen_keys: set[str] = set()

    async def _collect_row(row: Any) -> None:
        if not row:
            return
        ek = str(row["entity_key"] or "")
        if ek in seen_keys:
            return
        seen_keys.add(ek)
        d = _parse_dossier_row(row)
        secs = d.get("sections") or {}
        parts_h: list[str] = []
        app = secs.get("appearance") or {}
        if app:
            parts_h.append("внешность: " + ", ".join(f"{k}={v}" for k, v in list(app.items())[:5])[:220])
        ch = secs.get("character") or {}
        if ch.get("vibe") or ch.get("speech_style"):
            parts_h.append(f"вайб: {ch.get('vibe') or ch.get('speech_style')}"[:100])
        b_s = _fmt_boundary_brief(secs.get("boundaries") or {})
        if b_s:
            parts_h.append(f"границы: {b_s}")
        p_s = _fmt_preferences_brief(secs.get("preferences") or {})
        if p_s:
            parts_h.append(f"предпочтения: {p_s}")
        if parts_h:
            hints.append(f"Анкета {d['display_name']} ({d['entity_kind']}): " + " | ".join(parts_h))
        vs = str(d.get("visual_entity_slug") or "").strip()
        if vs and vs not in vis_slugs:
            vis_slugs.append(vs)

    for uid in user_ids or ():
        if int(uid or 0) > 0:
            cur = await ro.execute(
                "SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_key = ? LIMIT 1",
                (cid, f"u:{int(uid)}"),
            )
            await _collect_row(await cur.fetchone())
    for nm in names or ():
        nl = str(nm or "").strip().lower().lstrip("@")
        if len(nl) < 2:
            continue
        cur = await ro.execute(
            """SELECT * FROM entity_dossiers
               WHERE scope_chat_id = ?
                 AND (lower(display_name) LIKE ? OR lower(raw_display_name) LIKE ? OR lower(username) = ? OR lower(entity_key) LIKE ?)
               ORDER BY updated_at DESC LIMIT 2""",
            (cid, f"%{nl}%", f"%{nl}%", nl, f"%{make_slug(nl)}%"),
        )
        for r in await cur.fetchall():
            await _collect_row(r)
    return hints[:6], vis_slugs[:6]


async def get_requester_art_preferences(
    engine: Any,
    chat_id: int,
    user_id: int,
    *,
    extra_chat_ids: Sequence[int] = (),
) -> dict[str, Any]:
    """Load the ordering user's personal `preferences` and `boundaries` for `ArtPipeline`
    (checking the current chat first, then federated shared-group dossiers for DM parity)."""
    empty = {"preferences": {}, "boundaries": {}, "display_name": "", "summary_line": "", "slavik_look": ""}
    uid = int(user_id or 0)
    if engine is None or uid <= 0:
        return empty
    await engine.ensure_schema()
    ro = engine.ro_conn
    cid = int(chat_id or 0)
    ekey = f"u:{uid}"
    rows: list[Any] = []
    cur = await ro.execute(
        "SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_key = ? LIMIT 1",
        (cid, ekey),
    )
    r_local = await cur.fetchone()
    if r_local is not None:
        rows.append(r_local)
    peer_cids = [int(x) for x in (extra_chat_ids or ()) if int(x) and int(x) != cid]
    if peer_cids:
        ph = ",".join("?" for _ in peer_cids)
        cur_p = await ro.execute(
            f"SELECT * FROM entity_dossiers WHERE scope_chat_id IN ({ph}) AND entity_key = ? AND share_scope = 'federated' ORDER BY updated_at DESC LIMIT 4",
            (*peer_cids, ekey),
        )
        rows.extend(await cur_p.fetchall())
    if not rows:
        return empty

    merged_prefs: dict[str, Any] = {}
    merged_bounds: dict[str, Any] = {}
    source_chat_ids: list[int] = []
    slavik_look_stance = ""
    slavik_look_authority = 0
    disp_name = ""
    # Apply federated rows oldest->newest first, then local chat row highest priority
    for row in reversed(rows):
        d = _parse_dossier_row(row)
        scid = int(d.get("scope_chat_id") or 0)
        if scid and scid not in source_chat_ids:
            source_chat_ids.append(scid)
        if not disp_name and d.get("display_name"):
            disp_name = str(d["display_name"])
        secs = d.get("sections") or {}
        fmeta = d.get("field_meta") or {}
        if isinstance(secs.get("preferences"), dict):
            for pk, pv in secs["preferences"].items():
                if pv is not None and str(pv).strip():
                    merged_prefs[pk] = pv
                    if pk == "slavik_look":
                        fm = fmeta.get("preferences.slavik_look") if isinstance(fmeta.get("preferences.slavik_look"), dict) else {}
                        slavik_look_stance = str(fm.get("stance") or "")
                        slavik_look_authority = int(fm.get("authority") or 0)
        if isinstance(secs.get("boundaries"), dict):
            merged_bounds.update({k: v for k, v in secs["boundaries"].items() if v is not None and str(v).strip()})
    if rows:
        d0 = _parse_dossier_row(rows[0])
        if d0.get("display_name"):
            disp_name = str(d0["display_name"])

    p_str = _fmt_preferences_brief(merged_prefs)
    b_str = _fmt_boundary_brief(merged_bounds)
    bits: list[str] = []
    if p_str:
        bits.append(f"предпочтения: {p_str}")
    if b_str:
        bits.append(f"границы: {b_str}")
    return {
        "preferences": merged_prefs,
        "boundaries": merged_bounds,
        "display_name": disp_name,
        "summary_line": " | ".join(bits),
        "slavik_look": str(merged_prefs.get("slavik_look") or "").strip()[:180],
        "slavik_look_stance": slavik_look_stance,
        "slavik_look_authority": slavik_look_authority,
        "source_chat_ids": source_chat_ids,
    }


async def erase_user_dossiers(engine: Any, chat_id: int, user_id: int, *, all_chats: bool = False) -> dict[str, Any]:
    """Erase a user's dossiers, owned OCs, AND all relations touching the user or their deleted OCs."""
    cid, uid = int(chat_id or 0), int(user_id or 0)
    if uid <= 0:
        return {"ok": True, "dossiers": 0, "relations": 0}
    ukey = f"u:{uid}"
    if all_chats:
        cur_k = await engine.conn.execute(
            "SELECT scope_chat_id, entity_key FROM entity_dossiers WHERE user_id = ? OR owner_user_id = ? OR entity_key = ?",
            (uid, uid, ukey),
        )
        rows_k = await cur_k.fetchall()
        keys_all = sorted({ukey, *(str(r["entity_key"]) for r in rows_k if r["entity_key"])})
        ph = ",".join("?" for _ in keys_all)
        cur2 = await engine.conn.execute(
            f"DELETE FROM entity_relations WHERE src_key IN ({ph}) OR dst_key IN ({ph}) OR asserted_by_uid = ?",
            (*keys_all, *keys_all, uid),
        )
        cur1 = await engine.conn.execute(
            "DELETE FROM entity_dossiers WHERE user_id = ? OR owner_user_id = ? OR entity_key = ?",
            (uid, uid, ukey),
        )
    else:
        cur_k = await engine.conn.execute(
            "SELECT entity_key FROM entity_dossiers WHERE scope_chat_id = ? AND (user_id = ? OR owner_user_id = ? OR entity_key = ?)",
            (cid, uid, uid, ukey),
        )
        rows_k = await cur_k.fetchall()
        keys_chat = sorted({ukey, *(str(r["entity_key"]) for r in rows_k if r["entity_key"])})
        ph = ",".join("?" for _ in keys_chat)
        cur2 = await engine.conn.execute(
            f"DELETE FROM entity_relations WHERE scope_chat_id = ? AND (src_key IN ({ph}) OR dst_key IN ({ph}) OR asserted_by_uid = ?)",
            (cid, *keys_chat, *keys_chat, uid),
        )
        cur1 = await engine.conn.execute(
            "DELETE FROM entity_dossiers WHERE scope_chat_id = ? AND (user_id = ? OR owner_user_id = ? OR entity_key = ?)",
            (cid, uid, uid, ukey),
        )
    return {"ok": True, "dossiers": int(cur1.rowcount or 0), "relations": int(cur2.rowcount or 0)}


__all__ = [
    "DOSSIER_SECTIONS",
    "DOSSIER_ENTITY_KINDS",
    "RELATION_TYPES",
    "RELATION_STATUSES",
    "FIELD_STANCES",
    "make_slug",
    "make_entity_key",
    "extract_nick_signals",
    "sync_person_nick_signals",
    "upsert_dossier_fields",
    "remove_dossier_field",
    "upsert_relation",
    "delete_relation",
    "get_dossier_360",
    "list_chat_dossiers",
    "format_dossier_compact_segments",
    "format_chat_dossiers_digest",
    "get_art_dossier_hints",
    "get_requester_art_preferences",
    "erase_user_dossiers",
]
