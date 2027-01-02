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
import io
import json
import logging
import mimetypes
import tempfile
import time
import uuid
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from telethon.errors import (
    ChatForwardsRestrictedError,
    ChatWriteForbiddenError,
    InputUserDeactivatedError,
    PeerFloodError,
    RPCError,
    UserIsBlockedError,
    UserPrivacyRestrictedError,
)
from telethon.tl.functions.messages import GetCommonChatsRequest
from telethon.utils import get_peer_id

from .burst_sender import FloodCooldownActive, PartialSendError
from .media_gate import is_animated_image, sniff_media_kind
from .sandbox_repl import scope_for
from .telemetry import emit_event
from .tool_domains._shared import MAX_FILE_BYTES, media_download_timeout, record_call_effect, safe_read_workspace, set_call_ok, wrap_untrusted
from .turn_context import schema

log = logging.getLogger("slavik.dm_bridge")

TZ_LOCAL = timezone(timedelta(hours=5))

# Separate DM base limits (Option A2: mirrors normal group FREE base, strictly separate counter & no group throttle)
DM_DEFAULT_BASE_MSG = 24
DM_DEFAULT_BASE_ART = 6
DM_DEFAULT_BASE_MUSIC = 3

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
    """Read configurable base FREE limits for DMs from settings (defaults: 24 msg, 6 art, 3 music)."""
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
    strict: bool = False,
) -> Optional[set[int]]:
    """Query Telegram `GetCommonChatsRequest` for groups where BOTH Slavik and `user_id` currently sit.
    Strict calls never use a cached answer, including when the RPC fails."""
    uid = int(user_id or 0)
    if uid <= 0:
        return set()
    now_m = time.monotonic()
    cached = None if strict else _COMMON_CHATS_CACHE.get(uid)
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
                    if pid < 0 and not (getattr(ch, "left", False) or getattr(ch, "kicked", False)):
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
        if strict and isinstance(exc, PeerFloodError):
            raise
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
            props.setdefault("source_chat_id", {"type": "integer", "description": "Группа (<0) для голых ref_msg_ids. Свой арт из ЛС остаётся в ЛС. Для точного выбора — ref_msg_sources."})
            props["participant_chat_id"] = {"type": "integer", "maximum": -1,
                "description": "Общая группа для аватаров participant_names. Не меняет чат ref_msg_ids."}
            props.setdefault(
                "ref_msg_sources",
                {"type": "array", "items": {"type": "string"}, "description": "Явные источники: dm:msg_id, текущий dm_chat_id:msg_id или group_chat_id:msg_id"},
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

_DM_KINDS = ["auto", "photo", "voice", "audio", "video", "video_note", "gif", "document", "sticker"]
SEND_DM_SCHEMA = schema(
    "send_dm",
    "ЛС участнику группы (sender/@имя/ID). Текст, пересылки или файлы. reason приватен. "
    "src: msg:#id, vault:id, ws:path, img#N, avatar:@имя[/N|/all], A-N.",
    {
        "user": {"type": "string"}, "reason": {"type": "string"}, "text": {"type": "string"},
        "forward_msg_ids": {"type": "array", "maxItems": 10, "items": {"type": "integer"}},
        "attachments": {"type": "array", "maxItems": 10, "items": {
            "type": "object", "required": ["src"], "additionalProperties": False,
            "properties": {"src": {"type": "string"}, "kind": {"type": "string", "enum": _DM_KINDS}, "caption": {"type": "string"}},
        }},
    },
    required=("user", "reason"),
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


class _DMError(ValueError):
    """A public protocol or permission failure. Never echo private exception text."""


def _failure(exc: BaseException) -> str:
    global _PEER_FLOOD_UNTIL
    if isinstance(exc, _DMError):
        return str(exc)
    if isinstance(exc, PeerFloodError):
        _PEER_FLOOD_UNTIL = time.time() + 1800
        return "peer_flood"
    if isinstance(exc, ChatForwardsRestrictedError) or "CHAT_FORWARDS_RESTRICTED" in str(exc):
        return "noforwards"
    if isinstance(exc, UserPrivacyRestrictedError):
        return "privacy_restricted"
    if isinstance(exc, UserIsBlockedError):
        return "user_blocked_bot"
    if isinstance(exc, (InputUserDeactivatedError, ChatWriteForbiddenError)):
        return "send_forbidden"
    return type(exc).__name__


async def _member_id(executor, query: str) -> int:
    c = executor.ctx
    if query.lower() in ("sender", "автор", "отправитель", "ему", "ей"):
        uid = c.sender_id
    elif query.isdecimal():
        uid = int(query)
    else:
        try:
            uid, _, _ = await executor._resolve_user(query, strict_identity=True)
        except (ValueError, PermissionError, LookupError):
            raise _DMError("user_not_found_in_chat") from None
    if not uid or uid <= 0:
        raise _DMError("user_not_found_in_chat")
    return uid


async def _verified_member(c, uid: int):
    if c.chat_id not in (await get_live_common_chat_ids(c.client, uid, strict=True) or ()):
        raise _DMError("not_in_current_group")
    entity = await asyncio.wait_for(c.client.get_entity(uid), timeout=3.5)
    if getattr(entity, "id", None) != uid or getattr(entity, "deleted", False):
        raise _DMError("user_not_found_in_chat")
    if await c.db.is_user_ignored(uid, getattr(entity, "username", "") or ""):
        raise _DMError("user_ignored")
    return entity


async def _group_message(c, mid: int):
    """Native forwarding and byte copies share the same live source and erasure checks."""
    msg = await c.client.get_messages(c.chat_id, ids=mid)
    if getattr(msg, "chat_id", None) != c.chat_id or getattr(msg, "id", None) != mid:
        raise _DMError("message_not_in_current_group")
    if getattr(msg, "noforwards", False) or (c.chat or {}).get("noforwards"):
        raise _DMError("noforwards")
    group = await c.client.get_entity(c.chat_id)
    if group is None or getattr(group, "noforwards", False):
        raise _DMError("noforwards")
    uid = int(getattr(msg, "sender_id", 0) or 0)
    if not uid:
        raise _DMError("unknown_author")
    date = getattr(msg, "date", None)
    ts = date.timestamp() if date else 0
    if await c.db.dm_source_erased(c.chat_id, mid, uid, ts):
        raise _DMError("source_erased")
    sender = getattr(msg, "sender", None)
    if sender is None and hasattr(msg, "get_sender"):
        sender = await msg.get_sender()
    username = getattr(sender, "username", "") or ""
    if not username:
        stored = await c.db.get_message_by_id(c.chat_id, mid)
        username = (stored or {}).get("sender_username", "")
    if await c.db.is_user_ignored(uid, username):
        raise _DMError("author_ignored")
    return msg


@dataclass
class _DMMedia:
    data: bytes
    name: str
    mime: str = ""
    kind: str = "auto"
    attributes: tuple = ()
    source_mid: int = 0


async def _message_media(c, msg) -> _DMMedia:
    file = getattr(msg, "file", None)
    doc = getattr(msg, "document", None)
    if (getattr(file, "size", 0) or 0) > MAX_FILE_BYTES:
        raise _DMError("media_too_large")
    # Read this revision, never a thumbnail or the media cache keyed by message ID alone.
    data = await asyncio.wait_for(c.client.download_media(msg, file=bytes), timeout=media_download_timeout(getattr(file, "size", 0) or 0))
    kind = next((k for k in ("sticker", "voice", "video_note", "gif", "audio", "video", "photo")
                 if getattr(msg, k, None)), "document" if doc else "auto")
    mime = getattr(file, "mime_type", "") or getattr(doc, "mime_type", "") or ""
    name = getattr(file, "name", "") or f"msg-{msg.id}{getattr(file, 'ext', '') or ''}"
    return _DMMedia(data, name, mime, kind, tuple(getattr(doc, "attributes", ()) or ()), msg.id)


def _source_id(raw: str) -> int:
    if not raw.isdecimal() or int(raw) <= 0:
        raise _DMError("invalid_source")
    return int(raw)


async def _vault_item(c, src):
    item = await c.db.get_media_item(_source_id(src.removeprefix("vault:").removeprefix("V-")))
    if not item or item["chat_id"] != c.chat_id:
        raise _DMError("vault_not_in_current_group")
    if item["source_msg_id"] > 0:
        await _group_message(c, item["source_msg_id"])
    return item


async def _resolve_dm_media(executor, src: str) -> _DMMedia:
    c = executor.ctx
    if src.startswith(("msg:#", "#")):
        mid = _source_id(src.partition("#")[2])
        return await _message_media(c, await _group_message(c, mid))
    if src.startswith(("vault:", "V-")):
        item = await _vault_item(c, src)
        path = Path(item["file_path"])
        data = await asyncio.to_thread(safe_read_workspace, path)
        return _DMMedia(data, path.name, item["mime_type"], item["media_kind"], source_mid=item["source_msg_id"])
    if src.startswith(("ws:", "/workspace/")):
        scope = scope_for(c)
        rel = Path(src.removeprefix("ws:").removeprefix("/workspace/"))
        if getattr(scope, "chat_id", scope) != c.chat_id or rel.is_absolute() or ".." in rel.parts:
            raise _DMError("outside_workspace")
        root = c.sandbox.workspace_for(scope, is_owner=c.is_owner)
        data = await asyncio.to_thread(safe_read_workspace, root / rel, root=root)
        return _DMMedia(data, rel.name)
    if src.startswith("img#"):
        store = c.observation_store
        frame = store.get(src) if store else None
        if frame is None:
            raise _DMError("observation_unavailable")
        # Do not bypass a protected message or a foreign vault through its observed crop.
        origin = frame.source_ref
        mid = 0
        if origin.startswith(("msg:#", "#")):
            mid = _source_id(origin.partition("#")[2])
            await _group_message(c, mid)
        elif origin.startswith(("vault:", "V-")):
            mid = (await _vault_item(c, origin))["source_msg_id"]
        return _DMMedia(store.read(src), f"{src}{mimetypes.guess_extension(frame.mime)}", frame.mime,
                        "photo", source_mid=mid)
    if src.startswith(("avatar:", "A-")):
        from .avatar_catalog import AvatarUnavailable, catalog_for
        try:
            uid, _, data, mime, _ = await catalog_for(executor).resolve(src)
        except AvatarUnavailable as exc:
            # Current-photo-only adapters do not expose Telegram's profile history API.
            if exc.fact["reason"] != "history_unsupported" or "/" in src or not src.startswith("avatar:"):
                raise _DMError("avatar_unavailable") from exc
            uid = await _member_id(executor, src[7:])
            member = await _verified_member(c, uid)
            if getattr(getattr(member, "photo", None), "has_video", False):
                raise _DMError("avatar_unavailable")
            data = await c.client.download_profile_photo(member, file=bytes)
            mime = "image/jpeg"
        else:
            await _verified_member(c, uid)
        return _DMMedia(data, "avatar.jpg", mime, "photo")
    raise _DMError("invalid_source")


def _sniff_dm_media(media: _DMMedia):
    from PIL import Image, UnidentifiedImageError

    raw = media.data
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_FILE_BYTES:
        raise _DMError("media_unavailable")
    named_type = mimetypes.guess_type(media.name)[0] or ""
    hinted = (media.mime or named_type).lower()
    if media.name.lower().endswith(".tgs") or "tgsticker" in hinted:
        raise _DMError("unsupported_animation")
    if raw.startswith(b"\x1f\x8b"):
        # TGS is gzipped Lottie JSON, including when renamed and sent as a document.
        header = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, 4096).lstrip()
        if header.startswith(b"{") or len(header) == 4096:
            raise _DMError("unsupported_animation")
    category, mime = sniff_media_kind(raw)
    if category != "video":
        try:
            with Image.open(io.BytesIO(raw)) as image:
                mime = image.get_format_mimetype() or mime
                category = "image"
                image.verify()
        except UnidentifiedImageError:
            if category == "image" or hinted.startswith("image/"):
                raise _DMError("unsupported_visual") from None
    if category == "other":
        if (hinted.startswith("video/") or named_type.startswith(("image/", "video/"))
                or media.kind in ("photo", "video", "video_note", "gif", "sticker")):
            raise _DMError("unsupported_visual")
        if raw[:4] == b"OggS" and b"theora" in raw[:128]:
            return "video", "video/ogg"
        mime = hinted
    return category, mime


async def _check_dm_media(c, uid: int, media: _DMMedia, kind: str, allow_nsfw: bool) -> str:
    category, mime = await asyncio.to_thread(_sniff_dm_media, media)
    animated = category == "image" and await asyncio.to_thread(is_animated_image, media.data)
    if category == "video" and (media.mime.startswith("audio/") or media.name.lower().endswith(".m4a")):
        # ISO BMFF and WebM can also carry audio alone. Verify the actual streams first.
        from .video_meme import probe_video_info
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "media.bin"
            await asyncio.to_thread(path.write_bytes, media.data)
            info = await probe_video_info(path)
        if info["has_audio"] and not info["vcodec"]:
            category, mime = "other", media.mime or "audio/mp4"
    if category != "other":
        if c.media_gate is None:
            raise _DMError("media_gate_unavailable")
        try:
            verdict = await c.media_gate.assert_safe(
                media.data, mime_hint=mime, chat_id=uid, user_id=c.sender_id,
                label="send_dm", allow_nsfw=allow_nsfw,
            )
        except PermissionError:
            raise _DMError("media_blocked") from None
        if not verdict or not verdict.get("safe") or verdict.get("category") == "non_visual":
            raise _DMError("media_blocked")
        if (animated or category == "video") and int(verdict.get("frames_checked") or 0) < 2:
            raise _DMError("unverified_animation")
    if kind == "auto":
        kind = media.kind
    if kind == "auto" or kind not in _DM_KINDS:
        kind = ("gif" if animated or mime == "image/gif" else "photo" if category == "image"
                else "video" if category == "video" else "audio" if mime.startswith("audio/") else "document")
    if category == "other" and kind in ("photo", "video", "video_note", "gif", "sticker"):
        raise _DMError("unsupported_visual")
    if mime and (not Path(media.name).suffix or (category != "other" and kind != "document"
                                                 and mimetypes.guess_type(media.name)[0] != mime)):
        media.name = Path(media.name).stem + (mimetypes.guess_extension(mime) or "")
    return kind


async def _upload_options(media: _DMMedia, kind: str, caption: str):
    from telethon.tl.types import (
        DocumentAttributeAnimated, DocumentAttributeAudio, DocumentAttributeSticker,
        DocumentAttributeVideo, InputStickerSetEmpty,
    )
    options = dict(caption=caption or None, action=kind)
    if kind == "document":
        options.update(force_document=True)
    elif kind in ("voice", "audio"):
        voice = kind == "voice"
        attrs = [a for a in media.attributes if isinstance(a, DocumentAttributeAudio) and bool(a.voice) == voice]
        if not attrs:
            from .video_meme import probe_video_info
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "audio.bin"
                await asyncio.to_thread(path.write_bytes, media.data)
                info = await probe_video_info(path)
            if not info["has_audio"]:
                raise _DMError("audio_unavailable")
            attrs = [DocumentAttributeAudio(round(info["duration"]), voice=voice,
                                            title=None if voice else Path(media.name).stem)]
        options.update(voice_note=voice, action="record-audio", attributes=attrs)
    elif kind in ("video", "video_note"):
        note = kind == "video_note"
        attrs = [a for a in media.attributes if isinstance(a, DocumentAttributeVideo) and bool(a.round_message) == note]
        options.update(action="record-round" if note else "video", video_note=note,
                       supports_streaming=True, attributes=attrs or None)
    elif kind == "gif":
        options.update(action="video", attributes=[DocumentAttributeAnimated()], nosound_video=False)
    elif kind == "sticker":
        attrs = [a for a in media.attributes if isinstance(a, DocumentAttributeSticker)]
        options.update(action="document", force_document=True,
                       attributes=attrs or [DocumentAttributeSticker(alt="", stickerset=InputStickerSetEmpty())])
    return options


def _dm_parts(args: dict) -> list[dict]:
    if not all(isinstance(args.get(k), str) and args[k].strip() for k in ("user", "reason")):
        raise _DMError("missing_user_or_reason")
    text = args.get("text", "")
    forwards = args.get("forward_msg_ids", [])
    attachments = args.get("attachments", [])
    if not isinstance(text, str) or not all(isinstance(v, list) and len(v) <= 10 for v in (forwards, attachments)):
        raise _DMError("invalid_payload")
    parts = [{"type": "text"}] if text.strip() else []
    for mid in forwards:
        if type(mid) is not int or mid <= 0:
            raise _DMError("invalid_message_id")
        parts.append({"type": "forward", "source_msg_id": mid})
    for n, item in enumerate(attachments):
        if (not isinstance(item, dict) or set(item) - {"src", "kind", "caption"}
                or not isinstance(item.get("src"), str) or not item["src"].strip()
                or item.get("kind", "auto") not in _DM_KINDS or not isinstance(item.get("caption", ""), str)):
            raise _DMError("invalid_attachment")
        parts.append({"type": "attachment", "index": n, "src": item["src"].strip()})
    if not parts:
        raise _DMError("empty_payload")
    return parts


def _dm_receipt(delivered, failed, *, unanswered_turns=None, **facts):
    ids = [part["msg_id"] for part in delivered]
    status = ("partial" if failed else "sent") if ids else "failed"
    if status != "sent":
        set_call_ok(False)
        facts["error"] = failed[0]["error"]
    return json.dumps(dict(ok=status == "sent", status=status, dm_msg_id=ids[-1] if ids else 0, dm_msg_ids=ids,
                           delivered=delivered, failed=failed, unanswered_turns=unanswered_turns, **facts),
                      ensure_ascii=False)


_NON_DOWNLOADABLE_MEDIA_TYPES = frozenset((
    "MessageMediaEmpty", "MessageMediaWebPage", "MessageMediaGeo", "MessageMediaGeoLive",
    "MessageMediaContact", "MessageMediaVenue", "MessageMediaPoll", "MessageMediaDice",
    "MessageMediaGame", "MessageMediaUnsupported", "MessageMediaGiveaway",
    "MessageMediaGiveawayResults", "MessageMediaStory",
))


def _has_downloadable_media(msg) -> bool:
    if any(getattr(msg, k, None) for k in ("file", "photo", "document", "video", "sticker",
                                           "voice", "video_note", "gif", "audio")):
        return True
    media = getattr(msg, "media", None)
    return media is not None and type(media).__name__ not in _NON_DOWNLOADABLE_MEDIA_TYPES


def _message_revision(msg):
    return (getattr(msg, "edit_date", None), getattr(msg, "sender_id", None),
            getattr(getattr(msg, "document", None), "id", None),
            getattr(getattr(msg, "photo", None), "id", None))


async def _dm_policy(c, uid, username, root):
    """Refresh revocable permissions, including after downloads and slow visual checks."""
    if _PEER_FLOOD_UNTIL > time.time():
        raise _DMError("peer_flood_cooldown")
    dm = await c.db.get_chat(uid) or {}
    if dm.get("dm_opt_out"):
        raise _DMError("dm_opt_out")
    if await c.db.is_user_ignored(uid, username):
        raise _DMError("user_ignored")
    if not await c.db.dm_turn_active(uid, root):
        raise _DMError("reservation_revoked")
    source = await c.db.get_chat(c.chat_id) or {}
    return bool(c.chat.get("allow_nsfw") and source.get("allow_nsfw") and dm.get("allow_nsfw"))


async def execute_send_dm(executor: Any, args: dict[str, Any]) -> str:
    """One durable logical turn per target and group trigger. Only positive RPC IDs are deliveries."""
    c = executor.ctx
    cid = int(c.chat_id)
    try:
        if cid >= 0 or c.is_dm or getattr(c, "effective_origin_is_dm", False):
            raise _DMError("already_in_dm")
        if getattr(c, "is_shadow", False) or getattr(c, "_historical_shadow", False):
            raise _DMError("shadow_dry_run")
        if c.client is None or c.sender is None:
            raise _DMError("client_unavailable")
        if time.time() < _PEER_FLOOD_UNTIL:
            raise _DMError("peer_flood_cooldown")
        parts = _dm_parts(args)
        uid = await _member_id(executor, args["user"].strip())
        if (await c.db.get_chat(uid) or {}).get("dm_opt_out"):
            raise _DMError("dm_opt_out")
        turn_id = str(getattr(c, "turn_id", "") or "")
        # Foreground, its workers and replays can have different trace IDs for the same trigger.
        root = str(getattr(c, "root_key", "") or (f"{cid}:{c.msg_id}" if c.msg_id else turn_id))
        error, count = await c.db.reserve_dm_turn(uid, root, is_owner=uid == c.settings.owner_id)
        if error:
            return _dm_receipt([], [{"error": error}], unanswered_turns=count)
    except Exception as exc:
        return _dm_receipt([], [{"error": _failure(exc)}])

    try:
        member = await _verified_member(c, uid)
        me_id = (await c.client.get_me()).id
        if uid == me_id:
            raise _DMError("cannot_dm_self")
        if getattr(member, "bot", False):
            raise _DMError("target_is_bot")
        username = getattr(member, "username", "") or ""
        name = " ".join(filter(None, (getattr(member, "first_name", ""), getattr(member, "last_name", "")))) or str(uid)
    except (Exception, asyncio.CancelledError) as exc:
        count = await c.db.finalize_dm_turn(uid, root, "failed")
        if isinstance(exc, asyncio.CancelledError):
            raise
        return _dm_receipt([], [{"error": _failure(exc)}], unanswered_turns=count)

    delivered, failed, warnings = [], [], []
    group_id = uuid.uuid4().hex
    first_at = None
    uncertain = False
    stop = ""
    restricted = False

    async def checkpoint(part, value, text, source_mid, file_kind=""):
        nonlocal first_at
        if isinstance(value, dict):
            text = value.get("clean_text", value.get("text", text))
            value = value.get("msg_id")
        if getattr(value, "chat_id", uid) != uid:
            raise _DMError("unexpected_destination")
        mid = getattr(value, "id", value)
        if type(mid) is not int or mid <= 0 or any(p["msg_id"] == mid for p in delivered):
            raise _DMError("missing_delivery_id")
        now = time.time()
        delivered.append({**part, "msg_id": mid})
        if first_at is None:
            first_at = now
            invalidate_common_chats_cache(uid)
            if hasattr(c, "dm_sent_targets_in_turn"):
                c.dm_sent_targets_in_turn.add(uid)
            try:
                await ensure_dm_chat_provisioned(c.db, uid, title=name, username=username,
                                                 initiated_by_bot=True, source_chat_id=cid)
            except Exception as exc:
                warnings.append({"msg_id": mid, "provision": _failure(exc)})
        try:
            title = (c.chat or {}).get("title") or cid
            about = f"ЛС из группы «{title}» (chat_id={cid}), повод: {args['reason'][:200]}"
            if file_kind:  # the person may reply to this file, and then it has to be known what it is
                shown = (await c.db.get_message_by_id(cid, source_mid) or {}).get("media_desc") if source_mid else ""
                about = f"{part.get('src') or f'#{source_mid}'}{f': {shown[:400]}' if shown else ''} | {about}"
            await c.db.record_dm_part(
                uid, root, msg_id=mid, sent_at=now, turn_id=turn_id, requester_id=c.sender_id,
                source_chat_id=cid, source_msg_id=source_mid or c.msg_id, kind="dm_" + part["type"],
                delivery_group_id=group_id, sender_id=me_id, sender_name=getattr(c.settings, "bot_name", "Славик"),
                text=text, description=about, media_type=file_kind or "proactive_dm",
            )
        except Exception as exc:
            warnings.append({"msg_id": mid, "record": _failure(exc)})

    try:
        for part in parts:
            if stop or time.time() < _PEER_FLOOD_UNTIL:
                failed.append({**part, "error": stop or "peer_flood_cooldown", "attempted": False})
                continue
            sending = False
            try:
                allow = await _dm_policy(c, uid, username, root)
                if part["type"] == "text":
                    text = args["text"].strip()
                    sending = True
                    try:
                        receipts = await c.sender.send_burst(c.client, uid, text, burst_enabled=False,
                                                             allow_tg_links=True, is_dm=True, return_receipts=True)
                    except PartialSendError as exc:
                        for value in exc.receipts:
                            await checkpoint(part, value, text, 0)
                        raise exc.cause
                    for value in receipts or [None]:
                        await checkpoint(part, value, text, 0)
                elif part["type"] == "forward":
                    mid = part["source_msg_id"]
                    if restricted:
                        raise _DMError("noforwards")
                    msg = await _group_message(c, mid)
                    revision, kind = _message_revision(msg), ""
                    if _has_downloadable_media(msg):
                        media = await _message_media(c, msg)
                        kind = await _check_dm_media(c, uid, media, "auto", allow)
                        if revision != _message_revision(await _group_message(c, mid)):
                            raise _DMError("source_changed")
                        if not await _dm_policy(c, uid, username, root) and allow:
                            raise _DMError("media_policy_changed")
                    sending = True
                    result = await c.sender.run_action_safe(
                        uid, lambda: c.client.forward_messages(uid, mid, from_peer=cid),
                    )
                    if isinstance(result, (list, tuple)):
                        result = result[0] if len(result) == 1 else None
                    await checkpoint(part, result, getattr(msg, "raw_text", "") or "", mid, kind)
                else:
                    item = args["attachments"][part["index"]]
                    media = await _resolve_dm_media(executor, part["src"])
                    if media.source_mid and restricted:
                        raise _DMError("noforwards")
                    kind = await _check_dm_media(c, uid, media, item.get("kind", "auto"), allow)
                    part["kind"] = kind
                    caption = item.get("caption", "")
                    options = await _upload_options(media, kind, caption)
                    if media.source_mid:
                        await _group_message(c, media.source_mid)
                    if not await _dm_policy(c, uid, username, root) and allow:
                        raise _DMError("media_policy_changed")
                    file = io.BytesIO(media.data)
                    file.name = Path(media.name).name
                    sending = True
                    result = await c.sender.send_file_safe(c.client, uid, file, **options)
                    await checkpoint(part, result, caption, media.source_mid, kind)
            except asyncio.CancelledError:
                uncertain |= sending
                raise
            except Exception as exc:
                code = _failure(exc)
                known = (isinstance(exc, FloodCooldownActive)
                         or isinstance(exc, RPCError) and 0 < exc.code < 500
                         or code == "noforwards")
                unknown = sending and not known
                uncertain |= unknown
                failed.append({**part, "error": code, "attempted": sending, "uncertain": unknown})
                if isinstance(exc, ChatForwardsRestrictedError) or "CHAT_FORWARDS_RESTRICTED" in str(exc):
                    restricted = True
                if unknown or code in {"reservation_revoked", "peer_flood", "privacy_restricted", "user_blocked_bot", "send_forbidden",
                                       "dm_opt_out", "user_ignored"}:
                    stop = "not_attempted"
    finally:
        state = ("uncertain" if uncertain else "failed" if not delivered
                 else "partial" if failed or len(delivered) < len(parts) else "sent")
        try:
            count = await c.db.finalize_dm_turn(uid, root, state,
                                               first_msg_id=delivered[0]["msg_id"] if delivered else None,
                                               first_sent_at=first_at)
        except Exception as exc:
            warnings.append({"finalize": _failure(exc)})
            count = None
    facts = dict(target_user_id=uid, target_name=name, source_chat_id=cid, delivery_group_id=group_id,
                 unanswered_turns=count, uncertain=uncertain)
    if warnings:
        facts["storage_errors"] = warnings
    if delivered:
        record_call_effect("send_dm", {**facts, "dm_msg_id": delivered[-1]["msg_id"],
                                       "dm_msg_ids": [part["msg_id"] for part in delivered]})
    emit_event("proactive_dm_sent", chat_id=cid, user_id=uid, msg_id=c.msg_id, ok=bool(delivered) and not failed,
               data={"group": group_id, "state": state, "delivered": len(delivered), "failed": len(failed)})
    return _dm_receipt(delivered, failed, **facts)
