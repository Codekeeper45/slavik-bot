from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import random
import re
import tempfile
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Any, Optional, Sequence

from collections import OrderedDict, deque

from PIL import Image, ImageOps
from telethon import events, utils as tl_utils
from .forum_delivery import ForumClient as TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    ChatWriteForbiddenError,
    SessionPasswordNeededError,
    UserBannedInChannelError,
)
from telethon.tl.functions.messages import (
    GetStickerSetRequest,
    SendReactionRequest,
)
from telethon.tl.functions.updates import GetStateRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import (
    Channel,
    SendMessageCancelAction,
    UpdateChannelUserTyping,
    UpdateChatUserTyping,
    UpdateMessagePoll,
    UpdateMessagePollVote,
    UpdateMessageReactions,
    UpdateUserTyping,
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    InputStickerSetShortName,
    MessageMediaDice,
    MessageMediaDocument,
    MessageMediaPhoto,
    PeerChannel,
    ReactionEmoji,
    User,
)

from .art_pipeline import ArtPipeline
from .burst_sender import (
    AntiBanSender,
    FloodCooldownActive,
    PartialSendError,
    extract_candidate_msg_ids,
    extract_text_with_entity_urls,
    strip_quote_tags,
)
from .commands import CommandHandler
from .config import Settings
from .context_enrichment import (
    ContextEnrichmentEngine,
    extract_custom_emojis_hint,
    extract_poll_snapshot,
    extract_webpage_preview,
    format_dice_desc,
    format_poll_media_desc,
    has_real_reply,
    is_meaningful_edit,
    real_reply_to_msg_id,
)
from .db import Database, IngressReceipt
from .media_utils import download_best_visual, unwrap_story_media
from .diagnostics import DiagnosticsMonitor
from .pricing import estimate_usage_cost, evaluate_turn_anomalies, normalize_tool_signature
from .fish_voice import FishVoiceCatalog
from .games import ChatGameManager
from .llm import LLMClient, choose_adaptive_reasoning_effort
from .style_coach import (
    DEFAULT_CONTEXT_AI_CONDITION,
    DEFAULT_STYLE_COACH_INTENSITY,
    DEFAULT_STYLE_COACH_MODE,
    DEFAULT_STYLE_COACH_MODEL,
    build_style_coach_context,
    peak8_recent_replies,
    FACT_FOCUS,
    edit_draft,
    format_post_tool_director_note,
    format_style_coach_post_tool_echo,
    format_style_coach_tail_block,
    generate_style_coach_hint,
    polish_keeps_answer,
    should_skip_post_tool_style,
    should_skip_style_coach_trivial,
)
from .media_gate import MediaEgressGate, compute_dhash
from .memory import MemoryManager, format_history_lines, mark_other_topic_rows, name_match_score
from .memory_engine import AssociationEngine, MemoryEngine
from .prompt_assembler import _safe_display_name, assemble_chat_messages, attach_inline_images_to_messages
from .ref_engine import RefEngine
from . import visual_identity
from .persona import (
    DEFAULT_LORE,
    DEFAULT_PERSONAS,
    LEGACY_STOCK_PERSONA_HASHES,
    SELF_LORE,
    STOCK_SLAVIK_PERSONA_IDS,
    self_core_for,
    auto_photo_title_from_desc,
    build_dynamic_context_block,
    build_static_system_prompt,
    is_slavik_family_persona,
    without_bot_name,
)
from .quotas import QuotaManager
from .sandbox_repl import SandboxManager
from .skills_forge import SkillsForge
from .sticker_pack import SlavikStickerPackManager
from .living_engine import LivingEngine
from .telemetry import emit_event, get_bot_version, telemetry_scope
from .tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from .vector_memory import HybridVectorMemory

log = logging.getLogger("slavik.tg")
TZ_LOCAL = timezone(timedelta(hours=5))

MAX_TOOL_STEPS = 50
MAX_TURN_WALL_SEC = 900.0
MAX_AUDIO_BYTES = 4_000_000
MAX_IMAGE_BYTES = 10_000_000
AGENDA_STALE_SEC = 24 * 3600  # a follow-up that is >24h overdue (bot was offline) is dropped, not sent late
PROACTIVE_MIN_GAP_SEC = 2 * 3600  # at most one unsolicited agenda ping per chat per 2h
# Model sometimes echoes the history line format back ("[#123 14:02] Славик (ты): ...") — strip it
_ECHO_PREFIX_RE = re.compile(
    r"^\s*(?:\[#\d+[^\]]*\]\s*)*(?:Славик(?:\s*\(ты\))?|Slavik)(?:\s*\(@[\w]+\))?(?:\s*\[[^\]]+\])*\s*:\s*",
    re.I,
)

