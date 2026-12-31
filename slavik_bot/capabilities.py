"""Unified Capability Registry for Slavik (v38.0).

Single source of truth describing effects, parallel-safety, side-effect update barriers,
and transport availability across BOTH direct LLM tool calls and Python REPL RPC calls.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class CapabilitySpec:
    name: str
    effects: frozenset[str]          # read | mutate | send | external_llm | local
    parallel_safe: bool = False      # safe to run concurrently via asyncio.gather in api.batch([...])
    check_turn_updates: bool = False # poll mid-turn user refinements before external side-effects
    transports: frozenset[str] = frozenset({"llm", "python"})
    quota_kind: str = ""             # web | art | media | llm | vision | semantic | ""
    owner_only: bool = False


_SPECS: tuple[CapabilitySpec, ...] = (
    # Pure read-only search, history, memory & analytics (parallel-safe in api.batch!)
    CapabilitySpec("chat_search", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("chat_recent", frozenset({"read"}), parallel_safe=True, transports=frozenset({"python"})),
    CapabilitySpec("chat_context", frozenset({"read"}), parallel_safe=True, transports=frozenset({"python"})),
    CapabilitySpec("chat_read_context", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("chat_read_history", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("chat_sql", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("chat_topics", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("chat_analytics", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("count_mentions", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("chat_semantic_search", frozenset({"read"}), parallel_safe=True, quota_kind="semantic"),
    CapabilitySpec("hybrid_search", frozenset({"read"}), parallel_safe=True, quota_kind="semantic"),
    CapabilitySpec("get_chat_digest", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("get_dossier", frozenset({"read"}), parallel_safe=True, transports=frozenset({"python"})),
    CapabilitySpec("dossier", frozenset({"read", "mutate"}), parallel_safe=False),
    CapabilitySpec("recall", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("search_memory", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("list_media", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("list_saved_media", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("list_chat_sticker_packs", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("get_tool_result", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("toster_archive_query", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("web_search", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("web_image_search", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("reverse_image_search", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("web_extract", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("fetch_url", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("pinterest_search", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("pinterest_board", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("video_search", frozenset({"read"}), parallel_safe=True, quota_kind="web"),
    CapabilitySpec("identify_audio", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("youtube_find_windows", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("look", frozenset({"read", "local"}), parallel_safe=True, transports=frozenset({"python"})),
    CapabilitySpec("observe", frozenset({"read", "local"}), parallel_safe=True, transports=frozenset({"python"})),
    CapabilitySpec("inspect_image", frozenset({"read", "external_llm"}), parallel_safe=True, quota_kind="vision"),
    CapabilitySpec("web_inspect_image", frozenset({"read", "external_llm"}), parallel_safe=True, quota_kind="vision"),
    CapabilitySpec("inspect_video", frozenset({"read", "external_llm"}), parallel_safe=False, quota_kind="vision"),
    CapabilitySpec("style_consult", frozenset({"read", "external_llm"}), parallel_safe=True, quota_kind="llm"),
    CapabilitySpec("shift_state", frozenset({"mutate", "local"}), parallel_safe=False, transports=frozenset({"llm"})),
    CapabilitySpec("llm", frozenset({"read", "external_llm"}), parallel_safe=True, quota_kind="llm"),
    # File / art generation (resource-heavy / quota-mutating -> ordered unless specialized batch)
    CapabilitySpec("download_chat_media", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("list_avatars", frozenset({"read"}), parallel_safe=True, transports=frozenset({"python"})),
    CapabilitySpec("download_avatars", frozenset({"read"}), parallel_safe=True, transports=frozenset({"python"})),
    CapabilitySpec("make_ref_board", frozenset({"local"}), parallel_safe=False, transports=frozenset({"python"})),
    CapabilitySpec("download_avatar", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("fetch_file", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("download_file", frozenset({"read"}), parallel_safe=True),
    CapabilitySpec("generate_art_to_file", frozenset({"mutate", "external_llm"}), parallel_safe=False, quota_kind="art"),
    CapabilitySpec("generate_arts_to_files", frozenset({"mutate", "external_llm"}), parallel_safe=False, quota_kind="art"),
    CapabilitySpec("render_html_to_png", frozenset({"local"}), parallel_safe=False),
    # Mutating / external side-effect capabilities (STRICTLY ordered + turn-update barrier!)
    CapabilitySpec("send_message", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("reply_to_message", frozenset({"send"}), check_turn_updates=True),
    CapabilitySpec("send_quote", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_photo", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_album", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_file", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_video", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_voice", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_sticker", frozenset({"send"}), check_turn_updates=True),
    CapabilitySpec("send_sticker_file", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_web_image", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_saved_media", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_poll", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("send_dice", frozenset({"send"}), check_turn_updates=True, quota_kind="media"),
    CapabilitySpec("edit_my_message", frozenset({"mutate", "send"}), check_turn_updates=True),
    CapabilitySpec("delete_my_message", frozenset({"mutate", "send"}), check_turn_updates=True),
    CapabilitySpec("react", frozenset({"mutate", "send"}), check_turn_updates=True),
    CapabilitySpec("click_bot_button", frozenset({"mutate", "send"}), check_turn_updates=True),
    CapabilitySpec("save_media", frozenset({"mutate"}), parallel_safe=False),
    CapabilitySpec("manage_operational_skill", frozenset({"mutate"}), transports=frozenset({"llm"})),
    CapabilitySpec("save_memory", frozenset({"mutate"}), parallel_safe=False),
    CapabilitySpec("remember_user", frozenset({"mutate"}), parallel_safe=False),
    CapabilitySpec("propose_skill", frozenset({"mutate"}), parallel_safe=False),
    # Explicitly forbidden from Python sandbox
    CapabilitySpec("manage_self_settings", frozenset({"mutate"}), transports=frozenset({"llm"}), owner_only=True),
)

CAPABILITY_REGISTRY: dict[str, CapabilitySpec] = {s.name: s for s in _SPECS}


def resolve_capability(method: str) -> Optional[CapabilitySpec]:
    return CAPABILITY_REGISTRY.get(str(method or "").strip())


def is_parallel_safe_rpc(method: str, args: Optional[dict[str, Any]] = None) -> bool:
    """True when an RPC call inside `api.batch([...])` is pure read-only and safe to run concurrently."""
    m = str(method or "").strip()
    if m == "dossier":
        act = str((args or {}).get("action") or "read").strip().lower()
        return act in ("read", "list")
    spec = CAPABILITY_REGISTRY.get(m)
    return bool(spec and spec.parallel_safe)


def requires_turn_update_check(method: str, args: Optional[dict[str, Any]] = None) -> bool:
    """True when an RPC call has external Telegram side-effects and must poll `ctx.updates` first."""
    m = str(method or "").strip()
    if m.startswith("send_"):
        return True
    spec = CAPABILITY_REGISTRY.get(m)
    return bool(spec and spec.check_turn_updates)


def list_python_capabilities() -> list[str]:
    return sorted(s.name for s in _SPECS if "python" in s.transports)
