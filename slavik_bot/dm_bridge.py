"""DM access control, verified shared-group context, and proactive group->DM messaging (v37.15).

Core privacy invariants:
  1. Incoming non-owner DMs are allowed ONLY for users who share at least one active enabled group
     with Slavik, were proactively contacted by Slavik, are active game players, or were explicitly
     enabled (and NOT manually opted-out via `dm_opt_out=1`).
  2. In DM, Slavik may access memory/history ONLY of active groups (`chat_id < 0, enabled=1`) where
     BOTH Slavik and this exact user are currently members (verified live via Telegram
     `GetCommonChatsRequest`, fail-closed on unverified membership) AND where this user has interacted
     (or the group from which Slavik initiated the DM). Never leaks other groups or other DMs.
  3. Proactive `send_dm` from a group chat resolves targets strictly inside the current group,
     respects `dm_opt_out`, ignored users, unanswered DM caps, and Telegram PeerFlood/privacy errors,
     returning objective facts only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from telethon.errors import (
    ChatWriteForbiddenError,
    InputUserDeactivatedError,
    PeerFloodError,
    UserIsBlockedError,
    UserPrivacyRestrictedError,
)
from telethon.tl.functions.messages import GetCommonChatsRequest
from telethon.utils import get_peer_id

from .telemetry import emit_event
from .tool_domains._shared import record_call_effect, set_call_ok, wrap_untrusted
from .turn_context import schema

log = logging.getLogger("slavik.dm_bridge")

TZ_LOCAL = timezone(timedelta(hours=5))

# Separate DM base limits (Option A2: mirrors normal group FREE base, strictly separate counter & no group throttle)
DM_DEFAULT_BASE_MSG = 24
DM_DEFAULT_BASE_ART = 6
DM_DEFAULT_BASE_MUSIC = 1

# In-memory live membership cache: user_id -> (monotonic_ts, set_of_group_chat_ids)
_COMMON_CHATS_CACHE: dict[int, tuple[float, set[int]]] = {}
_COMMON_CHATS_STALE_MAX_SEC = 900.0  # 15m stale fallback ONLY when Telegram RPC fails transiently
_PEER_FLOOD_UNTIL: float = 0.0


def invalidate_common_chats_cache(user_id: Optional[int] = None) -> None:
    if user_id is None:
        _COMMON_CHATS_CACHE.clear()
    else:
        _COMMON_CHATS_CACHE.pop(int(user_id), None)


def reset_peer_flood_cooldown() -> None:
    global _PEER_FLOOD_UNTIL
    _PEER_FLOOD_UNTIL = 0.0


def is_native_vision_enabled(chat: Optional[dict[str, Any]]) -> bool:
    """Resolve per-chat native vision setting:
      - `native_vision == 1` -> forced ON
      - `native_vision == 0` -> forced OFF
      - `native_vision == -1` (default/auto) -> ON for SFW chats, OFF for `allow_nsfw=1` chats.
    """
    ch = chat if isinstance(chat, dict) else {}
    nv = ch.get("native_vision")
    if nv is not None:
        try:
            nv_i = int(nv)
            if nv_i in (0, 1):
                return bool(nv_i)
        except (TypeError, ValueError):
            pass
    return not bool(ch.get("allow_nsfw", 0))


async def get_dm_base_limits(db: Any) -> tuple[int, int, int]:
    """Read configurable base FREE limits for DMs from settings (defaults: 24 msg, 6 art, 1 music)."""
    if db is None or not hasattr(db, "get_setting"):
        return DM_DEFAULT_BASE_MSG, DM_DEFAULT_BASE_ART, DM_DEFAULT_BASE_MUSIC

    async def _read_int(key: str, default: int) -> int:
        try:
            raw = await db.get_setting(key, "")
            if raw is not None and str(raw).strip() != "":
                return max(0, int(str(raw).strip()))
        except Exception:
            pass
        return default

    bm = await _read_int("dm_base_msg_limit", DM_DEFAULT_BASE_MSG)
    ba = await _read_int("dm_base_art_limit", DM_DEFAULT_BASE_ART)
    bmu = await _read_int("dm_base_music_limit", DM_DEFAULT_BASE_MUSIC)
    return bm, ba, bmu


async def get_live_common_chat_ids(
    client: Any,
    user_id: int,
    *,
    ttl_sec: float = 180.0,
    force_refresh: bool = False,
) -> Optional[set[int]]:
    """Query Telegram `GetCommonChatsRequest` for groups where BOTH Slavik and `user_id` currently sit.
    Returns `None` (fail-closed!) when Telegram cannot be queried and no recent cache exists."""
    uid = int(user_id or 0)
    if uid <= 0:
        return set()
    now_m = time.monotonic()
    cached = _COMMON_CHATS_CACHE.get(uid)
    if not force_refresh and cached is not None and (now_m - cached[0]) < float(ttl_sec):
        return set(cached[1])
    if client is None:
        if cached is not None and (now_m - cached[0]) < _COMMON_CHATS_STALE_MAX_SEC:
            return set(cached[1])
        return None
    try:
        peer = await asyncio.wait_for(client.get_input_entity(uid), timeout=4.0)
        found: set[int] = set()
        max_id = 0
        for _ in range(3):
            res = await asyncio.wait_for(
                client(GetCommonChatsRequest(user_id=peer, max_id=max_id, limit=100)),
                timeout=4.5,
            )
            chats_list = list(getattr(res, "chats", None) or [])
            if not chats_list:
                break
            last_raw_id = 0
            for ch in chats_list:
                try:
                    pid = int(get_peer_id(ch))
                    if pid < 0:
                        found.add(pid)
                    cid_raw = int(getattr(ch, "id", 0) or 0)
                    if cid_raw > 0:
                        last_raw_id = cid_raw
                except Exception:
                    continue
            if len(chats_list) < 100 or last_raw_id <= 0 or last_raw_id == max_id:
                break
            max_id = last_raw_id
        _COMMON_CHATS_CACHE[uid] = (now_m, set(found))
        return found
    except Exception as exc:
        log.debug("GetCommonChatsRequest failed for user=%s: %s", uid, exc)
        if cached is not None and (now_m - cached[0]) < _COMMON_CHATS_STALE_MAX_SEC:
            return set(cached[1])
        return None


async def resolve_verified_shared_groups(
    client: Any,
    db: Any,
    user_id: int,
    *,
    require_user_messages: bool = True,
    include_source_chat_id: int = 0,
    ttl_sec: float = 180.0,
    common_chat_ids_override: Optional[set[int]] = None,
) -> list[dict[str, Any]]:
    """Return strictly verified active group chats (`chat_id < 0, enabled=1`) shared between Slavik and `user_id`.

    When `require_user_messages=True`, also requires that `user_id` actually interacted in that group
    (has stored messages there, or that group was the source from which Slavik initiated the DM).
    Fail-closed: returns `[]` if live membership cannot be confirmed.
    """
    uid = int(user_id or 0)
    if uid <= 0 or db is None:
        return []
    live_ids = (
        set(int(x) for x in common_chat_ids_override)
        if common_chat_ids_override is not None
        else await get_live_common_chat_ids(client, uid, ttl_sec=ttl_sec)
    )
    if live_ids is None or not live_ids:
        return []
    all_chats = await db.list_chats()
    active_groups = [
        c for c in all_chats
        if int(c.get("chat_id") or 0) < 0
        and int(c.get("enabled") or 0) == 1
        and str(c.get("chat_type") or "group") != "dm"
        and int(c.get("chat_id") or 0) in live_ids
    ]
    if not active_groups:
        return []
    if require_user_messages:
        interacted = await db.get_user_group_chat_ids(uid) if hasattr(db, "get_user_group_chat_ids") else set()
        src_cid = int(include_source_chat_id or 0)
        if src_cid < 0 and src_cid in live_ids:
            interacted = set(interacted) | {src_cid}
        active_groups = [c for c in active_groups if int(c["chat_id"]) in interacted]
    return [
        {
            "chat_id": int(c["chat_id"]),
            "title": str(c.get("title") or c["chat_id"]).strip()[:64],
            "username": str(c.get("username") or "").strip(),
        }
        for c in active_groups
    ]


async def check_dm_incoming_access(
    client: Any,
    db: Any,
    games: Any,
    user_id: int,
    chat: Optional[dict[str, Any]],
    *,
    is_owner: bool = False,
    is_bot_sender: bool = False,
    common_chat_ids_override: Optional[set[int]] = None,
) -> tuple[bool, str]:
    """Decide whether an incoming private DM from `user_id` is accepted (Option A1)."""
    if is_owner:
        return True, "dm_owner"
    if is_bot_sender or int(user_id or 0) <= 0:
        return False, "dm_bot_sender"
    ch = chat if isinstance(chat, dict) else {}
    if int(ch.get("dm_opt_out") or 0) == 1:
        return False, "dm_opt_out"
    if int(ch.get("enabled") or 0) == 1:
        return True, "dm_enabled"
    if games is not None:
        from .clocktower.tg_bridge import is_active_game_dm_player
        if await is_active_game_dm_player(games, int(user_id)):
            return True, "game_dm"
    if int(ch.get("dm_initiated_by_bot") or 0) == 1:
        return True, "dm_bot_initiated"
    if db is not None and hasattr(db, "has_bot_message_in_chat"):
        try:
            if await db.has_bot_message_in_chat(int(user_id)):
                return True, "dm_bot_initiated"
        except Exception:
            pass
    shared = await resolve_verified_shared_groups(
        client,
        db,
        int(user_id),
        require_user_messages=False,
        common_chat_ids_override=common_chat_ids_override,
    )
    if shared:
        return True, "dm_shared_group"
    return False, "dm_no_shared_group"


async def resolve_dm_allowed_chat_map(ctx: Any) -> dict[int, str]:
    """Return `{chat_id: title}` of active groups (`chat_id < 0`) authorized for the current DM context.

    - Non-DM (group chat): `{ctx.chat_id: title}`.
    - DM with verified owner (`is_owner` / `is_owner_verified`): ALL active enabled groups (`chat_id < 0, enabled=1`).
    - DM with non-owner: STRICTLY verified live shared groups (`ctx.shared_groups` or live `GetCommonChatsRequest`), fail-closed.
    - NEVER includes foreign DMs (`chat_id > 0`).
    """
    if not getattr(ctx, "is_dm", False):
        cid_cur = int(getattr(ctx, "chat_id", 0) or 0)
        return {cid_cur: str((getattr(ctx, "chat", None) or {}).get("title") or cid_cur)} if cid_cur else {}
    allowed: dict[int, str] = {}
    for g in (getattr(ctx, "shared_groups", None) or ()):
        try:
            gcid = int(g.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if gcid < 0:
            allowed[gcid] = str(g.get("title") or gcid).strip()[:64]
    db = getattr(ctx, "db", None)
    is_owner = bool(getattr(ctx, "is_owner_verified", False) or getattr(ctx, "is_owner", False))
    if is_owner and db is not None and hasattr(db, "list_chats"):
        try:
            for ch in await db.list_chats():
                cid_c = int(ch.get("chat_id") or 0)
                if cid_c < 0 and int(ch.get("enabled") or 0) == 1 and str(ch.get("chat_type") or "group") != "dm":
                    allowed.setdefault(cid_c, str(ch.get("title") or cid_c).strip()[:64])
        except Exception:
            pass
    elif not is_owner and not allowed and db is not None:
        uid = int(getattr(ctx, "sender_id", 0) or getattr(ctx, "chat_id", 0) or 0)
        if uid > 0:
            try:
                pre = await resolve_verified_shared_groups(
                    getattr(ctx, "client", None),
                    db,
                    uid,
                    require_user_messages=True,
                    include_source_chat_id=int((getattr(ctx, "chat", None) or {}).get("dm_source_chat_id") or 0),
                )
                for g in pre:
                    gcid = int(g.get("chat_id") or 0)
                    if gcid < 0:
                        allowed[gcid] = str(g.get("title") or gcid).strip()[:64]
            except Exception:
                pass
    return allowed


def _match_allowed_chat_token(raw_val: Any, allowed_map: dict[int, str], dm_chat_id: int) -> Optional[int]:
    """Resolve an int chat_id, numeric string, or unambiguous group title against `allowed_map`."""
    if raw_val is None:
        return None
    if isinstance(raw_val, int) and not isinstance(raw_val, bool):
        if raw_val == dm_chat_id or raw_val in allowed_map:
            return raw_val
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    try:
        iv = int(s)
        if iv == dm_chat_id or iv in allowed_map:
            return iv
        return None
    except ValueError:
        pass
    s_low = s.lower()
    exact = [cid for cid, title in allowed_map.items() if title.lower() == s_low]
    if len(exact) == 1:
        return exact[0]
    subs = [cid for cid, title in allowed_map.items() if s_low in title.lower()]
    if len(subs) == 1:
        return subs[0]
    return None


async def authorize_dm_target_chats(
    ctx: Any,
    *,
    chat_id: Any = None,
    chat_ids: Any = None,
    source_chat_id: Any = None,
    max_chats: int = 8,
) -> tuple[list[int], list[Any], dict[int, str]]:
    """Strictly authorize target group chat_id(s) requested inside a DM tool call.

    Returns `(allowed_targets, denied_raws, allowed_map)`.
    - Never allows foreign DMs (`cid > 0` where `cid != ctx.chat_id`).
    - Supports `chat_ids="all"` or `["all"]` to expand up to `max_chats` authorized groups.
    """
    dm_cid = int(getattr(ctx, "chat_id", 0) or 0)
    allowed_map = await resolve_dm_allowed_chat_map(ctx)
    raw_items: list[Any] = []
    if source_chat_id is not None and str(source_chat_id).strip() != "":
        raw_items.append(source_chat_id)
    if chat_id is not None and str(chat_id).strip() != "":
        raw_items.append(chat_id)
    if isinstance(chat_ids, str) and chat_ids.strip().lower() == "all":
        return list(allowed_map.keys())[:max_chats], [], allowed_map
    if isinstance(chat_ids, (list, tuple)):
        if any(str(x or "").strip().lower() == "all" for x in chat_ids):
            return list(allowed_map.keys())[:max_chats], [], allowed_map
        raw_items.extend(chat_ids[:max_chats])

    ok_cids: list[int] = []
    denied: list[Any] = []
    for item in raw_items:
        if item is None or str(item).strip() == "":
            continue
        matched = _match_allowed_chat_token(item, allowed_map, dm_cid)
        if matched is not None:
            if matched not in ok_cids:
                ok_cids.append(matched)
        else:
            if item not in denied:
                denied.append(item)
    return ok_cids[:max_chats], denied, allowed_map


def format_dm_access_denied(denied: Sequence[Any], allowed_map: dict[int, str]) -> str:
    avail = ", ".join(f"«{title}» ({cid})" for cid, title in list(allowed_map.items())[:25]) or "нет общих активных групп"
    return (
        f"Доступ запрещён для chat_id={list(denied)}: в ЛС доступны только подтверждённые общие активные группы "
        f"с этим собеседником (чужие группы и чужие ЛС закрыты). Доступные группы: {avail}."
    )


_DM_MULTI_CHAT_SCHEMA_TOOLS = frozenset({
    "chat_search", "chat_read_history", "hybrid_search", "find_chat_references",
    "get_chat_digest", "count_mentions", "chat_analytics",
})
_DM_SINGLE_CHAT_SCHEMA_TOOLS = frozenset({
    "chat_read_context", "chat_topics", "chat_sql", "chat_ant_search",
    "chat_inspect_image", "inspect_video", "inspect_attachment", "media_vault",
})
_DM_SOURCE_CHAT_SCHEMA_TOOLS = frozenset({
    "web_image_search", "browser", "style_consult",
})
_DM_ART_SCHEMA_TOOLS = frozenset({
    "generate_art", "generate_sticker_set",
})


def augment_tools_for_dm(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a DM-augmented copy of `tools` adding `chat_id` / `chat_ids` / `source_chat_id`
    to chat/media/ref/art tools WITHOUT mutating global `TOOL_SCHEMAS` (0 bytes in group chats, KV-cache stable in DM)."""
    import copy

    out: list[dict[str, Any]] = []
    for t in tools:
        fn = (t or {}).get("function") if isinstance(t, dict) else None
        tname = str((fn or {}).get("name") or "")
        if tname not in (
            _DM_MULTI_CHAT_SCHEMA_TOOLS
            | _DM_SINGLE_CHAT_SCHEMA_TOOLS
            | _DM_SOURCE_CHAT_SCHEMA_TOOLS
            | _DM_ART_SCHEMA_TOOLS
        ):
            out.append(t)
            continue
        tc = copy.deepcopy(t)
        props = tc.setdefault("function", {}).setdefault("parameters", {}).setdefault("properties", {})
        if tname in _DM_MULTI_CHAT_SCHEMA_TOOLS:
            props.setdefault("chat_id", {"type": "integer", "description": "ID общей группы (<0) в ЛС"})
            props.setdefault("chat_ids", {"type": "array", "items": {"type": "integer"}, "description": "До 8 ID общих групп для сводки/поиска за 1 вызов"})
        elif tname in _DM_SINGLE_CHAT_SCHEMA_TOOLS:
            props.setdefault("chat_id", {"type": "integer", "description": "ID общей группы (<0) в ЛС"})
        elif tname in _DM_SOURCE_CHAT_SCHEMA_TOOLS:
            props.setdefault("source_chat_id", {"type": "integer", "description": "ID общей группы (<0) для чтения вложения/сообщения в ЛС"})
        elif tname in _DM_ART_SCHEMA_TOOLS:
            props.setdefault("source_chat_id", {"type": "integer", "description": "ID общей группы (<0) для ref_msg_ids и аватаров участников"})
            props.setdefault(
                "ref_msg_sources",
                {"type": "array", "items": {"type": "string"}, "description": "Рефы из разных общих групп в формате 'chat_id:msg_id'"},
            )
        out.append(tc)
    return out