SLAVIK_CLEAN_STICKER_PACKS: list[tuple[str, str, int]] = [
    ("kittenkkittek", "котик мем реакция хайповый кот", 12),
    ("DopustimTakByCenab", "допустим так кот ирония", 8),
    ("Candibober42", "мем спокойный крутой звезда", 8),
    ("Chirpani_videomemes", "видеомем абсурд кринж звонок", 6),
    ("VikostVSpack", "важные переговоры сарказм ухмылка", 6),
    ("VmPXUAiW_by_stickers_stealer_bot", "череп кринж угар", 5),
    ("rnoNlDRsZbdJJmLf_by_stickers_stealer_bot", "милый спокойный уют", 5),
]




_FB_NEG_RE = re.compile(
    r"(?:\bзаткнись\b|\bотстань\b|\bотъебись\b|\bотвали\b|\bиди\s+нахуй\b|\bпош[её]л\s+нахуй\b|\bзаебал\w*\b|\bзадолбал\w*\b"
    r"|\bне\s+пизди\b|\bнапиздел\w*\b|\bпиздишь\b|\bне\s+пиши\b|\bбесишь\b|\bхватит\s+врать\b|\bвр[её]шь\b"
    r"|\bбред\s+нес[её]шь\b|\bнес[её]шь\s+чушь\b|\bтупишь\b|\bглючишь\b|\bсломался\b|\bсдох\b|\bдостал\w*\b)",
    re.I,
)
_FB_FUNNY_RE = re.compile(
    r"(?:аха+х+|хаха+|хпха+|ржу|орнул|угар|😂|🤣|😁|💀)",
    re.I,
)
_FB_POS_RE = re.compile(
    r"(?:\bшедевр\b|\bреально\s+умный\b|\bлучшее\b|\bкрасав\w*\b|\bспасиб\w*\b|\bспс\b|\bимба\b|\bкайф\b|\bмне\s+нравится\b|🔥|❤|👍)",
    re.I,
)


def _classify_feedback_sentiment(text: str, default: str = "engaged") -> str:
    """Observability-only text sentiment for chat_feedback (never restricts bot replies!)."""
    s = (text or "").strip()
    if not s:
        return default
    if _FB_NEG_RE.search(s):
        return "negative"
    if _FB_POS_RE.search(s):
        return "positive"
    if _FB_FUNNY_RE.search(s):
        return "funny"
    return default


def _is_silent_token(text):
    import unicodedata
    token = "".join(c for c in text or "" if unicodedata.category(c) != "Cf" and c not in "\ufe0f\ufe0e\u034f")
    return bool(re.fullmatch(r"\s*\[?\s*SILENT\s*\]?\s*\.?\s*", token, flags=re.I))


def _permissions_allow_send(permissions: Any, chat_entity: Any = None) -> Optional[bool]:
    """Evaluate real Telethon ParticipantPermissions (+ optional chat default_banned_rights)."""
    if permissions is None:
        return None
    if getattr(permissions, "is_creator", False) or getattr(permissions, "is_admin", False):
        if getattr(chat_entity, "broadcast", False):
            return bool(getattr(permissions, "post_messages", False))
        return True
    if getattr(permissions, "has_left", False):
        return False
    participant = getattr(permissions, "participant", None)
    br = getattr(participant, "banned_rights", None)
    if getattr(permissions, "is_banned", False) or br is not None:
        if br is not None and (
            getattr(br, "send_messages", False)
            or getattr(br, "send_plain", False)
            or getattr(br, "view_messages", False)
        ):
            until = getattr(br, "until_date", None)
            if until is not None:
                ts = until.timestamp() if hasattr(until, "timestamp") else float(until)
                if not (ts > 0 and ts <= time.time()):
                    return False
            else:
                return False
    dbr = getattr(chat_entity, "default_banned_rights", None)
    if dbr is not None and (getattr(dbr, "send_messages", False) or getattr(dbr, "send_plain", False)):
        return False
    if getattr(permissions, "has_default_permissions", False) or getattr(permissions, "is_banned", False):
        return True
    return None


def _track_turn(fn):
    from functools import wraps

    @wraps(fn)
    async def tracked(self, *args, **kwargs):
        if getattr(self, "_draining", False):
            return
        active = self.__dict__.setdefault("_turn_tasks", set())
        task = asyncio.current_task()
        active.add(task)
        try:
            return await fn(self, *args, **kwargs)
        finally:
            active.discard(task)
    return tracked


def _scope_turn(fn):
    from functools import wraps
    from inspect import signature

    params = signature(fn)

    @wraps(fn)
    async def tracked(self, *args, **kwargs):
        from . import flight
        from .llm import ihkdev_safety_scope
        from .telemetry import current_scope
        bound = params.bind(self, *args, **kwargs).arguments
        cid, mid = bound["chat_id"], bound["msg_id"]
        incoming = current_scope()
        tid = incoming["turn_id"] if incoming["chat_id"] == cid and incoming["msg_id"] == mid else ""
        self._active_turns_count = getattr(self, "_active_turns_count", 0) + 1
        try:
            with (
                telemetry_scope(turn_id=tid or uuid.uuid4().hex[:16], chat_id=cid,
                                user_id=int(bound["sender_id"] or 0), msg_id=mid),
                ihkdev_safety_scope(allow_nsfw=bool(bound["chat"].get("allow_nsfw")), chat_id=cid),
                flight.bind(self.db, bound.get("thread_id", 0)),
            ):
                return await fn(self, *args, **kwargs)
        finally:
            self._active_turns_count -= 1
            self._last_turn_activity_ts = time.monotonic()
    return tracked




