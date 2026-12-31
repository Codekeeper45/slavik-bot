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


def _in_active_hours(spec: str) -> bool:
    """Return True if local time (UTC+5) is inside 'HH-HH' or 'HH:MM-HH:MM' window (supports overnight like 12-02)."""
    s = (spec or "").strip()
    if not s or "-" not in s:
        return True
    try:
        a, b = s.split("-", 1)

        def _parse_hm(tok: str) -> tuple[int, int]:
            parts = tok.strip().split(":")
            if len(parts) == 1:
                h, m = int(parts[0]), 0
            elif len(parts) == 2:
                h, m = int(parts[0]), int(parts[1])
            else:
                raise ValueError("bad time token")
            if not (0 <= h <= 24 and 0 <= m <= 59) or (h == 24 and m != 0):
                raise ValueError("time out of range")
            return h, m

        ah, am = _parse_hm(a)
        bh, bm = _parse_hm(b)
        now = datetime.now(TZ_LOCAL)
        cur = now.hour * 60 + now.minute
        start = ah * 60 + am
        end = bh * 60 + bm
        if end == 0 and start > 0:
            end = 24 * 60
        if start <= end:
            return start <= cur <= end
        return cur >= start or cur <= end
    except Exception:
        return True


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


class SlavikUserbot:
    def __init__(self, settings: Settings, db: Database, llm: LLMClient):
        self.settings = settings
        self.db = db
        self.llm = llm
        if hasattr(self.llm, "set_usage_callback"):
            self.llm.set_usage_callback(self._on_llm_usage)
        if hasattr(self.llm, "set_helper_callback"):
            self.llm.set_helper_callback(self._on_helper_state)
        self.vec_mem = HybridVectorMemory(db, llm, enable_micro_batch=True, batch_delay_sec=30.0)
        self.memory_engine = MemoryEngine(db, vec_mem=self.vec_mem)
        setattr(db, "memory_engine", self.memory_engine)
        self.associations = AssociationEngine()
        from .personality_engine import MemeLifecycleTracker, OpenLoopCallbackTracker
        self.meme_tracker = MemeLifecycleTracker()
        self.loop_tracker = OpenLoopCallbackTracker()
        self.ref_engine = RefEngine(db, llm, self.memory_engine)
        self.memory = MemoryManager(db, llm, vec_mem=self.vec_mem, memory_engine=self.memory_engine)
        from .memory_engine.outcome_window import OutcomeWindow
        self.outcome_window = OutcomeWindow(self.memory_engine, self.memory)
        self.quotas = QuotaManager(db, settings.owner_id)
        self.sender = AntiBanSender(
            max_msgs_per_min=settings.global_max_msgs_per_min,
            min_cross_chat_gap_sec=settings.min_cross_chat_gap_sec,
        )
        self.media_gate = MediaEgressGate(db, llm)
        self.enrichment = ContextEnrichmentEngine(db, llm, settings)
        self.games = ChatGameManager(db, llm)
        from .clocktower.tg_bridge import bind_bot_game_runtime
        bind_bot_game_runtime(self)
        self.skills_forge = SkillsForge(db, Path(__file__).resolve().parent.parent / "skills", llm=llm)
        self.sticker_pack = SlavikStickerPackManager(db)
        from .stream_moments import StreamMoments
        from .music_studio import MusicStudio
        from .tool_domains.browser_agent import BrowserAgentManager
        from .background_tasks import BackgroundTaskManager
        from .operation_registry import OperationRegistry

        self.ops = OperationRegistry()
        self.db.operation_registry = self.ops
        self._recent_ingress: OrderedDict[tuple[int, int, int], deque[IngressReceipt]] = OrderedDict()
        self.db.recent_ingress = self._recent_ingress
        self.stream_moments = StreamMoments(settings, db, llm)
        self.music = MusicStudio(settings, db, llm)
        self.browser_agent = BrowserAgentManager(self)
        self.bg_tasks = BackgroundTaskManager(self)
        self.diag = DiagnosticsMonitor(db, settings.owner_id)
        self.art = ArtPipeline(
            settings, db, llm, self.sender,
            media_gate=self.media_gate, sticker_pack=self.sticker_pack, vec_mem=self.vec_mem, quotas=self.quotas,
            memory_engine=self.memory_engine, ops=self.ops,
        )
        self.fish = FishVoiceCatalog(settings.fish_audio_api_key)
        self.sandbox = SandboxManager(settings.db_path.parent, Path(__file__).resolve().parent / "sandbox_worker.py")
        self.bg_tasks.governor = self.sandbox.governor
        self.living = LivingEngine(
            db, llm, settings.db_path.parent, settings.default_aux_model,
            tavily_api_key=settings.tavily_api_key,
        )
        self.started_at = time.time()
        self.commands = CommandHandler(
            db,
            llm,
            self.memory,
            self.quotas,
            self.sender,
            self.art,
            self.fish,
            settings,
            self.started_at,
            on_chat_enabled=self._on_chat_enabled_cb,
            games=self.games,
            media_gate=self.media_gate,
            sticker_pack=self.sticker_pack,
        )

        self.client: Optional[TelegramClient] = None
        self.me: Optional[User] = None
        self.connected = False
        self.authorized = False
        self._auth_phone_hash: Optional[str] = None
        self._auth_phone: Optional[str] = None
        self._chat_locks: dict[int, asyncio.Lock] = {}
        # (chat_id, sender_id) -> (cmd_msg_id, raw_cmd_lower, mono_ts) for mutually exclusive burst/command routing
        self._last_cmd_handled: dict[tuple[int, int], tuple[int, str, float]] = {}
        self._active_turns_count: int = 0
        self._last_turn_activity_ts: float = time.monotonic()
        self._pending_sleep_chats: set[int] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        # Turns in flight per person: (chat_id, user_id) -> {"ids": message ids holding a turn, "dropped": int}
        self._user_inflight: dict[tuple[int, int], dict[str, Any]] = {}
        # Messages one answer already covered as part of a series: (chat_id, msg_id) -> {"turn", "done", "ts"}
        self._series_cover: dict[tuple[int, int], dict[str, Any]] = {}
        # Active Telegram typing pings: (chat_id, user_id) -> (monotonic_ts, is_typing)
        self._typing_state: dict[tuple[int, int], tuple[float, bool]] = {}
        # Telegram media album coalescing buffer: (chat_id, grouped_id) -> {"items": [...]}
        self._album_buf: dict[tuple[int, int], dict[str, Any]] = {}
        # Incoming message de-dup against Telethon reconnect replays
        self._seen_msg_ids: "OrderedDict[tuple[int, int], float]" = OrderedDict()
        # Reaction de-dup: UpdateMessageReactions re-sends the whole recent list on every change
        self._seen_reactions: "OrderedDict[tuple[int, int, int, str], float]" = OrderedDict()
        self._last_proactive: dict[int, float] = {}
        from .marinara_craft import LoreTimingTracker, ProactivePacingTracker
        self.proactive_pacing = ProactivePacingTracker()
        # Reference lore is only sticky: people may ask about the same show for an hour. The cooldown is for stories about himself.
        self._lore_timing = LoreTimingTracker(sticky_turns=2, cooldown_turns=0)
        self._self_lore_timing = LoreTimingTracker(sticky_turns=2, cooldown_turns=5)
        self._last_ctx_decision_ts: dict[int, float] = {}
        self._ctx_decision_inflight: set[int] = set()
        # Maps (chat_id, msg_id) -> trigger kind ('direct' | 'spontaneous' | 'context_ai')
        self._trigger_kinds: "OrderedDict[tuple[int, int], str]" = OrderedDict()
        # Maps (chat_id, msg_id) -> {"reason", "decision_score", "decision_threshold", "decision_log_id"}
        self._trigger_meta: "OrderedDict[tuple[int, int], dict[str, Any]]" = OrderedDict()
        # Maps (chat_id, bot_msg_id) -> {"turn_id", "trigger_kind", "ts", "trigger_msg_id", "thread_id"}
        self._recent_bot_turns: "OrderedDict[tuple[int, int], dict[str, Any]]" = OrderedDict()
        # (chat_id, sender_id, thread_id, reply_to_id, media_sig) -> [(normalized text, msg_id, ts)]
        self._recent_trigger_texts: "OrderedDict[tuple[int, int, int, int, str], list[tuple[str, int, float]]]" = OrderedDict()
        self._last_initiative_check_ts: float = 0.0
        # Maps (chat_id, thread_id) -> latest autonomous ('context_ai'|'spontaneous') turn for 180s follow-up correlation
        self._latest_autonomous_by_chat: dict[tuple[int, int], dict[str, Any]] = {}
        self._last_gallery_ts: dict[int, float] = {}
        self._msg_since_compress: dict[int, int] = {}
        self._last_sleep_day: str = ''
        self._sleep_days_mem: dict[int, str] = {}
        self._sleep_inflight: set[tuple[int, str]] = set()
        self._kick_alerted: set[int] = set()
        # chat_id -> unix ts until which Telegram forbids Slavik to write (mute/restriction); turns are skipped meanwhile
        self._write_blocked_until: dict[int, float] = {}
        self._gallery_dir = settings.db_path.parent / "media_vault"
        self._gallery_dir.mkdir(parents=True, exist_ok=True)

    def _on_chat_enabled_cb(self, cid: int) -> None:
        self._kick_alerted.discard(int(cid))
        self._write_blocked_until.pop(int(cid), None)
        self._spawn_bg(self.db.set_setting(f"write_blocked_until:{int(cid)}", ""))
        emit_event("state_change", chat_id=int(cid), state={"enabled": True})
        self._spawn_bg(self.backfill_chat_history(int(cid), limit=150))
        self._spawn_bg(self.heal_recent_history(int(cid)))
        try:
            from .chat_learner import maybe_auto_onboard_chat
            self._spawn_bg(maybe_auto_onboard_chat(self, int(cid), delay_sec=15.0), name=f"onboard_{cid}")
        except Exception:
            pass

    def _spawn_bg(self, coro, *, name: Optional[str] = None) -> None:
        task = asyncio.create_task(coro, name=name) if name else asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done_cb(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            try:
                exc = t.exception()
            except Exception:
                return
            if exc is not None:
                log.warning("Background task %s failed: %s: %s", t.get_name(), type(exc).__name__, exc)

        task.add_done_callback(_done_cb)

    async def _repeat_request_note(
        self,
        chat_id: int,
        sender_id: int,
        msg_id: int,
        text: str,
        *,
        thread_id: int = 0,
        reply_to_id: int = 0,
        media_sig: str = "",
    ) -> str:
        """Same person sent the same text in the same reply/topic/media context while an earlier turn was already on it.
        Returns a factual note for the turn (what the earlier turn sent or started) and leaves the decision to Slavik."""
        norm = re.sub(r"\s+", " ", str(text or "")).strip().lower()
        if len(norm) < 6:
            return ""
        now = time.time()
        key = (int(chat_id), int(sender_id), int(thread_id or 0), int(reply_to_id or 0), str(media_sig or "")[:64])
        hist = [h for h in self._recent_trigger_texts.get(key, []) if now - h[2] < 900.0]
        prev = next((h for h in reversed(hist) if h[0] == norm and h[1] != int(msg_id)), None)
        hist.append((norm, int(msg_id), now))
        self._recent_trigger_texts[key] = hist[-8:]
        if isinstance(self._recent_trigger_texts, OrderedDict):
            self._recent_trigger_texts.move_to_end(key)
            while len(self._recent_trigger_texts) > 256:
                self._recent_trigger_texts.popitem(last=False)
        else:
            while len(self._recent_trigger_texts) > 256:
                self._recent_trigger_texts.pop(next(iter(self._recent_trigger_texts)), None)
        if prev is None:
            return ""
        sent = sorted(mid for (cid, mid), info in list(self._recent_bot_turns.items())
                      if cid == int(chat_id) and int(info.get("trigger_msg_id") or 0) == prev[1])
        briefs: list[str] = []
        for mid in sent[:5]:
            row = await self.db.get_message_by_id(chat_id, int(mid))
            if row:
                body = str(row.get("text") or "").replace("\n", " ").strip()[:90]
                if not body and row.get("media_desc"):
                    body = str(row.get("media_desc") or "").replace("\n", " ").strip()[:90]
                kind = f"[{row.get('media_type')}] " if row.get("media_type") else ""
                briefs.append(f"#{mid} {kind}{body}".strip())
        active_jobs = self.art.get_active_jobs(chat_id) if hasattr(self, "art") and hasattr(self.art, "get_active_jobs") else []
        job_note = ""
        if active_jobs:
            job_note = f" Сейчас в фоне уже идут арт-задания ({len(active_jobs)} шт.)."
        done = ("Тот ход уже отправил: " + "; ".join(briefs) + ".") if briefs else "Тот ход в чат пока ничего не отправил."
        return (
            f"Факт контекста: сообщение #{msg_id} дословно повторяет #{prev[1]} того же человека ({int(now - prev[2])} с назад). "
            f"{done}{job_note} Тут сам реши по ситуации, нужно ли дополнить, продолжить или ответить коротко."
        )

    def _chat_lock(self, chat_id: int) -> asyncio.Lock:
        if chat_id not in self._chat_locks:
            self._chat_locks[chat_id] = asyncio.Lock()
        return self._chat_locks[chat_id]

    async def finalize_completed_work(self, **kwargs: Any) -> str:
        """Slavik's own finishing turn over completed background work (analysis_job, background_task, browser_agent)."""
        from .background_tasks import slavik_finalize_work_reply

        return await slavik_finalize_work_reply(self, **kwargs)

    # A series: people often say one thing in several messages. Right before the main request Slavik is shown what the
    # same person wrote after the message he is answering, and his one answer (or silence) covers all of it: the turns
    # queued for those messages do not run. No waiting is added anywhere.
    SERIES_MAX_MSGS = 6
    SERIES_WINDOW_SEC = 600.0

    def _remember_ingress(self, receipt: IngressReceipt) -> None:
        if not receipt.inserted or not receipt.msg_seq or (
            receipt.previous_msg_id and receipt.gap_sec is None
        ):
            return
        key = (receipt.chat_id, receipt.thread_id, receipt.sender_id)
        ring = self._recent_ingress.setdefault(key, deque(maxlen=64))
        ring.append(receipt)
        self._recent_ingress.move_to_end(key)
        while len(self._recent_ingress) > 1024:
            self._recent_ingress.popitem(last=False)

    def ingress_series_facts(self, chat_id: int, thread_id: int, sender_id: int, msg_id: int = 0) -> dict[str, Any]:
        """Only observed messages through the trigger, including non-triggering ones."""
        ring = self._recent_ingress.get((chat_id, thread_id, sender_id), ())
        rows = sorted((r for r in ring if not msg_id or r.msg_id <= msg_id), key=lambda r: r.msg_seq)
        if not rows or (msg_id and rows[-1].msg_id != msg_id):
            return {}
        start = len(rows) - 1
        while start and rows[start].message_ts - rows[start - 1].message_ts <= self.SERIES_WINDOW_SEC:
            start -= 1
        first = rows[start]
        truncated = start == 0 and len(rows) == getattr(ring, "maxlen", None) and (
            first.gap_sec is not None and first.gap_sec <= self.SERIES_WINDOW_SEC
        )
        return {"msg_ids": [r.msg_id for r in rows[start:]], "msg_seq": rows[-1].msg_seq,
                "gap_before_series_sec": None if truncated else first.gap_sec, "truncated": truncated}

    def _series_map(self) -> dict[tuple[int, int], dict[str, Any]]:
        return self.__dict__.setdefault("_series_cover", {})

    def _live_inflight(self, chat_id: int, st_inf: dict[str, Any]) -> int:
        """Turns this person really still holds: a message already taken into another turn's series holds none."""
        return sum(1 for mid in st_inf.get("ids") or () if (int(chat_id), int(mid)) not in self._series_map())

    def _series_answered(self, chat_id: int, msg_id: int) -> bool:
        ent = self._series_map().get((int(chat_id), int(msg_id)))
        return bool(ent and ent.get("done"))

    def _record_typing_update(self, upd: Any) -> None:
        """Track live Telegram typing pings so short/split multi-message bursts coalesce cleanly."""
        cid = 0
        uid = 0
        if isinstance(upd, UpdateUserTyping):
            uid = int(getattr(upd, "user_id", 0) or 0)
            cid = uid
        elif isinstance(upd, UpdateChatUserTyping):
            raw_cid = int(getattr(upd, "chat_id", 0) or 0)
            cid = -raw_cid if raw_cid > 0 else raw_cid
            uid = int(getattr(getattr(upd, "from_id", None), "user_id", 0) or 0)
        elif isinstance(upd, UpdateChannelUserTyping):
            raw_ch = int(getattr(upd, "channel_id", 0) or 0)
            cid = int(f"-100{raw_ch}") if raw_ch > 0 else raw_ch
            uid = int(getattr(getattr(upd, "from_id", None), "user_id", 0) or 0)
        if not cid or not uid:
            return
        act = getattr(upd, "action", None)
        is_typing = not isinstance(act, SendMessageCancelAction)
        ts_map = getattr(self, "_typing_state", None)
        if ts_map is None:
            ts_map = self._typing_state = {}
        if len(ts_map) > 512:
            cutoff = time.monotonic() - 30.0
            for k in [k for k, (t_v, _) in ts_map.items() if t_v < cutoff]:
                ts_map.pop(k, None)
        ts_map[(cid, uid)] = (time.monotonic(), is_typing)

    def _is_sender_actively_typing(self, chat_id: int, sender_id: int, *, max_age_sec: float = 4.5) -> bool:
        ts_map = getattr(self, "_typing_state", None)
        if not ts_map or not sender_id:
            return False
        rec = ts_map.get((int(chat_id), int(sender_id)))
        if not rec:
            return False
        t_v, is_t = rec
        return bool(is_t and (time.monotonic() - t_v) <= max_age_sec)

    async def _wait_for_burst_completion(
        self,
        chat_id: int,
        sender_id: int,
        msg_id: int,
        text: str,
        *,
        has_media: bool = False,
        thread_id: int = 0,
    ) -> int:
        """Brief typing-aware coalesce wait before acquiring the chat lock for rapid multi-message bursts.

        Triggers ONLY on objective physical signals:
        - sender is actively typing right now (live Telegram typing ping <= 4.5s), OR
        - ultra-short unfinished text fragment (<= 14 chars without '?'/'!' and no media, or trailing '...' / ',').
        Returns waited ms (0ms for normal complete messages when sender is not typing).
        """
        if not sender_id or getattr(self, "_historical_shadow", False):
            return 0
        clean = (text or "").strip()
        short_frag = bool(
            (not has_media)
            and (
                (0 < len(clean) <= 14 and not clean.endswith(("?", "!")))
                or clean.endswith(("...", "…", ","))
            )
        )
        actively_typing = self._is_sender_actively_typing(chat_id, sender_id)
        if not actively_typing and not short_frag:
            return 0

        t0 = time.monotonic()
        soft_cap = 2.4 if actively_typing else 1.0
        hard_cap = 3.6
        last_seen_id = int(msg_id)
        while True:
            elapsed = time.monotonic() - t0
            if elapsed >= hard_cap:
                break
            cur_typing = self._is_sender_actively_typing(chat_id, sender_id)
            if cur_typing:
                soft_cap = max(soft_cap, min(hard_cap, elapsed + 1.1))
            if elapsed >= soft_cap and not cur_typing:
                break
            await asyncio.sleep(0.25)
            # Check if a follow-up from the same sender already landed in DB (bounded so SQLite never breaches hard_cap)
            if self.db is not None and hasattr(self.db, "get_messages_since"):
                try:
                    newer = await asyncio.wait_for(
                        self.db.get_messages_since(chat_id, last_seen_id, limit=8),
                        timeout=0.35,
                    )
                    same = [
                        r for r in newer
                        if not r.get("is_bot")
                        and int(r.get("sender_id") or 0) == int(sender_id)
                        and int(r.get("thread_id") or 0) == int(thread_id or 0)
                    ]
                    if same:
                        last_seen_id = max(int(r.get("msg_id") or 0) for r in same)
                        # If they sent the follow-up and stopped typing, we have the full burst!
                        if not self._is_sender_actively_typing(chat_id, sender_id, max_age_sec=2.5):
                            break
                        soft_cap = min(hard_cap, (time.monotonic() - t0) + 1.0)
                except Exception:
                    pass
            # Explicit SendMessageCancelAction -> exit immediately once >= 0.35s passed
            rec_now = (getattr(self, "_typing_state", None) or {}).get((int(chat_id), int(sender_id)))
            if rec_now and (not rec_now[1]) and (time.monotonic() - t0) >= 0.35:
                break
        return int((time.monotonic() - t0) * 1000)

    _NATIVE_VISUAL_MEDIA_TYPES = frozenset({
        "фото", "картинка-файл", "стикер", "гифка", "видео", "кружок",
        "photo", "sticker", "gif", "video",
    })

    async def _prepare_turn_inline_images(
        self,
        chat_id: int,
        msg_id: int,
        reply_to_id: Optional[int],
        recent: Sequence[dict[str, Any]],
        tgt_row: Optional[dict[str, Any]],
        *,
        max_images: int = 2,
        shadow: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch & compress up to 2 compact JPEG images (trigger + reply_target) for Terra's direct native vision."""
        shadow = shadow or bool(getattr(self, "_historical_shadow", False))
        provider = getattr(self, "_shadow_visual_provider", None) if shadow else None
        local = getattr(self, "_shadow_visual_bytes", {}) if shadow else {}
        client_read = not shadow or getattr(self, "_shadow_visual_client_read", False)
        if not (provider or local or (client_read and self.client is not None)):
            return []
        cand_ids: list[tuple[int, str]] = []
        trig_row = next((r for r in reversed(recent or ()) if int(r.get("msg_id") or 0) == int(msg_id)), None)
        t_mt = str((trig_row or {}).get("media_type") or "").strip().lower()
        if t_mt in self._NATIVE_VISUAL_MEDIA_TYPES:
            cand_ids.append((int(msg_id), f"{t_mt} из #{int(msg_id)}"))
        rep_mid = int(reply_to_id or 0)
        if 0 < rep_mid < int(msg_id) and len(cand_ids) < max_images:
            r_row = tgt_row or next((r for r in reversed(recent or ()) if int(r.get("msg_id") or 0) == rep_mid), None)
            r_mt = str((r_row or {}).get("media_type") or "").strip().lower()
            if r_mt in self._NATIVE_VISUAL_MEDIA_TYPES:
                cand_ids.append((rep_mid, f"{r_mt} из реплая #{rep_mid}"))
        if not cand_ids:
            return []

        from .media_cache import download_media_cached

        def _compress_jpeg(raw_b: bytes) -> str:
            try:
                with Image.open(io.BytesIO(raw_b)) as im:
                    im = ImageOps.exif_transpose(im)
                    if im.mode in ("RGBA", "LA", "P"):
                        im = im.convert("RGBA")
                        bg = Image.new("RGB", im.size, (240, 240, 240))
                        bg.paste(im, mask=im.split()[-1])
                        im = bg
                    elif im.mode != "RGB":
                        im = im.convert("RGB")
                    if max(im.size) > 768:
                        im.thumbnail((768, 768))
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=80, optimize=True)
                    out_b = buf.getvalue()
                    if len(out_b) > 220_000:
                        im.thumbnail((512, 512))
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=72, optimize=True)
                        out_b = buf.getvalue()
                    if 64 <= len(out_b) <= 260_000:
                        return base64.b64encode(out_b).decode("ascii")
            except Exception:
                return ""
            return ""

        out: list[dict[str, Any]] = []
        for mid_c, lbl_c in cand_ids[:max_images]:
            try:
                if not 0 < mid_c <= int(msg_id):
                    continue
                raw_vis = local.get((chat_id, mid_c))
                if provider and not raw_vis:
                    import inspect
                    result = provider(chat_id, mid_c)
                    raw_vis = await result if inspect.isawaitable(result) else result
                    if raw_vis:
                        # Only the per-case Shadow client shares this map, including for later crops.
                        local[(chat_id, mid_c)] = raw_vis
                if not raw_vis and client_read and self.client is not None:
                    tg_msg = await asyncio.wait_for(self.client.get_messages(chat_id, ids=mid_c), timeout=2.5)
                    if not tg_msg or not getattr(tg_msg, "media", None):
                        continue
                    if shadow:
                        # Isolated reads bypass the process-wide production media cache.
                        if tg_msg.id != mid_c or tg_msg.chat_id != chat_id:
                            continue
                        raw_vis = await asyncio.wait_for(self.client.download_media(tg_msg, file=bytes), timeout=2.5)
                    elif isinstance(tg_msg.media, MessageMediaPhoto):
                        raw_vis = await download_media_cached(
                            self.client, tg_msg, chat_id=int(chat_id), msg_id=mid_c, timeout=2.5
                        )
                    else:
                        raw_vis, _ = await asyncio.wait_for(
                            download_best_visual(self.client, tg_msg, max_bytes=8_000_000), timeout=2.5,
                        )
                if not raw_vis or len(raw_vis) < 64:
                    continue
                b64 = await asyncio.to_thread(_compress_jpeg, raw_vis)
                if b64:
                    out.append({"msg_id": mid_c, "label": lbl_c, "mime": "image/jpeg", "b64": b64})
            except Exception as _nve:
                log.debug("Native inline visual skipped chat=%s msg=%s: %s", chat_id, mid_c, _nve)
        return out

    async def _series_followups(self, chat_id: int, sender_id: int, msg_id: int, thread_id: int = 0) -> list[dict[str, Any]]:
        """What the same person wrote after #msg_id (facts only). The series ends where they turned to someone else
        or sent media nobody has looked at yet: that message gets its own turn."""
        trig = await self.db.get_message_by_id(chat_id, int(msg_id))
        t0 = float((trig or {}).get("ts") or 0.0)
        thr = int((trig or {}).get("thread_id") or thread_id or 0)
        out: list[dict[str, Any]] = []
        other_count = 0
        last_author_ts = t0
        bot_name_low = str(getattr(getattr(self, "settings", None), "bot_name", "") or "славик").strip().lower()
        bot_un_low = str(getattr(getattr(self, "me", None), "username", "") or "").strip().lower()
        for row in await self.db.get_messages_since(chat_id, int(msg_id), limit=80):
            if int(row.get("thread_id") or 0) != thr:
                continue
            if row.get("is_bot"):
                break
            if int(row.get("sender_id") or 0) != int(sender_id):
                other_count += 1
                continue
            if (int(chat_id), int(row.get("msg_id") or 0)) in self._series_map():
                continue
            row_ts = float(row.get("ts") or 0.0)
            if t0 and row_ts - t0 > self.SERIES_WINDOW_SEC:
                break
            txt = str(row.get("text") or "").strip()
            if txt.startswith("/"):
                continue            # a bot command is not part of what he asks
            if str(row.get("media_type") or "").strip() and not str(row.get("media_desc") or "").strip():
                break
            rid = int(row.get("reply_to_msg_id") or 0)
            series_ids = {int(x["msg_id"]) for x in out}
            if rid and rid != int(msg_id) and rid not in series_ids:
                tgt = await self.db.get_message_by_id(chat_id, rid)
                if tgt and not tgt.get("is_bot") and int(tgt.get("sender_id") or 0) != int(sender_id):
                    break
            # P1-12: If other participants spoke in between and this message isn't an explicit reply into the series,
            # break when the conversation moved on (>=3 bystander messages, >15s gap, or fresh direct invocation)
            # while still keeping rapid multi-bubble continuations (<=15s after 1-2 bystander remarks).
            if other_count > 0 and rid != int(msg_id) and rid not in series_ids:
                gap_sec = (row_ts - last_author_ts) if (row_ts and last_author_ts) else 0.0
                txt_low = txt.lower()
                fresh_call = bool(
                    (bot_un_low and f"@{bot_un_low}" in txt_low)
                    or (bot_name_low and re.match(rf"^(?:эй[,\s]+)?{re.escape(bot_name_low)}\b", txt_low))
                )
                if other_count >= 3 or gap_sec > 15.0 or fresh_call:
                    break
            if not txt and not str(row.get("media_desc") or "").strip():
                continue
            out.append(row)
            if row_ts:
                last_author_ts = row_ts
            if len(out) >= self.SERIES_MAX_MSGS:
                break
        return out

    @staticmethod
    def _series_note(rows: list[dict[str, Any]], sender_name: str) -> str:
        parts: list[str] = []
        for row in rows:
            txt = str(row.get("text") or "").strip()
            md = str(row.get("media_desc") or "").strip()
            body = " ".join(filter(None, [
                f"[{row.get('media_type') or 'медиа'}: {md}]" if md else "",
                f"«{txt}»" if txt else "",
            ]))
            parts.append(f"#{int(row['msg_id'])} {body}")
        return (
            f"[Следом от {_safe_display_name(sender_name)} пришло ещё, пока ты не ответил: " + "; ".join(parts) + ". "
            "Это одна серия: ответ у тебя один на всё сразу (или молчание), отдельного хода на эти сообщения не будет.]"
        )

    def _cover_series(self, chat_id: int, msg_ids: list[int], turn_id: str) -> None:
        now = time.time()
        cover = self._series_map()
        if len(cover) > 400:
            for k in [k for k, v in cover.items() if now - float(v.get("ts") or 0.0) > 3600.0]:
                cover.pop(k, None)
        for mid in msg_ids:
            cover[(int(chat_id), int(mid))] = {"turn": turn_id, "done": False, "ts": now}

    def _close_series(self, chat_id: int, msg_ids: list[int], answered: bool) -> None:
        cover = self._series_map()
        for mid in msg_ids:
            key = (int(chat_id), int(mid))
            if answered and key in cover:
                cover[key]["done"] = True
            else:
                cover.pop(key, None)

    async def bootstrap_defaults(self) -> None:
        for p in DEFAULT_PERSONAS:
            existing_p = await self.db.get_persona(p["id"])
            code_hash = hashlib.sha256(p["system_prompt"].encode("utf-8")).hexdigest()[:16]
            hash_key = f"default_persona_hash_{p['id']}"
            prev_hash = await self.db.get_setting(hash_key, "")
            if not existing_p:
                await self.db.upsert_persona(
                    p["id"], p["name"], p["description"], p["system_prompt"],
                    p["burst_enabled"], p["max_burst"], p["temperature"], p["is_default"],
                    voice_id=str(p.get("voice_id") or ""),
                    tts_provider=str(p.get("tts_provider") or ""),
                )
                await self.db.set_setting(hash_key, code_hash)
            elif p["id"] in STOCK_SLAVIK_PERSONA_IDS:
                cur_db_hash = hashlib.sha256(str(existing_p.get("system_prompt") or "").encode("utf-8")).hexdigest()[:16]
                legacy_hashes = LEGACY_STOCK_PERSONA_HASHES.get(p["id"], ())
                if cur_db_hash == code_hash:
                    if prev_hash != code_hash:
                        await self.db.set_setting(hash_key, code_hash)
                elif (prev_hash and cur_db_hash == prev_hash) or (cur_db_hash in legacy_hashes):
                    await self.db.upsert_persona(
                        p["id"], p["name"], p["description"], p["system_prompt"],
                        p["burst_enabled"], p["max_burst"], p["temperature"], p["is_default"],
                        voice_id=str(existing_p.get("voice_id") or p.get("voice_id") or ""),
                        tts_provider=str(existing_p.get("tts_provider") or p.get("tts_provider") or ""),
                    )
                    await self.db.set_setting(hash_key, code_hash)
                    log.info("Auto-synced stock persona %s (%s)", p["id"], code_hash)
        existing_lore_rows = await self.db.list_lore(raw=True)
        existing_lore_by_slug = {str(r["slug"]): r for r in existing_lore_rows}
        for item in DEFAULT_LORE:
            if item["slug"] not in existing_lore_by_slug:
                await self.db.upsert_lore(item["slug"], item["title"], item["aliases"], item["content"], "", item["scope"])
        # Slavik's canon lives in code: sync stock `self_*` entries without clobbering manual Web Panel edits.
        # His own later self-notes (`self_note_*`) are data and are never touched here.
        canon_hash = hashlib.sha256(json.dumps(SELF_LORE, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
        if await self.db.get_setting("self_lore_hash", "") != canon_hash:
            try:
                prev_item_hashes = json.loads(await self.db.get_setting("self_lore_item_hashes", "{}") or "{}")
                if not isinstance(prev_item_hashes, dict):
                    prev_item_hashes = {}
            except Exception:
                prev_item_hashes = {}
            new_item_hashes: dict[str, str] = {}
            synced_n = 0
            for item in SELF_LORE:
                sl = item["slug"]
                code_h = hashlib.sha256(f"{item['title']}\n{item['aliases']}\n{item['content']}".encode()).hexdigest()[:16]
                new_item_hashes[sl] = code_h
                cur_row = existing_lore_by_slug.get(sl)
                if cur_row is None:
                    await self.db.upsert_lore(sl, item["title"], item["aliases"], item["content"], "", "global")
                    synced_n += 1
                    continue
                cur_h = hashlib.sha256(
                    f"{cur_row.get('title') or ''}\n{cur_row.get('aliases') or ''}\n{cur_row.get('content') or ''}".encode()
                ).hexdigest()[:16]
                prev_stock_h = str(prev_item_hashes.get(sl) or "")
                # Keep unknown and hand-edited stock rows intact.
                if (not prev_stock_h and self.db.v35_mode == "off") or cur_h == prev_stock_h or cur_h == code_h:
                    if cur_h != code_h:
                        await self.db.upsert_lore(sl, item["title"], item["aliases"], item["content"], "", "global")
                        synced_n += 1
            await self.db.set_setting("self_lore_hash", canon_hash)
            await self.db.set_setting("self_lore_item_hashes", json.dumps(new_item_hashes, ensure_ascii=False, sort_keys=True))
            if not await self.db.get_setting("self_memory_since", ""):
                await self.db.set_setting("self_memory_since", str(int(time.time())))
            log.info("Synced Slavik canon lore (%d/%d updated, %s)", synced_n, len(SELF_LORE), canon_hash)
        try:
            from .knowledge_base import sync_lore_vector_index, sync_stock_culture_lore
            await sync_stock_culture_lore(self.db)
            if getattr(self, "vec_mem", None) is not None:
                self._spawn_bg(sync_lore_vector_index(self.db, self.vec_mem), name="sync_lore_vec")
        except Exception as _kb_e:
            log.warning("sync_stock_culture_lore skipped: %s", _kb_e)
        try:
            from .solution_kb import sync_stock_solution_cards
            await sync_stock_solution_cards(self.db)
        except Exception as _sk_e:
            log.warning("sync_stock_solution_cards skipped: %s", _sk_e)

        defaults = {
            "chat_model": self.settings.default_chat_model,
            "aux_model": self.settings.default_aux_model,
            "image_model": self.settings.default_image_model,
            "art_repair_model": "",
            "tts_provider": self.settings.default_tts_provider,
            "tts_voice": self.settings.default_tts_voice,
            "reasoning_effort": self.settings.default_reasoning_effort,
            "trigger_aliases": ", ".join(self.settings.default_aliases),
            "art_style_prefix": "",
            "visual_qa_enabled": "1",
            "web_refs_enabled": "1",
        }
        for k, v in defaults.items():
            if await self.db.get_setting(k, "__MISSING__") == "__MISSING__":
                await self.db.set_setting(k, v)
        await self.quotas.load_tier_specs()

    async def start(self) -> None:
        await self.bootstrap_defaults()
        # Hydrate persisted write-forbidden backoffs so restarts never re-trigger muted chats
        try:
            cur_wb = await self.db.ro_conn.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'write_blocked_until:%' AND value != ''"
            )
            now_wb = time.time()
            for r_wb in await cur_wb.fetchall():
                try:
                    c_wb = int(str(r_wb["key"]).split(":", 1)[1])
                    u_wb = float(r_wb["value"])
                    if u_wb > now_wb:
                        self._write_blocked_until[c_wb] = u_wb
                    else:
                        await self.db.set_setting(str(r_wb["key"]), "")
                except Exception:
                    pass
        except Exception:
            pass
        try:
            await self.memory_engine.ensure_schema()
            await self.outcome_window.restore()
            self.memory_engine._prefer_bg_cold_dense = True
            self._spawn_bg(self.memory_engine.warm_active_chats(limit=8))
        except Exception as e:
            log.warning("Memory 3.0 ensure_schema failed: %s", e)
        try:
            from .knowledge_base import warmup_lore_cache
            self._spawn_bg(warmup_lore_cache(self.db))
        except Exception as e:
            log.debug("Lore warmup skipped: %s", e)
        if hasattr(self.db, "warm_read_caches"):
            self._spawn_bg(self.db.warm_read_caches())
        if hasattr(self.llm, "refresh_custom_model_status"):
            async def _custom_status_poller() -> None:
                while not getattr(self, "_draining", False):
                    try:
                        await self.llm.refresh_custom_model_status(timeout=5.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception as _st_e:
                        log.debug("Custom provider status poll skipped: %s", _st_e)
                    try:
                        await asyncio.sleep(60.0)
                    except asyncio.CancelledError:
                        raise
            self._spawn_bg(_custom_status_poller())
        try:
            pruned = await self.db.prune_old_records()
            if any(pruned.values()):
                log.info("Startup DB prune: %s", pruned)
        except Exception:
            pass
        if not self.settings.telegram_api_id or not self.settings.telegram_api_hash:
            log.warning("Telegram API credentials missing — running in panel-only mode.")
            return

        self.settings.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(
            str(self.settings.session_path),
            self.settings.telegram_api_id,
            self.settings.telegram_api_hash,
            device_model=self.settings.telegram_device_model,
            system_version="Linux ARM64",
            app_version="1.1.0",
        )
        await self.client.connect()
        self.connected = True
        if await self.client.is_user_authorized():
            await self._on_authorized()
        else:
            self.authorized = False
            log.info("Telegram session not authorized yet — authorize via Web Panel or scripts/auth_telegram.py")

    async def _on_authorized(self) -> None:
        self.me = await self.client.get_me()
        self.authorized = True
        log.info("Telegram authorized as %s (@%s, id=%s)", self.me.first_name, self.me.username, self.me.id)
        self._register_handlers()
        if not getattr(self, "_agenda_started", False):
            self._agenda_started = True
            self._spawn_bg(self._agenda_ticker())
            from .media_outbox import run_outbox_ticker
            self._spawn_bg(run_outbox_ticker(self))
            from .analysis_jobs import worker
            self._spawn_bg(worker(self))
        # Sandbox hygiene: kill containers orphaned by a previous crash/restart and start the idle reaper
        try:
            await self.sandbox.cleanup_orphans()
        except Exception as e:
            log.debug("Sandbox orphan cleanup skipped: %s", e)
        await self.sandbox.governor.reconcile(self.sandbox)
        if not getattr(self, "_historical_shadow", False) and not getattr(self, "_project_recovery", None):
            self._project_recovery = asyncio.create_task(self.bg_tasks.recovery_loop(), name="project_recovery")
        self.sandbox.start_reaper()
        # v9.6 Speed Engine: pre-warm 1 standby Docker container (with numpy/matplotlib/PIL pre-imported)
        try:
            self.sandbox.start_warm_pool(1)
        except Exception as e:
            log.debug("Sandbox warm pool startup skipped: %s", e)
        if not getattr(self, "_idle_sleep_started", False):
            self._idle_sleep_started = True
            self._spawn_bg(self._idle_sleep_scheduler())
        if not getattr(self, "_history_heal_started", False):
            self._history_heal_started = True
            self._spawn_bg(self.heal_recent_history_all(initial_delay_sec=20.0))
        try:
            await self.sync_dialogs()
        except Exception as e:
            log.warning("Initial sync_dialogs failed: %s", e)
        try:
            fed_res = await self.memory_engine.recompute_chat_federation(bot_self_id=int(getattr(self.me, "id", 0) or 0))
            log.info("Startup cross-chat federation scan: %s", fed_res)
        except Exception as e:
            log.debug("Startup cross-chat federation skipped: %s", e)
        try:
            from .memory_engine.evolution import (
                migrate_self_evolution_to_memory_items,
                migrate_self_notes_to_evolution,
            )
            mig_evo = await migrate_self_evolution_to_memory_items(self.db)
            if mig_evo.get("migrated"):
                log.info("Unified legacy self_evolution into memory_items(family='self'): %s", mig_evo)
            mig_res = await migrate_self_notes_to_evolution(self.db)
            if mig_res.get("migrated"):
                log.info("Unified legacy self_notes into memory_items(family='self'): %s", mig_res)
        except Exception as e:
            log.debug("self_evolution/self_notes migration skipped: %s", e)
        await self._warm_active_channels()
        try:
            if self.client and self.authorized:
                await self.art.resume_interrupted_jobs(self.client)
        except Exception as e:
            log.warning("Resume interrupted art jobs skipped: %s", e)
        if not getattr(self, "_pts_keepalive_started", False):
            self._pts_keepalive_started = True
            self._spawn_bg(self._channel_pts_keepalive())
        self._spawn_bg(self.sync_self_profile())
        self._spawn_bg(self.sync_account_stickers(describe_with_vision=False))
        from .clocktower.tg_bridge import warm_startup_caches_for_bot
        self._spawn_bg(warm_startup_caches_for_bot(self))

    async def _warm_active_channels(self) -> None:
        """Immediately prime Telethon global state & channel pts for enabled supergroups
        so commands/messages arrive with zero delay right after startup/reconnect."""
        if not self.client or not self.authorized:
            return
        try:
            await self.client(GetStateRequest())
        except Exception as e:
            log.debug("GetStateRequest prime skipped: %s", e)
        try:
            chats = await self.db.list_chats()
            for c in chats:
                cid = int(c["chat_id"])
                if c.get("enabled") and cid < 0:
                    try:
                        await self.client.get_messages(cid, limit=1)
                    except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                        await self._handle_chat_access_error(cid, str(c.get("title") or ""), ae)
                    except Exception:
                        pass
        except Exception as e:
            log.debug("Channel pts prime skipped: %s", e)

    async def _idle_sleep_scheduler(self) -> None:
        from .proactive_scheduler import run_idle_sleep_scheduler
        await run_idle_sleep_scheduler(self)

    async def _channel_pts_keepalive(self) -> None:
        """Keep active supergroup update streams warm so Telegram never stalls updates into 60-90s Got difference gaps."""
        while True:
            try:
                await asyncio.sleep(55.0)
                if not self.client or not self.authorized or not self.client.is_connected():
                    continue
                await self._warm_active_channels()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.debug("pts keepalive error: %s", e)

    async def stop(self) -> None:
        self._draining = True
        if window := getattr(self, "outcome_window", None):
            await window.close()
        pending = set(getattr(self, "_turn_tasks", ())) - {asyncio.current_task()}
        if pending:
            _, late = await asyncio.wait(pending, timeout=18)
            for turn in late:
                turn.cancel()
            if late:
                log.warning("Turn drain timeout: %d", len(late))
                await asyncio.wait(late, timeout=2)
        # 1. Gracefully drain active art/sticker jobs while Telegram client & LLM are still live!
        if hasattr(self.art, "drain_active_jobs"):
            try:
                await self.art.drain_active_jobs(timeout=25.0)
            except Exception as e:
                log.warning("Art drain on stop failed: %s", e)
        if hasattr(self.vec_mem, "flush_pending_embeds"):
            try:
                await asyncio.wait_for(self.vec_mem.flush_pending_embeds(), timeout=6.0)
            except Exception:
                pass
        if getattr(self, "_project_recovery", None):
            self._project_recovery.cancel()
            await asyncio.gather(self._project_recovery, return_exceptions=True)
            self._project_recovery = None
        if hasattr(self, "bg_tasks") and self.bg_tasks is not None:
            try:
                await self.bg_tasks.shutdown()
            except Exception:
                pass
        all_tasks = (
            list(self._bg_tasks)
            + list(getattr(self.commands, "_auto_del_tasks", set()))
            + list(getattr(self.art, "_tasks", set()))
            + list(getattr(getattr(self, "enrichment", None), "_bg_tasks", set()))
            + list(getattr(getattr(self, "stream_moments", None), "_tasks", {}).values())
        )
        for t in all_tasks:
            t.cancel()
        if all_tasks:
            try:
                await asyncio.wait(all_tasks, timeout=5.0)
            except Exception:
                pass
        self.games.stop_timers()
        try:
            await asyncio.wait_for(self.sandbox.stop_all(), timeout=15.0)
        except Exception as e:
            log.warning("Sandbox stop_all timeout/error on shutdown: %s", e)
        if getattr(self, "fish", None) and hasattr(self.fish, "aclose"):
            try:
                await asyncio.wait_for(self.fish.aclose(), timeout=4.0)
            except Exception:
                pass
        if self.client and self.connected:
            try:
                await asyncio.wait_for(self.client.disconnect(), timeout=8.0)
            except Exception as e:
                log.warning("Telegram client disconnect timeout/error on shutdown: %s", e)
            self.connected = False

    # ---- Interactive Web-Panel Auth Helpers ----
    async def auth_send_code(self, phone: Optional[str] = None) -> dict[str, Any]:
        if not self.client:
            raise RuntimeError("Telegram client not initialized")
        ph = (phone or self.settings.telegram_phone or "").strip()
        if not ph:
            raise ValueError("Укажи номер телефона")
        res = await self.client.send_code_request(ph)
        self._auth_phone = ph
        self._auth_phone_hash = res.phone_code_hash
        return {"status": "code_sent", "phone": ph}

    async def auth_verify_code(self, code: str, password: str = "") -> dict[str, Any]:
        if not self.client or not self._auth_phone or not self._auth_phone_hash:
            raise ValueError("Сначала запроси код авторизации")
        clean_code = re.sub(r"\D+", "", code or "")
        try:
            await self.client.sign_in(
                phone=self._auth_phone, code=clean_code, phone_code_hash=self._auth_phone_hash
            )
        except SessionPasswordNeededError:
            if not password:
                return {"status": "password_required"}
            await self.client.sign_in(password=password)
        await self._on_authorized()
        return {
            "status": "authorized",
            "user": {"id": self.me.id, "first_name": self.me.first_name, "username": self.me.username},
        }

    async def auth_verify_password(self, password: str) -> dict[str, Any]:
        if not self.client:
            raise RuntimeError("Telegram client not initialized")
        await self.client.sign_in(password=password)
        await self._on_authorized()
        return {
            "status": "authorized",
            "user": {"id": self.me.id, "first_name": self.me.first_name, "username": self.me.username},
        }

    async def backfill_chat_history(self, chat_id: int, limit: int = 150) -> int:
        """Pull recent history directly from Telegram into local DB when joining/enabling a chat."""
        if not self.client or not self.authorized:
            return 0
        saved = 0
        try:
            lim = max(10, min(500, int(limit or 150)))
            msgs = list(await self.client.get_messages(chat_id, limit=lim) or [])
            batch_rows: list[tuple[int, int, int, str, str, Optional[int], str, str, str, int, float, int]] = []
            for m in reversed(msgs):
                if not m or (getattr(m, "action", None) is not None and not (m.raw_text or "").strip() and not m.media):
                    continue
                if await self.db.get_message_by_id(chat_id, int(m.id)):
                    continue
                rt, rd = self._media_label(m) if m.media else ("", "")
                r_sender = await m.get_sender()
                rn = (f"{getattr(r_sender, 'first_name', '') or ''} {getattr(r_sender, 'last_name', '') or ''}".strip()
                      or getattr(r_sender, "title", "") or str(m.sender_id or 0))
                batch_rows.append((
                    chat_id, int(m.id), int(m.sender_id or 0), rn, getattr(r_sender, "username", "") or "",
                    real_reply_to_msg_id(m),
                    self._format_forwarded_text(m, extract_text_with_entity_urls(m)), rt, rd,
                    1 if (self.me and m.sender_id == self.me.id) else 0,
                    m.date.timestamp() if m.date else time.time(), self._extract_thread_id(m),
                ))
            if batch_rows:
                saved = await self.db.save_messages_batch(batch_rows)
                self._spawn_bg(self.vec_mem.sync_chat_index(chat_id))
            log.info("Backfilled %d recent messages for chat=%s", saved, chat_id)
        except Exception as e:
            log.warning("backfill_chat_history failed chat=%s: %s", chat_id, e)
        return saved

    async def _history_keep_days(self) -> float:
        try:
            return max(1.0, min(60.0, float(await self.db.get_setting("history_keep_days", "7") or 7)))
        except (TypeError, ValueError):
            return 7.0

    async def heal_recent_history(
        self, chat_id: int, days: Optional[float] = None, *, time_budget_sec: float = 180.0
    ) -> dict[str, Any]:
        """Keep at least `history_keep_days` of real Telegram history in the local cache of a chat:
        pulls missing head, tail (downtime) and interior holes under one shared budget. No media/vision cost."""
        from .history_sync import ensure_history_coverage

        if not self.client or not self.authorized:
            return {"ok": False, "reason": "not_authorized"}
        d = float(days) if days else await self._history_keep_days()
        try:
            cov = await ensure_history_coverage(
                self.client, self.db, int(chat_id),
                start_ts=time.time() - d * 86400.0,
                me_id=int(self.me.id) if self.me else 0,
                owner_id=int(self.settings.owner_id or 0),
                max_msgs=40000, time_budget_sec=float(time_budget_sec),
                max_keep=int(self.settings.max_stored_msgs_per_chat),
            )
        except Exception as e:
            log.warning("heal_recent_history chat=%s failed: %s", chat_id, e)
            return {"ok": False, "reason": str(e)[:200]}
        if int(cov.get("fetched_from_telegram") or 0) > 0:
            emit_event("history_heal", chat_id=int(chat_id), ok=True, echo_info=False, data=cov)
            if self.vec_mem is not None:
                self._spawn_bg(self.vec_mem.sync_chat_index(int(chat_id), limit_msgs=5000))
        return {"ok": True, **cov}

    async def heal_recent_history_all(self, initial_delay_sec: float = 0.0) -> None:
        """Startup pass over enabled group chats, one chat at a time to stay gentle with Telegram."""
        if initial_delay_sec > 0:
            await asyncio.sleep(initial_delay_sec)
        try:
            chats = [c for c in await self.db.list_chats() if c.get("enabled") and c.get("chat_type") != "dm"]
        except Exception:
            return
        for ch in chats:
            res = await self.heal_recent_history(int(ch["chat_id"]))
            if int(res.get("flood_wait_sec") or 0) > 0:
                log.warning("heal_recent_history_all stopping early due to FloodWait(%ss)", res["flood_wait_sec"])
                break

    async def sync_dialogs(self, limit: int = 80) -> list[dict[str, Any]]:
        if not self.client or not self.authorized:
            return await self.db.list_chats()
        async for d in self.client.iter_dialogs(limit=limit):
            ctype = "dm" if d.is_user else ("channel" if d.is_channel and not d.is_group else "group")
            uname = getattr(d.entity, "username", "") or ""
            await self.db.upsert_chat(d.id, title=d.name or str(d.id), username=uname, chat_type=ctype)
        return await self.db.list_chats()

    async def seed_slavik_stickers(self, describe_with_vision: bool = True) -> dict[str, Any]:
        if not self.client or not self.authorized:
            raise RuntimeError("Сначала авторизуй Telegram-аккаунт")
        added = 0
        errors = []
        for short_name, mood_hint, max_take in SLAVIK_CLEAN_STICKER_PACKS:
            try:
                res = await self.client(
                    GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=short_name), hash=0)
                )
                pack_title = res.set.title or short_name
                alt_map: dict[int, str] = {}
                for pack in res.packs:
                    for did in pack.documents:
                        alt_map.setdefault(did, pack.emoticon)

                for doc in res.documents[:max_take]:
                    alt = alt_map.get(doc.id, "")
                    for attr in (doc.attributes or []):
                        if isinstance(attr, DocumentAttributeSticker) and attr.alt:
                            alt = attr.alt
                    desc = f"{pack_title} ({alt}) — {mood_hint}"
                    if describe_with_vision and (doc.mime_type or "") == "image/webp" and added < 20:
                        try:
                            raw = await self.client.download_media(doc, file=bytes)
                            if raw:
                                vdesc = await self.llm.vision_describe(
                                    raw, mime_type="image/webp",
                                    prompt="Очень кратко (до 10 слов) опиши этот стикер и эмоцию, для чего он в чате.",
                                )
                                if vdesc:
                                    desc = vdesc[:140]
                        except Exception:
                            pass
                    await self.db.upsert_sticker(
                        doc_id=doc.id,
                        access_hash=doc.access_hash,
                        file_reference_b64=base64.b64encode(doc.file_reference or b"").decode("ascii"),
                        pack_short=short_name,
                        pack_title=pack_title,
                        alt_emoji=alt,
                        description=desc,
                        mood_tags=f"{alt} {mood_hint}",
                        mime_type=doc.mime_type or "image/webp",
                        approved=1,
                        added_by=self.settings.owner_id,
                    )
                    added += 1
            except Exception as e:
                errors.append(f"{short_name}: {e}")
        return {"added": added, "errors": errors}

    async def sync_self_profile(self, *, force_vision: bool = False) -> dict[str, Any]:
        """Cache Slavik's own Telegram profile name, @username, bio, and current avatar visual description."""
        if not self.client or not self.authorized:
            return {}
        try:
            me = await self.client.get_me()
            if not me:
                return {}
            self.me = me
            uid = int(getattr(me, "id", 0) or 0)
            fn = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip() or self.settings.bot_name
            un = str(getattr(me, "username", "") or "")
            photo_obj = getattr(me, "photo", None)
            photo_id = str(getattr(photo_obj, "photo_id", "") or "")
            bio = ""
            try:
                full_u = await self.client(GetFullUserRequest(me))
                bio = str(getattr(getattr(full_u, "full_user", None), "about", "") or "").strip()
            except Exception:
                bio = ""
            prev_raw = await self.db.get_setting("bot_self_profile_json", "")
            prev: dict[str, Any] = {}
            if prev_raw:
                try:
                    prev = json.loads(prev_raw)
                except Exception:
                    prev = {}
            avatar_desc = str(prev.get("avatar_desc") or "").strip()
            need_vis = force_vision or (bool(photo_id) and (prev.get("photo_id") != photo_id or not avatar_desc))
            vis_ok = False
            if not photo_id:
                avatar_desc = "аватарка не установлена"
                vis_ok = True
            elif need_vis:
                try:
                    raw_av = await self.client.download_profile_photo(me, file=bytes)
                    if raw_av:
                        cache_dir = self.settings.db_path.parent / "cache"
                        cache_dir.mkdir(parents=True, exist_ok=True)
                        await asyncio.to_thread((cache_dir / f"self_avatar_{uid}.jpg").write_bytes, raw_av)
                        vis_mdl = await self.db.get_setting("vision_model", "") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                        v_txt = await self.llm.vision_describe(
                            raw_av,
                            mime_type="image/jpeg",
                            prompt=(
                                "Кратко и точно (1-2 предложения) опиши персонажа/человека на этой аватарке "
                                "(волосы, глаза, головной убор, наряд — называй покрой прямо, например матроска/берет/куртка, "
                                "без штампа «школьная форма», стиль) и все надписи на ней."
                            ),
                            model=vis_mdl,
                        )
                        if v_txt and v_txt.strip():
                            avatar_desc = re.sub(r"\s+", " ", v_txt).strip()[:260]
                            vis_ok = True
                except Exception as av_e:
                    log.debug("Self-avatar vision skipped: %s", av_e)
            # Only advance persisted photo_id if Vision succeeded (prevents locking stale avatar_desc on transient error!)
            eff_photo_id = photo_id if (not need_vis or vis_ok) else str(prev.get("photo_id") or "")
            prof = {
                "user_id": uid,
                "name": fn,
                "username": un,
                "bio": bio[:180],
                "photo_id": eff_photo_id,
                "avatar_desc": avatar_desc,
                "updated_at": time.time(),
            }
            self._self_profile_cache = prof
            await self.db.set_setting("bot_self_profile_json", json.dumps(prof, ensure_ascii=False))
            log.info("Synced Slavik self-profile (@%s, photo_id=%s, avatar=%r)", un, photo_id, avatar_desc[:80])
            return prof
        except Exception as e:
            log.debug("sync_self_profile failed: %s", e)
            return {}

    async def sync_account_stickers(
        self,
        *,
        max_per_pack: int = 120,
        describe_with_vision: bool = False,
        max_vision_batches: int = 40,
    ) -> dict[str, Any]:
        """Index ALL stickerpacks installed on Slavik's Telegram userbot account (no 20-cap!) + faved/recent
        stickers + Saved GIFs, batch-describe blind items via 4x4 Vision contact sheets + OCR, and vector-index."""
        if not self.client or not self.authorized:
            return {"packs": 0, "stickers": 0, "gifs": 0}
        from .sticker_gif_engine import sync_all_account_stickers_and_gifs

        self._last_sticker_sync_ts = time.monotonic()
        res = await sync_all_account_stickers_and_gifs(
            self.client,
            self.db,
            self.llm,
            self.settings,
            vec_mem=self.vec_mem,
            max_packs=100,
            max_per_pack=int(max_per_pack or 120),
            describe_with_vision=bool(describe_with_vision),
            max_vision_batches=int(max_vision_batches),
            is_busy=lambda: int(getattr(self, "_active_turns_count", 0) or 0) > 0,
        )
        if int(res.get("packs") or 0) == 0 and not await self.db.list_stickers(approved_only=False):
            try:
                await self.seed_slavik_stickers(describe_with_vision=False)
            except Exception:
                pass
        return res

    # ---- Telegram Incoming Event Loop ----
    def _register_handlers(self) -> None:
        if getattr(self.client, "_slavik_handlers_registered", False):
            return
        self.client._slavik_handlers_registered = True

        @self.client.on(events.NewMessage(incoming=True))
        async def on_new_message(event):
            try:
                with telemetry_scope(turn_id=uuid.uuid4().hex[:16], chat_id=int(event.chat_id or 0), msg_id=event.id):
                    await self._handle_incoming(event)
            except Exception:
                log.exception("Unhandled error in on_new_message")

        @self.client.on(events.NewMessage(outgoing=True))
        async def on_own_account_message(event):
            try:
                await self._handle_outgoing_from_account(event)
            except Exception:
                log.debug("outgoing handler failed", exc_info=True)

        # These handlers existed as methods but were never subscribed -> deletion/reaction awareness was dead code
        @self.client.on(events.ChatAction())
        async def on_chat_action(event):
            try:
                if not self.me or not event.chat_id:
                    return
                # v9.7: Always capture GroupCall (voice chat/stream) & PinMessage service events!
                try:
                    await self.enrichment.handle_service_action(self.client, event)
                except Exception as sa_e:
                    log.debug("service action enrichment skipped: %s", sa_e)
                users_list = list(await event.get_users() or [])
                uids = [int(u.id) for u in users_list]
                cid = int(event.chat_id)
                # Real event subscriptions for other participants (join / rejoin / leave)
                if self.me.id not in uids and users_list:
                    is_join = bool(getattr(event, "user_added", False) or getattr(event, "user_joined", False))
                    is_leave = bool(getattr(event, "user_left", False) or getattr(event, "user_kicked", False))
                    if is_join or is_leave:
                        subs = await self.db.list_event_subscriptions(cid, status="active")
                        if subs:
                            ev_msg_id = int(getattr(getattr(event, "action_message", None), "id", 0) or getattr(event, "id", 0) or 0)
                            for u_obj in users_list:
                                uid_other = int(getattr(u_obj, "id", 0) or 0)
                                if not uid_other or uid_other == self.me.id or getattr(u_obj, "bot", False):
                                    continue
                                has_hist = await self.db.has_user_history_in_chat(cid, uid_other)
                                kind_ev = ("member_rejoin" if has_hist else "member_join") if is_join else "member_leave"
                                uname_o = str(getattr(u_obj, "username", "") or "").strip()
                                dname_o = " ".join(p for p in (getattr(u_obj, "first_name", ""), getattr(u_obj, "last_name", "")) if p).strip() or uname_o or f"id={uid_other}"
                                for sub in subs:
                                    sev = str(sub.get("event_type") or "member_join")
                                    if sev != kind_ev and not (sev == "member_join" and kind_ev == "member_join"):
                                        continue
                                    if not await self.db.record_event_subscription_run(int(sub["id"]), cid, uid_other, ev_msg_id):
                                        continue
                                    about_ev = (
                                        f"[СОБЫТИЕ {kind_ev}] Участник: {dname_o}"
                                        + (f" (@{uname_o})" if uname_o else "")
                                        + f" (id={uid_other}, впервые_в_истории={'нет' if has_hist else 'да'}"
                                        + (f", msg_id=#{ev_msg_id}" if ev_msg_id else "")
                                        + f"). Поручение подписки #{sub['id']}: {sub['instruction']}"
                                    )
                                    await self.db.create_agenda_item(
                                        cid,
                                        f"@{uname_o}" if uname_o else dname_o,
                                        about_ev[:480],
                                        time.time(),
                                        created_by=int(sub.get("created_by") or 0),
                                        thread_id=int(sub.get("thread_id") or 0),
                                        source_event_id=ev_msg_id,
                                    )
                    return
                if self.me.id not in uids:
                    return
                if event.user_kicked or event.user_left:
                    chat_row = await self.db.get_chat(cid) or {}
                    title = str(chat_row.get("title") or cid)
                    await self.db.update_chat(cid, enabled=0)
                    kind_s = "user_kicked" if event.user_kicked else "user_left"
                    await self.db.log_audit("chat_removed", chat_id=cid, summary=f"Auto-disabled on ChatAction({kind_s})")
                    emit_event("state_change", chat_id=cid, state={"enabled": False, "reason": kind_s})
                    if cid not in self._kick_alerted:
                        self._kick_alerted.add(cid)
                        await self._send_owner_alert(
                            f"⚠️ Славика удалили из чата «{title}» (`{cid}`, `{kind_s}`). Автоматически выключил этот чат."
                        )
                    return
                if not (event.user_added or event.created):
                    return
                added_by = getattr(event, "added_by", None)
                adder_id = getattr(added_by, "id", None) if added_by else getattr(getattr(event, "action_message", None), "sender_id", None)
                if adder_id == self.settings.owner_id:
                    chat_ent = await event.get_chat()
                    title = getattr(chat_ent, "title", None) or str(cid)
                    uname = getattr(chat_ent, "username", "") or ""
                    await self.db.upsert_chat(cid, title=title, username=uname, chat_type="group")
                    await self.db.update_chat(
                        cid,
                        enabled=1,
                        allow_spontaneous=0,
                        spontaneous_chance=0.0,
                        allow_user_save_stickers=1,
                        human_typos=1,
                        allow_deletion_react=0,
                        allow_proactive=0,
                        dynamic_limits_enabled=1,
                    )
                    self._kick_alerted.discard(cid)
                    emit_event("state_change", chat_id=cid, state={"enabled": True, "reason": "owner_added"})
                    log.info("Auto-enabled chat %s (%s) because owner added Slavik", cid, title)
                    self._spawn_bg(self.backfill_chat_history(cid, limit=150))
            except Exception:
                log.exception("Unhandled error in on_chat_action")

        @self.client.on(events.MessageDeleted())
        async def on_deleted(event):
            try:
                await self._handle_deleted(event)
            except Exception:
                log.exception("Unhandled error in on_deleted")

        @self.client.on(events.MessageEdited(incoming=True))
        async def on_edited(event):
            try:
                if event.chat_id and event.id:
                    cid_e, mid_e = int(event.chat_id), int(event.id)
                    new_txt = extract_text_with_entity_urls(event.message)
                    row_before = await self.db.get_message_by_id(cid_e, mid_e)
                    old_txt = str((row_before or {}).get("text") or "")
                    from .bot_buttons import extract_buttons_from_message, serialize_buttons_json
                    stamp = getattr(event.message, "edit_date", None)
                    updated = await self.db.update_message_text(
                        cid_e, mid_e, new_txt,
                        buttons_json=serialize_buttons_json(extract_buttons_from_message(event.message)),
                        edit_ts=stamp.timestamp() if stamp else None,
                    )
                    if not updated:
                        return
                    if row_before and not row_before.get("is_bot") and is_meaningful_edit(old_txt, new_txt):
                        if hasattr(self.db, "record_message_edit"):
                            try:
                                await self.db.record_message_edit(
                                    chat_id=cid_e,
                                    msg_id=mid_e,
                                    sender_id=int(row_before.get("sender_id") or 0),
                                    sender_name=str(row_before.get("sender_name") or ""),
                                    old_text=old_txt,
                                    new_text=new_txt,
                                )
                            except Exception:
                                pass
                    row_e = await self.db.get_message_by_id(cid_e, mid_e)
                    if row_e and not row_e.get("is_bot") and old_txt != new_txt:
                        await self.outcome_window.observe(cid_e, mid_e, row_e["sender_id"],
                            row_e.get("thread_id") or 0, row_e["text"], row_e["content_rev"], edited=True)
                    if row_e and (new_txt.strip() or (row_e.get("media_desc") or "").strip()):
                        self._spawn_bg(
                            self.vec_mem.index_single_message(
                                chat_id=cid_e,
                                msg_id=mid_e,
                                author=str(row_e.get("sender_name") or ""),
                                text=new_txt,
                                media_desc=str(row_e.get("media_desc") or ""),
                                thread_id=int(row_e.get("thread_id") or 0),
                            )
                        )
            except Exception as e:
                log.debug("edit sync failed: %s", e)

        @self.client.on(events.Raw(types=(UpdateUserTyping, UpdateChatUserTyping, UpdateChannelUserTyping)))
        async def on_user_typing(upd):
            try:
                self._record_typing_update(upd)
            except Exception:
                pass

        @self.client.on(events.Raw(types=UpdateMessageReactions))
        async def on_reactions(upd):
            try:
                await self._handle_reaction_update(upd)
            except Exception:
                log.exception("Unhandled error in on_reactions")

        @self.client.on(events.Raw(types=UpdateMessagePoll))
        async def on_poll_update(upd):
            try:
                await self.enrichment.handle_poll_update(upd)
            except Exception as pe:
                log.debug("on_poll_update skipped: %s", pe)

        @self.client.on(events.Raw(types=UpdateMessagePollVote))
        async def on_poll_vote_update(upd):
            try:
                await self.enrichment.handle_poll_vote_update(upd)
                from .clocktower.tg_bridge import sync_poll_vote_to_games
                await sync_poll_vote_to_games(self, upd)
            except Exception as pve:
                log.debug("on_poll_vote_update skipped: %s", pve)

    @staticmethod
    def _media_label(msg) -> tuple[str, str]:
        """Cheap (no download, no LLM) human label for any media, e.g. ("стикер", "эмодзи 😂")."""
        media = getattr(msg, "media", None)
        if not media:
            return "", ""
        if isinstance(media, MessageMediaPhoto):
            return "фото", ""
        if isinstance(media, MessageMediaDocument) and media.document:
            attrs = media.document.attributes or []
            mime = media.document.mime_type or ""
            st = next((a for a in attrs if isinstance(a, DocumentAttributeSticker)), None)
            if st:
                return "стикер", f"эмодзи {st.alt or ''}".strip()
            if any(isinstance(a, DocumentAttributeAnimated) for a in attrs):
                return "гифка", ""
            vid = next((a for a in attrs if isinstance(a, DocumentAttributeVideo)), None)
            if vid:
                return ("кружок" if getattr(vid, "round_message", False) else "видео"), ""
            fname_attr = next((a for a in attrs if isinstance(a, DocumentAttributeFilename)), None)
            fname = str(getattr(fname_attr, "file_name", "") or "").strip()[:120]
            aud = next((a for a in attrs if isinstance(a, DocumentAttributeAudio)), None)
            if aud:
                is_voice = bool(getattr(aud, "voice", False))
                dur_s = int(getattr(aud, "duration", 0) or 0)
                dur_txt = f"{dur_s // 60}:{dur_s % 60:02d}" if dur_s > 0 else ""
                if is_voice:
                    return "голосовое", (f"длительность {dur_txt}" if dur_txt else "")
                perf = str(getattr(aud, "performer", "") or "").strip()[:100]
                title = str(getattr(aud, "title", "") or "").strip()[:120]
                meta_parts: list[str] = []
                if perf and title:
                    meta_parts.append(f"Трек: {perf} — {title}")
                elif title:
                    meta_parts.append(f"Трек: {title}")
                elif perf:
                    meta_parts.append(f"Исполнитель: {perf}")
                if dur_txt:
                    meta_parts.append(f"({dur_txt})")
                if fname and fname.lower() not in (f"{perf} - {title}".lower(), title.lower()):
                    meta_parts.append(f"[файл: {fname}]")
                return "аудио", " ".join(meta_parts).strip()
            doc_sz = int(getattr(media.document, "size", 0) or 0)
            sz_bit = (f" ({doc_sz / 1024.0:.1f} КБ)" if doc_sz >= 1024 else f" ({doc_sz} Б)") if doc_sz > 0 else ""
            if mime.startswith("image/"):
                return "картинка-файл", (f"файл: {fname}{sz_bit}" if fname else "")
            return f"файл:{mime or 'unknown'}", (f"файл: {fname}{sz_bit}" if fname else "")
        wp_lbl, wp_desc = extract_webpage_preview(msg)
        if wp_lbl:
            return wp_lbl, wp_desc
        psnap = extract_poll_snapshot(msg, 0, 0)
        if psnap:
            return "опрос", format_poll_media_desc(psnap)
        if isinstance(media, MessageMediaDice) or type(media).__name__ == "MessageMediaDice":
            return "кубик", format_dice_desc(
                str(getattr(media, "emoticon", "") or "🎲"),
                getattr(media, "value", None),
            )
        mcls = type(media).__name__
        if mcls == "MessageMediaStory":
            sid_s = getattr(media, "id", None)
            return "сторис", (f"сторис #{sid_s}" if sid_s else "сторис")
        if mcls == "MessageMediaVenue":
            vt = str(getattr(media, "title", "") or "").strip()[:100]
            va = str(getattr(media, "address", "") or "").strip()[:120]
            vdesc = f"{vt} ({va})" if (vt and va) else (vt or va or "место")
            return "геометка", vdesc
        if mcls in ("MessageMediaGeo", "MessageMediaGeoLive"):
            g_obj = getattr(media, "geo", None)
            lat, lon = getattr(g_obj, "lat", None), getattr(g_obj, "long", None)
            return "геометка", (f"{float(lat):.5f}, {float(lon):.5f}" if lat is not None and lon is not None else "локация")
        if mcls == "MessageMediaContact":
            cfn = f"{getattr(media, 'first_name', '') or ''} {getattr(media, 'last_name', '') or ''}".strip()
            cph = str(getattr(media, "phone_number", "") or "").strip()
            cdesc = f"{cfn} ({cph})" if (cfn and cph) else (cfn or cph or "контакт")
            return "контакт", cdesc[:160]
        if mcls == "MessageMediaGame":
            gm_t = str(getattr(getattr(media, "game", None), "title", "") or "").strip()[:120]
            return "игра", gm_t or "Telegram-игра"
        return mcls, ""

    @staticmethod
    def _extract_thread_id(msg) -> int:
        """Extract Telegram Forum Topic ID (reply_to_top_id) when message lives in a forum topic, else 0."""
        rt = getattr(msg, "reply_to", None)
        if not rt or not getattr(rt, "forum_topic", False):
            return 0
        return int(getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None) or 0)

    def _on_helper_state(self, name: str, ok: bool, detail: str = "") -> None:
        """A helper layer answered or failed (director, initiative, embeddings, art, lore, memory): Embro hears of outages."""
        if not getattr(self, "client", None) or not getattr(self, "authorized", False):
            return
        if ok and name in ("director", "initiative", "embeddings") and hasattr(self.llm, "clear_opencode_go_429"):
            self.llm.clear_opencode_go_429()
        if ok and self.diag.helper_healthy(name):
            return
        fallback_detail = ""
        if (
            not ok
            and not detail
            and name in ("director", "initiative", "embeddings")
            and hasattr(self.llm, "is_opencode_go_cooled")
            and self.llm.is_opencode_go_cooled()
        ):
            fallback_detail = str(getattr(self.llm, "_opencode_limit_text", "") or "")
        self._spawn_bg(self.diag.note_helper(
            name, ok, detail or fallback_detail,
            alert_fn=self._send_owner_alert,
        ))

    async def _on_llm_usage(self, rec: dict[str, Any]) -> None:
        try:
            await self.db.log_model_usage(
                subsystem=str(rec.get("subsystem") or "main_llm"),
                operation=rec.get("operation") or "",
                error_kind=rec.get("error_kind") or "",
                http_status=rec.get("http_status"),
                model=str(rec.get("model") or ""),
                chat_id=int(rec.get("chat_id") or 0),
                user_id=int(rec.get("user_id") or 0),
                turn_id=str(rec.get("turn_id") or ""),
                input_tokens=int(rec.get("input_tokens") or 0),
                cached_tokens=int(rec.get("cached_tokens") or 0),
                output_tokens=int(rec.get("output_tokens") or 0),
                reasoning_tokens=int(rec.get("reasoning_tokens") or 0),
                images_count=int(rec.get("images_count") or 0),
                latency_ms=int(rec.get("latency_ms") or 0),
                ok=bool(rec.get("ok", True)),
                error=str(rec.get("error") or ""),
            )
        except Exception:
            pass

    async def _maybe_notify_ai_reviewer(self) -> None:
        """Quietly DM Embro (at most once per 24h) when enough unreviewed turns/anomalies accumulate."""
        try:
            st = await self.db.get_ai_reviewer_status()
            if not st.get("needs_review") or not st.get("dm_enabled"):
                return
            now = time.time()
            last_dm = float(st.get("last_dm_ts") or 0.0)
            if now - last_dm < 86400.0:
                return
            await self.db.set_setting("ai_review_last_dm_ts", str(int(now)))
            reasons_s = "; ".join(st.get("reasons") or ())
            dm_txt = (
                "📊 Пора позвать ИИ-Оценщика (Antigravity) на ревью Славика!\n"
                f"• Причина: {reasons_s}\n"
                f"• Новых ходов: {st['unreviewed_turns']} (подозрительных: {st['unreviewed_anomalies']}, ошибок: {st['unreviewed_errors']})\n"
                f"• Открой панель (#mem_telemetry) или напиши Antigravity: «Проведи ИИ-ревью Славика»"
            )
            await self._send_owner_alert(dm_txt)
        except Exception as e:
            log.debug("AI reviewer DM check skipped: %s", e)

    async def _send_owner_alert(self, text: str) -> bool:
        if not self.client or not self.authorized or not self.settings.owner_id:
            return False
        try:
            return bool(await self.sender.send_burst(
                self.client, int(self.settings.owner_id), text, burst_enabled=False
            ))
        except Exception as e:
            log.debug("Owner DM alert skipped: %s", e)
            return False

    async def _handle_chat_access_error(self, chat_id: int, chat_title: str, exc: BaseException) -> None:
        """Gracefully handle kicks/bans/mutes (ChannelPrivateError / UserBannedInChannelError / ChatWriteForbiddenError)
        without noisy tracebacks: auto-disable the kicked chat and alert Embro once in DM."""
        cid = int(chat_id)
        title = chat_title or str(cid)
        ename = type(exc).__name__
        emit_event(
            "error_access",
            chat_id=cid,
            ok=False,
            data={"title": title, "error_type": ename},
            error=str(exc)[:240],
        )
        if isinstance(exc, (ChannelPrivateError, UserBannedInChannelError)):
            log.warning("Access revoked in chat=%s (%s): %s -> auto-disabling chat", cid, title, ename)
            try:
                await self.db.update_chat(cid, enabled=0)
                await self.db.log_audit("chat_kicked", chat_id=cid, summary=f"Auto-disabled after {ename}", error=str(exc)[:200])
            except Exception:
                pass
            if cid not in self._kick_alerted:
                self._kick_alerted.add(cid)
                await self._send_owner_alert(
                    f"⚠️ Пропал доступ к чату «{title}» (`{cid}`): `{ename}` — вероятно кик или бан. "
                    f"Автоматически выключил этот чат, чтобы не ловить ошибки."
                )
        else:
            log.warning("Write forbidden in chat=%s (%s): %s", cid, title, ename)
            until_ts = await self._resolve_write_block_until(cid)
            # Re-check at least hourly: an admin may lift the mute early; persist across restarts so muted chats don't burn turns.
            block_until = until_ts
            self.__dict__.setdefault("_rights_retry", {})[cid] = time.time() + 3600
            self._write_blocked_until[cid] = block_until
            try:
                await self.db.set_setting(f"write_blocked_until:{cid}", str(int(block_until)))
            except Exception:
                pass
            emit_event("write_blocked", chat_id=cid, ok=False, data={"until": until_ts, "error_type": ename})
            mute_last = getattr(self, "_mute_alert_last_ts", None)
            if mute_last is None:
                mute_last = {}
                self._mute_alert_last_ts = mute_last
            now_m = time.time()
            if cid not in self._kick_alerted and (now_m - float(mute_last.get(cid, 0.0))) >= 43200.0:
                self._kick_alerted.add(cid)
                mute_last[cid] = now_m
                await self._send_owner_alert(
                    f"⚠️ В чате «{title}» (`{cid}`) запрещена отправка сообщений (`{ename}` — мут или нет прав)."
                )

    OWNER_VIA_ACCOUNT_NAME = "Embro (с аккаунта Славика)"

    async def _handle_outgoing_from_account(self, event) -> None:
        """Messages that leave Slavik's account but were not sent by the bot were typed by Embro by hand.
        Store them as Embro's (not as Slavik's own words) so Slavik can tell the two apart."""
        if event.is_private:
            return
        chat_id = int(event.chat_id)
        mid = int(event.id)
        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled"):
            return
        # The bot marks its sends right after Telegram returns; the update can arrive a moment earlier.
        await asyncio.sleep(4.0)
        if self.sender.is_own_message(chat_id, mid):
            return
        row = await self.db.get_message_by_id(chat_id, mid)
        if row and row.get("is_bot"):
            return
        await self.db.mark_owner_manual(chat_id, mid, ts=event.message.date.timestamp() if event.message.date else None)
        text = extract_text_with_entity_urls(event.message)
        mlabel, mdesc = self._media_label(event.message) if event.media else ("", "")
        receipt = await self.db.ingest_live_message(
            chat_id=chat_id, msg_id=mid, sender_id=int(self.settings.owner_id or 0),
            sender_name=self.OWNER_VIA_ACCOUNT_NAME, sender_username="",
            reply_to_msg_id=real_reply_to_msg_id(event.message),
            text=text, media_type=mlabel, media_desc=mdesc, is_bot=False,
            ts=event.message.date.timestamp() if event.message.date else None,
            max_keep=self.settings.max_stored_msgs_per_chat,
            thread_id=self._extract_thread_id(event.message) if hasattr(self, "_extract_thread_id") else 0,
        )
        self._remember_ingress(receipt)
        await self.outcome_window.ingress(receipt, text, real_reply_to_msg_id(event.message))
        emit_event("owner_via_account", chat_id=chat_id, msg_id=mid, echo_info=False, data={"preview": text[:120]})

    async def _resolve_write_block_until(self, chat_id: int, fallback_sec: float = 900.0) -> float:
        """Real mute end from Telegram (banned_rights.until_date) when available, else a short fallback window."""
        try:
            if self.client and self.me:
                perms = await self.client.get_permissions(int(chat_id), self.me.id)
                br = getattr(getattr(perms, "participant", None), "banned_rights", None)
                until = getattr(br, "until_date", None) if br else None
                if until is not None and getattr(br, "send_messages", False):
                    ts = until.timestamp() if hasattr(until, "timestamp") else float(until)
                    # Telegram uses a far-future date (or 0) for "forever"
                    return ts if ts > time.time() else time.time() + 86400.0 * 365
        except Exception as e:
            log.debug("write block resolve failed chat=%s: %s", chat_id, e)
        return time.time() + fallback_sec

    async def _blocked_for_turn(self, cid):
        if not self._is_write_blocked(cid):
            return False
        if not self.client or not self.me:
            return True
        retry = self.__dict__.setdefault("_rights_retry", {})
        if retry.get(cid, 0) <= time.time():
            retry[cid] = time.time() + 3600
            try:
                permissions = await asyncio.wait_for(self.client.get_permissions(cid, self.me.id), 3)
                chat_entity = None
                if not (getattr(permissions, "is_creator", False) or getattr(permissions, "is_admin", False)):
                    if hasattr(self.client, "get_entity"):
                        chat_entity = await asyncio.wait_for(self.client.get_entity(cid), 3)
                if _permissions_allow_send(permissions, chat_entity) is True:
                    self._write_blocked_until.pop(cid, None)
                    await self.db.set_setting(f"write_blocked_until:{cid}", "")
                    return False
            except Exception as exc:
                log.debug("Mute recheck failed: %s", exc)
        return True

    def _is_write_blocked(self, chat_id: int) -> bool:
        cid = int(chat_id)
        until = self._write_blocked_until.get(cid)
        if until is None:
            return False
        if until <= time.time():
            self._write_blocked_until.pop(cid, None)
            self._kick_alerted.discard(cid)
            try:
                self._spawn_bg(self.db.set_setting(f"write_blocked_until:{cid}", ""))
            except Exception:
                pass
            return False
        return True

    _CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\U00020000-\U000dffff\ufffd]")
    _CJK_BRACKET_GLITCH_RE = re.compile(r"[【】「」『』〔〕《》]{2,}|】【")
    _CTRL_TAIL_GLITCH_RE = re.compile(r"[\t\x00-\x08\x0b\x0c\x0e-\x1f]+[A-Za-z0-9_]{2,}\s*$")
    _FOREIGN_SCRIPT_GLITCH_RE = re.compile(r"[\u0530-\u058f\u0900-\u0dff\u10a0-\u10ff]{2,}")
    _GLUED_LATIN_RE = re.compile(r"[а-яё]{2,}[a-z]{4,}")
    _NON_RU_CYR_RE = re.compile(r"[үөһӊҥ]")
    _INTENTIONAL_SCRIPT_HINT_RE = re.compile(
        r"\b(казах\w*|қазақ\w*|япон\w*|китай\w*|корей\w*|армян\w*|грузин\w*|инди\w*|хинди|телугу|малаялам|тамил\w*|иероглиф\w*|кандзи|хираган\w*|катакан\w*|хангыль|перевод\w*|переведи|как будет|по-японски|по-китайски|по-корейски|по-казахски)\b",
        flags=re.I,
    )

    @classmethod
    def _text_integrity_issue(cls, draft: str, trigger_text: str = "") -> str:
        """Decoding-glitch check (protocol, not meaning): script the model never meant to emit.
        Skips code blocks/links, anything the trigger itself contains, and intentional translation/script requests."""
        d = re.sub(r"```.*?```|`[^`]*`|https?://\S+", " ", draft or "", flags=re.S)
        trig = trigger_text or ""
        if not re.search(r"[А-Яа-яЁё]", d):
            return ""
        if cls._CTRL_TAIL_GLITCH_RE.search(d) and not cls._CTRL_TAIL_GLITCH_RE.search(trig):
            return "управляющий мусорный хвост в конце ответа"
        script_requested = bool(cls._INTENTIONAL_SCRIPT_HINT_RE.search(trig))
        if not script_requested and cls._CJK_RE.search(d) and not cls._CJK_RE.search(trig):
            return "иероглифы в русском тексте"
        if not script_requested and cls._CJK_BRACKET_GLITCH_RE.search(d) and not cls._CJK_BRACKET_GLITCH_RE.search(trig):
            return "артефактные CJK-скобки в русском тексте"
        if not script_requested and cls._FOREIGN_SCRIPT_GLITCH_RE.search(d) and not cls._FOREIGN_SCRIPT_GLITCH_RE.search(trig):
            return "посторонняя письменность в русском тексте"
        if not script_requested and cls._NON_RU_CYR_RE.search(d.lower()) and not cls._NON_RU_CYR_RE.search(trig.lower()):
            return "буквы чужой кириллицы"
        m = cls._GLUED_LATIN_RE.search(d.lower())
        if m and m.group(0) not in trig.lower():
            return f"латиница приклеена к русскому слову «{m.group(0)[:30]}»"
        return ""

    @staticmethod
    async def _extract_video_audio_ogg(video_bytes: bytes) -> bytes:
        """Extract mono 16kHz OGG audio track from a Telegram video_note (кружок) via host ffmpeg."""
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "vnote.mp4"
            out = Path(td) / "vnote.ogg"
            inp.write_bytes(video_bytes)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", str(inp), "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "libopus", "-b:a", "24k", str(out),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return b""
            return out.read_bytes() if out.is_file() and out.stat().st_size > 100 else b""

    async def _auto_transcribe_incoming(
        self,
        msg,
        *,
        chat_id: int,
        chat: dict[str, Any],
        thread_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        reply_to_id: Optional[int],
        stored_text: str,
        media_label: str,
    ) -> None:
        """Our #3: Background auto-transcription of incoming voice & round video_note messages in enabled chats."""
        try:
            size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
            if size > 8_000_000:
                return
            doc = getattr(getattr(msg, "media", None), "document", None)
            attrs = getattr(doc, "attributes", None) or []
            dur = 0
            for a in attrs:
                if hasattr(a, "duration") and a.duration:
                    dur = max(dur, int(a.duration))
            if dur > 120:
                return
            aud_mdl = chat.get("audio_model_override") or self.settings.default_audio_model
            raw = await self.client.download_media(msg, file=bytes)
            if not raw or len(raw) > 8_000_000:
                return
            if media_label == "кружок":
                audio_raw = await self._extract_video_audio_ogg(raw)
                if not audio_raw:
                    return
                tr = await self.llm.transcribe_audio(audio_raw, mime_type="audio/ogg", model=aud_mdl)
            else:
                mime = (getattr(doc, "mime_type", None) or "audio/ogg") if doc else "audio/ogg"
                tr = await self.llm.transcribe_audio(raw, mime_type=mime, model=aud_mdl)
            tr = (tr or "").strip()
            if not tr:
                return
            desc = f"Расшифровка ({media_label}): {tr}"
            await self.db.save_message(
                chat_id=chat_id, msg_id=msg.id, sender_id=sender_id,
                sender_name=sender_name, sender_username=sender_username,
                reply_to_msg_id=reply_to_id, text=stored_text,
                media_type=media_label, media_desc=desc, is_bot=False,
                thread_id=thread_id,
            )
            await self.vec_mem.index_single_message(
                chat_id=chat_id, msg_id=msg.id, author=sender_name,
                text=stored_text, media_desc=desc, thread_id=thread_id,
            )
        except Exception as e:
            log.debug("Auto-STT skipped chat=%s msg=%s: %s", chat_id, getattr(msg, "id", 0), e)

    async def _auto_archive_chat_media(self, msg, *, chat_id: int, chat: dict[str, Any], **kwargs) -> None:
        from .llm import ihkdev_safety_scope
        with ihkdev_safety_scope(allow_nsfw=bool(chat.get("allow_nsfw")), chat_id=chat_id):
            await self._archive_media_scoped(msg, chat_id=chat_id, chat=chat, **kwargs)

    async def _archive_media_scoped(
        self,
        msg,
        *,
        chat_id: int,
        chat: dict[str, Any],
        sender_id: int,
        sender_name: str,
        media_label: str,
        caption: str = "",
        existing_desc: str = "",
    ) -> None:
        """Self-learning per-chat visual gallery archiver (strictly isolated by chat_id!).
        Quietly saves unique photos & representative stickers of each chat with dHash dedup,
        MediaEgressGate NSFW protection, compact resizing, Vision description, and vector indexing."""
        try:
            now = time.time()
            if now - self._last_gallery_ts.get(chat_id, 0.0) < 10.0:
                return
            self._last_gallery_ts[chat_id] = now

            if media_label not in ("фото", "картинка-файл", "стикер", "гифка"):
                return
            size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
            if size > 8_000_000:
                return

            pack_short = ""
            st_emoji = ""
            st_set_id = 0
            st_set_hash = 0
            is_sticker = (media_label == "стикер")
            is_gif = (media_label == "гифка")
            msg_doc = msg.media.document if (isinstance(getattr(msg, "media", None), MessageMediaDocument) and msg.media.document) else None
            if is_sticker and msg_doc is not None:
                attrs = msg_doc.attributes or []
                st_attr = next((a for a in attrs if isinstance(a, DocumentAttributeSticker)), None)
                if st_attr:
                    st_emoji = (getattr(st_attr, "alt", "") or "").strip()[:4]
                    ss = getattr(st_attr, "stickerset", None)
                    st_set_id = int(getattr(ss, "id", 0) or 0)
                    st_set_hash = int(getattr(ss, "access_hash", 0) or 0)
                    pack_short = str(getattr(ss, "short_name", "") or getattr(ss, "id", "") or "").strip()[:48]
                if pack_short and await self.db.count_chat_auto_pack_stickers(chat_id, pack_short) >= 4:
                    return

            raw, mime = await download_best_visual(self.client, msg, max_bytes=12_000_000)
            if not raw or len(raw) < 400:
                return

            # Chat-learned native GIFs: check NSFW, describe, and save directly into saved_gifs + vec_mem (0 bytes on disk!)
            if is_gif:
                if msg_doc is None or not getattr(msg_doc, "id", None):
                    return
                if not chat.get("allow_nsfw", 0):
                    from .llm import resolve_vision_model
                    _aux_g = chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                    _main_g = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                    _vis_g = await resolve_vision_model(self.db, chat, self.settings, fallback=_aux_g)
                    verdict_g = await self.media_gate.check_bytes(
                        raw, mime_hint=mime or "image/jpeg",
                        vision_model=_vis_g,
                        fallback_models=[m for m in (_aux_g, _main_g) if m],
                        chat_id=chat_id, user_id=sender_id, label="auto_gallery:гифка",
                    )
                    if not verdict_g.get("safe"):
                        return
                from .llm import is_usable_vision_desc
                gdesc = (existing_desc or "").strip()
                if gdesc and not is_usable_vision_desc(gdesc):
                    gdesc = ""
                allow_nsfw_g = bool(chat.get("allow_nsfw", 0))
                if not gdesc or len(gdesc) < 12:
                    from .llm import preferred_muse_vision_fallbacks, preferred_muse_vision_model, resolve_vision_model
                    vis_mdl = await resolve_vision_model(self.db, chat, self.settings)
                    _explicit_non_muse = bool(vis_mdl and "muse-ember" not in vis_mdl.lower() and "muse-spark" not in vis_mdl.lower())
                    pref_muse_g = "" if (allow_nsfw_g or chat.get("vision_model_override") or _explicit_non_muse) else preferred_muse_vision_model(self.settings)
                    try:
                        gdesc = (
                            await self.llm.vision_describe(
                                raw, mime_type=mime or "image/jpeg",
                                prompt="Кратко (8-14 слов на русском) опиши эту GIF-анимацию: кто/что, эмоция, текст на картинке и для какой реакции в чате подходит.",
                                model=(pref_muse_g or vis_mdl),
                                fallback_models=(preferred_muse_vision_fallbacks(self.settings, vis_mdl) if pref_muse_g else None),
                                allow_nsfw=allow_nsfw_g,
                                reasoning_effort=("minimal" if pref_muse_g else "none"),
                            ) or ""
                        ).strip()
                    except Exception:
                        gdesc = ""
                if gdesc and not is_usable_vision_desc(gdesc):
                    log.debug("Rejected unusable GIF vision description on chat=%s msg=%s: %s", chat_id, msg.id, gdesc[:100])
                    gdesc = ""
                if gdesc and hasattr(self.db, "upsert_saved_gif"):
                    gdid = int(msg_doc.id)
                    await self.db.upsert_saved_gif(
                        doc_id=gdid,
                        access_hash=int(msg_doc.access_hash),
                        file_reference_b64=base64.b64encode(getattr(msg_doc, "file_reference", b"") or b"").decode("ascii"),
                        chat_scope=int(chat_id),
                        source="chat",
                        query_hint=str(caption or "")[:120],
                        description=gdesc[:240],
                        mood_tags=f"{sender_name} {caption}".strip()[:160],
                        mime_type=str(getattr(msg_doc, "mime_type", None) or "video/mp4"),
                        approved=1,
                        vision_done=1,
                        source_chat_id=int(chat_id),
                        source_msg_id=int(msg.id),
                    )
                    try:
                        await self.db.update_message_media_desc(chat_id, int(msg.id), gdesc[:500])
                    except Exception:
                        pass
                    if self.vec_mem is not None:
                        await self.vec_mem.enqueue_item({
                            "chat_id": int(chat_id),
                            "thread_id": 0,
                            "kind": "gif",
                            "ref_id": gdid,
                            "ts": now,
                            "author": f"гифка [чат от {sender_name}]"[:64],
                            "text": f"{gdesc} | {caption}".strip()[:600],
                        })
                return

            dh = compute_dhash(raw)
            if not dh:
                return
            dup_item = await self.db.find_media_by_dhash(chat_id, dh)
            if dup_item:
                from .llm import is_usable_vision_desc
                dup_desc = str(dup_item.get("vision_desc") or "").strip()
                if dup_desc and is_usable_vision_desc(dup_desc):
                    try:
                        await self.db.update_message_media_desc(chat_id, int(msg.id), dup_desc[:500])
                    except Exception:
                        pass
                return

            # Fail-closed NSFW safety gate BEFORE saving into gallery!
            if not chat.get("allow_nsfw", 0):
                from .llm import resolve_vision_model
                _aux_g = chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                _main_g = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                _vis_g = await resolve_vision_model(self.db, chat, self.settings, fallback=_aux_g)
                verdict = await self.media_gate.check_bytes(
                    raw,
                    mime_hint=mime or "image/jpeg",
                    vision_model=_vis_g,
                    fallback_models=[m for m in (_aux_g, _main_g) if m],
                    chat_id=chat_id,
                    user_id=sender_id,
                    label=f"auto_gallery:{media_label}",
                )
                if not verdict.get("safe"):
                    return

            # Crisp reference quality while keeping disk lean (~80-220 KB per item; preserves neutral alpha backdrop)
            def _compress_sync(b: bytes, as_webp: bool) -> tuple[bytes, str, str]:
                with Image.open(io.BytesIO(b)) as im_raw:
                    im = ImageOps.exif_transpose(im_raw)
                    if as_webp:
                        im = im.convert("RGBA")
                        im.thumbnail((512, 512), Image.Resampling.LANCZOS)
                        out = io.BytesIO()
                        im.save(out, format="WEBP", quality=88, method=4)
                        return out.getvalue(), "image/webp", "webp"
                    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
                    if has_alpha:
                        rgba = im.convert("RGBA")
                        rgba.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                        bg = Image.new("RGB", rgba.size, (240, 240, 240))
                        bg.paste(rgba, mask=rgba.split()[-1])
                        im = bg
                    else:
                        im = im.convert("RGB")
                        im.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                    out = io.BytesIO()
                    im.save(out, format="JPEG", quality=90, optimize=True)
                    return out.getvalue(), "image/jpeg", "jpg"

            comp_bytes, comp_mime, ext = await asyncio.to_thread(_compress_sync, raw, is_sticker)

            desc = (existing_desc or "").strip()
            allow_nsfw = bool(chat.get("allow_nsfw", 0))
            if not desc or len(desc) < 12:
                from .llm import preferred_muse_vision_fallbacks, preferred_muse_vision_model, resolve_vision_model
                vis_mdl = await resolve_vision_model(self.db, chat, self.settings)
                pref_muse_ag = "" if (allow_nsfw or chat.get("vision_model_override")) else preferred_muse_vision_model(self.settings)
                v_prompt = (
                    "Кратко (1-2 предложения на русском) опиши стиль, персонажа, эмоции и текст этого стикера для базы референсов чата."
                    if is_sticker else
                    "Кратко (1-2 предложения на русском) опиши кто/что изображено, стиль и текст на этой картинке для визуальной памяти чата."
                )
                try:
                    desc = (
                        await visual_identity.describe(self, msg, chat,
                            comp_bytes,
                            mime_type=comp_mime,
                            prompt=v_prompt,
                            model=(pref_muse_ag or vis_mdl),
                            fallback_models=(preferred_muse_vision_fallbacks(self.settings, vis_mdl) if pref_muse_ag else None),
                            allow_nsfw=allow_nsfw,
                            reasoning_effort=("minimal" if pref_muse_ag else "none"),
                        ) or ""
                    ).strip()
                except Exception:
                    desc = ""

            cdir = self._gallery_dir / f"chat_{int(chat_id)}"
            cdir.mkdir(parents=True, exist_ok=True)
            fp = cdir / f"auto_{int(now)}_{uuid.uuid4().hex[:6]}.{ext}"
            fp.write_bytes(comp_bytes)

            tags_parts = [media_label, sender_name]
            if pack_short:
                tags_parts.append(f"pack:{pack_short}")
            if st_emoji:
                tags_parts.append(st_emoji)
            tags_str = ", ".join(p for p in tags_parts if p)[:280]
            title = (
                f"Стикер ({sender_name}{': ' + pack_short if pack_short else ''})"
                if is_sticker else
                auto_photo_title_from_desc(desc, sender_name, limit=80)
            )
            from .llm import is_usable_vision_desc
            if desc and not is_usable_vision_desc(desc):
                log.debug("Rejected unusable image vision description on chat=%s msg=%s: %s", chat_id, msg.id, desc[:100])
                desc = ""
            vid = await self.db.save_media_item(
                chat_id=chat_id,
                source_msg_id=int(msg.id),
                media_kind=("sticker" if is_sticker else "photo"),
                title=title[:140],
                tags=tags_str,
                note=caption[:300],
                vision_desc=desc[:500],
                file_path=str(fp),
                mime_type=comp_mime,
                added_by=sender_id,
                dhash=dh,
                source_kind=("auto_sticker" if is_sticker else "auto_photo"),
                sender_name=sender_name,
            )
            if desc:
                try:
                    await self.db.update_message_media_desc(chat_id, int(msg.id), desc[:500])
                except Exception:
                    pass
            if vid:
                await self.vec_mem.enqueue_item({
                    "chat_id": chat_id,
                    "thread_id": 0,
                    "kind": "vault",
                    "ref_id": int(vid),
                    "ts": now,
                    "author": f"галерея #{vid} [{media_label} от {sender_name}]",
                    "text": f"{title} {tags_str} {desc}".strip(),
                })
                # Ref Engine 2.0: separate caption_text, local Tesseract + VLM OCR (pixels!) & visual_desc
                ref_ocr_text = ""
                try:
                    ref_res = await self.ref_engine.index_media_record(
                        chat_id=chat_id,
                        source_kind="vault",
                        source_ref=str(vid),
                        media_kind=media_label,
                        file_path=str(fp),
                        caption_text=str(caption or ""),
                        visual_desc=str(desc or ""),
                        img_bytes=comp_bytes,
                        allow_nsfw=allow_nsfw,
                    )
                    ref_ocr_text = str((ref_res or {}).get("ocr_text") or "").strip()
                except Exception as ocr_e:
                    log.debug("RefEngine OCR index skipped: %s", ocr_e)
                # Also save native Telegram sticker doc_id (chat-scoped) so Slavik can reuse chat's favorite stickers natively!
                if is_sticker and msg_doc is not None and getattr(msg_doc, "id", None) and desc:
                    try:
                        from .sticker_gif_engine import ocr_sticker_pil
                        from .tool_domains.batch_helpers import enrich_sticker_mood_tags

                        st_ocr = ref_ocr_text
                        if not st_ocr:
                            try:
                                with Image.open(io.BytesIO(comp_bytes)) as _im_st:
                                    st_ocr = await asyncio.to_thread(ocr_sticker_pil, _im_st.copy())
                            except Exception:
                                st_ocr = ""
                        sdid = int(msg_doc.id)
                        st_tags = enrich_sticker_mood_tags(st_emoji, f"{pack_short} {caption}".strip())
                        await self.db.upsert_sticker(
                            doc_id=sdid,
                            access_hash=int(msg_doc.access_hash),
                            file_reference_b64=base64.b64encode(getattr(msg_doc, "file_reference", b"") or b"").decode("ascii"),
                            pack_short=pack_short or f"chat_{int(chat_id)}",
                            pack_title=pack_short or "Стикеры чата",
                            alt_emoji=st_emoji,
                            description=desc[:200],
                            mood_tags=st_tags,
                            mime_type=str(getattr(msg_doc, "mime_type", None) or "image/webp"),
                            approved=1,
                            added_by=int(sender_id or 0),
                            preserve_rejected=True,
                            preserve_existing_meta=True,
                            ocr_text=st_ocr,
                            chat_scope=int(chat_id),
                            vision_done=1,
                            set_id=st_set_id,
                            set_access_hash=st_set_hash,
                        )
                        if self.vec_mem is not None:
                            await self.vec_mem.enqueue_item({
                                "chat_id": int(chat_id),
                                "thread_id": 0,
                                "kind": "sticker",
                                "ref_id": sdid,
                                "ts": now,
                                "author": f"стикер {st_emoji} [{pack_short or 'чат'}]"[:64],
                                "text": f"{st_emoji} | {desc} | {st_ocr} | {st_tags}"[:600],
                            })
                    except Exception as st_auto_e:
                        log.debug("Chat-native sticker auto-learn skipped: %s", st_auto_e)
                await self.db.rotate_chat_auto_gallery(chat_id, max_auto=160)
        except Exception as e:
            log.warning("auto_archive_chat_media skipped chat=%s msg=%s: %s", chat_id, getattr(msg, "id", 0), e)

    async def _describe_incoming_media(self, msg, chat: dict[str, Any]) -> tuple[str, str]:
        if not msg or not msg.media:
            return "", ""
        if type(msg.media).__name__ == "MessageMediaStory" and self.client is not None:
            msg = await unwrap_story_media(self.client, msg)
        label, cheap_desc = self._media_label(msg)
        allow_nsfw = bool(chat.get("allow_nsfw", 0))
        from .llm import ihkdev_safety_scope, resolve_vision_model
        vis_mdl = await resolve_vision_model(self.db, chat, self.settings)
        aud_mdl = chat.get("audio_model_override") or self.settings.default_audio_model
        size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
        with ihkdev_safety_scope(allow_nsfw=allow_nsfw, chat_id=int(chat.get("chat_id") or 0)):
            return await self._describe_incoming_media_scoped(
                msg, chat, label=label, cheap_desc=cheap_desc, allow_nsfw=allow_nsfw,
                vis_mdl=vis_mdl, aud_mdl=aud_mdl, size=size,
            )

    async def _describe_incoming_media_scoped(
        self, msg, chat: dict[str, Any], *, label: str, cheap_desc: str, allow_nsfw: bool, vis_mdl: str, aud_mdl: str, size: int,
    ) -> tuple[str, str]:
        try:
            if isinstance(msg.media, MessageMediaPhoto):
                raw = await self.client.download_media(msg, file=bytes)
                if raw:
                    return "фото", await visual_identity.describe(self, msg, chat,
                        raw,
                        mime_type="image/jpeg",
                        prompt=(
                            "Кратко и точно опиши на русском, что изображено на картинке (2–3 предложения). "
                            "Если это график, диаграмма или таблица — обязательно перечисли заголовок, цвета и значения ключевых сегментов/легенды."
                        ),
                        model=vis_mdl,
                        allow_nsfw=allow_nsfw,
                    )
                return "фото", ""
            if isinstance(msg.media, MessageMediaDocument) and msg.media.document:
                doc = msg.media.document
                mime = doc.mime_type or ""
                if label == "стикер":
                    pack_lbl = ""
                    try:
                        pack_lbl = await self.enrichment.resolve_sticker_pack_label(self.client, msg)
                    except Exception:
                        pack_lbl = ""
                    desc = pack_lbl or cheap_desc
                    if mime == "image/webp" and size <= 1_000_000:
                        raw = await self.client.download_media(msg, file=bytes)
                        if raw:
                            vd = await visual_identity.describe(self, msg, chat,
                                raw, mime_type="image/webp",
                                prompt="Кратко (до 12 слов) опиши этот стикер и его эмоцию.",
                                model=vis_mdl,
                                allow_nsfw=allow_nsfw,
                            )
                            if vd:
                                desc = f"{pack_lbl} | {vd}" if pack_lbl else vd
                    elif mime in ("video/webm", "application/x-tgsticker"):
                        thumb, t_mime = await download_best_visual(self.client, msg, max_bytes=8_000_000)
                        if thumb:
                            vd = await visual_identity.describe(self, msg, chat,
                                thumb, mime_type=t_mime or "image/png",
                                prompt="Кратко (до 12 слов) опиши этот стикер и его эмоцию.",
                                model=vis_mdl,
                                allow_nsfw=allow_nsfw,
                            )
                            if vd:
                                desc = f"{pack_lbl} | {vd}" if pack_lbl else vd
                    return "стикер", desc
                if label in ("голосовое", "аудио") or "audio" in mime:
                    meta_prefix = (cheap_desc or "").strip()
                    # Check the size BEFORE downloading (previously a 1 GB audio file was fully downloaded first)
                    if size and size > MAX_AUDIO_BYTES:
                        return label or "аудио", meta_prefix
                    raw = await self.client.download_media(msg, file=bytes)
                    if raw and len(raw) <= MAX_AUDIO_BYTES:
                        tr = (await self.llm.transcribe_audio(raw, mime_type=mime or "audio/ogg", model=aud_mdl) or "").strip()
                        if meta_prefix and label == "аудио":
                            full_desc = f"{meta_prefix} | Текст/вокал: {tr}" if tr else meta_prefix
                            return "аудио", full_desc
                        return label or "голосовое", (tr or meta_prefix)
                    return label or "голосовое", meta_prefix
                if label == "кружок":
                    parts_desc: list[str] = []
                    raw_v = None
                    if size <= 18_000_000:
                        raw_v = await self.client.download_media(msg, file=bytes)
                        if raw_v and len(raw_v) <= 18_000_000 and self.settings.openrouter_api_key and hasattr(self.llm, "video_describe"):
                            try:
                                vid_mdl = await self.db.get_setting("video_model", self.settings.default_video_model)
                                vd_res = await asyncio.wait_for(
                                    self.llm.video_describe(
                                        raw_v, mime_type=mime or "video/mp4",
                                        prompt="Кратко (2–3 предложения на русском) опиши видео-кружок в динамике: кто в кадре, что делает, эмоции и детали.",
                                        model=vid_mdl, include_audio=True, audio_model=aud_mdl,
                                        vision_fallback_model=vis_mdl, allow_nsfw=allow_nsfw,
                                    ),
                                    timeout=45.0,
                                )
                                if vd_res.get("ok") and vd_res.get("text"):
                                    return label, str(vd_res["text"])[:500]
                            except Exception:
                                pass
                        if raw_v and len(raw_v) <= 12_000_000:
                            ogg = await self._extract_video_audio_ogg(raw_v)
                            if ogg:
                                tr = (await self.llm.transcribe_audio(ogg, mime_type="audio/ogg", model=aud_mdl) or "").strip()
                                if tr:
                                    parts_desc.append(f"Речь в кружке: {tr}")
                    thumb, t_mime = await download_best_visual(
                        self.client, msg, max_bytes=12_000_000, preloaded_video=raw_v
                    )
                    if thumb:
                        vd = await self.llm.vision_describe(
                            thumb, mime_type=t_mime or "image/png",
                            prompt="Кратко (1 предложение) опиши этот кадр кружка.",
                            model=vis_mdl,
                            allow_nsfw=allow_nsfw,
                        )
                        if vd:
                            parts_desc.append(f"Кадр: {vd}")
                    return label, " | ".join(parts_desc)
                if label in ("гифка", "видео"):
                    if size <= 18_000_000 and self.settings.openrouter_api_key and hasattr(self.llm, "video_describe"):
                        try:
                            raw_v = await self.client.download_media(msg, file=bytes)
                            if raw_v and len(raw_v) <= 18_000_000:
                                vid_mdl = await self.db.get_setting("video_model", self.settings.default_video_model)
                                vd_res = await asyncio.wait_for(
                                    self.llm.video_describe(
                                        raw_v, mime_type=mime or "video/mp4",
                                        prompt=f"Кратко (2–3 предложения на русском) опиши {label} в динамике: сюжет, действия, текст в кадре и суть.",
                                        model=vid_mdl, include_audio=(label == "видео"), audio_model=aud_mdl,
                                        vision_fallback_model=vis_mdl, allow_nsfw=allow_nsfw,
                                    ),
                                    timeout=45.0,
                                )
                                if vd_res.get("ok") and vd_res.get("text"):
                                    return label, str(vd_res["text"])[:500]
                        except Exception:
                            pass
                    thumb, t_mime = await download_best_visual(self.client, msg, max_bytes=12_000_000)
                    if thumb:
                        vd = await self.llm.vision_describe(
                            thumb, mime_type=t_mime or "image/png",
                            prompt=f"Кратко (1 предложение) опиши этот кадр ({label}).",
                            model=vis_mdl,
                            allow_nsfw=allow_nsfw,
                        )
                        return label, vd
                    return label, cheap_desc
                if mime in ("image/jpeg", "image/png", "image/webp") and size <= MAX_IMAGE_BYTES:
                    raw = await self.client.download_media(msg, file=bytes)
                    if raw:
                        return "картинка-файл", await visual_identity.describe(self, msg, chat,
                            raw, mime_type=mime, model=vis_mdl, allow_nsfw=allow_nsfw,
                            prompt="Кратко опиши картинку, персонажей и видимый текст на русском.",
                        )
                return label, cheap_desc
        except Exception as e:
            log.debug("Media describe error: %s", e)
        return label or type(msg.media).__name__, cheap_desc

    def _record_trigger_meta(self, chat_id: int, msg_id: int, **kwargs: Any) -> None:
        if not chat_id or not msg_id:
            return
        store = getattr(self, "_trigger_meta", None)
        if store is None:
            store = OrderedDict()
            self._trigger_meta = store
        key = (int(chat_id), int(msg_id))
        cur = dict(store.get(key) or {})
        cur.update(kwargs)
        store[key] = cur
        while len(store) > 512:
            store.popitem(last=False)

    def _pop_trigger_meta(self, chat_id: int, msg_id: int) -> dict[str, Any]:
        store = getattr(self, "_trigger_meta", None)
        if not store or not chat_id or not msg_id:
            return {}
        return dict(store.pop((int(chat_id), int(msg_id)), {}) or {})

    def _register_bot_turn(
        self,
        *,
        chat_id: int,
        bot_msg_ids: list[int],
        turn_id: str,
        trigger_kind: str,
        trigger_msg_id: int,
        thread_id: int = 0,
    ) -> None:
        if not chat_id or not bot_msg_ids:
            return
        now = time.time()
        turns_map = getattr(self, "_recent_bot_turns", None)
        if turns_map is None:
            turns_map = OrderedDict()
            self._recent_bot_turns = turns_map
        info = {
            "turn_id": str(turn_id),
            "trigger_kind": str(trigger_kind or "direct"),
            "ts": now,
            "trigger_msg_id": int(trigger_msg_id or 0),
            "thread_id": int(thread_id or 0),
            "bot_msg_id": int(bot_msg_ids[-1]),
            "followups_logged": 0,
        }
        for mid in bot_msg_ids:
            if int(mid) > 0:
                turns_map[(int(chat_id), int(mid))] = dict(info, bot_msg_id=int(mid))
        while len(turns_map) > 1000:
            turns_map.popitem(last=False)
        if trigger_kind in ("context_ai", "spontaneous"):
            auto_map = getattr(self, "_latest_autonomous_by_chat", None)
            if auto_map is None:
                auto_map = {}
                self._latest_autonomous_by_chat = auto_map
            auto_map[(int(chat_id), int(thread_id or 0))] = info

    async def _correlate_incoming_followup(
        self,
        *,
        chat_id: int,
        thread_id: int,
        msg_id: int,
        reply_to_id: Optional[int],
        sender_id: int,
        sender_name: str,
        text: str,
    ) -> None:
        """Correlate human replies to Slavik and post-autonomous follow-up messages back to turn_id."""
        if not hasattr(self.db, "log_chat_feedback"):
            return
        now = time.time()
        turns_map = getattr(self, "_recent_bot_turns", None) or {}
        if reply_to_id:
            hit = turns_map.get((int(chat_id), int(reply_to_id)))
            bot_ts = float(hit["ts"]) if hit else 0.0
            turn_id = str(hit["turn_id"]) if hit else ""
            tkind = str(hit["trigger_kind"]) if hit else ""
            is_bot_target = hit is not None
            if not is_bot_target:
                row = await self.db.get_message_by_id(chat_id, int(reply_to_id))
                if row and row.get("is_bot"):
                    is_bot_target = True
                    bot_ts = float(row.get("ts") or 0.0)
                    if hasattr(self.db, "find_turn_by_sent_msg_id"):
                        tr = await self.db.find_turn_by_sent_msg_id(chat_id, int(reply_to_id))
                        if tr:
                            turn_id = str(tr.get("turn_id") or "")
                            tkind = str(tr.get("trigger_kind") or "")
            if is_bot_target:
                delay = round(max(0.0, now - bot_ts), 2) if bot_ts > 0 else None
                fb_sent = _classify_feedback_sentiment(text, default="engaged")
                await self.db.log_chat_feedback(
                    chat_id=chat_id,
                    turn_id=turn_id,
                    trigger_kind=tkind,
                    bot_msg_id=int(reply_to_id),
                    actor_user_id=int(sender_id or 0),
                    actor_name=sender_name,
                    thread_id=thread_id, followup_msg_id=msg_id,
                    feedback_kind="reply_to_bot",
                    sentiment=fb_sent,
                    delay_sec=delay,
                    preview=text[:240],
                    meta={"reply_msg_id": int(msg_id), "thread_id": int(thread_id or 0)},
                )
                emit_event(
                    "chat_feedback_followup",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=turn_id or None,
                    ok=True,
                    echo_info=False,
                    data={
                        "feedback_kind": "reply_to_bot",
                        "sentiment": fb_sent,
                        "bot_msg_id": int(reply_to_id),
                        "trigger_kind": tkind,
                        "delay_sec": delay,
                        "preview": text[:160],
                    },
                )
                return

        auto_map = getattr(self, "_latest_autonomous_by_chat", None) or {}
        auto_hit = auto_map.get((int(chat_id), int(thread_id or 0)))
        if auto_hit is not None:
            age = now - float(auto_hit.get("ts") or 0.0)
            if 0.0 <= age <= 180.0 and int(auto_hit.get("followups_logged") or 0) < 2:
                auto_hit["followups_logged"] = int(auto_hit.get("followups_logged") or 0) + 1
                fb_auto_sent = _classify_feedback_sentiment(text, default="neutral")
                await self.db.log_chat_feedback(
                    chat_id=chat_id,
                    turn_id=str(auto_hit.get("turn_id") or ""),
                    trigger_kind=str(auto_hit.get("trigger_kind") or ""),
                    bot_msg_id=int(auto_hit.get("bot_msg_id") or 0),
                    actor_user_id=int(sender_id or 0),
                    actor_name=sender_name,
                    thread_id=thread_id, followup_msg_id=msg_id,
                    feedback_kind="post_autonomous_followup",
                    sentiment=fb_auto_sent,
                    delay_sec=round(age, 2),
                    preview=text[:240],
                    meta={"followup_msg_id": int(msg_id), "thread_id": int(thread_id or 0)},
                )
                emit_event(
                    "chat_feedback_followup",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=str(auto_hit.get("turn_id") or "") or None,
                    ok=True,
                    echo_info=False,
                    data={
                        "feedback_kind": "post_autonomous_followup",
                        "sentiment": fb_auto_sent,
                        "bot_msg_id": int(auto_hit.get("bot_msg_id") or 0),
                        "trigger_kind": str(auto_hit.get("trigger_kind") or ""),
                        "delay_sec": round(age, 2),
                        "preview": text[:160],
                    },
                )

    async def _classify_trigger(self, event, text: str, chat: dict[str, Any], is_dm: bool) -> Optional[str]:
        """Classify why Slavik should reply: 'direct' | 'context_ai' | None."""
        cid = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
        mid = int(getattr(event, "id", 0) or 0)
        snd_id = int(getattr(event, "sender_id", 0) or 0)
        if snd_id and snd_id != int(self.settings.owner_id or 0):
            snd_un = str(getattr(getattr(event, "sender", None), "username", "") or "")
            if await self.db.is_user_ignored(snd_id, snd_un):
                self._record_trigger_meta(cid, mid, reason="ignored_sender")
                return None

        if is_dm:
            from .dm_bridge import check_dm_incoming_access
            dm_ok, dm_reason = await check_dm_incoming_access(
                self.client,
                self.db,
                self.games,
                snd_id,
                chat,
                is_owner=(snd_id == int(self.settings.owner_id or 0)),
                is_bot_sender=bool(getattr(getattr(event, "sender", None), "bot", False)),
            )
            self._record_trigger_meta(cid, mid, reason=dm_reason)
            return "direct" if dm_ok else None

        if await self._blocked_for_turn(cid):
            # Muted/restricted: Telegram rejects any send, so a turn would only burn tokens and time.
            self._record_trigger_meta(cid, mid, reason="write_blocked")
            return None

        if not chat.get("enabled"):
            self._record_trigger_meta(cid, mid, reason="chat_disabled")
            return None
        if not _in_active_hours(chat.get("active_hours", "")):
            self._record_trigger_meta(cid, mid, reason="outside_active_hours")
            return None

        low = (text or "").lower()
        stripped = low.lstrip()
        # Ignore ephemeral loading/typing placeholders from companion bots/userbots (e.g. Nyavka «думаю…»)
        if (
            not getattr(getattr(event, "message", None), "media", None)
            and re.fullmatch(
                r"(?:думаю|печатаю|генерирую|ищу|минутку|секунду|подожди|loading|thinking)[\s.…⏳⌛]*",
                stripped.strip(),
            )
        ):
            self._record_trigger_meta(cid, mid, reason="ephemeral_placeholder")
            return None
        # Do NOT butt in when someone explicitly starts a message with @mention of an ignored bot/user in DB
        if stripped.startswith("@"):
            first_tok = stripped.split(None, 1)[0].rstrip(",:!?.;")
            if len(first_tok) >= 2 and await self.db.is_user_ignored(0, first_tok[1:]):
                self._record_trigger_meta(cid, mid, reason=f"ignored_at_mention:{first_tok}")
                return None

        # Independent combinable reply triggers (all enabled modes work together)
        allow_mentions = bool(chat.get("allow_mentions", 1))
        raw_mode = str(chat.get("reply_mode") or "").strip().lower()
        # Whether to join in unasked is decided by Decision-1 from the conversation, never by a random roll.
        allow_ctx_ai = (
            bool(chat.get("allow_context_ai")) or bool(chat.get("allow_spontaneous")) or raw_mode in ("context_ai", "random")
        )
        is_forwarded_msg = bool(getattr(getattr(event, "message", None), "fwd_from", None))

        if allow_mentions:
            if has_real_reply(event):
                try:
                    rep = await event.get_reply_message()
                    if rep and self.me and rep.sender_id == self.me.id:
                        if self._is_bot_loop_throttled(cid, snd_id, kind="direct"):
                            self._record_trigger_meta(cid, mid, reason="bot_loop_cooldown")
                            return None
                        self._record_trigger_meta(cid, mid, reason="reply_to_bot")
                        return "direct"
                except Exception:
                    pass

            if self.me and self.me.username and f"@{self.me.username.lower()}" in low:
                self._record_trigger_meta(cid, mid, reason="at_mention")
                return "direct"

            # Pure forwarded posts mentioning a namesake (e.g. streamer Buster «Слава/Славик») must NOT force direct;
            # Decision-1 (`context_ai`) can still evaluate whether to comment naturally.
            if not is_forwarded_msg:
                alias_str = await self.db.get_setting("trigger_aliases", ", ".join(self.settings.default_aliases))
                aliases = [a.strip().lower() for a in alias_str.split(",") if a.strip()]
                # Don't falsely trigger on common idioms with 'слава' ("слава богу", "дурная слава", etc.)
                low_for_alias = re.sub(
                    r"(?<![а-яё])(?:слава\s+(?:богу|богам|тебе\s+господи|аллаху|небесам|кпсс|россии|украине|императору|труду|героям)|(?:дурная|добрая|вечная|мировая|былая|сомнительная)\s+слава)(?![а-яё])",
                    " ",
                    low,
                )
                for al in aliases:
                    if re.search(rf"(?<![а-яёa-z0-9]){re.escape(al)}(?![а-яёa-z0-9])", low_for_alias):
                        if self._is_bot_loop_throttled(cid, snd_id, kind="direct"):
                            self._record_trigger_meta(cid, mid, reason="bot_loop_cooldown")
                            return None
                        self._record_trigger_meta(cid, mid, reason=f"alias:{al}")
                        return "direct"

        # Even when Decision-1 thinks the line was meant for Slavik, it is a guess: the turn runs on Embro's account and
        # may end in silence (the prompt says "похоже, обращаются к тебе").
        if allow_ctx_ai and not self._is_bot_loop_throttled(cid, snd_id, kind="context_ai"):
            if await self._decide_context_reply(event, text, chat):
                return "context_ai"

        from .clocktower.tg_bridge import classify_group_game_trigger
        _g_tid = self._extract_thread_id(event.message)
        _is_rep_other_human = has_real_reply(event)
        g_trig, g_rsn = await classify_group_game_trigger(
            self.games, chat, cid, snd_id, low, thread_id=_g_tid, is_reply_to_other_human=_is_rep_other_human,
        )
        if g_trig:
            self._record_trigger_meta(cid, mid, reason=g_rsn)
            return g_trig

        if cid and mid and (cid, mid) not in (getattr(self, "_trigger_meta", None) or {}):
            self._record_trigger_meta(cid, mid, reason="no_trigger")
        return None

    def _is_bot_loop_throttled(self, chat_id: int, sender_id: int, *, kind: str = "direct") -> bool:
        """Guard against rapid-fire bot-to-bot ping-pong with LLM userbots (no [бот] tag, e.g. Басурманен).
        Never throttles owner, DMs, or normal human pacing."""
        if not chat_id or chat_id > 0 or not sender_id or int(sender_id) == int(self.settings.owner_id or 0):
            return False
        hist_map = self.__dict__.setdefault("_sender_turn_pace", {})
        key = (int(chat_id), int(sender_id))
        now = time.time()
        stamps = [ts for ts in (hist_map.get(key) or ()) if (now - ts) <= 600.0]
        hist_map[key] = stamps
        if len(stamps) < 6:
            return False
        gaps = [stamps[i] - stamps[i - 1] for i in range(1, len(stamps))]
        fast_gaps = sum(1 for g in gaps if g <= 25.0)
        since_last = now - stamps[-1]
        # Rapid-fire bot signature: >=6 turns in 10 min with >=4 rapid (<25s) back-and-forth replies
        if fast_gaps >= 4:
            if kind == "context_ai":
                return True
            if len(stamps) >= 8 and since_last < 120.0:
                return True
        return False

    def _record_sender_turn_pace(self, chat_id: int, sender_id: int) -> None:
        if not chat_id or chat_id > 0 or not sender_id or int(sender_id) == int(self.settings.owner_id or 0):
            return
        hist_map = self.__dict__.setdefault("_sender_turn_pace", {})
        key = (int(chat_id), int(sender_id))
        now = time.time()
        stamps = [ts for ts in (hist_map.get(key) or ()) if (now - ts) <= 600.0]
        stamps.append(now)
        hist_map[key] = stamps[-24:]

    async def _is_triggered(self, event, text: str, chat: dict[str, Any], is_dm: bool) -> bool:
        kind = await self._classify_trigger(event, text, chat, is_dm)
        if kind:
            cid = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
            mid = int(getattr(event, "id", 0) or 0)
            if cid and mid:
                tk = getattr(self, "_trigger_kinds", None)
                if tk is None:
                    tk = OrderedDict()
                    self._trigger_kinds = tk
                tk[(cid, mid)] = kind
                while len(tk) > 256:
                    tk.popitem(last=False)
            return True
        return False

    async def _ctx_decision_reply_note(self, event, chat_id: int) -> str:
        """Who and what the new message replies to: Decision-1 must see that "Ты про что?" was asked of someone else."""
        rep_id = real_reply_to_msg_id(event) or 0
        if not rep_id:
            return ""
        row: Optional[dict[str, Any]] = None
        try:
            row = await self.db.get_message_by_id(chat_id, rep_id)
        except Exception:
            row = None
        who = ""
        body = ""
        if row:
            who = "Славику (мне)" if row.get("is_bot") else str(row.get("sender_name") or "участнику")
            body = str(row.get("text") or row.get("media_desc") or "").replace("\n", " ").strip()
        else:
            try:
                rep = await event.get_reply_message()
                if rep is not None:
                    snd = await rep.get_sender()
                    is_me = bool(self.me and getattr(snd, "id", None) == self.me.id)
                    who = "Славику (мне)" if is_me else (
                        " ".join(x for x in (getattr(snd, "first_name", ""), getattr(snd, "last_name", "")) if x).strip() or "участнику"
                    )
                    body = extract_text_with_entity_urls(rep).replace("\n", " ").strip()
            except Exception:
                pass
        if not who:
            return f" (ответ на сообщение #{rep_id})"
        return f" (ответ {who}: «{body[:160]}»)" if body else f" (ответ {who})"

    async def _ctx_decision_feedback_note(self, chat_id: int, hours: float = 24.0) -> str:
        """How the chat met Slavik's recent autonomous messages (follow-ups and replies), for Decision-1."""
        try:
            cur = await self.db.conn.execute(
                """SELECT actor_name, preview FROM chat_feedback
                   WHERE chat_id = ? AND ts >= ? AND trigger_kind IN ('context_ai', 'spontaneous')
                     AND feedback_kind IN ('reply_to_bot', 'post_autonomous_followup')
                     AND length(trim(preview)) >= 3
                   ORDER BY id DESC LIMIT 4""",
                (int(chat_id), time.time() - hours * 3600.0),
            )
            rows = await cur.fetchall()
        except Exception:
            return ""
        if not rows:
            return ""
        items = [f"{str(r[0] or 'участник')[:30]}: «{str(r[1] or '')[:120]}»" for r in rows]
        return "Как чат отвечал на недавние самостоятельные реплики Славика: " + "; ".join(items)

    async def _ctx_decision_saturation_note(self, chat_id: int, thread_id: int = 0) -> tuple[str, int, int]:
        """Count recent uninvited replies in the last 10m and consecutive ignored autonomous turns in the last 20m."""
        conn = getattr(self.db, "ro_conn", None) or getattr(self.db, "conn", None)
        if conn is None:
            return "", 0, 0
        now = time.time()
        try:
            cur = await conn.execute(
                """SELECT id, ts, trigger_msg_id, sent_msg_ids_json
                   FROM turn_traces
                   WHERE chat_id = ? AND ts >= ?
                     AND trigger_kind IN ('context_ai', 'spontaneous')
                     AND COALESCE(suppressed_reason, '') = ''
                   ORDER BY id DESC LIMIT 4""",
                (int(chat_id), now - 1200.0),
            )
            rows = await cur.fetchall()
        except Exception:
            return "", 0, 0
        if not rows:
            return "", 0, 0
        recent_10m = sum(1 for r in rows if (now - float(r[1] or 0.0)) <= 600.0)
        consecutive_ignored = 0
        for r in rows:
            age_s = now - float(r[1] or 0.0)
            if age_s < 25.0:
                # Give humans at least 25s to read and respond before counting a turn as ignored.
                continue
            trig_mid = int(r[2] or 0)
            sent_ids: set[int] = set()
            try:
                raw_ids = json.loads(str(r[3] or "[]"))
                if isinstance(raw_ids, list):
                    sent_ids = {int(x) for x in raw_ids if str(x).isdigit()}
            except Exception:
                sent_ids = set()
            engaged = False
            try:
                cur_m = await conn.execute(
                    """SELECT msg_id, is_bot, reply_to_msg_id, text
                       FROM messages
                       WHERE chat_id = ? AND msg_id > ?
                       ORDER BY msg_id ASC LIMIT 6""",
                    (int(chat_id), trig_mid),
                )
                after_rows = await cur_m.fetchall()
                for ar in after_rows:
                    if ar[1]:
                        sent_ids.add(int(ar[0] or 0))
                        continue
                    rep_id = int(ar[2] or 0)
                    txt_l = str(ar[3] or "").lower()
                    if (rep_id and rep_id in sent_ids) or ("славик" in txt_l):
                        engaged = True
                        break
                if not engaged and sent_ids:
                    ph = ",".join("?" for _ in sent_ids)
                    cur_rx = await conn.execute(
                        f"SELECT 1 FROM message_reactions WHERE chat_id = ? AND is_bot_self = 0 AND msg_id IN ({ph}) LIMIT 1",
                        (int(chat_id), *sent_ids),
                    )
                    if await cur_rx.fetchone():
                        engaged = True
            except Exception:
                break
            if engaged:
                break
            consecutive_ignored += 1
        note = ""
        if recent_10m > 0:
            if consecutive_ignored >= 2:
                note = (
                    f"Активность Славика: за последние 10 мин он сам вклинивался {recent_10m} раз(а), "
                    f"и последние {consecutive_ignored} реплики чат проигнорировал — сейчас стоит говорить только если повод реально яркий."
                )
            elif consecutive_ignored == 1:
                note = (
                    f"Активность Славика: за последние 10 мин он сам вклинивался {recent_10m} раз(а) "
                    "(последнюю реплику чат проигнорировал — не части с комментариями)."
                )
            elif recent_10m >= 2:
                note = f"Активность Славика: за последние 10 мин он уже сам вклинивался {recent_10m} раз(а) — не перегружай чат."
        return note, recent_10m, consecutive_ignored

    async def _decide_context_reply(self, event, text: str, chat: dict[str, Any]) -> bool:
        """Context-aware trigger powered by Gemini Decision-1 (`decision_evaluate`).
        Evaluates recent chat context to decide whether Славик should naturally join the conversation.
        Fail-closed on errors/timeouts and guarded by per-chat cooldown + single-flight lock."""
        chat_id = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
        cur_mid = int(getattr(event, "id", 0) or 0)
        if not chat_id:
            return False
        raw_txt = (text or "").strip()
        has_media = bool(getattr(getattr(event, "message", None), "media", None))
        if len(raw_txt) < 4 and not has_media:
            self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:short_msg")
            emit_event(
                "context_decision_skip",
                chat_id=chat_id,
                msg_id=cur_mid,
                ok=True,
                echo_info=False,
                data={"reason": "short_msg", "len": len(raw_txt)},
            )
            return False
        # Avoid triggering on other bots in contextual mode
        sender_uid = int(getattr(event, "sender_id", 0) or 0)
        try:
            snd = await event.get_sender()
            if snd and getattr(snd, "bot", False):
                self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:other_bot")
                emit_event(
                    "context_decision_skip",
                    chat_id=chat_id,
                    user_id=sender_uid,
                    msg_id=cur_mid,
                    ok=True,
                    echo_info=False,
                    data={"reason": "other_bot"},
                )
                return False
            if snd and getattr(snd, "id", None):
                sender_uid = int(snd.id)
            sender_name = (
                " ".join(x for x in (getattr(snd, "first_name", ""), getattr(snd, "last_name", "")) if x).strip()
                or getattr(snd, "username", "")
                or "Участник"
            )
        except Exception:
            sender_name = "Участник"

        now = time.time()
        thread_id = self._extract_thread_id(getattr(event, "message", None))
        _msg_obj = getattr(event, "message", None)
        _rt_obj = getattr(_msg_obj, "reply_to", None)
        _raw_rep_id = int(
            getattr(_rt_obj, "reply_to_msg_id", 0)
            or getattr(_msg_obj, "reply_to_msg_id", 0)
            or 0
        )
        if _rt_obj and getattr(_rt_obj, "forum_topic", False) and getattr(_rt_obj, "reply_to_top_id", None) is None:
            cur_reply_to_id = 0
        elif thread_id > 0 and _raw_rep_id == thread_id:
            cur_reply_to_id = 0
        else:
            cur_reply_to_id = _raw_rep_id

        try:
            cooldown_sec = max(5, min(3600, int(chat.get("context_reply_cooldown_sec") or 25)))
        except (TypeError, ValueError):
            cooldown_sec = 25
        cd_key = (chat_id, thread_id)
        last_ts_map = getattr(self, "_last_ctx_decision_ts", None)
        if last_ts_map is None:
            last_ts_map = {}
            self._last_ctx_decision_ts = last_ts_map
        elapsed_cd = now - float(last_ts_map.get(cd_key, last_ts_map.get(chat_id, 0.0)) or 0.0)

        inflight_set = getattr(self, "_ctx_decision_inflight", None)
        if inflight_set is None:
            inflight_set = set()
            self._ctx_decision_inflight = inflight_set
        if cd_key in inflight_set:
            self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:inflight")
            emit_event(
                "context_decision_skip",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=True,
                echo_info=False,
                data={"reason": "inflight", "thread_id": thread_id},
            )
            return False

        recent = await self.db.get_recent_messages(
            chat_id, limit=12, thread_id=thread_id if thread_id > 0 else None
        )
        prior_recent = [r for r in recent if int(r.get("msg_id") or 0) != cur_mid]
        _rep_row_d1 = (
            next((r for r in prior_recent if int(r.get("msg_id") or 0) == cur_reply_to_id), None)
            if cur_reply_to_id > 0
            else None
        )
        _rep_is_media_target = bool(
            _rep_row_d1
            and (_rep_row_d1.get("media_type") or _rep_row_d1.get("media_desc"))
            and len(str(_rep_row_d1.get("text") or "").strip()) < 24
        )
        active_slavik_dialogue = False
        if (cur_reply_to_id == 0 or _rep_is_media_target) and prior_recent:
            for _rr in prior_recent[-3:]:
                if _rr.get("is_bot") and (now - float(_rr.get("ts") or 0.0)) <= 180.0:
                    active_slavik_dialogue = True
                    break

        sat_note, recent_auto_10m, consecutive_ignored = await self._ctx_decision_saturation_note(chat_id, thread_id)
        if consecutive_ignored >= 2:
            eff_interject_cd = min(240, max(cooldown_sec * 4, 150))
        elif consecutive_ignored == 1:
            eff_interject_cd = min(180, max(int(cooldown_sec * 2.5), 75))
        elif recent_auto_10m >= 3:
            eff_interject_cd = min(180, max(int(cooldown_sec * 2.0), 90))
        else:
            eff_interject_cd = cooldown_sec

        interject_in_cooldown = elapsed_cd < eff_interject_cd
        eff_min_cd = 3.0 if active_slavik_dialogue else float(eff_interject_cd)
        if elapsed_cd < eff_min_cd:
            rem_cd = round(eff_min_cd - elapsed_cd, 1)
            self._record_trigger_meta(chat_id, cur_mid, reason=f"ctx_skip:cooldown({rem_cd}s)")
            emit_event(
                "context_decision_skip",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=True,
                echo_info=False,
                data={
                    "reason": "cooldown",
                    "remaining_sec": rem_cd,
                    "cooldown_sec": cooldown_sec,
                    "eff_interject_cd": eff_interject_cd,
                    "consecutive_ignored": consecutive_ignored,
                    "recent_auto_10m": recent_auto_10m,
                    "thread_id": thread_id,
                },
            )
            return False

        try:
            threshold = max(0.40, min(0.95, float(chat.get("context_reply_threshold") or 0.68)))
        except (TypeError, ValueError):
            threshold = 0.68

        inflight_set.add(cd_key)
        t0_dec = time.monotonic()
        state_str = ""
        recent_mids: list[int] = []
        try:
            reply_note = await self._ctx_decision_reply_note(event, chat_id)
            feedback_note = await self._ctx_decision_feedback_note(chat_id)
            if sat_note:
                feedback_note = f"{sat_note}\n{feedback_note}" if feedback_note else sat_note
            cur_media_desc = ""
            if not raw_txt and has_media:
                for r in recent:
                    if int(r.get("msg_id") or 0) == cur_mid and r.get("media_desc"):
                        cur_media_desc = f"[{r.get('media_type') or 'медиа'}: {str(r.get('media_desc'))[:260]}]"
                        break
                if not cur_media_desc and cur_mid > 0 and hasattr(self.db, "get_message_by_id"):
                    try:
                        cur_row_db = await self.db.get_message_by_id(chat_id, cur_mid)
                        if cur_row_db and cur_row_db.get("media_desc"):
                            cur_media_desc = f"[{cur_row_db.get('media_type') or 'медиа'}: {str(cur_row_db.get('media_desc'))[:260]}]"
                    except Exception:
                        pass
                if not cur_media_desc:
                    self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:bare_media_no_desc")
                    emit_event(
                        "context_decision_skip",
                        chat_id=chat_id,
                        user_id=sender_uid,
                        msg_id=cur_mid,
                        ok=True,
                        echo_info=False,
                        data={"reason": "bare_media_no_desc"},
                    )
                    return False
            latest_body = raw_txt[:400] or cur_media_desc
            from .context_threads import build_decision1_thread_state
            state_str, recent_mids = await build_decision1_thread_state(
                self.db,
                chat_id=chat_id,
                chat_title=str(chat.get("title") or chat_id),
                thread_id=thread_id,
                cur_mid=cur_mid,
                sender_name=sender_name,
                latest_body=latest_body,
                reply_to_id=cur_reply_to_id,
                reply_note=reply_note,
                feedback_note=feedback_note,
                recent_msgs=recent,
            )
            custom_cond = str(chat.get("context_ai_condition") or "").strip()[:1200]
            use_custom_cond = bool(custom_cond and custom_cond != DEFAULT_CONTEXT_AI_CONDITION.strip())
            if use_custom_cond:
                q_map = {
                    "should_reply": {
                        "type": "noul",
                        "instructions": (
                            "Оцени по условию владельца чата ниже, должен ли живой участник Славик "
                            "вмешаться в беседу прямо сейчас на [НОВОЕ СООБЩЕНИЕ]:\n"
                            f"{custom_cond}"
                        ),
                        "criteria": {
                            "true": f"Ситуация в чате и [НОВОЕ СООБЩЕНИЕ] соответствует условию вмешательства: {custom_cond[:600]}",
                            "false": (
                                "Условие вмешательства владельца не выполнено, реплика не требует участия Славика "
                                "или беседа идёт строго мимо заданного правила."
                            ),
                        },
                    }
                }
            else:
                q_map = {
                    "addressed_to_slavik": {
                        "type": "noul",
                        "instructions": (
                            "Обращается ли автор [НОВОЕ СООБЩЕНИЕ] прямо к Славику (отвечает на недавний вопрос/реплику Славика, "
                            "продолжает активный диалог именно с ним или даёт ему задачу/уточнение без слова «Славик» и без кнопки Reply)?"
                        ),
                        "criteria": {
                            "true": (
                                "По контексту последних сообщений в этой ветке автор явно пишет именно Славику: "
                                "отвечает на его недавнюю реплику по существу, продолжает рассказ ему или уточняет задачу/поиск/арт "
                                "(например «другой стиль», «убери ватермарку», «следующая задача») — даже если Славик только что говорил."
                            ),
                            "false": (
                                "Реплика адресована другому человеку или другому боту (по имени/реплаю), это общий вброс в чат "
                                "или короткая закрывающая реакция без новой мысли/просьбы («ок», «спасибо», «хехе», «круто», «ахах», «понятно»)."
                            ),
                        },
                    },
                    "other_dialogue_or_target": {
                        "type": "noul",
                        "instructions": (
                            "Адресовано ли [НОВОЕ СООБЩЕНИЕ] конкретному другому участнику (личный вопрос ему, разборка/спор двоих, "
                            "ответ внутри чужого диалога 1-на-1, где третьему влезать неловко или лишне)?"
                        ),
                        "criteria": {
                            "true": (
                                "Сообщение — прямой вопрос, наезд, ответ или реплика внутри чужого разговора 1-на-1 между другими участниками "
                                "(например «И чо как?», «Это рофл?», личный спор двоих, перепалка без участия Славика)."
                            ),
                            "false": (
                                "Это открытый вброс в общий чат, общая тема для всех, прямое продолжение разговора со Славиком "
                                "или ситуация, где знакомому человеку реально плохо и уместно поддержать."
                            ),
                        },
                    },
                    "should_reply": {
                        "type": "noul",
                        "instructions": (
                            "Если живой друг Славик молча читает чат: стоит ли ему вклиниться именно сейчас на [НОВОЕ СООБЩЕНИЕ], "
                            "потому что момент реально яркий/открытый и есть свежий ход, или лучше промолчать и не комментировать всё подряд?"
                        ),
                        "criteria": {
                            "true": (
                                "Открытая яркая история, абсурдный поворот, общий вопрос в зал, свежая новость/мем без чужого спора 1-на-1 "
                                "или живому знакомому реально плохо/на него наехали — реплика Славика здесь попадёт в кассу, а не прозвучит как дежурный комментарий."
                            ),
                            "false": (
                                "Обычный поток чужого разговора, обрывок мысли из серии коротких сообщений, спор/разборка других людей, "
                                "реплика на которую можно только поддакнуть, пересказать слова автора, прочитать непрошеную лекцию/фактчек "
                                "или вставить дежурный комментарий; либо Славик уже недавно влезал в чат и его проигнорировали."
                            ),
                        },
                    },
                }
            _dec_allow_nsfw = bool(chat.get("allow_nsfw", 0))
            _dec_to = 10.0 if _dec_allow_nsfw else 8.0
            res = await asyncio.wait_for(
                self.llm.decision_evaluate(
                    state=state_str,
                    questions=q_map,
                    model="gemini-decision-2",
                    session_key=f"ctx_reply_{chat_id}",
                    timeout=_dec_to,
                    allow_nsfw=_dec_allow_nsfw,
                ),
                timeout=_dec_to + 1.5,
            )
            lat_ms = int((time.monotonic() - t0_dec) * 1000)
            answers_all = res.get("answers") or {}
            ans = answers_all.get("should_reply") or {}
            ans_addr = answers_all.get("addressed_to_slavik") or {}
            ans_other = answers_all.get("other_dialogue_or_target") or {}
            interject_score = float(ans.get("noul") or 0.0)
            addr_score = float(ans_addr.get("noul") or 0.0) if ans_addr else 0.0
            other_score = float(ans_other.get("noul") or 0.0) if ans_other else 0.0
            used_mdl = str(res.get("model") or "gemini-decision-2")
            low_used_mdl = used_mdl.lower()
            is_scaledown_mdl = ("scaledown" in low_used_mdl) or ("classify-1" in low_used_mdl)
            is_d2_mdl = "decision-2" in low_used_mdl
            is_luna_mdl = "luna-decision" in low_used_mdl
            if use_custom_cond:
                eff_threshold = max(0.54, round(threshold - 0.06, 3)) if is_scaledown_mdl else threshold
            elif is_d2_mdl:
                # Calibrated on 27 real Kubik slices: bad butt-ins 0.06-0.43, vivid open moments 0.66-0.86.
                eff_threshold = max(0.46, round(threshold - 0.14, 3))
            elif is_luna_mdl:
                # On the strict 3-question rubric, luna scores bad butt-ins 0.08-0.20 and open moments 0.48-0.73.
                eff_threshold = max(0.42, round(threshold - 0.20, 3))
            elif is_scaledown_mdl:
                eff_threshold = max(0.54, round(threshold - 0.06, 3))
            else:
                eff_threshold = threshold
            # "It was meant for Slavik" without his name or a reply is only a guess, so it needs to be a sure one.
            addr_threshold = 0.62 if is_scaledown_mdl else 0.72
            _reply_to_other_text = bool(cur_reply_to_id != 0 and not _rep_is_media_target)
            eff_addr_threshold = (0.74 if is_scaledown_mdl else 0.82) if _reply_to_other_text else addr_threshold
            addr_reply_other_veto = bool(ans_addr) and _reply_to_other_text and (addr_threshold <= addr_score < eff_addr_threshold)
            addr_ok = bool(ans_addr) and (addr_score >= eff_addr_threshold)
            other_veto = bool(ans_other) and (other_score >= 0.60)
            eff_interject_threshold = (
                min(0.92, round(eff_threshold + 0.10, 3))
                if (_reply_to_other_text and other_score >= 0.40)
                else eff_threshold
            )
            interject_score_ok = (not other_veto) and (interject_score >= eff_interject_threshold)
            interject_ok = (not interject_in_cooldown) and interject_score_ok
            ok = addr_ok or interject_ok
            score = max(addr_score, interject_score) if addr_ok else interject_score
            in_tok = int((res.get("usage") or {}).get("input_tokens") or 0)
            # Full cooldown after an actual reply; short <=8s anti-burst window after skip so real follow-ups aren't muted.
            if ok:
                last_ts_map[cd_key] = time.time()
            else:
                skip_cd = min(8.0, cooldown_sec * 0.25)
                last_ts_map[cd_key] = time.time() - max(0.0, eff_interject_cd - skip_cd)
            if addr_ok:
                reason_s = f"addressed={addr_score:.3f} >= {eff_addr_threshold:.2f} (interject={interject_score:.3f}/{eff_interject_threshold:.2f}, other={other_score:.3f})"
                trig_reason = f"context_ai:addressed({addr_score:.3f}>={eff_addr_threshold:.2f})"
            else:
                veto_note = f" [veto:reply_to_other<{eff_addr_threshold:.2f}]" if addr_reply_other_veto else ""
                other_note = f" [veto:other_1on1={other_score:.2f}]" if other_veto else ""
                cd_note = f" [cooldown:{eff_interject_cd}s]" if (interject_in_cooldown and interject_score_ok) else ""
                reason_s = (
                    f"score={interject_score:.3f} {'>=' if interject_score_ok else '<'} threshold={eff_interject_threshold:.2f}{other_note}{cd_note}"
                    + (f" (addressed={addr_score:.3f}/{eff_addr_threshold:.2f}{veto_note})" if ans_addr else "")
                )
                trig_reason = f"context_ai({interject_score:.3f}{'>=' if interject_score_ok else '<'}{eff_interject_threshold:.2f}{other_note}{cd_note})"
            dec_id = 0
            if hasattr(self.db, "log_decision"):
                try:
                    dec_id = await self.db.log_decision(
                        subsystem="context_ai",
                        decision=("reply" if ok else "skip"),
                        chat_id=chat_id,
                        thread_id=thread_id,
                        msg_id=cur_mid,
                        user_id=sender_uid,
                        score=round(score, 4),
                        threshold=round(eff_addr_threshold if addr_ok else eff_interject_threshold, 4),
                        model=used_mdl,
                        latency_ms=lat_ms,
                        reason=reason_s,
                        input_state=state_str,
                        meta={
                            "recent_msg_ids": recent_mids[-10:],
                            "cooldown_sec": cooldown_sec,
                            "eff_interject_cd": eff_interject_cd,
                            "recent_auto_10m": recent_auto_10m,
                            "consecutive_ignored": consecutive_ignored,
                            "sender_name": sender_name[:60],
                            "raw_ans": ans,
                            "addressed_score": round(addr_score, 4) if ans_addr else None,
                            "other_score": round(other_score, 4) if ans_other else None,
                            "other_veto": other_veto,
                            "interject_score": round(interject_score, 4),
                            "addressed_triggered": addr_ok,
                            "addressed_reply_other_veto": addr_reply_other_veto,
                            "active_slavik_dialogue": active_slavik_dialogue,
                            "interject_in_cooldown": interject_in_cooldown,
                            "input_tokens": in_tok,
                            "custom_condition_used": use_custom_cond,
                        },
                    )
                except Exception as e_dl:
                    log.debug("log_decision skipped: %s", e_dl)
            self._on_helper_state("initiative", True)
            self._record_trigger_meta(
                chat_id,
                cur_mid,
                reason=trig_reason,
                decision_score=round(score, 4),
                decision_threshold=round(addr_threshold if addr_ok else threshold, 4),
                decision_log_id=dec_id,
            )
            emit_event(
                "context_decision",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=True,
                ms=lat_ms,
                max_str=3500,
                state={
                    "triggered": ok,
                    "mode": "context_ai",
                    "thread_id": thread_id,
                    "addressed": addr_ok,
                },
                data={
                    "score": round(score, 4),
                    "addressed_score": round(addr_score, 4) if ans_addr else None,
                    "interject_score": round(interject_score, 4),
                    "threshold": round(addr_threshold if addr_ok else threshold, 2),
                    "model": used_mdl,
                    "sender": sender_name[:50],
                    "reason": reason_s,
                    "decision_log_id": dec_id,
                    "recent_msg_ids": recent_mids[-10:],
                    "input_tokens": in_tok,
                    "input_state": state_str[:3000],
                },
                echo_info=ok,
            )
            return ok
        except Exception as e:
            from .llm import DecisionProviderCooldownError
            lat_ms = int((time.monotonic() - t0_dec) * 1000)
            is_cd_err = isinstance(e, DecisionProviderCooldownError) or ("429" in str(e) and "cooldown" in str(e).lower())
            dec_kind = "provider_cooldown" if is_cd_err else "provider_error"
            log.debug("Context reply decision failed chat=%s (%s, fail-closed): %s", chat_id, dec_kind, e)
            err_s = f"{type(e).__name__}: {str(e)[:200]}"
            self._on_helper_state("initiative", False, "" if is_cd_err else str(e)[:400])
            dec_id = 0
            if hasattr(self.db, "log_decision"):
                try:
                    dec_id = await self.db.log_decision(
                        subsystem="context_ai",
                        decision=dec_kind,
                        chat_id=chat_id,
                        thread_id=thread_id,
                        msg_id=cur_mid,
                        user_id=sender_uid,
                        score=None,
                        threshold=round(threshold, 4),
                        model="gemini-decision-2",
                        latency_ms=lat_ms,
                        reason=err_s,
                        input_state=state_str,
                        meta={
                            "recent_msg_ids": recent_mids[-10:],
                            "sender_name": sender_name[:60],
                            "provider_unavailable": True,
                            "skip_category": dec_kind,
                        },
                    )
                except Exception:
                    pass
            self._record_trigger_meta(
                chat_id,
                cur_mid,
                reason=("ctx_provider_cooldown" if is_cd_err else f"ctx_error:{type(e).__name__}"),
                decision_log_id=dec_id,
            )
            emit_event(
                "context_decision",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=False,
                ms=lat_ms,
                max_str=3500,
                error=err_s,
                state={
                    "triggered": False,
                    "mode": "context_ai",
                    "thread_id": thread_id,
                    "provider_unavailable": True,
                    "skip_category": dec_kind,
                },
                data={
                    "threshold": round(threshold, 2),
                    "sender": sender_name[:50],
                    "decision_log_id": dec_id,
                    "skip_category": dec_kind,
                    "input_state": state_str[:3000],
                },
                echo_info=False,
            )
            return False
        finally:
            inflight_set.discard(cd_key)

    async def _decide_deletion_reaction(self, chat: dict[str, Any], row: dict[str, Any], age_sec: float) -> bool:
        """Decision-1: would a short jab at someone who has just deleted their message be funny here and now?

        The deleted text itself is not shown to the judge: it may be private. Errors mean "no"."""
        chat_id = int(chat.get("chat_id") or 0)
        now = time.time()
        asked = getattr(self, "_last_deletion_ask_ts", None)
        if asked is None:
            asked = self._last_deletion_ask_ts = {}
        # A clean-up of twenty messages is one question, not twenty
        if now - float(asked.get(chat_id, 0.0)) < 60.0:
            return False
        asked[chat_id] = now
        sname = str(row.get("sender_name") or "Участник")
        tid = int(row.get("thread_id") or 0)
        recent = await self.db.get_recent_messages(chat_id, limit=10, thread_id=tid or None)
        lines = [
            f"{'Славик' if m.get('is_bot') else (m.get('sender_name') or 'Участник')}: "
            f"{str(m.get('text') or m.get('media_desc') or '').strip()[:200]}"
            for m in recent
        ]
        state = (
            f"Групповой чат «{chat.get('title') or chat_id}». Последние реплики (удалённой среди них нет):\n"
            + "\n".join(ln for ln in lines if not ln.endswith(": "))
            + f"\n\n[СОБЫТИЕ]: {sname} удаляет своё сообщение ({len(str(row.get('text') or ''))} знаков) "
            f"через {int(age_sec)} с после отправки."
        )
        try:
            thr = max(0.40, min(0.95, float(chat.get("context_reply_threshold") or 0.68)))
        except (TypeError, ValueError):
            thr = 0.68
        t0 = time.monotonic()
        try:
            nsfw = bool(chat.get("allow_nsfw", 0))
            res = await asyncio.wait_for(
                self.llm.decision_evaluate(
                    state=state,
                    questions={
                        "tease": {
                            "type": "noul",
                            "instructions": (
                                "Уместно ли участнику Славику прямо сейчас беззлобно, в пару слов подколоть автора за удалённое сообщение?"
                            ),
                            "criteria": {
                                "true": "Идёт живой разговор, исчезновение реплики заметно и забавно, подкол рассмешит и самого автора.",
                                "false": (
                                    "Похоже на правку опечатки или дубль (автор тут же написал заново), автор мог удалить личное или "
                                    "пожалеть о сказанном, разговор серьёзный или ссора, в чате тихо либо Славика просили не лезть."
                                ),
                            },
                        }
                    },
                    model="gemini-decision-2",
                    session_key=f"del_react_{chat_id}",
                    timeout=8.0,
                    allow_nsfw=nsfw,
                ),
                timeout=9.5,
            )
        except Exception as e:
            log.debug("Deletion decision failed chat=%s: %s", chat_id, e)
            return False
        score = float((((res.get("answers") or {}).get("tease")) or {}).get("noul") or 0.0)
        used = str(res.get("model") or "gemini-decision-2")
        if "scaledown" in used.lower() or "classify-1" in used.lower():
            thr = max(0.54, round(thr - 0.06, 3))
        ok = score >= thr
        try:
            await self.db.log_decision(
                subsystem="deletion_react", decision="reply" if ok else "skip", chat_id=chat_id, thread_id=tid,
                msg_id=int(row.get("msg_id") or 0), user_id=int(row.get("sender_id") or 0), score=round(score, 4),
                threshold=thr, model=used, latency_ms=int((time.monotonic() - t0) * 1000), input_state=state,
            )
        except Exception as e_dl:
            log.debug("log_decision skipped: %s", e_dl)
        return ok

    async def _handle_deleted(self, event) -> None:
        chat_id = event.chat_id  # None for private chats / basic groups (Telegram doesn't say where)
        if not chat_id or not self.me or not self.client:
            return
        del_ids = [int(mid) for mid in (event.deleted_ids or []) if int(mid) > 0]
        if not del_ids:
            return
        # Read candidate rows BEFORE purging from DB so deletion-react can inspect them if enabled
        cand_rows: list[dict[str, Any]] = []
        for mid in del_ids[:5]:
            row = await self.db.get_message_by_id(chat_id, mid)
            if row:
                cand_rows.append(row)
        # ALWAYS purge deleted messages from DB + vector/FTS index regardless of allow_deletion_react!
        try:
            await self.db.delete_messages_by_ids(chat_id, del_ids)
        except Exception as e:
            log.debug("delete_messages_by_ids in _handle_deleted failed: %s", e)
        if getattr(self, "art", None) is not None and hasattr(self.art, "purge_art_originals"):
            try:
                self.art.purge_art_originals(chat_id, del_ids)
            except Exception:
                pass
        emit_event(
            "message_delete",
            chat_id=int(chat_id),
            data={"source": "telegram_event", "msg_ids": del_ids[:20], "count": len(del_ids)},
        )

        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled") or not chat.get("allow_deletion_react", 0):
            return
        if self._is_write_blocked(chat_id):
            return
        if not _in_active_hours(chat.get("active_hours", "")):
            return
        _, hour, _ = self.living._today_local()
        if 1 <= hour < 9:
            return
        for row in cand_rows[:3]:
            if not row or row.get("is_bot"):
                continue
            r_sid = int(row.get("sender_id") or 0)
            r_sun = str(row.get("sender_username") or "")
            if r_sid and r_sid != int(self.settings.owner_id or 0) and await self.db.is_user_ignored(r_sid, r_sun):
                continue
            age = time.time() - float(row.get("ts") or 0)
            txt = (row.get("text") or "").strip()
            if age > 180 or len(txt) < 6:
                continue
            if not await self._decide_deletion_reaction(chat, row, age):
                return
            # The cooldown is spent only on a real reaction, not on a "no".
            if not self.living.can_react_to_deletion(chat_id, cooldown_sec=600.0):
                return
            sname = row.get("sender_name") or "кто-то"
            aux = chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
            with telemetry_scope(chat_id=chat_id):
                res = await self.llm.chat_complete(
                    [{"role": "user", "content": (
                        f"Ты Славик. Участник {sname} только что написал в чат и сразу удалил своё сообщение. "
                        "Скинь ОДНУ короткую сухую ироничную реплику (2–7 слов, с Заглавной, без кавычек, без точки в конце, без `!`, без длинного тире « — » и без клише вроде «поздно, я всё видел ахаха» — каждый раз по-новому, живым языком). "
                        "СТРОГО не цитируй и не пересказывай удалённый текст — человек мог удалить что-то личное. "
                        "Не идёт шутка — ответь `[SILENT]`."
                    )}],
                    model=aux, temperature=0.92, reasoning_effort="none", max_tokens=200, session_key=f"del_{chat_id}",
                )
            line = (res.get("content") or "").strip().strip('"«»')
            if re.fullmatch(r"\s*`?\[?\s*SILENT\s*\]?`?\s*\.?\s*", line, flags=re.I):
                return
            line = re.sub(r"\s+[—–]\s+", ", ", line).strip()
            if len(line) <= 120 and line.endswith(".") and not line.endswith(".."):
                line = line[:-1].rstrip()
            if line and len(line) < 120 and txt.lower()[:20] not in line.lower():
                try:
                    receipts = await self.sender.send_burst(
                        self.client, chat_id, line, burst_enabled=False,
                        human_typos=bool(chat.get("human_typos", 0)),
                        allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                        return_receipts=True,
                    )
                    for rc in receipts:
                        await self._save_bot_message(chat_id, rc["msg_id"], rc["text"], rc.get("reply_to"))
                except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                    await self._handle_chat_access_error(chat_id, str(chat.get("title") or ""), ae)
            return

    async def _resolve_reactor_name(self, chat_id: int, uid: int) -> str:
        if uid <= 0:
            return ""
        if self.me and int(uid) == int(self.me.id):
            return self.settings.bot_name
        if self.settings.owner_id and int(uid) == int(self.settings.owner_id):
            return "Embro"
        if hasattr(self.db, "resolve_known_user_name"):
            try:
                nm = await self.db.resolve_known_user_name(chat_id, uid)
                if nm:
                    return nm
            except Exception:
                pass
        if self.client is not None:
            try:
                ent = await self.client.get_entity(int(uid))
                fn = f"{getattr(ent, 'first_name', '') or ''} {getattr(ent, 'last_name', '') or ''}".strip()
                if fn:
                    return fn[:42]
                un = str(getattr(ent, "username", "") or "").strip()
                if un:
                    return f"@{un}"
            except Exception:
                pass
        return f"id={uid}"

    async def _handle_reaction_update(self, upd) -> None:
        if not self.me or not getattr(upd, "reactions", None):
            return
        try:
            chat_id = tl_utils.get_peer_id(upd.peer)
        except Exception:
            return
        msg_id = int(getattr(upd, "msg_id", 0) or 0)
        if msg_id <= 0:
            return
        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled"):
            return
        own = self.sender.is_own_message(chat_id, msg_id)
        if not own:
            row = await self.db.get_message_by_id(chat_id, msg_id)
            own = bool(row and row.get("is_bot"))

        # 1. Extract full aggregate counts + peer reaction attributions for BOTH user messages and Slavik's messages!
        counts_map: dict[str, int] = {}
        for r_cnt in (getattr(upd.reactions, "results", None) or [])[:12]:
            em_c = getattr(getattr(r_cnt, "reaction", None), "emoticon", None) or "custom"
            c_val = int(getattr(r_cnt, "count", 0) or 0)
            if em_c and c_val > 0:
                counts_map[str(em_c)] = counts_map.get(str(em_c), 0) + c_val

        recent_r = getattr(upd.reactions, "recent_reactions", None) or []
        peer_list: list[dict[str, Any]] = []
        for rr in recent_r[:15]:
            uid_p = int(getattr(getattr(rr, "peer_id", None), "user_id", 0) or 0)
            em_p = getattr(getattr(rr, "reaction", None), "emoticon", "") or ""
            if not uid_p or not em_p:
                continue
            is_self_p = bool(self.me and uid_p == int(self.me.id))
            actor_nm = await self._resolve_reactor_name(chat_id, uid_p)
            peer_list.append({
                "uid": uid_p,
                "name": actor_nm,
                "emoji": em_p,
                "is_bot_self": is_self_p,
            })

        if hasattr(self.db, "upsert_message_reactions"):
            try:
                await self.db.upsert_message_reactions(
                    chat_id=chat_id,
                    msg_id=msg_id,
                    counts=counts_map,
                    peers=peer_list,
                    replace_peers=bool(recent_r) or (not counts_map),
                )
            except Exception as rx_e:
                log.debug("upsert_message_reactions skipped chat=%s msg=%s: %s", chat_id, msg_id, rx_e)

        # 2. Behavioral telemetry feedback strictly for reactions on SLAVIK's own messages
        if not own:
            return
        turns_map = getattr(self, "_recent_bot_turns", None) or {}
        turn_hit = turns_map.get((int(chat_id), int(msg_id)))
        db_turn_loaded = False
        for p_item in peer_list[:6]:
            uid = int(p_item["uid"])
            if p_item.get("is_bot_self") or uid == self.me.id:
                continue
            em = str(p_item["emoji"])
            actor_name = str(p_item.get("name") or "")
            key = (chat_id, msg_id, int(uid), em)
            seen_r = getattr(self, "_seen_reactions", None)
            if seen_r is None:
                seen_r = OrderedDict()
                self._seen_reactions = seen_r
            if key in seen_r:
                continue  # the same reaction is re-sent in every subsequent update
            now_r = time.time()
            seen_r[key] = now_r
            if hasattr(self, "proactive_pacing"):
                self.proactive_pacing.record_user_reaction(chat_id, now_r)
            while len(seen_r) > 5000:
                seen_r.popitem(last=False)
            if turn_hit is None and not db_turn_loaded and hasattr(self.db, "find_turn_by_sent_msg_id"):
                db_turn_loaded = True
                try:
                    turn_hit = await self.db.find_turn_by_sent_msg_id(chat_id, msg_id)
                except Exception:
                    turn_hit = None
            raw_cat = "neutral"
            try:
                if hasattr(self, "living") and hasattr(self.living, "classify_reaction"):
                    raw_cat = self.living.classify_reaction(em)[0]
            except Exception:
                raw_cat = "neutral"
            sent_lbl = "negative" if raw_cat == "toxic" else raw_cat
            if sent_lbl in ("positive", "negative"):
                try:
                    from .sticker_gif_engine import lookup_sent_msg_doc
                    hit_md = lookup_sent_msg_doc(chat_id, msg_id)
                    if hit_md is None and getattr(self, "memory_engine", None) is not None:
                        from .memory_engine.visual_memory import lookup_sent_media
                        sm_db = await lookup_sent_media(self.memory_engine, chat_id, msg_id)
                        if sm_db and str(sm_db.get("media_source") or "") in ("sticker", "gif"):
                            mk_s = str(sm_db.get("media_key") or "")
                            if mk_s.startswith("doc:") and mk_s[4:].isdigit():
                                hit_md = (str(sm_db["media_source"]), int(mk_s[4:]))
                    if hit_md is not None:
                        _hk, _hdid = hit_md
                        _delta = 1 if sent_lbl == "positive" else -1
                        if _hk == "gif" and hasattr(self.db, "bump_saved_gif_like"):
                            await self.db.bump_saved_gif_like(_hdid, delta=_delta)
                        elif _hk == "sticker" and hasattr(self.db, "bump_sticker_like"):
                            await self.db.bump_sticker_like(_hdid, delta=_delta)
                except Exception:
                    pass
            if not turn_hit and hasattr(self.db, "find_turn_by_sent_msg_id"):
                turn_hit = await self.db.find_turn_by_sent_msg_id(chat_id, msg_id)
            t_id = str((turn_hit or {}).get("turn_id") or "")
            tkind = str((turn_hit or {}).get("trigger_kind") or "")
            bot_ts = float((turn_hit or {}).get("ts") or 0.0)
            delay = round(max(0.0, now_r - bot_ts), 2) if bot_ts > 0 else None
            if hasattr(self.db, "log_chat_feedback"):
                try:
                    await self.db.log_chat_feedback(
                        chat_id=chat_id,
                        turn_id=t_id,
                        trigger_kind=tkind,
                        bot_msg_id=msg_id,
                        actor_user_id=int(uid),
                        actor_name=actor_name,
                        feedback_kind="reaction",
                        emoji=em,
                        sentiment=sent_lbl,
                        delay_sec=delay,
                    )
                except Exception:
                    pass
            emit_event(
                "chat_feedback_reaction",
                chat_id=chat_id,
                user_id=int(uid),
                msg_id=msg_id,
                turn_id=t_id or None,
                ok=True,
                echo_info=False,
                data={
                    "actor": actor_name,
                    "emoji": em,
                    "sentiment": sent_lbl,
                    "trigger_kind": tkind,
                    "delay_sec": delay,
                },
            )
            # v13: Record reaction observation with grounded turn_id & Slavik's message text as `author='code', status='candidate'`
            # so «Послевкусие» can interpret the full outcome without blindly stamping emoji labels into personal history!
            _me_rx = getattr(self, "memory_engine", None)
            if int(uid) > 0 and sent_lbl in ("positive", "funny", "negative") and hasattr(_me_rx, "add_relationship_event"):
                try:
                    ev_kind = "praise" if sent_lbl == "positive" else ("inside_joke" if sent_lbl == "funny" else "conflict")
                    bot_snip = ""
                    try:
                        b_row_rx = await self.db.get_message_by_id(chat_id, msg_id)
                        if b_row_rx:
                            bot_snip = re.sub(r"\s+", " ", str(b_row_rx.get("text") or b_row_rx.get("media_desc") or "")).strip()[:120]
                    except Exception:
                        bot_snip = ""
                    ev_txt = (
                        f"Поставил {em} на реплику Славика" + (f" («{bot_snip[:70]}»)" if bot_snip else "")
                        if sent_lbl in ("positive", "funny")
                        else f"Негативная реакция {em} на реплику Славика" + (f" («{bot_snip[:70]}»)" if bot_snip else "")
                    )
                    self._spawn_bg(
                        _me_rx.add_relationship_event(
                            chat_id=chat_id,
                            user_id=int(uid),
                            kind=ev_kind,
                            summary=ev_txt[:220],
                            msg_id=msg_id,
                            salience=4 if sent_lbl != "negative" else 5,
                            slavik_action=bot_snip[:160],
                            human_reaction=f"реакция {em}",
                            turn_id=t_id,
                            bot_msg_ids=[int(msg_id)] if int(msg_id or 0) > 0 else [],
                            author="code",
                            status="candidate",
                        )
                    )
                except Exception:
                    pass

    async def _save_bot_message(
        self,
        chat_id: int,
        msg_id: int,
        text: str,
        reply_to: Optional[int],
        thread_id: int = 0,
        *,
        media_type: str = "",
        media_desc: str = "",
    ) -> None:
        if not self.me:
            return
        clean_t = text.replace("||", "\n")
        # Never store a forum topic root id as reply_to_msg_id (matches real_reply_to_msg_id for incoming msgs!)
        eff_reply_to = None if (int(thread_id or 0) > 0 and reply_to is not None and int(reply_to) == int(thread_id)) else reply_to
        await self.db.save_message(
            chat_id=chat_id,
            msg_id=msg_id,
            sender_id=self.me.id,
            sender_name=self.settings.bot_name,
            sender_username=self.me.username or "",
            reply_to_msg_id=eff_reply_to,
            text=clean_t,
            media_type=media_type,
            media_desc=media_desc,
            is_bot=True,
            max_keep=self.settings.max_stored_msgs_per_chat,
            thread_id=thread_id,
        )
        self._spawn_bg(
            self.vec_mem.index_single_message(
                chat_id=chat_id, msg_id=msg_id, author=self.settings.bot_name, text=clean_t, thread_id=thread_id
            )
        )

    async def _run_proactive_agenda_turn(
        self, chat: dict[str, Any], item: dict[str, Any], *, is_explicit: bool,
    ) -> tuple[str, bool]:
        from .proactive_scheduler import run_proactive_agenda_turn
        return await run_proactive_agenda_turn(self, chat, item, is_explicit=is_explicit)

    async def _agenda_ticker(self) -> None:
        from .proactive_scheduler import run_agenda_ticker
        await run_agenda_ticker(self)

    def _format_forwarded_text(self, message, raw_text: str) -> str:
        fwd = getattr(message, "fwd_from", None)
        if not fwd:
            return raw_text
        src_label = (getattr(fwd, "from_name", None) or "").strip()
        if not src_label:
            fid = getattr(fwd, "from_id", None)
            if fid is not None:
                cid = getattr(fid, "channel_id", None) or getattr(fid, "user_id", None) or getattr(fid, "chat_id", None)
                src_label = f"источник #{cid}" if cid else "другого чата"
            else:
                src_label = "другого чата"
        src_label = src_label.replace("\n", " ")[:60]
        return f"[переслано (цитата, оригинал от {src_label})] {raw_text}".strip()

    async def _handle_incoming(self, event) -> None:
        if getattr(self, "_draining", False):
            return
        if not self.me:
            return
        _ev_received_mono = time.monotonic()
        chat_id = event.chat_id
        msg_dedup_key = (int(chat_id or 0), int(getattr(event, "id", 0) or 0))
        if msg_dedup_key[0] and msg_dedup_key[1]:
            if msg_dedup_key in self._seen_msg_ids:
                return
            self._seen_msg_ids[msg_dedup_key] = time.time()
            while len(self._seen_msg_ids) > 5000:
                self._seen_msg_ids.popitem(last=False)

        is_dm = bool(event.is_private)
        chat_entity = await event.get_chat()
        sender = await event.get_sender()
        from_id = getattr(event.message, "from_id", None)
        post_author = str(getattr(event.message, "post_author", None) or "").strip()[:48]
        is_anon_admin = (sender is None) and (not is_dm)
        if not sender and not is_anon_admin:
            return
        if sender is not None and getattr(sender, "id", None) == self.me.id:
            return
        is_other_bot = bool(sender is not None and getattr(sender, "bot", False))

        chat_title = getattr(chat_entity, "title", None) or (
            f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip() if sender else str(chat_id)
        )
        chat_uname = getattr(chat_entity, "username", "") or ""
        ctype = "dm" if is_dm else ("channel" if (getattr(event, "is_channel", False) and not getattr(event, "is_group", False)) else "group")
        existing_chat = await self.db.get_chat(chat_id)
        if (
            existing_chat
            and existing_chat.get("title") == chat_title
            and existing_chat.get("username") == chat_uname
            and existing_chat.get("chat_type") == ctype
        ):
            chat = existing_chat
        else:
            chat = await self.db.upsert_chat(chat_id, title=chat_title, username=chat_uname, chat_type=ctype)

        is_peer_chan = isinstance(from_id, PeerChannel) or isinstance(sender, Channel)
        abs_chat = abs(int(chat_id or 0))
        from_chan_id = int(getattr(from_id, "channel_id", 0) or 0) if isinstance(from_id, PeerChannel) else (
            int(getattr(sender, "id", 0) or 0) if isinstance(sender, Channel) else 0
        )
        is_self_chat_admin = is_anon_admin or (
            from_chan_id > 0 and (abs_chat == from_chan_id or str(abs_chat).endswith(str(from_chan_id)))
        )

        if is_self_chat_admin:
            sender_id = int(chat_id)
            is_owner = False
            sender_username = ""
            sender_name = f"Админ чата ({post_author})" if post_author else f"Админ чата ({chat_title[:42]})"
        elif is_peer_chan:
            raw_cid = int(getattr(sender, "id", 0) or from_chan_id or 0)
            sender_id = -int(f"100{raw_cid}") if raw_cid > 0 else raw_cid
            is_owner = False
            sender_username = getattr(sender, "username", "") or ""
            ch_t = (getattr(sender, "title", "") or chat_title or "Канал")[:44]
            sender_name = f"{ch_t} ({post_author}) [канал/админ]" if post_author else f"{ch_t} [канал/админ]"
        else:
            sender_id = int(sender.id)
            is_owner = isinstance(sender, User) and int(sender_id) == int(self.settings.owner_id)
            sender_username = getattr(sender, "username", "") or ""
            # Ignore list = "never reply", not "never remember": the message is stored as chat context,
            # _classify_trigger refuses to start a turn for it.
            sender_name = (
                "Embro"
                if is_owner
                else (
                    f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip()
                    or getattr(sender, "title", "")
                    or str(sender_id)
                )
            )
        text = extract_text_with_entity_urls(event.message)

        thread_id = self._extract_thread_id(event.message)
        # In Telegram Forum supergroups, forum_topic=True with reply_to_top_id=None means "message in topic", NOT reply!
        reply_to_id = real_reply_to_msg_id(event)

        if is_other_bot:
            if not chat.get("enabled") or is_dm:
                return
            from .bot_buttons import extract_buttons_from_message, format_buttons_tag, serialize_buttons_json
            bot_disp = f"{sender_name} [бот]" if "[бот]" not in sender_name else sender_name
            stored_bot_txt = self._format_forwarded_text(event.message, text)
            b_ml, b_mc = self._media_label(event.message) if event.media else ("", "")
            b_btns = extract_buttons_from_message(event.message)
            b_btns_json = serialize_buttons_json(b_btns)
            await self.db.save_message(
                chat_id=chat_id,
                msg_id=event.id,
                sender_id=sender_id,
                sender_name=bot_disp,
                sender_username=sender_username,
                reply_to_msg_id=reply_to_id,
                text=stored_bot_txt,
                media_type=b_ml,
                media_desc=b_mc,
                is_bot=False,
                max_keep=self.settings.max_stored_msgs_per_chat,
                thread_id=thread_id,
                buttons_json=b_btns_json,
            )
            if stored_bot_txt.strip() or b_mc.strip():
                self._spawn_bg(
                    self.vec_mem.index_single_message(
                        chat_id=chat_id, msg_id=event.id, author=bot_disp,
                        text=stored_bot_txt, media_desc=b_mc, thread_id=thread_id,
                    )
                )
            # Safe interactive wake-up: if this bot posted INTERACTIVE buttons (callback/reply/game)
            # AND either replied directly to Slavik's recent message (<=180s) OR explicitly mentioned Slavik
            # (e.g. human typed "дуэль @slavik" and Iris replied to the human tagging Slavik with [Принять | Отказаться]),
            # let Slavik decide to click or stay [SILENT]! Strictly bounded against bot-to-bot loops (max 3/180s, >=10s cd).
            _has_interactive_btns = any(
                str(b.get("kind") or "") in ("callback", "reply", "game") for b in (b_btns or ())
            )
            if _has_interactive_btns and not self._is_write_blocked(chat_id):
                try:
                    _now_b = time.time()
                    _wake_ok = False
                    if reply_to_id:
                        _rep_row = await self.db.get_message_by_id(chat_id, int(reply_to_id))
                        if (
                            _rep_row
                            and _rep_row.get("is_bot")
                            and (_now_b - float(_rep_row.get("ts") or 0.0)) <= 180.0
                        ):
                            _wake_ok = True
                    if not _wake_ok and self.me is not None:
                        _me_id = int(getattr(self.me, "id", 0) or 0)
                        _me_un = str(getattr(self.me, "username", "") or "").strip().lower()
                        _bot_txt_low = (stored_bot_txt or "").lower()
                        if _me_un and f"@{_me_un}" in _bot_txt_low:
                            _wake_ok = True
                        if not _wake_ok and _me_id > 0:
                            for _ent in (getattr(event.message, "entities", None) or ()):
                                if int(getattr(_ent, "user_id", 0) or 0) == _me_id:
                                    _wake_ok = True
                                    break
                        if not _wake_ok:
                            _bname_l = str(getattr(self.settings, "bot_name", "Славик") or "Славик").strip().lower()
                            if _bname_l and len(_bname_l) >= 4 and re.search(rf"(?<!\w){re.escape(_bname_l)}(?!\w)", _bot_txt_low):
                                _wake_ok = True
                    if _wake_ok:
                        _b_hist = getattr(self, "_bot_button_wake_hist", None)
                        if _b_hist is None:
                            _b_hist = self._bot_button_wake_hist = {}
                        _ts_list = [t_v for t_v in _b_hist.get(int(chat_id), []) if _now_b - t_v <= 180.0]
                        if len(_ts_list) < 3 and (not _ts_list or (_now_b - _ts_list[-1]) >= 10.0):
                            _ts_list.append(_now_b)
                            _b_hist[int(chat_id)] = _ts_list
                            _b_trig = f"{stored_bot_txt} {format_buttons_tag(b_btns)}".strip()
                            async def _run_bot_btn_wake() -> None:
                                async with self._chat_lock(chat_id):
                                    await self._generate_and_send_reply(
                                        chat=chat,
                                        chat_id=chat_id,
                                        msg_id=int(event.id),
                                        sender_id=sender_id,
                                        sender_name=bot_disp,
                                        sender_username=sender_username,
                                        trigger_text=_b_trig,
                                        is_dm=False,
                                        is_owner=False,
                                        reply_to_id=int(reply_to_id or 0),
                                        quote_text="",
                                        thread_id=thread_id,
                                        trigger_kind="bot_callback_prompt",
                                        trigger_reason="bot_replied_with_buttons",
                                    )
                            self._spawn_bg(_run_bot_btn_wake(), name=f"bot_btn_wake_{chat_id}_{event.id}")
                except Exception as _bw_e:
                    log.debug("bot_button wake-up skipped: %s", _bw_e)
            return

        is_ignored_sender = bool(
            sender_id
            and not is_owner
            and await self.db.is_user_ignored(sender_id, sender_username)
        )
        is_scoped_game_dm = False
        if is_dm and not is_owner:
            if is_ignored_sender:
                return
            from .dm_bridge import check_dm_incoming_access, ensure_dm_chat_provisioned
            dm_ok, dm_reason = await check_dm_incoming_access(
                self.client,
                self.db,
                self.games,
                sender_id,
                chat,
                is_owner=False,
                is_bot_sender=bool(getattr(sender, "bot", False)),
            )
            if not dm_ok:
                return
            is_scoped_game_dm = (dm_reason == "game_dm")
            if dm_reason in ("dm_shared_group", "dm_bot_initiated") and not chat.get("enabled"):
                chat = await ensure_dm_chat_provisioned(
                    self.db, chat_id, title=sender_name, username=sender_username
                )
        if not is_ignored_sender and (is_owner or not self._is_write_blocked(chat_id)):
            try:
                if await self.commands.try_handle(
                    self.client, event, text, sender_id, sender_name, is_dm, is_owner=is_owner
                ):
                    self._last_cmd_handled[(int(chat_id), int(sender_id))] = (
                        int(event.id),
                        (text or "").strip().lower().lstrip("/.").split()[0] if (text or "").strip() else "",
                        time.monotonic(),
                    )
                    return
            except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                await self._handle_chat_access_error(chat_id, chat_title, ae)
                return

        if not is_dm and not chat.get("enabled"):
            return

        from . import flight
        # Incoming updates each run in a separate Telethon task.
        if not is_ignored_sender:
            with flight.bind(self.db, thread_id):
                flight.record("incoming", dict(author=sender_name, text=text, reply=reply_to_id, media=bool(event.media)))
        # Telemetry strictly AFTER chat-enabled privacy gate so disabled/private chats are NEVER logged!
        emit_event(
            "incoming_msg",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=event.id,
            data={
                "sender": sender_name[:60],
                "is_owner": is_owner,
                "is_dm": is_dm,
                "thread_id": thread_id,
                "reply_to": reply_to_id,
                "has_media": bool(event.media),
                "preview": text[:160],
            },
            echo_info=False,
        )

        quote_text = (getattr(event.reply_to, "quote_text", None) or "").strip() if event.reply_to else ""
        stored_text = (
            await self.enrichment.format_forwarded_text_rich(self.client, event.message, text)
            if getattr(event.message, "fwd_from", None)
            else text
        )
        m_label, m_cheap = self._media_label(event.message) if event.media else ("", "")
        if m_label == "стикер":
            try:
                _sp_lbl = await self.enrichment.resolve_sticker_pack_label(self.client, event.message)
                if _sp_lbl:
                    m_cheap = _sp_lbl
            except Exception:
                pass
            # Passive O(1) sticker-pack discovery for idle Sticker Pack Harvester (v35.9)
            if bool(chat.get("allow_stickers", 1)) and hasattr(self.db, "record_discovered_sticker_pack"):
                try:
                    _st_doc = (
                        event.message.media.document
                        if (isinstance(getattr(event.message, "media", None), MessageMediaDocument) and event.message.media.document)
                        else None
                    )
                    if _st_doc is not None:
                        _st_attr = next(
                            (a for a in (_st_doc.attributes or []) if isinstance(a, DocumentAttributeSticker)),
                            None,
                        )
                        _ss = getattr(_st_attr, "stickerset", None) if _st_attr else None
                        _sid = int(getattr(_ss, "id", 0) or 0)
                        _shash = int(getattr(_ss, "access_hash", 0) or 0)
                        _sn = str(getattr(_ss, "short_name", "") or "").strip()
                        if (_sid and _shash) or (_sn and not _sn.isdigit()):
                            self._spawn_bg(
                                self.db.record_discovered_sticker_pack(
                                    set_id=_sid,
                                    set_access_hash=_shash,
                                    short_name=_sn,
                                    chat_id=chat_id,
                                    sender_id=sender_id,
                                    allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                                    is_owner=bool(is_owner),
                                    is_link=False,
                                )
                            )
                except Exception:
                    pass
        elif m_label == "опрос" and hasattr(self.db, "upsert_chat_poll"):
            try:
                _psnap = extract_poll_snapshot(event.message, chat_id, thread_id)
                if _psnap:
                    await self.db.upsert_chat_poll(**_psnap)
            except Exception:
                pass
        _ce_hint = extract_custom_emojis_hint(event.message)
        if _ce_hint:
            m_cheap = f"{m_cheap} {_ce_hint}".strip() if m_cheap else _ce_hint
        from .bot_buttons import extract_buttons_from_message, serialize_buttons_json
        _msg_btns_json = serialize_buttons_json(extract_buttons_from_message(event.message))
        receipt = await self.db.ingest_live_message(
            ts=event.message.date.timestamp() if event.message.date else None,
            chat_id=chat_id,
            msg_id=event.id,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            reply_to_msg_id=reply_to_id,
            text=stored_text,
            media_type=m_label,
            media_desc=m_cheap,
            is_bot=False,
            max_keep=self.settings.max_stored_msgs_per_chat,
            thread_id=thread_id,
            buttons_json=_msg_btns_json,
        )
        self._remember_ingress(receipt)
        if not is_scoped_game_dm and (window := getattr(self, "outcome_window", None)):
            await window.ingress(receipt, stored_text, reply_to_id)
        if stored_text and hasattr(self, "associations") and not is_scoped_game_dm:
            try:
                self.associations.observe_message(chat_id, stored_text, sender_name=sender_name)
            except Exception:
                pass
        if (
            stored_text
            and "addstickers/" in stored_text.lower()
            and bool(chat.get("allow_stickers", 1))
            and hasattr(self.db, "record_discovered_sticker_pack")
        ):
            for _m_sp in list(re.finditer(r"t\.me/addstickers/([A-Za-z0-9_]{3,64})", stored_text, re.I))[:3]:
                self._spawn_bg(
                    self.db.record_discovered_sticker_pack(
                        short_name=_m_sp.group(1),
                        chat_id=chat_id,
                        sender_id=sender_id,
                        allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                        is_owner=bool(is_owner),
                        is_link=True,
                    )
                )
        if sender_id > 0 and not is_self_chat_admin and not is_peer_chan and not is_scoped_game_dm:
            if not is_dm and hasattr(self.db, "touch_chat_member_activity"):
                self._spawn_bg(self.db.touch_chat_member_activity(chat_id, sender_id, seen_ts=time.time()))
            if sender_id not in getattr(self.sender, "_virtual_dm_inbox", {}):
                self.enrichment.schedule_user_enrichment(
                    self.client,
                    user_id=sender_id,
                    sender_entity=sender,
                    display_name=sender_name,
                    username=sender_username,
                    chat_allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                )
        # Correlate human replies to Slavik and post-autonomous follow-ups back to turn_id (skip ignored users!)
        if not is_ignored_sender:
            try:
                await self._correlate_incoming_followup(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    msg_id=int(event.id),
                    reply_to_id=reply_to_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    text=stored_text,
                )
            except Exception as e_fb:
                log.debug("incoming followup correlation skipped: %s", e_fb)
        if not is_ignored_sender:
            from .clocktower.tg_bridge import try_send_fast_game_reply
            if await try_send_fast_game_reply(
                self, event, chat, chat_id=chat_id, thread_id=thread_id,
                sender_id=sender_id, sender_name=sender_name, sender_username=sender_username,
                text=text, is_dm=is_dm,
            ):
                return

        with flight.bind(self.db,thread_id):
            triggered = await self._is_triggered(event, text, chat, is_dm)
            if not is_ignored_sender:
                flight.record("triggered" if triggered else "no_trigger")
        _trig_completed_mono = time.monotonic()
        trigger_kind = self._trigger_kinds.pop((chat_id, int(event.id)), "direct") if triggered else ""
        tmeta = self._pop_trigger_meta(chat_id, int(event.id))
        trigger_reason = str(tmeta.get("reason") or "")
        decision_score = tmeta.get("decision_score")
        decision_log_id = tmeta.get("decision_log_id")
        # Skip premature pre-vision indexing when a triggered media message will be described & indexed right below
        if not is_scoped_game_dm and (stored_text.strip() or m_cheap.strip()) and not (triggered and getattr(event, "media", None)):
            self._spawn_bg(
                self.vec_mem.index_single_message(
                    chat_id=chat_id, msg_id=event.id, author=sender_name,
                    text=stored_text, media_desc=m_cheap, thread_id=thread_id,
                )
            )
        if sender_id > 0 and not is_scoped_game_dm:
            msg_cnt = self.memory.bump_user_cadence(chat_id, sender_id)
            if msg_cnt == 1 or msg_cnt >= 15:
                self._spawn_bg(self.memory.maybe_update_user_facts(chat_id, sender_id, sender_name, sender_username))
            if receipt.inserted and receipt.msg_seq - receipt.portrait_cursor >= self.memory._portrait_cadence:
                self._spawn_bg(
                    self.memory.maybe_update_person_portrait(
                        chat_id, sender_id, sender_name, sender_username, owner_id=self.settings.owner_id
                    )
                )
        if not is_scoped_game_dm:
            _cc = self._msg_since_compress.get(chat_id, 0) + 1
            if _cc >= 15:
                self._msg_since_compress[chat_id] = 0
                self._spawn_bg(self.memory.maybe_compress_history(chat_id))
            else:
                self._msg_since_compress[chat_id] = _cc
        emit_event(
            "trigger_eval",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=event.id,
            state={
                "triggered": bool(triggered),
                "trigger_kind": trigger_kind,
                "reason": trigger_reason,
                "decision_score": decision_score,
                "decision_threshold": tmeta.get("decision_threshold"),
                "enabled": bool(chat.get("enabled")),
                "is_dm": is_dm,
                "thread_id": thread_id,
            },
            data={"sender": sender_name[:50], "preview": text[:160]},
            echo_info=bool(triggered),
        )

        # Telegram Media Album (grouped_id) coalescing: collect all photos/videos in one album (~1.25s)
        # so multi-photo albums NEVER lose their caption, double-trigger, or hit anti-flood!
        album_events: list[Any] = [event]
        gid = getattr(event.message, "grouped_id", None)
        if gid:
            akey = (int(chat_id), int(gid))
            a_item = {
                "event": event,
                "msg_id": int(event.id),
                "text": text,
                "stored_text": stored_text,
                "reply_to_id": reply_to_id,
                "quote_text": quote_text,
                "triggered": bool(triggered),
                "trigger_kind": trigger_kind,
                "m_label": m_label,
            }
            existing_a = self._album_buf.get(akey)
            if existing_a is not None:
                existing_a["items"].append(a_item)
                return
            self._album_buf[akey] = {"items": [a_item]}
            await asyncio.sleep(1.25)
            done_a = self._album_buf.pop(akey, None)
            items_a = sorted((done_a or {}).get("items") or [a_item], key=lambda it: int(it["msg_id"]))
            triggered = any(it["triggered"] for it in items_a)
            if triggered:
                if any(it.get("trigger_kind") == "direct" for it in items_a if it["triggered"]):
                    trigger_kind = "direct"
                else:
                    trigger_kind = next((it.get("trigger_kind") or "direct" for it in items_a if it["triggered"]), "direct")
            if not triggered:
                for it in items_a:
                    ev_i = it["event"]
                    ml_i = it["m_label"]
                    if ev_i.media and ml_i in ("голосовое", "кружок"):
                        self._spawn_bg(
                            self._auto_transcribe_incoming(
                                ev_i.message,
                                chat_id=chat_id, chat=chat, thread_id=thread_id,
                                sender_id=sender_id, sender_name=sender_name, sender_username=sender_username,
                                reply_to_id=it["reply_to_id"], stored_text=it["stored_text"], media_label=ml_i,
                            )
                        )
                    elif ev_i.media and ml_i in ("фото", "картинка-файл", "стикер", "гифка"):
                        self._spawn_bg(
                            self._auto_archive_chat_media(
                                ev_i.message,
                                chat_id=chat_id, chat=chat,
                                sender_id=sender_id, sender_name=sender_name,
                                media_label=ml_i, caption=it["stored_text"],
                            )
                        )
                return
            if len(items_a) >= 2:
                primary_a = next((it for it in items_a if (it["stored_text"] or "").strip()), None) or next((it for it in items_a if it["triggered"]), items_a[0])
                event = primary_a["event"]
                reply_to_id = primary_a["reply_to_id"] or next((it["reply_to_id"] for it in items_a if it["reply_to_id"]), None)
                quote_text = primary_a["quote_text"] or next((it["quote_text"] for it in items_a if it["quote_text"]), "")
                caps = [it["stored_text"].strip() for it in items_a if (it["stored_text"] or "").strip()]
                ids_lbl = ", ".join(f"{idx_a}-й: #{it['msg_id']}" for idx_a, it in enumerate(items_a[:10], 1))
                base_cap = " | ".join(dict.fromkeys(caps))
                stored_text = f"{base_cap} [Альбом из {len(items_a)} медиа: {ids_lbl}]".strip()
                album_events = [it["event"] for it in items_a]
                emit_event(
                    "album_coalesced", chat_id=chat_id, user_id=sender_id, msg_id=int(event.id),
                    data={"grouped_id": int(gid), "count": len(items_a), "msg_ids": [it["msg_id"] for it in items_a[:10]]},
                )
        elif not triggered:
            if event.media and m_label in ("голосовое", "кружок"):
                self._spawn_bg(
                    self._auto_transcribe_incoming(
                        event.message,
                        chat_id=chat_id,
                        chat=chat,
                        thread_id=thread_id,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        sender_username=sender_username,
                        reply_to_id=reply_to_id,
                        stored_text=stored_text,
                        media_label=m_label,
                    )
                )
            elif event.media and m_label in ("фото", "картинка-файл", "стикер", "гифка"):
                self._spawn_bg(
                    self._auto_archive_chat_media(
                        event.message,
                        chat_id=chat_id,
                        chat=chat,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        media_label=m_label,
                        caption=stored_text,
                    )
                )
            return

        # Anti-flood: one person holds at most one running and one queued turn per chat (Embro: four in all). A message over
        # that limit starts no turn of its own, the queued one sees it in the history and answers everything at once.
        # A message another turn already took into its series holds no slot (see `_series_followups`).
        # The in-flight slot is claimed synchronously (no await between check and set) so two messages
        # arriving at the same time can't both slip through.
        is_unsolicited_trigger = (trigger_kind in ("context_ai", "spontaneous"))
        ukey = (chat_id, sender_id)
        st_inf = self._user_inflight.get(ukey)
        if st_inf is not None:
            _max_inf = 4 if int(sender_id) == int(self.settings.owner_id) else 2
            _live_inf = self._live_inflight(chat_id, st_inf)
            if _live_inf >= _max_inf:
                st_inf["dropped"] = st_inf.get("dropped", 0) + 1
                emit_event(
                    "quota_check",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=event.id,
                    ok=False,
                    state={"reason": "inflight_flood", "active": _live_inf, "dropped": st_inf["dropped"]},
                    data={"reason": "inflight_flood", "active": _live_inf, "dropped": st_inf["dropped"]},
                )
                return
            st_inf["ids"].add(int(event.id))
        else:
            st_inf = {"ids": {int(event.id)}, "dropped": 0}
            self._user_inflight[ukey] = st_inf

        try:
            if not is_unsolicited_trigger:
                _burst_wait_ms = await self._wait_for_burst_completion(
                    chat_id, sender_id, int(event.id), stored_text,
                    has_media=bool(event.media), thread_id=thread_id,
                )
                if _burst_wait_ms > 0:
                    emit_event(
                        "typing_burst_wait", chat_id=chat_id, user_id=sender_id, msg_id=event.id,
                        ms=_burst_wait_ms, ok=True, echo_info=False,
                        data={"waited_ms": _burst_wait_ms, "text_len": len(stored_text)},
                    )
            is_game_turn = bool(self.games and await self.games.is_active_game_turn(chat_id, sender_id, is_dm))
            # Spontaneous & Gemini Decision-1 (`context_ai`) triggers are billed to the owner (Embro),
            # NEVER deducted from the triggering user's personal daily / 5h limits!
            quota_uid = (
                int(self.settings.owner_id)
                if (is_unsolicited_trigger and int(self.settings.owner_id or 0) > 0)
                else sender_id
            )
            async with self._chat_lock(chat_id):
                _lock_acquired_mono = time.monotonic()
                # Re-read chat config after waiting for lock so /слвыкл or settings edits apply immediately!
                fresh_chat = await self.db.get_chat(chat_id)
                if fresh_chat:
                    chat = fresh_chat
                if is_dm and not is_owner and int(chat.get("dm_opt_out") or 0) == 1:
                    emit_event("state_change", chat_id=chat_id, msg_id=event.id, state={"aborted": "dm_opt_out"})
                    return
                if not chat.get("enabled") and not (is_dm and (is_owner or is_game_turn)):
                    emit_event("state_change", chat_id=chat_id, msg_id=event.id, state={"aborted": "chat_disabled_during_wait"})
                    return
                if self._series_answered(chat_id, int(event.id)):
                    # Slavik already answered this message together with the ones before it: no turn, no quota spent.
                    _sc = self._series_map().get((int(chat_id), int(event.id))) or {}
                    emit_event(
                        "series_merged", chat_id=chat_id, user_id=sender_id, msg_id=event.id,
                        data={"answered_by_turn": str(_sc.get("turn") or ""), "trigger_kind": trigger_kind or "direct"},
                    )
                    return
                _lch = self._last_cmd_handled.get((int(chat_id), int(sender_id)))
                if _lch and _lch[0] > int(event.id) and (time.monotonic() - _lch[2]) < 15.0:
                    _bare_self = (stored_text or "").strip().lower().lstrip("/.").rstrip("!?")
                    if _bare_self and _lch[1] and _bare_self == _lch[1]:
                        emit_event(
                            "state_change", chat_id=chat_id, user_id=sender_id, msg_id=event.id,
                            state={"aborted": "superseded_by_command", "cmd_msg_id": _lch[0], "cmd": _lch[1]},
                        )
                        return
                if getattr(self, "_draining", False) or self._is_write_blocked(chat_id):
                    return
                # Do NOT let `context_ai` bypass a user's exhausted personal 5h/daily request limit!
                if (
                    is_unsolicited_trigger
                    and sender_id > 0
                    and sender_id != int(self.settings.owner_id or 0)
                    and hasattr(self.quotas, "is_user_quota_exhausted")
                ):
                    _u_ex, _u_rsn = await self.quotas.is_user_quota_exhausted(chat_id, sender_id, is_dm=is_dm)
                    if _u_ex:
                        emit_event(
                            "quota_check",
                            chat_id=chat_id,
                            user_id=sender_id,
                            msg_id=event.id,
                            ok=False,
                            data={"kind": "msg", "allowed": False, "reason": f"ctx_ai_blocked:{_u_rsn}", "trigger_kind": trigger_kind},
                        )
                        return
                try:
                    q = await self.quotas.check_and_consume(
                        chat_id, quota_uid, kind="msg", is_dm=is_dm,
                        active_game_unlimited=is_game_turn, display_name=sender_name,
                    )
                except TypeError:
                    q = await self.quotas.check_and_consume(
                        chat_id, quota_uid, kind="msg", is_dm=is_dm, active_game_unlimited=is_game_turn
                    )
                _q_payload = {
                    "kind": "msg",
                    "allowed": bool(q.allowed),
                    "reason": str(getattr(q, "reason", "") or ""),
                    "tier": str(getattr(q, "tier", "") or ""),
                    "trigger_kind": trigger_kind or "direct",
                    "billed_owner": bool(is_unsolicited_trigger and quota_uid == int(self.settings.owner_id or 0)),
                }
                emit_event(
                    "quota_check",
                    chat_id=chat_id,
                    user_id=quota_uid,
                    msg_id=event.id,
                    ok=bool(q.allowed),
                    state=_q_payload,
                    data=_q_payload,
                    echo_info=(not q.allowed),
                )
                if not q.allowed:
                    if (not is_unsolicited_trigger) and q.should_warn and q.warning_text:
                        try:
                            _sent_qw = await self.sender.send_burst(
                                self.client, chat_id, q.warning_text, reply_to=event.id, burst_enabled=False,
                                allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                                thread_id=thread_id,
                            )
                            if _sent_qw:
                                await self._save_bot_message(
                                    chat_id,
                                    int(_sent_qw[-1]),
                                    q.warning_text,
                                    event.id,
                                    thread_id=thread_id,
                                    media_type="system_quota_notice",
                                    media_desc="Системное уведомление о лимите (отправлено автоматически кодом, не твоя реплика)",
                                )
                                if not is_dm:
                                    self._schedule_auto_delete(
                                        chat_id,
                                        [int(mid_q) for mid_q in _sent_qw if int(mid_q or 0) > 0],
                                        delay_sec=30.0,
                                    )
                        except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                            await self._handle_chat_access_error(chat_id, chat_title, ae)
                    return
                if not is_dm and sender_id > 0:
                    self._record_sender_turn_pace(chat_id, sender_id)
                media_evs = sorted(
                    [ev_a for ev_a in album_events if getattr(ev_a, "media", None)],
                    key=lambda ev_a: int(getattr(ev_a, "id", 0) or 0),
                )[:4]
                if media_evs:
                    descs_list = await asyncio.gather(
                        *(self._describe_incoming_media(ev_a.message, chat) for ev_a in media_evs),
                        return_exceptions=True,
                    )
                    total_album_media = len(album_events)
                    for album_pos, (ev_a, d_res) in enumerate(zip(media_evs, descs_list), 1):
                        if isinstance(d_res, BaseException):
                            continue
                        m_type, m_desc = d_res
                        if ev_a.id == event.id:
                            ev_txt = stored_text
                        elif getattr(ev_a.message, "fwd_from", None):
                            ev_raw = extract_text_with_entity_urls(ev_a.message)
                            ev_txt = await self.enrichment.format_forwarded_text_rich(self.client, ev_a.message, ev_raw)
                        else:
                            ev_txt = extract_text_with_entity_urls(ev_a.message)
                        ev_rt = real_reply_to_msg_id(ev_a) if getattr(ev_a, "reply_to", None) else reply_to_id
                        ev_ce = extract_custom_emojis_hint(ev_a.message)
                        if m_desc and ev_ce and ev_ce not in m_desc:
                            m_desc = f"{m_desc} {ev_ce}".strip()
                        if m_desc and total_album_media >= 2:
                            m_desc = f"[альбом: {album_pos}-й из {total_album_media}] {m_desc}"
                        if m_desc:
                            await self.db.save_message(
                                chat_id=chat_id, msg_id=ev_a.id, sender_id=sender_id,
                                sender_name=sender_name, sender_username=sender_username,
                                reply_to_msg_id=ev_rt, text=ev_txt,
                                media_type=m_type, media_desc=m_desc, is_bot=False,
                                thread_id=thread_id, prune=False,
                            )
                            self._spawn_bg(
                                self.vec_mem.index_single_message(
                                    chat_id=chat_id, msg_id=ev_a.id, author=sender_name,
                                    text=ev_txt, media_desc=m_desc, thread_id=thread_id,
                                )
                            )
                        if m_type in ("фото", "картинка-файл", "стикер", "гифка"):
                            self._spawn_bg(
                                self._auto_archive_chat_media(
                                    ev_a.message,
                                    chat_id=chat_id,
                                    chat=chat,
                                    sender_id=sender_id,
                                    sender_name=sender_name,
                                    media_label=m_type,
                                    caption=ev_txt or stored_text,
                                    existing_desc=m_desc,
                                )
                            )
                if has_real_reply(event) and reply_to_id:
                    await self._ensure_reply_target_cached(event, chat_id, chat)
                repeat_note = ""
                if not is_unsolicited_trigger:
                    try:
                        _rep_media_sig = f"{m_label}:{m_cheap[:40]}" if (m_label or m_cheap) else ""
                        repeat_note = await self._repeat_request_note(
                            chat_id,
                            sender_id,
                            int(event.id),
                            stored_text,
                            thread_id=thread_id,
                            reply_to_id=int(reply_to_id or 0),
                            media_sig=_rep_media_sig,
                        )
                    except Exception as _rp_e:
                        log.debug("repeat note skipped chat=%s msg=%s: %s", chat_id, event.id, _rp_e)

                await self._generate_and_send_reply(
                    chat=chat,
                    chat_id=chat_id,
                    msg_id=event.id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    sender_username=sender_username,
                    trigger_text=stored_text,
                    is_dm=is_dm,
                    is_owner=is_owner,
                    reply_to_id=reply_to_id,
                    quote_text=quote_text,
                    thread_id=thread_id,
                    trigger_kind=(trigger_kind or "direct"),
                    decision_score=decision_score,
                    decision_log_id=decision_log_id,
                    trigger_reason=trigger_reason,
                    repeat_note=repeat_note,
                    message_charge=q if quota_uid == sender_id else None,
                    forwarded=bool(getattr(event.message, "fwd_from", None)),
                    event_received_mono=_ev_received_mono,
                    trigger_completed_mono=_trig_completed_mono,
                    chat_lock_acquired_mono=_lock_acquired_mono,
                )
        finally:
            cur_inf = self._user_inflight.get(ukey)
            if cur_inf is not None:
                cur_inf["ids"].discard(int(event.id))
                if not cur_inf["ids"]:
                    self._user_inflight.pop(ukey, None)

    @staticmethod
    def _is_placeholder_media_desc(desc: str) -> bool:
        """True when media_desc is empty or a bare python_repl filename stub (without real Vision text)."""
        d = (desc or "").strip()
        if not d:
            return True
        return bool(re.fullmatch(r"Создано в python_repl\s*\([^)]*\)\.?", d))

    async def _cache_single_message(self, msg, chat_id: int, chat: dict[str, Any], describe_media: bool = True, commit: bool = True) -> None:
        cached = await self.db.get_message_by_id(chat_id, msg.id)
        need_desc = describe_media and bool(msg.media) and self._is_placeholder_media_desc((cached or {}).get("media_desc") or "")
        if cached and not need_desc:
            return
        rt, rd = self._media_label(msg) if msg.media else ("", "")
        # Vision verifies the original message in SQLite. Cache a missing source first.
        describe_after_save = need_desc and commit and rt in ("фото", "картинка-файл", "стикер")
        if need_desc and not describe_after_save:
            rt, rd = await self._describe_incoming_media(msg, chat)
        r_sender = await msg.get_sender()
        rn = (
            f"{getattr(r_sender, 'first_name', '') or ''} {getattr(r_sender, 'last_name', '') or ''}".strip()
            or getattr(r_sender, "title", "") or str(msg.sender_id or 0)
        )
        ru = getattr(r_sender, "username", "") or ""
        txt = self._format_forwarded_text(msg, extract_text_with_entity_urls(msg))
        await self.db.save_message(
            chat_id=chat_id, msg_id=msg.id, sender_id=msg.sender_id or 0,
            sender_name=rn, sender_username=ru,
            reply_to_msg_id=real_reply_to_msg_id(msg),
            text=txt, media_type=rt, media_desc=rd,
            is_bot=bool(self.me and msg.sender_id == self.me.id),
            ts=msg.date.timestamp() if msg.date else None,
            commit=commit, prune=False,
            thread_id=self._extract_thread_id(msg),
        )
        if describe_after_save:
            _, desc = await self._describe_incoming_media(msg, chat)
            if desc:
                await self.db.update_message_media_desc(chat_id, msg.id, desc)
        if commit and getattr(msg, "reactions", None) and hasattr(self.db, "upsert_message_reactions"):
            try:
                c_map: dict[str, int] = {}
                for rc in (getattr(msg.reactions, "results", None) or [])[:10]:
                    cv = int(getattr(rc, "count", 0) or 0)
                    if cv > 0:
                        ck = str(getattr(getattr(rc, "reaction", None), "emoticon", None) or "custom")
                        c_map[ck] = c_map.get(ck, 0) + cv
                p_lst = []
                for pr in (getattr(msg.reactions, "recent_reactions", None) or [])[:10]:
                    p_u = int(getattr(getattr(pr, "peer_id", None), "user_id", 0) or 0)
                    p_e = getattr(getattr(pr, "reaction", None), "emoticon", "") or ""
                    if p_u and p_e:
                        p_lst.append({
                            "uid": p_u,
                            "name": await self._resolve_reactor_name(chat_id, p_u),
                            "emoji": p_e,
                            "is_bot_self": bool(self.me and p_u == int(self.me.id)),
                        })
                if c_map or p_lst:
                    await self.db.upsert_message_reactions(chat_id=chat_id, msg_id=int(msg.id), counts=c_map, peers=p_lst)
            except Exception:
                pass

    async def _ensure_reply_target_cached(self, event, chat_id: int, chat: dict[str, Any]) -> None:
        """Cache the replied message AND (if it replies to an older thread parent) 1 extra hop up."""
        try:
            rep = await event.get_reply_message()
        except Exception:
            return
        if not rep:
            return
        await self._cache_single_message(rep, chat_id, chat, describe_media=True)
        # 2nd hop for 3-person debate threads: cache parent of the replied message too (cheap label only)
        parent_id = real_reply_to_msg_id(rep)
        if parent_id and not await self.db.get_message_by_id(chat_id, int(parent_id)):
            try:
                gp = await self.client.get_messages(chat_id, ids=int(parent_id))
                if gp:
                    await self._cache_single_message(gp, chat_id, chat, describe_media=False)
            except Exception:
                pass

    async def _build_self_capabilities_fact(
        self,
        *,
        chat: dict[str, Any],
        sender_id: int,
        is_dm: bool,
        is_owner: bool,
        sandbox_allowed: bool,
        shared_groups: Sequence[dict[str, Any]] = (),
        consult_only_advisors: bool = False,
    ) -> str:
        """Objective live capability & DM-policy facts for the current sender/chat (never hardcoded lore)."""
        bits: list[str] = []
        if is_dm:
            bits.append("ЛС с Embro: открыты" if is_owner else "ЛС: открыты (отдельный лимит запросов/артов от групп, зависит от тарифа)")
            if shared_groups:
                g_items = ", ".join(
                    f"«{str(g.get('title') or g.get('chat_id'))[:40]}» (chat_id={int(g['chat_id'])})"
                    for g in list(shared_groups)[:30]
                )
                bits.append(
                    f"общие активные группы с этим собеседником ({len(shared_groups)} шт.; полный доступ в ЛС через "
                    "chat_id / chat_ids / source_chat_id в chat_search, chat_read_history, chat_read_context, chat_sql, "
                    "chat_analytics, chat_topics, hybrid_search, chat_inspect_image, inspect_video, inspect_attachment, "
                    "find_chat_references, media_vault, generate_art, forward_messages и shared_group_messages): "
                    f"{g_items}"
                )
            elif not is_owner:
                bits.append("общих активных групп с этим собеседником нет (чужие группы недоступны)")
        else:
            if is_owner:
                bits.append("ЛС с Embro: открыты")
            elif sender_id > 0 and self.db is not None and hasattr(self.db, "get_chat"):
                try:
                    dm_row = await self.db.get_chat(int(sender_id))
                    if dm_row and int(dm_row.get("dm_opt_out") or 0) == 1:
                        bits.append("ЛС с этим собеседником: отключены вручную")
                    else:
                        bits.append("ЛС с участниками общих активных групп: открыты (отдельный лимит от групп)")
                except Exception:
                    pass
            bits.append("инструмент send_dm: можно написать участнику этой группы первым в ЛС, если это нужно/уместно")
        if sandbox_allowed:
            bits.append("песочница python_repl (/workspace): доступна" + (" (+ /chat_workspace ro)" if is_owner else ""))
        else:
            bits.append("песочница python_repl: недоступна для этого отправителя")
        if consult_only_advisors:
            bits.append(
                "советники style_consult (по твоему выбору, без навязчивых автоподсказок): "
                "Helium (intent/world/creative/theory — смысл, логика, факты и медиа) и GLM (style — дерзость, острый панч, характер); "
                "в тонком или остром моменте лучше позвать подходящего советника, а когда всё просто — решай сам"
            )
        if bool(chat.get("allow_art", 1)):
            bits.append("арты: вкл")
        if bool(chat.get("allow_voice", 1)):
            bits.append("голос: вкл")
        if bool(chat.get("allow_stickers", 1)):
            bits.append("стикеры/GIF: вкл")
        return "; ".join(bits)

    @_track_turn
    @_scope_turn
    async def _generate_and_send_reply(
        self,
        chat: dict[str, Any],
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        trigger_text: str,
        is_dm: bool,
        reply_to_id: Optional[int] = None,
        quote_text: str = "",
        thread_id: int = 0,
        is_owner: Optional[bool] = None,
        trigger_kind: str = "direct",
        decision_score: Optional[float] = None,
        decision_log_id: Optional[int] = None,
        trigger_reason: str = "",
        repeat_note: str = "",
        forwarded: bool = False,
        message_charge=None,
        event_received_mono: float = 0.0,
        trigger_completed_mono: float = 0.0,
        chat_lock_acquired_mono: float = 0.0,
    ) -> None:
        from .turn_state import TurnState
        from .turn_prelude import run_turn_prelude
        from .turn_gather import run_turn_gather
        from .turn_recall import run_turn_recall
        from .turn_prompt import run_turn_prompt
        from .turn_loop import run_turn_loop
        from .turn_delivery import run_turn_delivery
        from .turn_epilogue import run_turn_epilogue

        ts = TurnState(
            chat=chat,
            chat_id=chat_id,
            msg_id=msg_id,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            trigger_text=trigger_text,
            is_dm=is_dm,
            reply_to_id=reply_to_id,
            quote_text=quote_text,
            thread_id=thread_id,
            is_owner=is_owner,
            trigger_kind=trigger_kind,
            decision_score=decision_score,
            decision_log_id=decision_log_id,
            trigger_reason=trigger_reason,
            repeat_note=repeat_note,
            forwarded=forwarded,
            message_charge=message_charge,
            event_received_mono=event_received_mono,
            trigger_completed_mono=trigger_completed_mono,
            chat_lock_acquired_mono=chat_lock_acquired_mono,
        )
        await run_turn_prelude(self, ts)
        await run_turn_gather(self, ts)
        await run_turn_recall(self, ts)
        await run_turn_prompt(self, ts)
        await run_turn_loop(self, ts)
        await run_turn_delivery(self, ts)
        await run_turn_epilogue(self, ts)

    # Used ONLY for the lightweight non-blocking [turn_meta] hint to Slavik himself (Slavik decides whether to call chat_update!).
    _HEAVY_PROGRESS_TOOLS = frozenset({
        "python_repl", "video_director", "web_crawl", "web_map",
        "find_chat_references", "video_to_meme", "generate_sticker_set",
        "get_chat_digest", "chat_ant_search", "chat_inspect_image", "web_inspect_image",
    })

    @classmethod
    def _build_step_turn_meta(
        cls,
        *,
        step: int,
        step_tools: list[str],
        elapsed_sec: float,
        remaining_sec: float,
        allow_progress_updates: bool,
        progress_sent: bool,
        sent_media: bool,
        sent_texts: bool,
        progress_nudged: bool,
        budget_time_nudged: bool,
    ) -> tuple[str, bool, bool]:
        """Return (meta_suffix, new_progress_nudged, new_budget_time_nudged) for the last tool output of a step."""
        notes: list[str] = []
        used_py = "python_repl" in step_tools
        used_art = "generate_art" in step_tools
        if used_py and remaining_sec > 0:
            notes.append(f"step={step + 1}/{MAX_TOOL_STEPS}, remaining_sec={int(remaining_sec)}")

        if step + 1 in (12, 18, 24):
            notes.append(f"шаг {step + 1}/{MAX_TOOL_STEPS}, прошло {int(max(0, elapsed_sec))}с")
        elif not budget_time_nudged and remaining_sec <= 120 and step >= 2:
            budget_time_nudged = True
            notes.append(f"осталось ~{int(max(1, remaining_sec))}с до лимита хода")

        if (
            allow_progress_updates
            and not progress_sent
            and not sent_media
            and not sent_texts
            and not used_art
            and not progress_nudged
        ):
            used_heavy = bool(cls._HEAVY_PROGRESS_TOOLS.intersection(step_tools))
            if (step == 0 and (used_heavy or elapsed_sec >= 5.0)) or step >= 1:
                progress_nudged = True
                notes.append(
                    f"progress_sent=false, elapsed={int(max(0, elapsed_sec))}s, chat_update доступен для промежуточного статуса при продолжении (если ответ готов — БЕЗ chat_update)"
                )

        if not notes:
            return "", progress_nudged, budget_time_nudged
        return "\n[turn_meta: " + " | ".join(notes) + "]", progress_nudged, budget_time_nudged

    def _schedule_auto_delete(self, chat_id: int, msg_ids: list[int], delay_sec: float = 30.0) -> None:
        """Delete ephemeral system notices (like quota warnings) in group chats after `delay_sec` (mirrors /сллимит)."""
        ids = [int(i) for i in (msg_ids or []) if int(i or 0) > 0]
        if not ids or delay_sec <= 0 or self.client is None:
            return

        async def _del() -> None:
            try:
                await asyncio.sleep(delay_sec)
                await self.client.delete_messages(chat_id, ids)
                await self.db.delete_messages_by_ids(chat_id, ids)
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        self._spawn_bg(_del())

    @staticmethod
    def _is_duplicate_of_sent(candidate: str, sent_texts: list[str]) -> bool:
        """True when `candidate` repeats a text already sent in this turn word for word (case, spaces and edge punctuation aside)."""
        def _norm(t: str) -> str:
            t = strip_quote_tags(t or "").replace("||", " ").lower()
            return re.sub(r"\s+", " ", t).strip(" \t\n.,!?…;:()«»\"'")

        cand = _norm(candidate)
        return bool(cand) and any(cand == _norm(prev) for prev in sent_texts)

    @staticmethod
    def _is_leaked_media_history_echo(candidate: str) -> bool:
        """True when the model literally echoed prompt_assembler's `[отправил голосовое/фото/...]` history tag
        or raw `Голосовое отправлено (msg_id=#...)` tool receipt as its final message after a media/voice tool."""
        s = (candidate or "").strip()
        if not s:
            return False
        if re.fullmatch(
            r"(?:\[#\d+\]\s*)?\[отправил\s+(?:голосовое|голос|фото|видео|кружок|стикер|гифку|анимацию|файл|медиа|аудио)(?:\s*:[\s\S]*\]?|\])",
            s,
            flags=re.I,
        ):
            return True
        if re.fullmatch(
            r"Голосовое отправлено\s*\(msg_id=#\d+[\s\S]*\)\.?",
            s,
            flags=re.I,
        ):
            return True
        return False

    @staticmethod
    def _clean_final_text(text: str, *, trigger_text: str = "") -> str:
        t = (text or "").strip()
        if not t:
            return ""
        # 1. Strip leaked reasoning blocks (closed, unclosed <think>...EOF, or orphan </think>)
        t = re.sub(r"<think>.*?</think>", "", t, flags=re.S | re.I).strip()
        if "</think>" in t.lower():
            t = re.split(r"</think>", t, flags=re.I)[-1].strip()
        t = re.sub(r"<think>.*$", "", t, flags=re.S | re.I).strip()
        t = re.sub(r"</?think>", "", t, flags=re.I).strip()
        # 2. Strip leaked raw DSML / XML tool-calling markup (DeepSeek / GLM / proxy glitches)
        t = re.sub(r"<[|｜]\s*DSML\s*[|｜][^>]*>.*?(?:</[|｜]\s*DSML\s*[|｜][^>]*>|$)", "", t, flags=re.S | re.I)
        t = re.sub(r"</?[|｜]\s*DSML\s*[|｜][^>]*>", "", t, flags=re.I)
        t = re.sub(r"<\|(?:tool_calls_section_begin|tool_call_begin|tool_call|im_end)[^>]*>.*", "", t, flags=re.S | re.I)
        t = re.sub(r"<(?:tool_call|function_call|function_calls|minimax:tool_call)>.*?(?:</(?:tool_call|function_call|function_calls|minimax:tool_call)>|$)", "", t, flags=re.S | re.I)
        t = re.sub(r"<invoke\s+name=[^>]+>.*?(?:</invoke>|$)", "", t, flags=re.S | re.I)
        t = t.strip()
        # 3. Strip echoed chat-log prefix ("Славик (ты) [ответ на #123]: ")
        t = _ECHO_PREFIX_RE.sub("", t, count=1).strip()
        # 3b. Unescape accidental literal `\n\n` (and prose `\n`) outside code blocks (#7676)
        if "\\n" in t:
            _parts = re.split(r"(```[\s\S]*?```|`[^`\n]+`)", t)
            for _i in range(0, len(_parts), 2):
                if "\\n" in _parts[_i]:
                    _seg = _parts[_i].replace("\\n\\n", "\n\n")
                    _seg = re.sub(r"(?<![A-Za-z0-9_:\\/])\\n(?=[А-Яа-яЁёA-Za-z0-9«\"(—•\-])", "\n", _seg)
                    _parts[_i] = _seg
            t = "".join(_parts).strip()
        # 4. Strip spurious EOS BPE garbage token leaks (CJK/Hangul, rare non-Russian Cyrillic like 'рҭ',
        # Thai/Arabic/Devanagari tails, and known BPE gambling spam tokens like 'slotxo' at end of Russian replies)
        _trig_s = trigger_text or ""
        # Strip completely unassigned astral Unicode BPE token glitches (Planes 3-13 U+323B0..U+DFFFF & U+FFFD;
        # emojis live in Plane 1 U+1F000..U+1FFFF and are untouched) and trailing EOS tombstone '∎' (\u220e).
        if not re.search(r"[\U000323b0-\U000dffff\ufffd]", _trig_s):
            t = re.sub(r"[\U000323b0-\U000dffff\ufffd]+", "", t).strip()
        if "\u220e" not in _trig_s and t.endswith("\u220e"):
            t = re.sub(r"\s*\u220e+$", "", t).strip()
        # Strip trailing raw control-char debug tokens (e.g. '\tRTDBG') and CJK bracket/foreign-script EOS glitches
        if not re.search(r"[\t\x00-\x08\x0b\x0c\x0e-\x1f]+[A-Za-z0-9_]{2,}\s*$", _trig_s):
            t = re.sub(r"[\t\x00-\x08\x0b\x0c\x0e-\x1f]+[A-Za-z0-9_]{2,}\s*$", "", t).strip()
        if len(re.findall(r"[А-Яа-яЁёA-Za-z]", t)) >= 8:
            if not re.search(r"[【】「」『』〔〕]", _trig_s):
                t = re.sub(r"[\s\"”'«»]*[【】「」『』〔〕][【】「」『』〔〕\"”'«»\s]*$", "", t).strip()
            if not re.search(r"[\u0530-\u058f\u0900-\u0dff\u10a0-\u10ff]", _trig_s):
                t = re.sub(r"(?:[\s,.:;!?-]+|(?<=[А-Яа-яЁё]{3}))[\u0530-\u058f\u0900-\u0dff\u10a0-\u10ff]{2,}[\u0530-\u058f\u0900-\u0dff\u10a0-\u10ff\s]*$", "", t).strip()
            if not re.search(r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af\U00020000-\U000323af]", _trig_s):
                t = re.sub(
                    r"(?:[\s,.:;!?-]+(?:[\u4e00-\u9fff\u3400-\u4dbf\uac00-\ud7af]{2,}|[\U00020000-\U000323af]+)[\u4e00-\u9fff\u3400-\u4dbf\uac00-\ud7af\U00020000-\U000323af\s]*)+$",
                    "",
                    t,
                ).strip()
                # Also strip BPE CJK/Hangul/Armenian spam tokens glued with ZERO whitespace directly onto a Russian word (e.g. 'генерал彩票大发快三', 'исследовательскийուգ')
                t = re.sub(r"(?<=[А-Яа-яЁё]{3})[\u4e00-\u9fff\u3400-\u4dbf\uac00-\ud7af\u0530-\u058f]{2,}$", "", t).strip()
            # Unmistakable EOS BPE garbage tails ONLY (NEVER chop real Kazakh/Tatar/Arabic/Thai words like 'сәлем'/'Айгүл'!):
            # (a) Glued non-Russian Cyrillic 1-3 char glitch directly after 3+ Russian letters (e.g. 'комплиментықә' -> 'комплименты')
            # (b) Spaced 1-3 char orphan containing exotic non-Kazakh/non-Tatar Cyrillic (excluding әғқңөұүһ, e.g. Abkhaz 'рҭ')
            _t_before_eos = t
            if not re.search(r"[\u0460-\u052f]", _trig_s):
                t = re.sub(r"(?<=[А-Яа-яЁё]{3})[\u0460-\u052f]{1,3}$", "", t).strip()
                _exotic_cyr = r"[\u0460-\u0491\u0494-\u0499\u049c-\u04a1\u04a4-\u04ad\u04b2-\u04b9\u04bc-\u04d7\u04da-\u04e7\u04ea-\u052f]"
                t = re.sub(rf"[\s,.:;!?-]+[А-Яа-яЁё]{{0,2}}{_exotic_cyr}[А-Яа-яЁё\u0460-\u052f]{{0,2}}$", "", t).strip()
            # Known BPE gambling/spam & unmistakable lowercase Latin EOS garbage tails (e.g. 'slotxo', 'Пожалуйста aquts')
            if re.search(r"[А-Яа-яЁё]", t):
                _m_spam = re.search(
                    r"\s+(slotxo|pgslot|joker123|ufabet|sbobet|gacor|maxwin|togel|judol|slot[0-9a-z]{2,6}|toto[0-9]{2,5})\s*$",
                    t,
                    flags=re.I,
                )
                if _m_spam and _m_spam.group(1).lower() not in _trig_s.lower():
                    t = t[: _m_spam.start()].rstrip()
                if "```" not in t and not t.rstrip().endswith(("`", "/", ")", "]")):
                    from .typos import is_bpe_latin_eos_glitch
                    _m_lat_tail = re.search(r"(?<=[А-Яа-яЁё0-9,.!?»\"])[\s]+([a-z]{4,12})$", t)
                    if _m_lat_tail:
                        _ltok = _m_lat_tail.group(1)
                        if _ltok not in _trig_s.lower() and is_bpe_latin_eos_glitch(_ltok):
                            t = t[: _m_lat_tail.start()].rstrip()
                    else:
                        # Glued lowercase Latin garbage directly onto a Russian word at very end (e.g. 'Пожалуйстаaquts')
                        _m_glued = re.search(r"(?<=[А-Яа-яЁё]{3})([a-z]{4,10})$", t)
                        if _m_glued and _m_glued.group(1) not in _trig_s.lower() and is_bpe_latin_eos_glitch(_m_glued.group(1)):
                            t = t[: _m_glued.start()].rstrip()
            if t != _t_before_eos:
                emit_event(
                    "eos_sanitize",
                    ok=True,
                    echo_info=False,
                    data={"stripped_tail": _t_before_eos[len(t):][:60], "before_len": len(_t_before_eos), "after_len": len(t)},
                )
        # 5. Empty markdown/code-fence artifacts (e.g. "``", "```", invisible zero-width chars after send_voice)
        if re.sub(r"[`\s\u200b-\u200f\ufeff]+", "", t) in ("", "[]", "()"):
            return ""
        return t

    async def simulate_reply(
        self,
        prompt_text: str,
        as_owner: bool = True,
        persona_id: str = "slavik",
        model_override: str = "",
        history: Optional[list[dict[str, str]]] = None,
    ) -> dict[str, Any]:
        persona = await self.db.get_persona(persona_id) or DEFAULT_PERSONAS[0]
        fake_chat = {
            "chat_id": 0, "title": "Песочница панели", "chat_type": "group",
            "allow_stickers": 1, "custom_note": "Это тестовый диалог в админ-панели.",
        }
        sender_id = self.settings.owner_id if as_owner else 999999
        sender_name = "Embro" if as_owner else "Участник чата"
        sender_uname = self.settings.owner_username if as_owner else "guest_user"
        stickers = await self.db.list_stickers(approved_only=True)

        static_sys = build_static_system_prompt(persona=persona, chat=fake_chat, stickers=stickers)
        dyn_ctx = build_dynamic_context_block(
            chat=fake_chat, self_core=self_core_for(self.db),
            owner_id=self.settings.owner_id,
            owner_username=self.settings.owner_username,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_uname,
            summary_row={},
            matched_lore=await self.db.search_lore(prompt_text, limit=3, kind="community"),
            self_lore=(await self.db.search_lore(prompt_text, limit=2, kind="self") if is_slavik_family_persona(persona) else None),
            include_self_core=is_slavik_family_persona(persona),
        )
        msgs: list[dict[str, Any]] = [{"role": "system", "content": static_sys}]
        for turn in (history or [])[-12:]:
            msgs.append({"role": turn.get("role", "user"), "content": turn.get("content", "")})
        msgs.append({"role": "user", "content": f"{dyn_ctx}\n\n{sender_name}: {prompt_text}"})

        mdl = model_override or await self.db.get_setting("chat_model", self.settings.default_chat_model)
        effort = await self.db.get_setting("reasoning_effort", self.settings.default_reasoning_effort)
        res = await self.llm.chat_complete(
            msgs, model=mdl,
            temperature=(float(persona["temperature"]) if persona.get("temperature") is not None else 0.85),
            reasoning_effort=effort, max_tokens=1500, session_key="sandbox",
        )
        from .burst_sender import split_into_burst
        chunks = split_into_burst(
            res["content"],
            burst_enabled=bool(persona.get("burst_enabled", 1)),
            max_burst=int(persona.get("max_burst") or 3),
        )
        return {
            "raw": res["content"],
            "chunks": chunks,
            "model": res["model"],
            "latency_ms": res["latency_ms"],
            "tokens": res["prompt_tokens"] + res["completion_tokens"],
            "cached_tokens": res.get("cached_tokens", 0),
        }