async def ensure_dm_chat_provisioned(
    db: Any,
    user_id: int,
    *,
    title: str = "",
    username: str = "",
    initiated_by_bot: bool = False,
    source_chat_id: int = 0,
) -> dict[str, Any]:
    """Ensure a DM row in `chats` is enabled with dedicated DM base quotas (separate from group budgets)."""
    uid = int(user_id)
    existing = await db.get_chat(uid)
    base_msg, base_art, base_music = await get_dm_base_limits(db)
    was_new = existing is None
    if was_new:
        existing = await db.upsert_chat(uid, title=title or str(uid), username=username or "", chat_type="dm")
    fields: dict[str, Any] = {"chat_type": "dm"}
    if title and not (existing or {}).get("title"):
        fields["title"] = title
    if username and not (existing or {}).get("username"):
        fields["username"] = username
    if was_new or (
        not int((existing or {}).get("enabled") or 0)
        and not int((existing or {}).get("dm_opt_out") or 0)
    ):
        fields["enabled"] = 1
        fields["daily_msg_limit"] = 0
        fields["daily_art_limit"] = 0
        fields["daily_music_limit"] = 0
        fields["dynamic_limits_enabled"] = 0
        fields["strict_hard_limits"] = 0
        fields["allow_spontaneous"] = 0
        fields["allow_proactive"] = 0
        fields["allow_nsfw"] = 0
    # Upgrade legacy/stale DM rows (< current base DM limits) unless manually opted out
    if not int((existing or {}).get("dm_opt_out") or 0):
        cur_msg = int((existing or {}).get("user_daily_msg_limit") or 0)
        cur_art = int((existing or {}).get("user_daily_art_limit") or 0)
        cur_mus = int((existing or {}).get("user_daily_music_limit") or 0)
        if was_new or cur_msg < base_msg:
            fields["user_daily_msg_limit"] = base_msg
        if was_new or cur_art < base_art:
            fields["user_daily_art_limit"] = base_art
        if was_new or cur_mus < base_music:
            fields["user_daily_music_limit"] = base_music
    if initiated_by_bot:
        fields["dm_initiated_by_bot"] = 1
        if int(source_chat_id or 0) < 0:
            fields["dm_source_chat_id"] = int(source_chat_id)
    return await db.update_chat(uid, **fields)