__all__ = [
    'AGENDA_STALE_SEC',
    'AntiBanSender',
    'Any',
    'ArtPipeline',
    'AssociationEngine',
    'Channel',
    'ChannelPrivateError',
    'ChatGameManager',
    'ChatWriteForbiddenError',
    'CommandHandler',
    'ContextEnrichmentEngine',
    'DEFAULT_CONTEXT_AI_CONDITION',
    'DEFAULT_LORE',
    'DEFAULT_PERSONAS',
    'DEFAULT_STYLE_COACH_INTENSITY',
    'DEFAULT_STYLE_COACH_MODE',
    'DEFAULT_STYLE_COACH_MODEL',
    'Database',
    'DiagnosticsMonitor',
    'DocumentAttributeAnimated',
    'DocumentAttributeAudio',
    'DocumentAttributeFilename',
    'DocumentAttributeSticker',
    'DocumentAttributeVideo',
    'FACT_FOCUS',
    'FishVoiceCatalog',
    'FloodCooldownActive',
    'GetFullUserRequest',
    'GetStateRequest',
    'GetStickerSetRequest',
    'HybridVectorMemory',
    'Image',
    'ImageOps',
    'IngressReceipt',
    'InputStickerSetShortName',
    'LEGACY_STOCK_PERSONA_HASHES',
    'LLMClient',
    'LivingEngine',
    'MAX_AUDIO_BYTES',
    'MAX_IMAGE_BYTES',
    'MAX_TOOL_STEPS',
    'MAX_TURN_WALL_SEC',
    'MediaEgressGate',
    'MemoryEngine',
    'MemoryManager',
    'MessageMediaDice',
    'MessageMediaDocument',
    'MessageMediaPhoto',
    'Optional',
    'OrderedDict',
    'PROACTIVE_MIN_GAP_SEC',
    'PartialSendError',
    'Path',
    'PeerChannel',
    'QuotaManager',
    'ReactionEmoji',
    'RefEngine',
    'SELF_LORE',
    'SLAVIK_CLEAN_STICKER_PACKS',
    'STOCK_SLAVIK_PERSONA_IDS',
    'SandboxManager',
    'SendMessageCancelAction',
    'SendReactionRequest',
    'Sequence',
    'SessionPasswordNeededError',
    'Settings',
    'SkillsForge',
    'SlavikStickerPackManager',
    'TOOL_SCHEMAS',
    'TZ_LOCAL',
    'TelegramClient',
    'ToolContext',
    'ToolExecutor',
    'UpdateChannelUserTyping',
    'UpdateChatUserTyping',
    'UpdateMessagePoll',
    'UpdateMessagePollVote',
    'UpdateMessageReactions',
    'UpdateUserTyping',
    'User',
    'UserBannedInChannelError',
    '_ECHO_PREFIX_RE',
    '_FB_FUNNY_RE',
    '_FB_NEG_RE',
    '_FB_POS_RE',
    '_classify_feedback_sentiment',
    '_is_silent_token',
    '_permissions_allow_send',
    '_safe_display_name',
    '_scope_turn',
    '_track_turn',
    'assemble_chat_messages',
    'asyncio',
    'attach_inline_images_to_messages',
    'auto_photo_title_from_desc',
    'base64',
    'build_dynamic_context_block',
    'build_static_system_prompt',
    'build_style_coach_context',
    'choose_adaptive_reasoning_effort',
    'compute_dhash',
    'datetime',
    'deque',
    'download_best_visual',
    'edit_draft',
    'emit_event',
    'estimate_usage_cost',
    'evaluate_turn_anomalies',
    'events',
    'extract_candidate_msg_ids',
    'extract_custom_emojis_hint',
    'extract_poll_snapshot',
    'extract_text_with_entity_urls',
    'extract_webpage_preview',
    'format_dice_desc',
    'format_history_lines',
    'format_poll_media_desc',
    'format_post_tool_director_note',
    'format_style_coach_post_tool_echo',
    'format_style_coach_tail_block',
    'generate_style_coach_hint',
    'get_bot_version',
    'has_real_reply',
    'hashlib',
    'io',
    'is_meaningful_edit',
    'is_slavik_family_persona',
    'json',
    'log',
    'logging',
    'mark_other_topic_rows',
    'name_match_score',
    'normalize_tool_signature',
    'peak8_recent_replies',
    'polish_keeps_answer',
    'random',
    're',
    'real_reply_to_msg_id',
    'self_core_for',
    'should_skip_post_tool_style',
    'should_skip_style_coach_trivial',
    'strip_quote_tags',
    'telemetry_scope',
    'tempfile',
    'time',
    'timedelta',
    'timezone',
    'tl_utils',
    'unwrap_story_media',
    'uuid',
    'visual_identity',
    'without_bot_name',
]