# ==============================================================================
# Dynamic Turn Tools: `shared_group_messages` (DM-only) & `send_dm` (Group-only)
# ==============================================================================

SHARED_GROUP_MESSAGES_SCHEMA = schema(
    "shared_group_messages",
    "Читать или искать сообщения в ОБЩИХ активных группах с этим собеседником (только из списка его общих групп в контексте; "
    "доступ проверяется по текущему членству обоих). Можно передать один chat_id или батч chat_ids (до 8 групп) и queries (до 5 фраз) за 1 вызов. "
    "action='recent' — последние, 'search' — поиск по тексту/автору, 'context' — вокруг around_msg_id.",
    {
        "chat_id": {"type": "integer", "description": "ID общей группы (< 0)"},
        "chat_ids": {"type": "array", "items": {"type": "integer"}, "description": "До 8 ID общих групп за 1 вызов"},
        "action": {"type": "string", "enum": ["recent", "search", "context"], "description": "Режим чтения"},
        "query": {"type": "string", "description": "Поисковая фраза (для action='search')"},
        "queries": {"type": "array", "items": {"type": "string"}, "description": "До 5 поисковых фраз за 1 вызов (для action='search')"},
        "sender": {"type": "string", "description": "Фильтр имени/@username автора (опционально для action='search')"},
        "around_msg_id": {"type": "integer", "minimum": 1, "description": "ID сообщения в группе (для action='context')"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 40, "description": "Сколько сообщений вернуть на группу (до 40)"},
    },
    required=(),
)

SEND_DM_SCHEMA = schema(
    "send_dm",
    "Написать участнику ЭТОЙ группы первым в личные сообщения (ЛС), когда это нужно или уместно "
    "(попросил в личку, личный вопрос, секрет/роль, длинный материал, чтобы не засорять чат). "
    "После отправки ЛС с этим человеком откроется для продолжения диалога.",
    {
        "user": {
            "type": "string",
            "description": "Кому написать из этого чата: 'sender' (автор текущего сообщения), @username, имя или user_id",
        },
        "text": {"type": "string", "description": "Текст личного сообщения от первого лица Славика"},
        "reason": {
            "type": "string",
            "description": "Краткий внутренний повод (сохраняется в контексте ЛС, собеседнику не отправляется)",
        },
    },
    required=("user", "text", "reason"),
)


def _format_group_msg_lines(rows: Sequence[dict[str, Any]]) -> str:
    lines: list[str] = []
    for r in rows:
        mid = int(r.get("msg_id") or 0)
        ts = float(r.get("ts") or 0.0)
        dt_s = datetime.fromtimestamp(ts, TZ_LOCAL).strftime("%d.%m %H:%M") if ts > 0 else "--.-- --:--"
        who = "Славик" if r.get("is_bot") else str(r.get("sender_name") or r.get("sender_id") or "Участник")[:32]
        rep = int(r.get("reply_to_msg_id") or 0)
        rep_s = f" ->#{rep}" if rep > 0 else ""
        txt = str(r.get("text") or "").replace("\n", " ").strip()[:320]
        mt = str(r.get("media_type") or "").strip()
        md = str(r.get("media_desc") or "").replace("\n", " ").strip()[:180]
        med_s = ""
        if mt and md:
            med_s = f" [{mt}: {md}]"
        elif mt:
            med_s = f" [{mt}]"
        elif md:
            med_s = f" [{md}]"
        body = (txt + med_s).strip() or "[пусто]"
        lines.append(f"[#{mid} {dt_s}] {who}{rep_s}: {body}")
    return "\n".join(lines)


async def execute_shared_group_messages(c: Any, args: dict[str, Any]) -> str:
    """Privacy-hardened reader (single or batched up to 8 groups × 5 queries) for verified shared groups inside a DM turn."""
    if not getattr(c, "is_dm", False):
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "dm_only", "detail": "Инструмент доступен только в личных сообщениях."}, ensure_ascii=False)

    raw_cids: list[int] = []
    if isinstance(args.get("chat_ids"), list):
        for x in args["chat_ids"][:8]:
            try:
                v = int(x)
                if v not in raw_cids:
                    raw_cids.append(v)
            except (TypeError, ValueError):
                continue
    if args.get("chat_id") is not None:
        try:
            v = int(args["chat_id"])
            if v not in raw_cids:
                raw_cids.insert(0, v)
        except (TypeError, ValueError):
            pass
    is_batch_cids = isinstance(args.get("chat_ids"), list) and len(raw_cids) > 0 and args.get("chat_id") is None
    if not raw_cids:
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "missing_chat_id", "detail": "Укажи chat_id или chat_ids общей группы."}, ensure_ascii=False)
    if any(cid >= 0 for cid in raw_cids):
        set_call_ok(False)
        return json.dumps(
            {"ok": False, "error": "access_denied", "detail": "Доступ к личным сообщениям других людей запрещён."},
            ensure_ascii=False,
        )

    # Code-level permission gate: NEVER trust model-supplied chat_id(s) without checking verified membership!
    if bool(getattr(c, "is_owner", False)):
        all_chats = await c.db.list_chats()
        allowed_map = {
            int(ch["chat_id"]): str(ch.get("title") or ch["chat_id"])
            for ch in all_chats
            if int(ch.get("chat_id") or 0) < 0 and int(ch.get("enabled") or 0) == 1 and str(ch.get("chat_type") or "group") != "dm"
        }
    else:
        pre = list(getattr(c, "shared_groups", None) or ())
        if not pre:
            pre = await resolve_verified_shared_groups(
                c.client,
                c.db,
                int(c.sender_id or c.chat_id),
                require_user_messages=True,
                include_source_chat_id=int((c.chat or {}).get("dm_source_chat_id") or 0),
            )
        allowed_map = {int(g["chat_id"]): str(g.get("title") or g["chat_id"]) for g in pre if int(g.get("chat_id") or 0) < 0}

    denied_cids = [cid for cid in raw_cids if cid not in allowed_map]
    valid_cids = [cid for cid in raw_cids if cid in allowed_map][:8]
    if not valid_cids:
        set_call_ok(False)
        return json.dumps(
            {
                "ok": False,
                "error": "access_denied",
                "detail": "Нет доступа к этому чату: разрешены только общие активные группы, где вы оба сейчас состоите и общались.",
                "denied_chat_ids": denied_cids,
                "allowed_groups": [{"chat_id": k, "title": v} for k, v in allowed_map.items()],
            },
            ensure_ascii=False,
        )

    action = str(args.get("action") or "recent").strip().lower()
    limit = max(1, min(40, int(args.get("limit") or 20)))
    sender_f = str(args.get("sender") or "").strip()
    queries_list: list[str] = []
    if isinstance(args.get("queries"), list):
        for qx in args["queries"][:5]:
            qs = str(qx or "").strip()
            if qs and qs not in queries_list:
                queries_list.append(qs)
    q_single = str(args.get("query") or "").strip()
    if q_single and q_single not in queries_list:
        queries_list.insert(0, q_single)
    queries_list = queries_list[:5]

    from .llm import escalate_ihkdev_nsfw
    for cid in valid_cids:
        if (await c.db.get_chat(cid) or {}).get("allow_nsfw"):
            escalate_ihkdev_nsfw()
            break

    async def _fetch_one_group(target_cid: int) -> tuple[int, str, list[dict[str, Any]], Optional[str]]:
        group_title = allowed_map[target_cid]
        rows: list[dict[str, Any]] = []
        if action == "search":
            if not queries_list and not sender_f:
                rows = await c.db.get_recent_messages(target_cid, limit=limit)
            elif len(queries_list) <= 1:
                q0 = queries_list[0] if queries_list else ""
                rows = await c.db.search_messages(target_cid, q0, sender_filter=sender_f, limit=limit)
                rows.reverse()
            else:
                per_q = max(5, min(limit, (limit + len(queries_list) - 1) // len(queries_list) + 4))
                parts = await asyncio.gather(
                    *(c.db.search_messages(target_cid, qx, sender_filter=sender_f, limit=per_q) for qx in queries_list),
                    return_exceptions=True,
                )
                by_mid: dict[int, dict[str, Any]] = {}
                for part in parts:
                    if isinstance(part, list):
                        for r in part:
                            mid = int(r.get("msg_id") or 0)
                            if mid > 0 and mid not in by_mid:
                                by_mid[mid] = r
                rows = sorted(by_mid.values(), key=lambda x: int(x.get("msg_id") or 0))[-limit:]
        elif action == "context":
            around = int(args.get("around_msg_id") or 0)
            if around <= 0:
                return target_cid, group_title, [], "missing_around_msg_id"
            half = max(3, min(20, limit // 2))
            cur = await c.db.ro_conn.execute(
                """
                SELECT * FROM messages
                WHERE chat_id = ? AND msg_id BETWEEN ? AND ?
                ORDER BY msg_id ASC LIMIT ?
                """,
                (target_cid, max(1, around - half), around + half, limit),
            )
            rows = [dict(r) for r in await cur.fetchall()]
        else:
            rows = await c.db.get_recent_messages(target_cid, limit=limit)

        # Respect erasure fences for messages in that group if present
        try:
            cur_t = await c.db.ro_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_erasure_fences'"
            )
            if await cur_t.fetchone():
                cur_f = await c.db.ro_conn.execute(
                    "SELECT user_id, MAX(cutoff_ts) AS c FROM memory_erasure_fences WHERE chat_id IN (0, ?) GROUP BY user_id",
                    (target_cid,),
                )
                fences = {int(r["user_id"]): float(r["c"] or 0.0) for r in await cur_f.fetchall()}
                if fences:
                    rows = [
                        r for r in rows
                        if not (
                            int(r.get("sender_id") or 0) in fences
                            and float(r.get("ts") or 0.0) <= fences[int(r.get("sender_id") or 0)]
                        )
                    ]
        except Exception:
            pass
        return target_cid, group_title, rows, None

    # Single-group fast path (preserves exact legacy response format for single chat_id calls)
    if len(valid_cids) == 1 and not denied_cids and not is_batch_cids:
        target_cid, group_title, rows, err_code = await _fetch_one_group(valid_cids[0])
        if err_code == "missing_around_msg_id":
            set_call_ok(False)
            return json.dumps({"ok": False, "error": "missing_around_msg_id", "detail": "Для action='context' нужен around_msg_id."}, ensure_ascii=False)
        if not rows:
            return json.dumps(
                {
                    "ok": True,
                    "chat_id": target_cid,
                    "group_title": group_title,
                    "action": action,
                    "count": 0,
                    "messages": "",
                },
                ensure_ascii=False,
            )
        formatted = _format_group_msg_lines(rows)
        return wrap_untrusted(
            f"сообщения общей группы «{group_title}» (chat_id={target_cid}, {len(rows)} шт.)",
            formatted,
        )

    # Batched multi-group path (parallel across up to 8 verified shared groups)
    fetched = await asyncio.gather(*(_fetch_one_group(cid) for cid in valid_cids))
    sections: list[str] = []
    total_rows = 0
    for target_cid, group_title, rows, err_code in fetched:
        if err_code:
            sections.append(f"=== {group_title} (chat_id={target_cid}) — ошибка: {err_code} ===")
            continue
        total_rows += len(rows)
        if not rows:
            sections.append(f"=== {group_title} (chat_id={target_cid}) — 0 совпадений ===")
        else:
            sections.append(f"=== {group_title} (chat_id={target_cid}, {len(rows)} шт.) ===\n{_format_group_msg_lines(rows)}")
    if denied_cids:
        sections.append(f"[Отказано в доступе к chat_ids={denied_cids}: не входят в общие активные группы]")
    return wrap_untrusted(
        f"батч-чтение общих групп ({len(valid_cids)} групп, всего {total_rows} сообщений)",
        "\n\n".join(sections),
    )


async def execute_send_dm(executor: Any, args: dict[str, Any]) -> str:
    """Proactively initiate/send a private DM from a group chat to a verified member of that group."""
    global _PEER_FLOOD_UNTIL
    c = executor.ctx
    if getattr(c, "is_dm", False):
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "already_in_dm", "detail": "Ты уже общаешься с этим человеком в ЛС."}, ensure_ascii=False)
    if c.client is None or c.sender is None:
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "client_unavailable", "detail": "Telegram-клиент недоступен."}, ensure_ascii=False)

    user_q = str(args.get("user") or "").strip()
    text = str(args.get("text") or "").strip()
    reason = str(args.get("reason") or "").strip()[:200]
    if not text:
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "empty_text", "detail": "Текст личного сообщения пуст."}, ensure_ascii=False)
    if len(text) > 3500:
        text = text[:3500]

    now = time.time()
    if _PEER_FLOOD_UNTIL > now:
        wait_s = int(_PEER_FLOOD_UNTIL - now)
        set_call_ok(False)
        return json.dumps(
            {"ok": False, "error": "peer_flood_cooldown", "detail": f"Временная пауза Telegram на первые сообщения в ЛС (осталось {wait_s} сек)."},
            ensure_ascii=False,
        )

    owner_id = int(getattr(c.settings, "owner_id", 0) or 0)
    me_id = 0
    try:
        me = await c.client.get_me()
        me_id = int(getattr(me, "id", 0) or 0)
    except Exception:
        me_id = 0

    # Resolve target user strictly within this group chat
    target_uid = 0
    target_name = ""
    target_username = ""
    if not user_q or user_q.lower() in ("sender", "автор", "отправитель", "ему", "ей"):
        target_uid = int(c.sender_id or 0)
        target_name = str(c.sender_name or "")
        target_username = str(c.sender_username or "")
    elif user_q.lstrip("-").isdigit():
        target_uid = int(user_q)
    elif hasattr(executor, "_resolve_user"):
        try:
            ru, rname, runame = await executor._resolve_user(user_q)
            target_uid = int(ru or 0)
            target_name = str(rname or "")
            target_username = str(runame or "")
        except Exception:
            target_uid = 0

    if target_uid <= 0:
        set_call_ok(False)
        return json.dumps(
            {"ok": False, "error": "user_not_found_in_chat", "detail": f"Не удалось найти участника '{user_q}' в этом чате."},
            ensure_ascii=False,
        )
    if me_id and target_uid == me_id:
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "cannot_dm_self", "detail": "Нельзя написать в ЛС самому себе."}, ensure_ascii=False)

    # Confirm target belongs to this group (sender, owner, stored group message, or live Telegram permissions)
    in_group = (target_uid == int(c.sender_id or 0)) or (owner_id and target_uid == owner_id)
    if not in_group and hasattr(c.db, "get_user_group_chat_ids"):
        try:
            in_group = int(c.chat_id) in await c.db.get_user_group_chat_ids(target_uid)
        except Exception:
            in_group = False
    if not in_group:
        try:
            perm = await asyncio.wait_for(c.client.get_permissions(int(c.chat_id), target_uid), timeout=3.5)
            in_group = perm is not None
        except Exception:
            in_group = False
    if not in_group:
        set_call_ok(False)
        return json.dumps(
            {"ok": False, "error": "not_in_current_group", "detail": "Можно написать в ЛС только участнику текущей группы."},
            ensure_ascii=False,
        )

    # Check entity is human (not bot) and enrich name/username
    try:
        ent = await asyncio.wait_for(c.client.get_entity(target_uid), timeout=3.5)
        if getattr(ent, "bot", False):
            set_call_ok(False)
            return json.dumps({"ok": False, "error": "target_is_bot", "detail": "Нельзя писать в ЛС другому боту."}, ensure_ascii=False)
        if not target_name:
            fn = str(getattr(ent, "first_name", "") or "").strip()
            ln = str(getattr(ent, "last_name", "") or "").strip()
            target_name = f"{fn} {ln}".strip() or str(target_uid)
        if not target_username:
            target_username = str(getattr(ent, "username", "") or "")
    except Exception:
        pass

    # Respect ignore list & manual dm_opt_out
    if target_uid != owner_id:
        if await c.db.is_user_ignored(target_uid, target_username):
            set_call_ok(False)
            return json.dumps({"ok": False, "error": "user_ignored", "detail": "Пользователь в списке игнорируемых."}, ensure_ascii=False)
        dm_row = await c.db.get_chat(target_uid)
        if dm_row and int(dm_row.get("dm_opt_out") or 0) == 1:
            set_call_ok(False)
            return json.dumps({"ok": False, "error": "dm_opt_out", "detail": "Для этого пользователя ЛС отключены."}, ensure_ascii=False)

    # Anti-spam / PeerFlood protection: max 1 DM per target per turn, max 2 unanswered proactive DMs per 12h
    sent_targets: set[int] = getattr(c, "dm_sent_targets_in_turn", None)
    if sent_targets is None:
        sent_targets = set()
        c.dm_sent_targets_in_turn = sent_targets
    if target_uid in sent_targets:
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "duplicate_dm_in_turn", "detail": "В этом ходе уже отправлено личное сообщение этому человеку."}, ensure_ascii=False)

    if target_uid != owner_id and hasattr(c.db, "count_unanswered_bot_dm_streak"):
        try:
            streak = await c.db.count_unanswered_bot_dm_streak(target_uid, now - 12 * 3600.0)
            if streak >= 2:
                set_call_ok(False)
                return json.dumps(
                    {
                        "ok": False,
                        "error": "unanswered_dm_limit",
                        "detail": "У пользователя уже есть 2 неотвеченных личных сообщения от Славика за последние 12 часов — дождись ответа.",
                    },
                    ensure_ascii=False,
                )
        except Exception:
            pass

    # Send DM via AntiBanSender
    try:
        sent_ids = await c.sender.send_burst(
            c.client,
            target_uid,
            text,
            burst_enabled=False,
            allow_tg_links=True,
        )
    except UserPrivacyRestrictedError:
        set_call_ok(False)
        return json.dumps(
            {"ok": False, "error": "privacy_restricted", "detail": "У пользователя закрыты личные сообщения в настройках приватности Telegram."},
            ensure_ascii=False,
        )
    except UserIsBlockedError:
        set_call_ok(False)
        return json.dumps(
            {"ok": False, "error": "user_blocked_bot", "detail": "Пользователь заблокировал аккаунт Славика в Telegram."},
            ensure_ascii=False,
        )
    except PeerFloodError:
        _PEER_FLOOD_UNTIL = time.time() + 1800.0
        set_call_ok(False)
        emit_event("proactive_dm_sent", chat_id=int(c.chat_id), user_id=target_uid, ok=False, echo_info=True, data={"error": "peer_flood"})
        return json.dumps(
            {"ok": False, "error": "peer_flood", "detail": "Telegram временно ограничил отправку первых сообщений в ЛС (PeerFlood)."},
            ensure_ascii=False,
        )
    except (InputUserDeactivatedError, ChatWriteForbiddenError) as exc:
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "send_forbidden", "detail": str(exc)[:140]}, ensure_ascii=False)
    except Exception as exc:
        set_call_ok(False)
        return json.dumps({"ok": False, "error": "send_failed", "detail": f"{type(exc).__name__}: {str(exc)[:140]}"}, ensure_ascii=False)

    dm_msg_id = int(sent_ids[-1]) if sent_ids else 0
    await ensure_dm_chat_provisioned(
        c.db,
        target_uid,
        title=target_name,
        username=target_username,
        initiated_by_bot=True,
        source_chat_id=int(c.chat_id),
    )
    invalidate_common_chats_cache(target_uid)

    src_title = str((c.chat or {}).get("title") or c.chat_id)
    if dm_msg_id > 0:
        try:
            bot_name = str(getattr(c.settings, "bot_name", "Славик") or "Славик")
            await c.db.save_message(
                chat_id=target_uid,
                msg_id=dm_msg_id,
                sender_id=me_id or 0,
                sender_name=bot_name,
                sender_username="",
                reply_to_msg_id=None,
                text=text,
                media_type="proactive_dm",
                media_desc=f"Славик написал первым из группы «{src_title}» (chat_id={int(c.chat_id)}); повод: {reason or 'не указан'}",
                is_bot=1,
                ts=time.time(),
                thread_id=0,
            )
        except Exception as exc:
            log.debug("Failed to store proactive DM message target=%s: %s", target_uid, exc)

    sent_targets.add(target_uid)
    record_call_effect("send_dm", {"target_user_id": target_uid, "dm_msg_id": dm_msg_id, "source_chat_id": int(c.chat_id)})
    emit_event(
        "proactive_dm_sent",
        chat_id=int(c.chat_id),
        user_id=target_uid,
        msg_id=int(c.msg_id or 0),
        ok=True,
        echo_info=True,
        data={
            "target_user_id": target_uid,
            "target_name": target_name[:48],
            "dm_msg_id": dm_msg_id,
            "reason": reason[:140],
        },
    )
    return json.dumps(
        {
            "ok": True,
            "target_user_id": target_uid,
            "target_name": target_name or str(target_uid),
            "dm_msg_id": dm_msg_id,
            "source_chat_id": int(c.chat_id),
        },
        ensure_ascii=False,
    )
