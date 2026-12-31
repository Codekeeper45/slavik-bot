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
        from . import flight
        from .telemetry import current_scope
        turn_id = current_scope()["turn_id"]
        _pre_t0 = time.monotonic()
        # Where the time before the coach goes, step by step (20.12: 2.4 s median, not yet broken down)
        _pre_marks: list[tuple[str, float]] = [("start", _pre_t0)]
        self._last_turn_activity_ts = _pre_t0
        flight.record("started", dict(trigger=trigger_text, kind=trigger_kind))
        try:
            if decision_log_id and hasattr(self.db, "link_decision_turn"):
                try:
                    await self.db.link_decision_turn(int(decision_log_id), turn_id)
                except Exception:
                    pass
        except Exception:
            pass
        eff_is_owner = (int(sender_id) == int(self.settings.owner_id)) if is_owner is None else bool(is_owner)
        from .persona import NSFW_ONLY_PERSONA_IDS
        if not chat.get("allow_nsfw") and chat.get("persona_id") in NSFW_ONLY_PERSONA_IDS:
            chat = {**chat, "persona_id": "slavik"}
        persona = await self.db.get_persona(chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
        win_meta: Optional[dict[str, Any]] = None
        try:
            win_meta = await self.memory_engine.resolve_sliding_window(chat_id=chat_id, thread_id=thread_id)
            if thread_id and int(win_meta.get("window_count") or 0) < 10:
                win_meta = await self.memory_engine.resolve_sliding_window(chat_id=chat_id, thread_id=0)
            recent = list(win_meta.get("messages") or [])
        except Exception as w_e:
            log.debug("Sliding window fallback to legacy recent: %s", w_e)
            recent = await self.db.get_recent_messages(chat_id, limit=66, thread_id=(thread_id or None))
            if thread_id and len(recent) < 10:
                recent = await self.db.get_recent_messages(chat_id, limit=66)
        # A quiet forum topic borrows the whole chat as context: mark what was said in OTHER topics, so Slavik never
        # takes art he sent to another topic for something «выше» in this one (06.12, #26842).
        recent = mark_other_topic_rows(recent, thread_id, general=not thread_id)
        # v37.18 (#8668/#8669): If the same sender posted a follow-up media message AFTER msg_id whose vision
        # description is still pending, _series_followups intentionally leaves it for its own turn — hide it from
        # `recent` here so the current turn doesn't prematurely answer it and cause a double reply.
        if msg_id and sender_id:
            _trig_mid_i = int(msg_id)
            _trig_uid_i = int(sender_id)
            _trig_thr_i = int(thread_id or 0)
            recent = [
                r for r in recent
                if not (
                    not r.get("is_bot")
                    and int(r.get("msg_id") or 0) > _trig_mid_i
                    and int(r.get("sender_id") or 0) == _trig_uid_i
                    and int(r.get("thread_id") or 0) == _trig_thr_i
                    and str(r.get("media_type") or "").strip()
                    and not str(r.get("media_desc") or "").strip()
                )
            ]
        summary_row = await self.db.get_summary(chat_id)
        tgt_for_recall = await self.db.get_message_by_id(chat_id, int(reply_to_id)) if reply_to_id else None
        _pre_marks.append(("history", time.monotonic()))
        # Focused dossier selection: current sender + reply target + up to 5 active recent participants + mentioned users
        focused_uids: list[int] = [int(sender_id)]
        if tgt_for_recall and not tgt_for_recall.get("is_bot") and int(tgt_for_recall.get("sender_id") or 0) > 0:
            t_uid = int(tgt_for_recall["sender_id"])
            if t_uid not in focused_uids:
                focused_uids.append(t_uid)
        for m_r in reversed(recent[-18:]):
            if m_r.get("is_bot"):
                continue
            uid_r = int(m_r.get("sender_id") or 0)
            if uid_r > 0 and uid_r not in focused_uids:
                focused_uids.append(uid_r)
                if len(focused_uids) >= 7:
                    break
        trig_toks = [
            t for t in re.findall(r"@?[A-Za-zА-Яа-яЁё0-9_]{3,}", trigger_text or "")
            if len(t.lstrip("@")) >= 3
        ][:16]
        if trig_toks:
            for m_r in reversed(recent):
                if len(focused_uids) >= 10:
                    break
                if m_r.get("is_bot"):
                    continue
                uid_r = int(m_r.get("sender_id") or 0)
                if uid_r <= 0 or uid_r in focused_uids:
                    continue
                sn_r = str(m_r.get("sender_name") or "").strip()
                un_r = str(m_r.get("sender_username") or "").strip()
                matched_mention = any(
                    name_match_score(tok.lstrip("@"), sn_r, un_r) >= 0.78
                    for tok in trig_toks
                )
                if matched_mention:
                    focused_uids.append(uid_r)
        # Hydrate out-of-window reply targets in chronological order across the whole window so KV prefix stays stable
        recent_id_set = {int(m["msg_id"]) for m in recent if m.get("msg_id")}
        missing_rids: list[int] = []
        for m_r in reversed(recent):
            rid_m = int(m_r.get("reply_to_msg_id") or 0)
            if rid_m > 0 and rid_m not in recent_id_set and rid_m not in missing_rids:
                missing_rids.append(rid_m)
                if len(missing_rids) >= 12:
                    break
        extra_reply_targets = await self.db.get_messages_by_ids(chat_id, missing_rids) if missing_rids else {}
        tail_hist_lines = format_history_lines(
            recent[-6:],
            char_budget=2400,
            owner_id=self.settings.owner_id,
            extra_reply_targets=extra_reply_targets,
        )
        recall_query = " ".join(filter(None, [
            trigger_text,
            quote_text,
            (tgt_for_recall.get("text") or "")[:300] if tgt_for_recall else "",
            " ".join(tail_hist_lines[-3:]),
        ]))
        # Relationship habituation query MUST exclude Slavik's own previous replies so Slavik's
        # own repeated gag never falsely lifts refractory fatigue!
        _human_tgt_txt = (
            (tgt_for_recall.get("text") or "")[:300]
            if (tgt_for_recall and not tgt_for_recall.get("is_bot"))
            else ""
        )
        rel_query = " ".join(filter(None, [trigger_text, quote_text, _human_tgt_txt]))
        # Pictures are looked up by what people said, without Slavik's name: «Давай, Славик» under a photo is not its subject.
        meme_q = without_bot_name(rel_query)
        # Run independent read-only pre-turn DB queries together to cut round-trip overhead
        async def _empty_list() -> list[Any]:
            return []

        async def _empty_dict() -> dict[str, Any]:
            return {}

        lore_q = trigger_text + " " + " ".join(tail_hist_lines[-6:])
        _cd_self_slugs = (
            self.associations.get_cooldown_self_slugs(chat_id)
            if hasattr(self, "associations")
            else set()
        )
        lore_source = "ok"

        async def _search_community_lore() -> list[dict[str, Any]]:
            nonlocal lore_source
            from .knowledge_base import search_lore_in_time
            rows, lore_source = await search_lore_in_time(
                self.db,
                getattr(self, "vec_mem", None),
                budget_sec=4.5,
                query=lore_q,
                focus_text=trigger_text,
                chat_id=chat_id,
                limit=5,
                kind="community",
                use_remote_embed=(trigger_kind == "direct"),
            )
            return rows

        # Stickers/GIFs by meaning: started here, beside the reads below, awaited only when the context is built
        # (20.12: done serially it was the largest pre-turn step, ~2.3 s median).
        _media_task: Optional[asyncio.Task] = None
        if chat.get("allow_stickers", 1):
            from .sticker_gif_engine import search_gifs_hybrid, search_stickers_hybrid

            # Search by MEANING of what Slavik is answering: the words, or what is pictured when a person sent only a sticker/photo.
            _trig_row_st = next((m for m in reversed(recent or ()) if int(m.get("msg_id") or 0) == int(msg_id or 0)), None)
            st_q = " ".join(filter(None, [
                (trigger_text or "").strip(),
                str((_trig_row_st or {}).get("media_desc") or "").strip()[:160],
                quote_text,
                str((tgt_for_recall or {}).get("text") or (tgt_for_recall or {}).get("media_desc") or "").strip()[:160],
            ])).strip()[:240] or recall_query[:220]

            async def _match_media() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                _m_deadline = time.monotonic() + 2.0
                best: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = [([], [])]

                async def _run_match() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                    fav_st_ids: set[int] = set()
                    try:
                        from .memory_engine.visual_memory import list_favorite_sticker_doc_ids
                        if self.memory_engine is not None:
                            fav_st_ids = await asyncio.wait_for(
                                list_favorite_sticker_doc_ids(self.memory_engine, chat_id),
                                timeout=max(0.15, min(0.35, _m_deadline - time.monotonic() - 0.15)),
                            )
                    except Exception:
                        fav_st_ids = set()

                    async def _find_media(use_vector: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                        _allow_nsfw_m = bool(chat.get("allow_nsfw", 0))
                        (st_hits, _), (gf_hits, _) = await asyncio.gather(
                            search_stickers_hybrid(
                                self.db, self.vec_mem, query=st_q, chat_id=chat_id, limit=8,
                                favorite_doc_ids=fav_st_ids, use_vector=use_vector,
                            ),
                            search_gifs_hybrid(
                                self.db, self.vec_mem, query=st_q, chat_id=chat_id, limit=3,
                                use_vector=use_vector, allow_cross_chat_safe=True, allow_nsfw=_allow_nsfw_m,
                            )
                            if hasattr(self.db, "search_saved_gifs") else asyncio.sleep(0, result=([], 0.0)),
                        )
                        return st_hits, gf_hits

                    found = await _find_media(False)
                    best[0] = found
                    # Leave a 0.15s margin inside the outer 2.0s cap so lexical hits are NEVER discarded on vector timeout!
                    _rem_v = _m_deadline - time.monotonic() - 0.15
                    if trigger_kind == "direct" and (len(found[0]) < 3 or len(found[1]) < 2) and len(st_q) >= 4 and _rem_v > 0.15:
                        try:
                            found = await asyncio.wait_for(_find_media(True), timeout=_rem_v)
                            best[0] = found
                        except asyncio.TimeoutError:
                            pass
                    return best[0]

                try:
                    return await asyncio.wait_for(_run_match(), timeout=2.0)
                except Exception:
                    return best[0]

            _media_task = asyncio.create_task(_match_media())
        # v37.18 / v38.5 (P1.1): Compute _reply_media_cue + _sem_focus_q ONCE BEFORE warmup so
        # `_vec_warm_task`, `recall_system1`, and media/lore share the EXACT same cached query embedding key!
        _reply_media_cue = ""
        if reply_to_id:
            _rm_src = tgt_for_recall
            if _rm_src is None:
                for _rm_s1 in (recent or ()):
                    if int(_rm_s1.get("msg_id") or 0) == int(reply_to_id):
                        _rm_src = _rm_s1
                        break
            if _rm_src is not None:
                _rm_mt = str(_rm_src.get("media_type") or "").strip()
                _rm_md = str(_rm_src.get("media_desc") or "").strip()[:140]
                _rm_tx = str(_rm_src.get("text") or "").strip()[:120]
                if _rm_md:
                    _reply_media_cue = f"[{_rm_mt or 'медиа'}: {_rm_md}]"
                elif _rm_tx:
                    _reply_media_cue = _rm_tx
        _sem_focus_q = " ".join(filter(None, [(trigger_text or "").strip(), (quote_text or "").strip(), _reply_media_cue]))[:280]
        _vec_warm_task: Optional[asyncio.Task] = None
        if (
            self.vec_mem is not None
            and hasattr(self.vec_mem, "_get_query_vector")
            and len(_sem_focus_q) >= 8
            and not str(trigger_reason or "").startswith("shadow_bench:")
            and not getattr(self, "_historical_shadow", False)
            and not getattr(self.memory_engine, "_disable_vec_semantic", False)
        ):
            async def _warm_sem_q() -> Any:
                try:
                    return await asyncio.wait_for(self.vec_mem._get_query_vector(_sem_focus_q), timeout=0.65)
                except Exception:
                    return None
            _vec_warm_task = asyncio.create_task(_warm_sem_q())
        gather_branch_ms: dict[str, int] = {}
        gather_branch_status: dict[str, str] = {}

        async def _timed_gather_branch(
            bname: str,
            coro: Any,
            *,
            default: Any,
            timeout_sec: Optional[float] = None,
        ) -> Any:
            bt0 = time.monotonic()
            try:
                if timeout_sec is not None:
                    val = await asyncio.wait_for(coro, timeout=timeout_sec)
                else:
                    val = await coro
                gather_branch_status[bname] = "ok"
                return val
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                gather_branch_status[bname] = "timeout"
                log.warning("Pre-turn gather branch '%s' timed out after %.1fs (chat=%s)", bname, float(timeout_sec or 0.0), chat_id)
                return default() if callable(default) else default
            except Exception as _g_exc:
                gather_branch_status[bname] = f"error:{type(_g_exc).__name__}"
                log.debug("Pre-turn gather branch '%s' failed (chat=%s): %s", bname, chat_id, _g_exc)
                return default() if callable(default) else default
            finally:
                gather_branch_ms[bname] = int((time.monotonic() - bt0) * 1000)

        # The coach uses pins, edits and recent traces already in hand. Terra always joins the full enrichment.
        _traces_task = asyncio.create_task(
            _timed_gather_branch("turn_traces", self.db.list_turn_traces(limit=25, chat_id=chat_id), default=list)
        )
        from .dm_bridge import is_native_vision_enabled, resolve_verified_shared_groups
        _use_native_vis = is_native_vision_enabled(chat)
        shadow_turn = bool(getattr(self, "_historical_shadow", False) or str(trigger_reason or "").startswith("shadow_bench:"))
        _native_vis_task = asyncio.create_task(
            _timed_gather_branch(
                "native_vision",
                self._prepare_turn_inline_images(chat_id, msg_id, reply_to_id, recent, tgt_for_recall, shadow=shadow_turn)
                if _use_native_vis
                else _empty_list(),
                default=list,
                timeout_sec=3.5,
            )
        )
        shared_groups: list[dict[str, Any]] = []
        if is_dm and not getattr(self, "_historical_shadow", False):
            try:
                if eff_is_owner:
                    _all_ch = await self.db.list_chats()
                    shared_groups = [
                        {
                            "chat_id": int(c["chat_id"]),
                            "title": str(c.get("title") or c["chat_id"]).strip()[:64],
                            "username": str(c.get("username") or "").strip(),
                        }
                        for c in _all_ch
                        if int(c.get("chat_id") or 0) < 0
                        and int(c.get("enabled") or 0) == 1
                        and str(c.get("chat_type") or "group") != "dm"
                    ]
                else:
                    shared_groups = await asyncio.wait_for(
                        resolve_verified_shared_groups(
                            self.client,
                            self.db,
                            sender_id,
                            require_user_messages=True,
                            include_source_chat_id=int(chat.get("dm_source_chat_id") or 0),
                        ),
                        timeout=2.5,
                    )
            except Exception as _sg_exc:
                log.debug("Verified shared groups lookup failed user=%s: %s", sender_id, _sg_exc)
                shared_groups = []
        _terra_inputs = asyncio.gather(
            _timed_gather_branch("active_game", (self.games.get_active_game_for_player(sender_id) if is_dm else self.games.get_active(chat_id)), default=None),
            _traces_task,
            _timed_gather_branch("recent_music", self.db.list_recent_music_tracks(chat_id, limit=3) if hasattr(self.db, "list_recent_music_tracks") else _empty_list(), default=list),
        )
        _enrichment = asyncio.create_task(
            _timed_gather_branch(
                "enrichment",
                self.enrichment.fetch_turn_enrichment(
                    client=self.client,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    focused_uids=focused_uids,
                    is_dm=is_dm,
                    allow_bg_refresh=(not str(trigger_reason or "").startswith("shadow_bench:")),
                ) if hasattr(self, "enrichment") else _empty_dict(),
                default=dict,
                timeout_sec=3.0,
            ),
        )
        _is_slavik_persona = is_slavik_family_persona(persona)
        live_direct = trigger_kind == "direct" and (
            not str(trigger_reason or "").startswith("shadow_bench:")
            or getattr(self, "_historical_shadow", False)
        )
        live_tail_ids = {int(m.get("msg_id") or 0) for m in recent if m.get("msg_id")}
        visible_bot_lines = sum(1 for m in recent if m.get("is_bot"))

        async def _load_self_entries() -> list[dict[str, Any]]:
            if not _is_slavik_persona:
                return []
            from .memory_engine.evolution import search_self_entries
            return await search_self_entries(self.db, chat_id, trigger_text)

        async def _load_visual_focus() -> str:
            return await visual_identity.focus(self.db, chat_id, sender_id, trigger_text)

        async def _load_pending_brief() -> str:
            if not live_direct:
                return ""
            from .analysis_jobs import pending_brief
            return await pending_brief(self.db, chat_id, sender_id)

        async def _load_series_followups() -> list[Any]:
            if not live_direct:
                return []
            return await self._series_followups(chat_id, sender_id, msg_id, thread_id)

        async def _load_recent_bot_turns() -> list[dict[str, Any]]:
            if visible_bot_lines >= 3:
                return []
            return await self.db.get_recent_bot_interactions(
                chat_id, limit=8, thread_id=(thread_id or None)
            )

        async def _load_domain_brief() -> str:
            cur_dom = await self.db.ro_conn.execute(
                """SELECT statement FROM memory_items
                   WHERE scope_chat_id = ? AND family = 'culture' AND kind = 'domain'
                     AND status = 'active' AND superseded_by_id IS NULL
                   ORDER BY id DESC LIMIT 1""",
                (int(chat_id),),
            )
            row_dom = await cur_dom.fetchone()
            return str(row_dom["statement"] or "").strip() if row_dom else ""

        from .emotion_engine import Appraisal, TurnAffect
        from .style_coach import post_tool_echo_v35

        # v37.28: Zero-token Telegram display-name signal capture (`[she/it]`, `#tags`, clean short aliases)
        if sender_id > 0 and sender_name and any(ch in sender_name for ch in ("[", "#", "(")):
            _nick_cache = getattr(self, "_nick_sig_seen", None)
            if _nick_cache is None:
                _nick_cache = set()
                self._nick_sig_seen = _nick_cache
            _nkey = (int(chat_id), int(sender_id), str(sender_name)[:120])
            if _nkey not in _nick_cache:
                if len(_nick_cache) > 600:
                    _nick_cache.clear()
                _nick_cache.add(_nkey)
                from .memory_engine.dossiers import sync_person_nick_signals
                self._spawn_bg(sync_person_nick_signals(self.memory_engine, chat_id, sender_id, sender_name, sender_username))

        mode = getattr(self.db, "v35_mode", "off")
        self_core = self_core_for(self.db)
        automatic = mode != "off" and _is_slavik_persona
        echo_for_turn = post_tool_echo_v35 if automatic else format_style_coach_post_tool_echo
        relation = asyncio.create_task(_timed_gather_branch(
            "rel_brief",
            self.memory_engine.get_relationship_brief(
                chat_id, sender_id, owner_id=int(self.settings.owner_id or 0), limit=4, query=rel_query
            ) if hasattr(self.memory_engine, "get_relationship_brief") else asyncio.sleep(0, result=""),
            default="",
        ))
        appraisal = None
        if automatic and sender_id > 0 and msg_id > 0 and trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous"):
            appraisal = Appraisal(self.db, self.llm, chat, sender_id, msg_id, thread_id, recent,
                                  trigger_text or "", relation, self.living.get_cached_daily_life().get("vibe", ""), reply_to_id)
            self._bg_tasks.add(appraisal.task)
            appraisal.task.add_done_callback(self._bg_tasks.discard)
        (
            lore_hits,
            self_lore_hits,
            stickers,
            meme_hits_raw,
            v_recent,
            recent_art_gens,
            recent_react_rows,
            golden_replies,
            rel_brief,
            _self_entries_hits,
            _visual_focus_note,
            _pending_brief_str,
            prior,
            _raw_bt,
            _domain_brief,
        ) = await asyncio.gather(
            _timed_gather_branch("lore_community", _search_community_lore(), default=list, timeout_sec=4.5),
            _timed_gather_branch("lore_self", self.db.search_lore(lore_q, limit=2, chat_id=chat_id, kind="self", focus_text=trigger_text, cooldown_slugs=_cd_self_slugs), default=list, timeout_sec=1.8),
            _timed_gather_branch("stickers", self.db.list_stickers(approved_only=True, chat_id=chat_id) if chat.get("allow_stickers", 1) else _empty_list(), default=list, timeout_sec=1.8),
            _timed_gather_branch("meme_hits", self.db.search_media_vault(meme_q[:260], limit=8, chat_id=chat_id, exclude_generated=False) if meme_q else _empty_list(), default=list, timeout_sec=1.8),
            _timed_gather_branch("v_recent", self.db.list_chat_media_only(chat_id, limit=18, exclude_generated=False), default=list, timeout_sec=1.8),
            _timed_gather_branch("recent_art_gens", self.db.list_recent_art_generations(chat_id, limit=20) if hasattr(self.db, "list_recent_art_generations") else _empty_list(), default=list, timeout_sec=1.8),
            _timed_gather_branch("recent_reactions", self.db.list_recent_chat_reactions(chat_id, limit=12) if hasattr(self.db, "list_recent_chat_reactions") else _empty_list(), default=list, timeout_sec=1.8),
            _timed_gather_branch("golden_replies", self.db.get_top_liked_bot_replies(chat_id, limit=3) if hasattr(self.db, "get_top_liked_bot_replies") else _empty_list(), default=list, timeout_sec=1.8),
            relation,
            _timed_gather_branch("self_entries", _load_self_entries(), default=list, timeout_sec=1.8),
            _timed_gather_branch("visual_focus", _load_visual_focus(), default="", timeout_sec=1.8),
            _timed_gather_branch("pending_brief", _load_pending_brief(), default="", timeout_sec=1.8),
            _timed_gather_branch("series_followups", _load_series_followups(), default=list, timeout_sec=1.8),
            _timed_gather_branch("recent_bot_turns", _load_recent_bot_turns(), default=list, timeout_sec=1.8),
            _timed_gather_branch("domain_brief", _load_domain_brief(), default="", timeout_sec=1.8),
        )
        if lore_source != "ok" and gather_branch_status.get("lore_community") == "ok":
            gather_branch_status["lore_community"] = lore_source
        _lc_status = str(gather_branch_status.get("lore_community") or "ok")
        if _lc_status == "ok":
            self._on_helper_state("lore", True)
        else:
            self._on_helper_state("lore", False, f"lore_community={_lc_status}")
        _pre_marks.append(("gather", time.monotonic()))
        # Keep the compact version map in the visible conversation. Only enrich the latest three.
        visible_ids = {m.get("msg_id") for m in recent if not m.get("_other_topic")}
        art_versions = [g for g in recent_art_gens if g.get("msg_id") in visible_ids]
        recent_art_gens = recent_art_gens[-3:]
        _art_orig_task: Optional[asyncio.Task] = None
        if recent_art_gens and hasattr(self.db, "attach_art_originals"):
            async def _attach_art_origs() -> None:
                try:
                    await self.db.attach_art_originals(chat_id, recent_art_gens)
                except Exception as exc:
                    log.debug("art originals unavailable: %s", exc)
            _art_orig_task = asyncio.create_task(_attach_art_origs())
        sticker_packs_summary = ""
        _pre_marks.append(("art_originals", time.monotonic()))
        if chat.get("allow_stickers", 1) and stickers:
            from .sticker_gif_engine import format_all_sticker_packs_summary
            sticker_packs_summary = format_all_sticker_packs_summary(stickers, max_chars=480)
        self_prof = getattr(self, "_self_profile_cache", None)
        if not isinstance(self_prof, dict):
            try:
                _sp_raw = await self.db.get_setting("bot_self_profile_json", "")
                self_prof = json.loads(_sp_raw) if _sp_raw else None
                if isinstance(self_prof, dict):
                    self._self_profile_cache = self_prof
            except Exception:
                self_prof = None
        # Per-chat visual gallery & topic-matched local memes: keep originals prioritized AND preserve recent bot-generated items
        # (labeled clearly as [твой прошлый арт] in persona._vault_line) so Slavik is never blind to his own arts!
        from .db import is_bot_generated_media_item
        from .sticker_gif_engine import is_meme_vault_candidate

        meme_hits = [
            vi for vi in meme_hits_raw
            if int(vi.get("chat_id") or 0) in (int(chat_id), 0)
            and not is_bot_generated_media_item(vi)
            and is_meme_vault_candidate(vi)
        ][:3]
        seen_v: set[int] = set()
        orig_vault: list[dict[str, Any]] = []
        gen_vault: list[dict[str, Any]] = []
        for vi in meme_hits_raw + v_recent:
            vid = int(vi["id"])
            if vid not in seen_v and int(vi.get("chat_id") or 0) in (int(chat_id), 0):
                seen_v.add(vid)
                if is_bot_generated_media_item(vi):
                    if len(gen_vault) < 3:
                        gen_vault.append(vi)
                else:
                    if len(orig_vault) < 9:
                        orig_vault.append(vi)
        vault_items: list[dict[str, Any]] = (orig_vault + gen_vault)[:12]
        # Non-blocking daily life: NEVER freeze a live reply waiting 10-15s for Tavily + aux LLM!
        _get_cached_dl = getattr(self.living, "get_cached_daily_life", None)
        if callable(_get_cached_dl):
            dl = _get_cached_dl()
            if not (dl or {}).get("blocks") or (dl or {}).get("_is_fallback"):
                self._spawn_bg(self.living.get_or_generate_daily_life())
            dl_hint = self.living.format_daily_life_hint(dl) if (dl or {}).get("blocks") else ""
        else:
            dl = await self.living.get_or_generate_daily_life()
            dl_hint = self.living.format_daily_life_hint(dl)

        _pre_marks.append(("gallery_and_life", time.monotonic()))
        # Never double-inject Slavik turns that are ALREADY in the live multi-turn assistant tail!
        recent_bot_turns: list[dict[str, Any]] = [
            bt for bt in (_raw_bt or ()) if int(bt.get("msg_id") or 0) not in live_tail_ids
        ][:6]

        _pre_marks.append(("recent_bot_turns", time.monotonic()))
        # v9.6 Speed Engine: defer Daily Sleep Cycle to idle scheduler (never fight live turns for DB/LLM!)
        # Shadow benchmark runs also stay 100% deterministic with zero surprise background consolidation storms.
        if not str(trigger_reason or "").startswith("shadow_bench:"):
            if hasattr(self, "_pending_sleep_chats"):
                self._pending_sleep_chats.add(int(chat_id))
        # Cache-optimized split: static system prompt uses ONLY account-wide stickers (KV-stable across chats!)
        account_stickers = [s for s in stickers if int(s.get("chat_scope") or 0) == 0]
        from .memory_sources import origins
        voice_sources = []
        if getattr(self, "_historical_shadow", False):
            self._historical_voice = {"profile": mode if automatic else "peak8"}
        static_sys = build_static_system_prompt(persona=persona, chat=chat, stickers=account_stickers)
        sandbox_allowed = bool(chat.get("allow_sandbox", 1)) and (
            eff_is_owner or not bool(chat.get("sandbox_owner_only", 0))
        )
        sbx_status = ""
        if sandbox_allowed:
            _get_env_st = getattr(self.sandbox, "get_env_status_text", None)
            if callable(_get_env_st):
                try:
                    sbx_status = _get_env_st(chat_id, is_owner=eff_is_owner, max_turn_sec=MAX_TURN_WALL_SEC)
                except Exception:
                    sbx_status = ""
        if _is_slavik_persona and _self_entries_hits:
            existing = {item.get("content") for item in self_lore_hits or ()}
            self_lore_hits = list(self_lore_hits or ()) + [m for m in _self_entries_hits if m["content"] not in existing]
        # Marinara v35.4: Catalog Knowledge Router: an LLM call before the answer, so only when the search found nothing
        if (
            trigger_kind == "direct" and not lore_hits and not getattr(self, "_historical_shadow", False)
            and not str(trigger_reason or "").startswith("shadow_bench:")
        ):
            try:
                from .marinara_craft import route_lore_catalog
                _chat_lore_pool = [
                    r for r in (await self.db.list_lore_for_chat(chat_id))
                    if not str(r.get("slug") or "").startswith("self_")
                ]
                if len(_chat_lore_pool) >= 6:
                    _aux_kr = str(chat.get("aux_model_override") or "").strip() or str(
                        await self.db.get_setting("aux_model", self.settings.default_aux_model) or self.settings.default_aux_model
                    )
                    _routed = await route_lore_catalog(
                        self.llm,
                        _chat_lore_pool,
                        query=without_bot_name(trigger_text or ""),
                        recent_lines=lore_q[:400],
                        aux_model=_aux_kr,
                        limit=3,
                        timeout=1.6,
                    )
                    if _routed:
                        _seen_ls = {str(r.get("slug") or "") for r in (lore_hits or ())}
                        lore_hits = list(lore_hits or ()) + [r for r in _routed if str(r.get("slug") or "") not in _seen_ls]
            except Exception as _kr_e:
                log.debug("Knowledge router skipped: %s", _kr_e)
        # Marinara v35.4: Sticky + Cooldown timing on community lore and self_lore (prevents broken-record repeats)
        if hasattr(self, "_lore_timing"):
            lore_hits = self._lore_timing.apply(chat_id, lore_hits or (), trigger_text=trigger_text, limit=5, thread_id=thread_id)
        if _is_slavik_persona and hasattr(self, "_self_lore_timing"):
            self_lore_hits = self._self_lore_timing.apply(chat_id, self_lore_hits or (), trigger_text=trigger_text, limit=4, thread_id=thread_id)
        if hasattr(self, "proactive_pacing") and sender_id and (not self.me or sender_id != getattr(self.me, "id", 0)):
            self.proactive_pacing.record_user_message(chat_id)
        _pre_marks.append(("self_lore", time.monotonic()))
        matched_stickers: list[dict[str, Any]] = []
        matched_gifs: list[dict[str, Any]] = []
        recent_media_note = ""
        _s1_bg_task: Optional[asyncio.Task] = None
        if _media_task is not None:
            try:
                matched_stickers, matched_gifs = await _media_task
            except BaseException as _me:
                if not isinstance(_me, Exception):
                    for _t in (_art_orig_task, _traces_task, _native_vis_task, _terra_inputs, _enrichment):
                        if _t is not None and not _t.done():
                            _t.cancel()
                    raise
                matched_stickers, matched_gifs = [], []
            if not stickers:
                matched_stickers = []
            matched_stickers, matched_gifs = list(matched_stickers), list(matched_gifs)
            _pre_marks.append(("media_match", time.monotonic()))
            from .sticker_gif_engine import (
                get_recent_sent_docs,
                is_blind_sticker_desc,
                is_junk_sticker,
                is_nsfw_media_row,
                pick_expressive_reaction_pool,
            )

            _recent_sent_m = get_recent_sent_docs(chat_id)
            _allow_nsfw_m = bool(chat.get("allow_nsfw", 0))
            matched_stickers = [
                s for s in matched_stickers
                if not is_junk_sticker(s)
                and not is_blind_sticker_desc(s)
                and int(s.get("doc_id") or 0) not in _recent_sent_m
                and (_allow_nsfw_m or not is_nsfw_media_row(s))
            ][:6]
            matched_gifs = [
                g for g in matched_gifs
                if int(g.get("doc_id") or 0) not in _recent_sent_m
                and int(g.get("vision_done") or 0) == 1
                and len(str(g.get("description") or "").strip()) >= 12
                and (_allow_nsfw_m or not is_nsfw_media_row(g))
            ][:3]
            # v37.18 (S1): If short/vague replies ('Красава', 'Балдёж', user GIF) yield sparse semantic hits,
            # supplement from RAM-cached vetted reaction stickers & GIFs so Terra always sees live IDs.
            if (len(matched_stickers) < 3 and stickers) or (len(matched_gifs) < 2 and hasattr(self.db, "list_saved_gifs")):
                _all_gifs_pool: list[dict[str, Any]] = []
                if len(matched_gifs) < 2 and hasattr(self.db, "list_saved_gifs"):
                    try:
                        _all_gifs_pool = await self.db.list_saved_gifs(
                            approved_only=True,
                            chat_id=chat_id,
                            include_public_groups=True,
                            exclude_cooled=True,
                        )
                    except Exception:
                        _all_gifs_pool = []
                matched_stickers, matched_gifs = pick_expressive_reaction_pool(
                    stickers,
                    _all_gifs_pool,
                    existing_stickers=matched_stickers,
                    existing_gifs=matched_gifs,
                    exclude_doc_ids=_recent_sent_m,
                    allow_nsfw=_allow_nsfw_m,
                    target_stickers=4,
                    target_gifs=2,
                    seed_key=f"{chat_id}:{msg_id}:{(trigger_text or '')[:40]}",
                )
            # A fact, not a rule: which stickers/GIFs he has already sent here lately.
            _sent_media_facts: list[str] = []
            _bot_steps = 0
            for _rm_m in reversed(recent or ()):
                if not _rm_m.get("is_bot"):
                    continue
                _mt_low = str(_rm_m.get("media_type") or "").strip().lower()
                if _mt_low in ("sticker", "стикер", "gif", "гифка"):
                    _md_low = re.sub(r"\s+", " ", str(_rm_m.get("media_desc") or "")).strip()[:56]
                    _sent_media_facts.append(
                        ("стикер" if _mt_low in ("sticker", "стикер") else "GIF")
                        + (f" «{_md_low}»" if _md_low else "")
                        + (f" ({_bot_steps} твоих реплик назад)" if _bot_steps else " (последним сообщением)")
                    )
                    if len(_sent_media_facts) >= 3:
                        break
                _bot_steps += 1
            if _sent_media_facts:
                recent_media_note = "Недавно здесь уже кидал: " + "; ".join(_sent_media_facts)
        # Launch System 1 recall BEFORE awaiting reply_block/on-demand media so recall overlaps reply/art I/O!
        clean_trig = (trigger_text or "").strip()
        coach_trigger = f"#{msg_id} · тема {thread_id or 1} · автор {sender_id}\n{clean_trig}"
        if prior:
            before_coach = self._series_note(prior, sender_name)
            coach_trigger += "\n" + before_coach
            recall_query += "\n" + before_coach

        if _reply_media_cue and _reply_media_cue not in recall_query:
            recall_query = (recall_query + "\n" + _reply_media_cue).strip()

        async def _run_s1_recall():
            return await self.memory_engine.recall_system1(
                chat_id=chat_id,
                query=recall_query,
                semantic_query=_sem_focus_q,
                ingress_facts=self.ingress_series_facts(chat_id, thread_id, sender_id, msg_id),
                sender_id=sender_id,
                thread_id=thread_id,
                focused_user_ids=focused_uids,
                owner_id=int(self.settings.owner_id or 0),
                extra_peer_chats=(shared_groups if is_dm else ()),
                include_remote_vec=False,
            )

        _s1_bg_task = asyncio.create_task(_run_s1_recall())

        try:
            model = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
            reply_block = ""
            if reply_to_id:
                tgt = tgt_for_recall or await self.db.get_message_by_id(chat_id, int(reply_to_id))
                if tgt:
                    _tgt_mt = str(tgt.get("media_type") or "").strip().lower()
                    _tgt_md = str(tgt.get("media_desc") or "").strip()
                    if _tgt_mt in ("фото", "картинка-файл", "стикер", "photo", "sticker") and (
                        not _tgt_md
                        or _tgt_md.startswith("эмодзи ")
                        or (_tgt_mt in ("стикер", "sticker") and _tgt_md.startswith("пак ") and " | " not in _tgt_md)
                        or len(_tgt_md) < 18
                    ):
                        try:
                            _v_desc = await self.db.get_vault_desc_by_msg_id(chat_id, int(reply_to_id))
                            if not _v_desc and self.client is not None:
                                _r_msg = await self.client.get_messages(chat_id, ids=int(reply_to_id))
                                if _r_msg and getattr(_r_msg, "media", None):
                                    _, _v_desc = await asyncio.wait_for(self._describe_incoming_media(_r_msg, chat), timeout=5.0)
                                    _v_desc = (_v_desc or "").strip()
                            if _v_desc and not _v_desc.startswith("эмодзи "):
                                tgt = dict(tgt)
                                tgt["media_desc"] = _v_desc[:500]
                                await self.db.update_message_media_desc(chat_id, int(reply_to_id), _v_desc[:500])
                        except Exception as _ve:
                            log.debug("On-demand reply vision skipped chat=%s msg=%s: %s", chat_id, reply_to_id, _ve)
                    elif _tgt_mt in ("голосовое", "кружок", "аудио", "voice", "audio", "video_note"):
                        _audio_meta_re = re.compile(
                            r"длительность|duration|Расшифровка|кружок|голосовое|аудио|Трек|Исполнитель|файл|Речь в кружке",
                            flags=re.I,
                        )
                        if not re.search(r"[А-Яа-яЁёA-Za-z]{3,}", _audio_meta_re.sub("", _tgt_md)):
                            # Review #1561: transcribe the reply target on demand (bounded) so Slavik actually hears it.
                            try:
                                _r_msg = await self.client.get_messages(chat_id, ids=int(reply_to_id)) if self.client is not None else None
                                if _r_msg and getattr(_r_msg, "media", None):
                                    _, _a_desc = await asyncio.wait_for(self._describe_incoming_media(_r_msg, chat), timeout=20.0)
                                    _a_desc = (_a_desc or "").strip()
                                    if _a_desc and re.search(r"[А-Яа-яЁёA-Za-z]{3,}", _audio_meta_re.sub("", _a_desc)):
                                        if _a_desc.startswith(("Расшифровка", "Речь в кружке:")):
                                            _a_saved = _a_desc[:700]
                                        else:
                                            _a_saved = f"Расшифровка ({_tgt_mt}): {_a_desc}"[:700]
                                        tgt = dict(tgt)
                                        tgt["media_desc"] = _a_saved
                                        await self.db.update_message_media_desc(chat_id, int(reply_to_id), _a_saved)
                            except Exception as _ae:
                                log.debug("On-demand reply STT skipped chat=%s msg=%s: %s", chat_id, reply_to_id, _ae)
                    # On-demand button refresh when replying to an older bot message whose buttons_json wasn't stored yet
                    _tgt_sn = str(tgt.get("sender_name") or "")
                    _tgt_su = str(tgt.get("sender_username") or "").lower()
                    if (
                        not tgt.get("buttons_json")
                        and self.client is not None
                        and ("[бот]" in _tgt_sn or _tgt_su.endswith("bot"))
                    ):
                        try:
                            from .bot_buttons import extract_buttons_from_message, serialize_buttons_json
                            _rb_msg = await asyncio.wait_for(self.client.get_messages(chat_id, ids=int(reply_to_id)), timeout=2.0)
                            if isinstance(_rb_msg, list):
                                _rb_msg = _rb_msg[0] if _rb_msg else None
                            _rb_bj = serialize_buttons_json(extract_buttons_from_message(_rb_msg))
                            if _rb_bj:
                                tgt = dict(tgt)
                                tgt["buttons_json"] = _rb_bj
                                if hasattr(self.db, "update_message_buttons"):
                                    await self.db.update_message_buttons(chat_id, int(reply_to_id), _rb_bj)
                        except Exception:
                            pass
                    from .context_threads import build_reply_thread_and_artifact_block
                    reply_block = await build_reply_thread_and_artifact_block(
                        self.db,
                        chat_id=chat_id,
                        sender_name=sender_name,
                        reply_to_id=int(reply_to_id),
                        tgt=tgt,
                        quote_text=quote_text,
                        can_edit_own=bool(eff_is_owner or time.time() - float(tgt.get("ts") or 0) < 1700),
                    )

            # Pure AI agency: no hardcoded keyword-regex skill router; only approved custom skills & active workspace chart file
            skill_hint = self.skills_forge.match_approved_custom_skill(trigger_text)
            try:
                _lc_path = self.sandbox.workspace_for(chat_id, is_owner=eff_is_owner) / ".last_chart.py"
                _lc_in_sb = "/workspace/.last_chart.py"
                if not _lc_path.is_file() and eff_is_owner:
                    _alt_lc = self.sandbox.workspace_for(chat_id, is_owner=False) / ".last_chart.py"
                    if _alt_lc.is_file():
                        _lc_path = _alt_lc
                        _lc_in_sb = "/chat_workspace/.last_chart.py"
                if _lc_path.is_file() and (time.time() - _lc_path.stat().st_mtime) < 5400 and (
                    "создано в python_repl (" in (reply_block or "").lower()
                    or (time.time() - _lc_path.stat().st_mtime) < 900
                ):
                    _lc_note = (
                        f"В песочнице сохранён код недавнего графика `{_lc_in_sb}` "
                        "(при необходимости доработать прошлый график его можно прочитать и поправить; для новой темы рисуй свободно с нуля)."
                    )
                    skill_hint = f"{skill_hint}\n{_lc_note}" if skill_hint else _lc_note
            except Exception:
                pass
            skill_block = f"\n\n### ПОДСКАЗКА ИНСТРУМЕНТА\n{skill_hint}" if skill_hint else ""
            if repeat_note:
                skill_block += f"\n\n### ПОВТОР ПРОСЬБЫ\n{repeat_note}"
            visual_note = str(_visual_focus_note or "")
            from .turn_context import speaker_context
            speaker_note = speaker_context(recent, sender_id, msg_id, thread_id, reply_to_id)
            visual_note = "\n".join(filter(None, (speaker_note, visual_note)))
            if visual_note:
                skill_block += "\n\n" + visual_note
            initial_row = None
            if live_direct:
                pending = str(_pending_brief_str or "")
                if pending:
                    coach_trigger += "\nТекущие задания автора (данные): " + pending
                    skill_block += "\n\n### Уже запущенные разборы этого автора в этом чате\n" + pending
                if getattr(self, "bg_tasks", None) is not None:
                    bg_pending = self.bg_tasks.pending_brief(chat_id)
                    if bg_pending:
                        coach_trigger += "\nАктивные фоновые задачи чата: " + bg_pending
                        skill_block += "\n\n### Активные фоновые задачи в этом чате\n" + bg_pending
                from .context_threads import edit_map
                if versions := edit_map(art_versions):
                    skill_block += "\n\n" + versions
                initial_row = next((m for m in reversed(recent or ()) if int(m.get("msg_id") or 0) == int(msg_id or 0)), None)
                if initial_row is None:
                    initial_row = await self.db.get_message_by_id(chat_id, msg_id)
                if initial_row and (initial_row.get("media_type") or initial_row.get("reply_to_msg_id")):
                    from .context_threads import previous_media_request
                    try:
                        previous = await asyncio.wait_for(previous_media_request(
                            self.db, chat_id, sender_id, thread_id, initial_row), timeout=1.0)
                        if previous:
                            skill_block += "\n\n" + previous
                    except Exception as exc:
                        log.debug("Prior media agreements skipped: %s", type(exc).__name__)
            if _art_orig_task is not None:
                try:
                    await _art_orig_task
                except Exception:
                    pass
            stable_world_block = ""
            s1_res = None
            style_coach_res: dict[str, Any] = {"ok": False, "hint": "", "latency_ms": 0, "model": "", "intensity": ""}
            style_coach_block = ""
            style_coach_echo = ""
            _sc_bg_task: Optional[asyncio.Task] = None
            _helium_advisor_task: Optional[asyncio.Task] = None
            _helium_advisor_mode = ""
            _helium_advisor_joined = False
            _helium_advisor_started_t0 = 0.0
            _sc_delivery_stage = ""
            _sc_generated = False
            _sc_overlap_ms = 0
            _sc_blocked_ms = 0
            _sc_ctx_chars = 0
            _sc_started_t0 = 0.0
            _pre_marks.append(("reply_visual_series", time.monotonic()))
            _sc_enabled = str(await self.db.get_setting("style_coach_enabled", "0") or "0").strip() == "1"
            _sc_chat_override = str(chat.get("style_coach_model_override") or "").strip()
            _sc_mdl = (
                _sc_chat_override
                or str(await self.db.get_setting("style_coach_model", DEFAULT_STYLE_COACH_MODEL) or "").strip()
                or DEFAULT_STYLE_COACH_MODEL
            )
            _sc_h_ratio_s = str(await self.db.get_setting("style_coach_helium_ratio", "0") or "0").strip()
            _sc_h_mdl = str(await self.db.get_setting("style_coach_helium_model", "") or "").strip()
            _chat_int_ov = str(chat.get("style_coach_intensity_override") or "").strip()
            _base_sc_int = (
                str(await self.db.get_setting("style_coach_intensity", DEFAULT_STYLE_COACH_INTENSITY) or "").strip()
                or DEFAULT_STYLE_COACH_INTENSITY
            )
            from .style_coach import resolve_turn_style_intensity
            _sc_int = resolve_turn_style_intensity(
                _base_sc_int,
                chat_override=_chat_int_ov,
                allow_nsfw=bool(chat.get("allow_nsfw")),
                persona_id=str(chat.get("persona_id") or ""),
                pinned_facets=str(chat.get("persona_facets") or ""),
            )
            _sc_prm = str(await self.db.get_setting("style_coach_prompt", "") or "").strip()
            _sc_extra_ctx = ""
            _skip_sc = False
        except BaseException:
            for _t in (_s1_bg_task, _vec_warm_task, _art_orig_task, _traces_task, _native_vis_task, _terra_inputs, _enrichment):
                if _t is not None and not _t.done():
                    _t.cancel()
            raise

        assoc_res = None
        dyn_ctx = ""  # associations and source provenance appended after the base context
        affect = TurnAffect()
        _sc_mode = DEFAULT_STYLE_COACH_MODE
        _pre_marks.append(("coach_settings", time.monotonic()))
        pre_turn_db_only_ms = int((time.monotonic() - _pre_t0) * 1000)
        try:
            # Stage 1: await already-launched System 1 recall (overlapped with reply/art I/O!)
            try:
                s1_res = await _s1_bg_task
                if s1_res is not None:
                    stable_world_block = s1_res.stable_world_block or ""
                    if getattr(s1_res, "timed_out", False):
                        self._on_helper_state(
                            "memory",
                            False,
                            f"recall_system1 timeout ({round(float(getattr(s1_res, 'elapsed_ms', 0.0) or 0.0))}ms)",
                        )
                    else:
                        self._on_helper_state("memory", True)
            except asyncio.CancelledError:
                raise
            except Exception as _s1_e:
                log.debug("Memory3 System 1 recall skipped: %s", _s1_e)
                self._on_helper_state("memory", False, f"recall_system1: {type(_s1_e).__name__}: {str(_s1_e)[:160]}")
            # Place byte-stable SLAVIK_SELF_CORE in prefix-cached stable_world_block ONLY for 'slavik' persona!
            if _is_slavik_persona:
                stable_world_block = (
                    self_core + "\n\n" + stable_world_block
                    if stable_world_block.strip()
                    else self_core
                )
            # Phase 4+: Fast local unconscious associations (focus + local dense + 1-2 hop graph + episodes + lore + optional Toster archive)
            if hasattr(self, "associations"):
                try:
                    _shown_ids: set[int] = set()
                    if s1_res is not None:
                        for _rref in (getattr(s1_res, "shown_refs", None) or ()):
                            _rid_s = re.sub(r"[^0-9]", "", str(_rref or ""))
                            if _rid_s.isdigit():
                                _shown_ids.add(int(_rid_s))
                    _shown_self_slugs = {str(r.get("slug") or "") for r in (self_lore_hits or ()) if r.get("slug")}
                    _ta_assoc_path = ""
                    try:
                        from .tool_domains import toster_archive as _ta_mod
                        _ta_extra_chats = str(await self.db.get_setting("toster_archive_chats", "") or "")
                        if _ta_mod.offered(self.settings, chat_id, extra_chats=_ta_extra_chats):
                            _ta_assoc_path = str(getattr(self.settings, "toster_archive_db", "") or "")
                    except Exception:
                        _ta_assoc_path = ""
                    assoc_res = await self.associations.surface_associations(
                        self.db,
                        self.memory_engine,
                        chat_id,
                        trigger_text=trigger_text,
                        recent_texts=tail_hist_lines[-4:],
                        sender_id=sender_id,
                        already_shown_ids=_shown_ids,
                        already_shown_self_slugs=_shown_self_slugs,
                        visible_msg_ids=live_tail_ids,
                        include_self_lore=_is_slavik_persona,
                        toster_archive_path=_ta_assoc_path,
                        max_items=4,
                    )
                    if assoc_res and assoc_res.block_text:
                        dyn_ctx = (
                            dyn_ctx
                            + "\n\n### ВСПЛЫЛО В ГОЛОВЕ (мимолётные ассоциации памяти — не пересказывай в лоб, вплетай только если реально к месту)\n"
                            + assoc_res.block_text
                        )
                except Exception as _as_e:
                    log.debug("AssociationEngine skipped: %s", _as_e)

            affect = await appraisal.snapshot() if appraisal else TurnAffect()
            from .emotion_engine import format_scene_persona_tail, get_active_scene_persona
            from .persona import NSFW_ONLY_PERSONA_IDS as _NSFW_PIDS_SP
            if affect.stop:
                getattr(self.db, "scene_personas", {}).pop((int(chat_id), int(sender_id)), None)
            else:
                _active_sp = get_active_scene_persona(
                    self.db,
                    (int(chat_id), int(sender_id)),
                    int(thread_id or 0),
                    adult=bool(chat.get("allow_nsfw", 0)),
                )
                if _active_sp:
                    _sp_tail = format_scene_persona_tail(_active_sp["persona_id"])
                    if _sp_tail:
                        _sp_spark = bool(
                            affect.spark_live
                            or (bool(chat.get("allow_nsfw", 0)) and _active_sp["persona_id"] in _NSFW_PIDS_SP)
                        )
                        affect = TurnAffect(
                            coach=" ".join(filter(None, (affect.coach, _sp_tail)))[:960],
                            anchor="\n".join(filter(None, (affect.anchor, _sp_tail)))[:1050],
                            levels=affect.levels,
                            stop=affect.stop,
                            advisor_mode=affect.advisor_mode,
                            spark_live=_sp_spark,
                        )
            _sc_int = resolve_turn_style_intensity(
                _base_sc_int,
                chat_override=_chat_int_ov,
                allow_nsfw=bool(chat.get("allow_nsfw")),
                persona_id=str(chat.get("persona_id") or ""),
                pinned_facets=str(chat.get("persona_facets") or ""),
                affect_levels=affect.levels,
                affect_stop=affect.stop,
            )
            if appraisal and getattr(self, "_historical_shadow", False):
                self._historical_voice["affect"] = appraisal.metrics
                self._historical_voice["anchor_chars"] = len(affect.anchor)
                self._historical_voice["card_chars"] = len(affect.coach)
            if _sc_enabled and not _sc_chat_override:
                from .style_coach import DEFAULT_CREATIVE_ADVISOR_MODEL, pick_style_coach_model
                _eff_h_mdl = _sc_h_mdl or DEFAULT_CREATIVE_ADVISOR_MODEL
                if _sc_h_ratio_s.lower() == "auto":
                    _sc_h_ratio = 0.30
                else:
                    try:
                        _sc_h_ratio = float(_sc_h_ratio_s)
                    except ValueError:
                        _sc_h_ratio = 0.0
                _sc_mdl = pick_style_coach_model(
                    _sc_mdl,
                    self.llm,
                    helium_model=_eff_h_mdl,
                    helium_ratio=_sc_h_ratio,
                    has_chat_override=bool(_sc_chat_override),
                    allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                    is_shadow=str(trigger_reason or "").startswith("shadow_bench:"),
                    affect_levels=affect.levels,
                    affect_stop=affect.stop,
                    chat_id=chat_id,
                    smart_balance=True,
                )
            _sc_mode = str(await self.db.get_setting("style_coach_mode", DEFAULT_STYLE_COACH_MODE) or DEFAULT_STYLE_COACH_MODE).strip().lower()
            _trig_row_m = next((m for m in reversed(recent or ()) if int(m.get("msg_id") or 0) == int(msg_id or 0)), None)
            _tgt_has_media = bool(tgt_for_recall and (tgt_for_recall.get("media_type") or tgt_for_recall.get("media_desc")))
            _trig_has_media = bool(
                (_trig_row_m and (_trig_row_m.get("media_type") or _trig_row_m.get("media_desc")))
                or _tgt_has_media
            )
            _eff_primary_now = str(model or "").strip()
            if hasattr(self.llm, "effective_dialogue_route"):
                try:
                    _eff_primary_now = self.llm.effective_dialogue_route(_eff_primary_now)
                except Exception:
                    pass
            _spark_direct_voice = (
                bool(chat.get("allow_nsfw", 0))
                and _is_slavik_persona
                and getattr(affect, "spark_live", False)
                and not affect.stop
                and trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous")
                and not _eff_primary_now.strip().lower().startswith("custom/")
                and not getattr(self, "_historical_shadow", False)
            )
            from .style_coach import pick_adaptive_fast_coach_model, should_run_adaptive_style_coach
            _adaptive_wants_sc = (
                _sc_mode == "adaptive"
                and should_run_adaptive_style_coach(
                    affect_levels=affect.levels,
                    affect_stop=affect.stop,
                    advisor_mode=getattr(affect, "advisor_mode", "none"),
                    spark_live=_spark_direct_voice,
                    director_needed=getattr(affect, "director_needed", None),
                )
            )
            if _adaptive_wants_sc and not _sc_chat_override:
                _sc_mdl = pick_adaptive_fast_coach_model(
                    _sc_mdl, self.llm, allow_nsfw=bool(chat.get("allow_nsfw", 0))
                )
            _skip_sc = (
                (trigger_kind == "bot_callback_prompt")
                or _spark_direct_voice
                or (_sc_mode == "consult_only")
                or (_sc_mode == "adaptive" and not _adaptive_wants_sc)
                or (_eff_primary_now.strip().lower() == _sc_mdl.strip().lower())
                or should_skip_style_coach_trivial(trigger_text, has_media=_trig_has_media)
            )
            from .turn_context import recall_brief
            shared_recall = recall_brief(s1_res)
            if shared_recall:
                origin_note, voice_sources = await origins(
                    self.db, s1_res, chat_id, msg_id, time.time()
                )
                if origin_note:
                    dyn_ctx += "\n\nИсточники воспоминаний\n" + origin_note

            # v37.28.1 (Pure-AI Zero-Regex Advisor Routing): When Appraisal's `gemini-decision-2` selects
            # `advisor_mode` (`theory|world|creative|intent`), launch Gemini 4 Helium in parallel (even under
            # `consult_only`!), supplying chat dossier/boundaries digest + recent tail so Terra never falls
            # into RLHF refusals on playful vibe/age/ship/tier-list or world-knowledge tasks.
            _auto_adv_mode = str(getattr(affect, "advisor_mode", "none") or "none").strip().lower()
            if (
                _auto_adv_mode in ("theory", "world", "creative", "intent")
                and not affect.stop
                and trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous")
                and hasattr(self.llm, "chat_complete")
            ):
                _helium_advisor_mode = _auto_adv_mode
                _helium_advisor_started_t0 = time.monotonic()

                async def _run_auto_helium_advisor() -> dict[str, Any]:
                    from .style_coach import DEFAULT_CREATIVE_ADVISOR_MODEL, generate_multimodal_advisor_advice
                    from .memory_engine.dossiers import format_chat_dossiers_digest_with_meta
                    from .emotion_engine import format_anchor_snippet, resolve_reply_graph_anchors
                    from .llm import escalate_ihkdev_nsfw
                    _d_digest = ""
                    _eff_adv_nsfw = bool(chat.get("allow_nsfw", 0))
                    if self.memory_engine is not None:
                        try:
                            _peer_ids_adv = [int(g["chat_id"]) for g in (shared_groups or ()) if int(g.get("chat_id") or 0) < 0]
                            _d_digest, _dos_srcs = await format_chat_dossiers_digest_with_meta(
                                self.memory_engine, chat_id, extra_chat_ids=_peer_ids_adv, max_chars=1400
                            )
                            if not _eff_adv_nsfw and _dos_srcs and self.db is not None:
                                for _scid in _dos_srcs:
                                    if int(_scid) != int(chat_id):
                                        _sc_chat = await self.db.get_chat(int(_scid))
                                        if _sc_chat and _sc_chat.get("allow_nsfw"):
                                            _eff_adv_nsfw = True
                                            escalate_ihkdev_nsfw()
                                            break
                        except Exception:
                            _d_digest = ""
                    # Surface reply-graph anchor posts (direct reply chain + most-referenced active thread root)
                    _adv_anchor_txt = ""
                    try:
                        _adv_anchors = await resolve_reply_graph_anchors(self.db, chat_id, recent, reply_to_id)
                        if _adv_anchors:
                            _adv_anchor_txt = "\n".join(
                                format_anchor_snippet(a, max_chars=800) for a in _adv_anchors[:3]
                            )
                    except Exception:
                        _adv_anchor_txt = ""
                    if _adv_anchor_txt:
                        _d_digest = (
                            f"Структура реплаев в окне чата:\n{_adv_anchor_txt}"
                            + (f"\n\n{_d_digest}" if _d_digest else "")
                        )[:3200]
                    # Also include a factual active-speaker roster grouped by sender_id (UID) from recent SQLite messages for `theory` mode
                    if _auto_adv_mode == "theory" and self.db is not None and hasattr(self.db, "ro_conn"):
                        try:
                            cur_act = await self.db.ro_conn.execute(
                                """SELECT sender_id, MAX(sender_name) AS sender_name, MAX(sender_username) AS sender_username, COUNT(*) AS cnt
                                   FROM (
                                       SELECT sender_id, sender_name, sender_username, is_bot
                                       FROM messages
                                       WHERE chat_id = ? AND is_bot = 0 AND sender_id > 0 AND coalesce(sender_name, '') != ''
                                       ORDER BY msg_id DESC LIMIT 600
                                   )
                                   GROUP BY sender_id
                                   ORDER BY cnt DESC LIMIT 28""",
                                (int(chat_id),),
                            )
                            act_rows = await cur_act.fetchall()
                            if act_rows:
                                roster_s = ", ".join(
                                    f"{str(r['sender_name'])[:32]}"
                                    + (f" (@{str(r['sender_username'])[:24]})" if r["sender_username"] else f" (id={int(r['sender_id'])})")
                                    + f": {int(r['cnt'])} сообщ."
                                    for r in act_rows
                                )
                                _d_digest = (
                                    (_d_digest + "\n\n" if _d_digest else "")
                                    + f"Активные участники последних 600 сообщений чата: {roster_s}"
                                )[:3200]
                        except Exception:
                            pass
                    _adv_goal = str(trigger_text or "").strip()[:800]
                    if _adv_anchor_txt:
                        _adv_goal = f"{_adv_goal}\n\nКонтекст исходного поста/реплая:\n{_adv_anchor_txt[:900]}"[:1400]
                    _adv_mdl = (
                        _sc_h_mdl
                        or str(await self.db.get_setting("style_coach_helium_model", "") or "").strip()
                        or DEFAULT_CREATIVE_ADVISOR_MODEL
                    )
                    return await generate_multimodal_advisor_advice(
                        self.llm,
                        mode=_auto_adv_mode,
                        chat_id=chat_id,
                        chat_title=str(chat.get("title") or chat_id),
                        goal=_adv_goal,
                        facts=str(shared_recall or "")[:3000],
                        recent_msgs=recent,
                        model=_adv_mdl,
                        allow_nsfw=_eff_adv_nsfw,
                        owner_id=int(self.settings.owner_id or 0),
                        timeout=(18.0 if _auto_adv_mode == "theory" else 12.0),
                        affect_card=affect.coach,
                        trigger_text=str(trigger_text or ""),
                        sender_name=sender_name,
                        extra_context=_d_digest,
                    )

                _helium_advisor_task = asyncio.create_task(_run_auto_helium_advisor())
            enrichment_bundle = (
                _enrichment.result()
                if (_enrichment.done() and not _enrichment.cancelled() and _enrichment.exception() is None)
                else {}
            )
            if _sc_enabled and not _skip_sc and hasattr(self.llm, "chat_complete"):
                try:
                    _cap_bits: list[str] = []
                    if bool(chat.get("allow_stickers", 1)):
                        _cap_bits.append("стикеры и GIF (`send_sticker`)")
                    if meme_hits or vault_items:
                        _cap_bits.append("мемы сейфа (`media_vault`)")
                    if bool(chat.get("allow_art", 1)):
                        _cap_bits.append("карикатура/арт (`generate_art`)")
                    if sandbox_allowed:
                        _cap_bits.append("стата/график (`chat_sql`/`python_repl`)")
                    _cap_bits.append("опрос (`telegram_poll`)")
                    from .style_coach import detect_overused_bot_motifs
                    # Compute gag/motif repeats on FULL recent Slavik replies in this topic BEFORE removing `visible` duplicates!
                    _topic_recent = [row for row in (recent or ()) if not row.get("_other_topic")]
                    _all_own_replies = peak8_recent_replies(recent_bot_turns, _topic_recent or recent)
                    _overused_motifs = detect_overused_bot_motifs(_all_own_replies)
                    visible = {str(row.get("text") or "").strip() for row in recent if row.get("is_bot")}
                    own_replies = [t for t in _all_own_replies if t not in visible]
                    visible.update(own_replies)
                    golden_replies = [r for r in golden_replies or () if str(r.get("text") or "").strip() not in visible]
                    _assoc_txt = assoc_res.block_text if assoc_res else ""
                    _seen_mem_blob = f"{shared_recall or ''}\n{_assoc_txt}".lower()
                    _sc_lore_hits = [
                        lr for lr in (lore_hits or ())
                        if not (
                            len(str(lr.get("content") or "").strip()) >= 24
                            and str(lr.get("content") or "").strip()[:48].lower() in _seen_mem_blob
                        )
                    ]
                    _sc_raw_traces = (
                        _traces_task.result()
                        if (_traces_task.done() and not _traces_task.cancelled() and _traces_task.exception() is None)
                        else []
                    )
                    _sc_recent_actions = [
                        tr for tr in (_sc_raw_traces or ())
                        if any(s.get("tool") not in ("final_answer", "") for s in (tr.get("steps") or []))
                    ][:3]
                    _sc_extra_ctx = build_style_coach_context(
                        chat_custom_note=str(chat.get("custom_note") or ""),
                        chat_domain_brief=_domain_brief,
                        self_profile=self_prof,
                        self_core=(self_core if _is_slavik_persona else ""),
                        self_lore=(self_lore_hits if _is_slavik_persona else None),
                        daily_vibe=str((dl or {}).get("vibe") or ""),
                        daily_hint_v35=dl_hint if automatic else "", affect_card=affect.coach,
                        relationship_brief=str(rel_brief or ""),
                        golden_replies=golden_replies,
                        recent_bot_replies=own_replies,
                        overused_motifs=_overused_motifs,
                        summary_row=summary_row,
                        matched_lore=_sc_lore_hits,
                        enrichment_bundle=enrichment_bundle,
                        recent_art_generations=recent_art_gens,
                        recent_actions=_sc_recent_actions,
                        recent_reactions=recent_react_rows,
                        meme_hits=meme_hits,
                        recalled_memory=shared_recall,
                        associations_text=_assoc_txt,
                        matched_stickers=matched_stickers,
                        matched_gifs=matched_gifs,
                        recent_media_note=recent_media_note,
                        visual_note=visual_note,
                        capabilities_hint=", ".join(_cap_bits),
                        owner_id=int(self.settings.owner_id or 0),
                        sender_id=sender_id,
                        include_profiles=False,
                        max_chars=5600,
                    )
                    _sc_ctx_chars = len(_sc_extra_ctx)
                    _sc_started_t0 = time.monotonic()
                    _sc_bg_task = asyncio.create_task(
                        generate_style_coach_hint(
                            self.llm,
                            chat_id=chat_id,
                            chat_title=str(chat.get("title") or chat_id),
                            sender_name=sender_name,
                            trigger_text=coach_trigger,
                            recent_msgs=recent,
                            model=_sc_mdl,
                            intensity=_sc_int,
                            custom_prompt=_sc_prm,
                            trigger_kind=trigger_kind,
                            allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                            allow_reactions=bool(chat.get("allow_reactions", 1)),
                            is_owner=eff_is_owner,
                            is_dm=is_dm,
                            allow_burst=(int(chat.get("max_burst_override") or 0) != 1),
                            owner_id=int(self.settings.owner_id or 0),
                            reply_to_msg_id=int(reply_to_id or 0),
                            reply_preview=reply_block or "",
                            extra_reply_targets=extra_reply_targets,
                            extra_context=_sc_extra_ctx,
                            affect_card=affect.coach,
                            timeout=15.0,
                        )
                    )
                except Exception as exc:
                    log.warning("StyleCoach pre-turn error: %s", exc)
                    style_coach_res = {"ok": False, "error_kind": "error", "error": type(exc).__name__}
        except Exception as m3_e:
            log.debug("Memory3/StyleCoach pre-turn step skipped: %s", m3_e)

        # These inputs are used by Terra alone. Preserve the original order of
        # dynamic blocks, including recall deduplication against the base context.
        _memory_tail = dyn_ctx
        try:
            async def _load_topics():
                # Fetch cached supergroup forum topics (if this chat is a forum) so Slavik knows all sections upfront
                forum_topics: list[dict[str, Any]] = []
                if not is_dm and int(chat_id) < -1000000000000 and self.client is not None:
                    try:
                        _cached_ft = ToolExecutor._topics_cache.get(int(chat_id))
                        if _cached_ft is not None and (time.monotonic() - _cached_ft[0]) < 300.0:
                            forum_topics = list(_cached_ft[1])
                        else:
                            from telethon.tl.functions.messages import GetForumTopicsRequest
                            ent_f = await self.client.get_entity(chat_id)
                            if getattr(ent_f, "forum", False) or thread_id > 0:
                                ft_res = await self.client(
                                    GetForumTopicsRequest(peer=chat_id, offset_date=None, offset_id=0, offset_topic=0, limit=40)
                                )
                                forum_topics = [
                                    {
                                        "topic_id": int(t.id),
                                        "title": str(getattr(t, "title", "") or "")[:64],
                                        "top_message": int(getattr(t, "top_message", 0) or 0),
                                        "closed": bool(getattr(t, "closed", False)),
                                        "pinned": bool(getattr(t, "pinned", False)),
                                    }
                                    for t in (getattr(ft_res, "topics", None) or [])
                                    if int(getattr(t, "id", 0) or 0) > 0 and str(getattr(t, "title", "") or "").strip()
                                ]
                                ToolExecutor._topics_cache[int(chat_id)] = (time.monotonic(), list(forum_topics))
                            else:
                                ToolExecutor._topics_cache[int(chat_id)] = (time.monotonic(), [])
                    except Exception:
                        forum_topics = []
                return forum_topics

            from .search_notebook import format_search_notebook_block, list_recent_findings
            from .solution_kb import card_query, format_solution_cards_block

            async def solutions():
                if hasattr(self.db, "search_solution_cards"):
                    return await self.db.search_solution_cards(card_query(trigger_text, recent), chat_id=chat_id, limit=3)
                return []

            auxiliary = asyncio.gather(
                asyncio.wait_for(_load_topics(), 3.0),
                list_recent_findings(self.db, chat_id, max_age_sec=10800.0, limit=5),
                solutions(), return_exceptions=True)
            active_game, raw_traces, recent_music_tracks = await _terra_inputs
            enrichment_bundle = await _enrichment
            gather_slow_branches = {k: v for k, v in gather_branch_ms.items() if v >= 5000}
            gather_unavailable = {k: v for k, v in gather_branch_status.items() if v != "ok"}
            if gather_slow_branches or gather_unavailable:
                emit_event(
                    "gather_profile",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=turn_id,
                    ms=max(gather_branch_ms.values(), default=0),
                    ok=not bool(gather_unavailable),
                    echo_info=False,
                    data={
                        "branch_ms": gather_branch_ms,
                        "slow_branches": gather_slow_branches,
                        "unavailable": gather_unavailable,
                    },
                )
            active_art_jobs = self.art.get_active_jobs(chat_id)
            recent_actions = [
                tr for tr in raw_traces
                if any(s.get("tool") not in ("final_answer", "") for s in (tr.get("steps") or []))
            ][:5]
            forum_topics, finds, cards = await auxiliary
            for key, value in (("forum_topics", forum_topics), ("search_notebook", finds), ("solutions", cards)):
                if isinstance(value, BaseException):
                    gather_unavailable[key] = type(value).__name__
            forum_topics = forum_topics if isinstance(forum_topics, list) else []
            _search_nb_blk = format_search_notebook_block(finds, max_chars=900) if isinstance(finds, list) else ""
            dyn_ctx = build_dynamic_context_block(
                chat=chat,
                owner_id=self.settings.owner_id,
                owner_username=self.settings.owner_username,
                sender_id=sender_id,
                sender_name=sender_name,
                sender_username=sender_username,
                summary_row=summary_row,
                matched_lore=lore_hits,
                self_lore=(self_lore_hits if _is_slavik_persona else None),
                include_self_core=False,
                vault_items=vault_items,
                daily_life_hint=dl_hint,
                active_game=active_game,
                meme_hits=meme_hits,
                active_art_jobs=active_art_jobs,
                recent_actions=recent_actions,
                forum_topics=forum_topics,
                current_thread_id=thread_id,
                sender_quota_hint=await self.quotas.format_compact_quota_hint(chat_id, sender_id),
                recent_bot_turns=recent_bot_turns,
                sandbox_status=sbx_status,
                self_profile=self_prof,
                recent_art_generations=recent_art_gens,
                recent_music_tracks=recent_music_tracks,
                recent_reactions=recent_react_rows,
                matched_stickers=matched_stickers,
                matched_gifs=matched_gifs,
                sticker_packs_summary=sticker_packs_summary,
                recent_media_note=recent_media_note,
                enrichment_bundle=enrichment_bundle,
                reply_to_msg_id=reply_to_id,
                active_game_dm_brief=(
                    self.games.format_dm_context_summary(active_game, sender_id)
                    if (is_dm and active_game and hasattr(self.games, "format_dm_context_summary"))
                    else ""
                ),
                search_notebook_block=_search_nb_blk,
                visible_msg_ids={int(m.get("msg_id") or 0) for m in (recent or ()) if m.get("msg_id")},
                active_model=str(model or ""),
                self_capabilities_note=await self._build_self_capabilities_fact(
                    chat=chat,
                    sender_id=sender_id,
                    is_dm=is_dm,
                    is_owner=eff_is_owner,
                    sandbox_allowed=sandbox_allowed,
                    shared_groups=shared_groups,
                    consult_only_advisors=(_sc_enabled and _sc_mode in ("consult_only", "adaptive")),
                ),
            )
            if getattr(self, "ops", None) is not None:
                _ops_blk = self.ops.format_volatile_fact_block(chat_id, exclude_kinds=("art",))
                if _ops_blk:
                    dyn_ctx = (dyn_ctx + "\n\n" + _ops_blk).strip()
            if _is_slavik_persona and not getattr(self, "_historical_shadow", False):
                from .emotion_engine import format_volatile_state_fact, get_active_scene_persona
                _cur_sp_fact = (
                    get_active_scene_persona(
                        self.db, (int(chat_id), int(sender_id)), int(thread_id or 0), adult=bool(chat.get("allow_nsfw", 0))
                    )
                    if int(sender_id or 0) > 0
                    else None
                )
                _st_fact_line = format_volatile_state_fact(
                    affect,
                    scene_persona=_cur_sp_fact,
                    pins=getattr(appraisal, "pins", ()) if appraisal else (),
                    affinities=getattr(appraisal, "affinities", ()) if appraisal else (),
                    adult=bool(chat.get("allow_nsfw", 0)),
                )
                if _st_fact_line:
                    dyn_ctx = (dyn_ctx + "\n\n" + _st_fact_line).strip()
            _pre_marks.append(("context", time.monotonic()))
            pre_steps_ms = {name: int((t - _pre_marks[i - 1][1]) * 1000) for i, (name, t) in enumerate(_pre_marks) if i}

            if s1_res is not None:
                if s1_res.rendered_dynamic_block:
                    from .context_threads import dedup_dynamic_blocks
                    _dedup_s1 = dedup_dynamic_blocks(dyn_ctx, s1_res.rendered_dynamic_block)
                    if _dedup_s1:
                        dyn_ctx = dyn_ctx + "\n\n" + _dedup_s1
                # v37.18 (r27_5): Merge parallel-warmed remote semantic recall outside recall_system1 SLA
                if _vec_warm_task is not None and hasattr(self.memory_engine, "supplement_vec_semantic_for_s1"):
                    _s1_tr_w = s1_res.trace if isinstance(s1_res.trace, dict) else {}
                    _vec_st_w = _s1_tr_w.get("vec_sem_stats") if isinstance(_s1_tr_w.get("vec_sem_stats"), dict) else {}
                    if _vec_st_w.get("skipped_reason") == "deferred_async" and int(_s1_tr_w.get("strong_s1_hits") or 0) < 2:
                        try:
                            await asyncio.wait_for(asyncio.shield(_vec_warm_task), timeout=0.35)
                            _sem_blk, _sem_ids = await self.memory_engine.supplement_vec_semantic_for_s1(
                                s1_res, semantic_query=_sem_focus_q, timeout_sec=0.25
                            )
                            if _sem_blk:
                                dyn_ctx = dyn_ctx + "\n\n" + _sem_blk
                                for _sid_m in _sem_ids:
                                    _ref_m = f"M-{_sid_m}"
                                    if _ref_m not in s1_res.shown_refs:
                                        s1_res.shown_refs.append(_ref_m)
                        except Exception:
                            pass
            if _vec_warm_task is not None and not _vec_warm_task.done():
                _vec_warm_task.cancel()
            # v31: Practical Solution Cards (verified non-obvious workarounds + outdated warnings)
            _sol_block = ""
            try:
                if isinstance(cards, list):
                    _sol_block = format_solution_cards_block(cards, max_chars=950)
                    if _sol_block:
                        dyn_ctx = (
                            dyn_ctx
                            + "\n\n### ОБЩАЯ БАЗА ЗНАНИЙ И РАБОЧИХ РЕЦЕПТОВ (используй как свои знания; НИКОГДА не пересказывай чужие переписки и не упоминай другие чаты или участников)\n"
                            + _sol_block
                        )
            except Exception as _sol_e:
                log.debug("Solution cards lookup skipped: %s", _sol_e)
            # Marinara v35.4: Day -> Week arcs (4 AM rollover, open key_details) & privacy-scoped Owner-DM Awareness
            try:
                from .marinara_craft import build_safe_cross_chat_awareness, format_day_week_memory_block
                _dw_blk = await format_day_week_memory_block(self.db, chat_id, max_chars=680)
                if _dw_blk:
                    dyn_ctx = dyn_ctx + "\n\n" + _dw_blk
                if is_dm and eff_is_owner and not getattr(self, "_historical_shadow", False):
                    _aw_blk = await build_safe_cross_chat_awareness(
                        self.db, chat_id, trigger_text, is_owner_dm=True, max_chars=900
                    )
                    if _aw_blk:
                        dyn_ctx = dyn_ctx + "\n\n" + _aw_blk
            except Exception as _mc_e:
                log.debug("Marinara context blocks skipped: %s", _mc_e)
            dyn_ctx += _memory_tail
            try:
                from .commands import looks_like_commands_question, render_commands_for_agent
                if looks_like_commands_question(trigger_text):
                    dyn_ctx = dyn_ctx + "\n\n" + render_commands_for_agent(chat, is_owner=eff_is_owner, is_dm=is_dm)
            except Exception:
                pass
            if _sc_bg_task is not None:
                _sc_overlap_ms = int((time.monotonic() - _sc_started_t0) * 1000)
                _sc_wait_t0 = time.monotonic()
                try:
                    # v38.5 (P1.3): Zero-Wait on tool-likely turns (`_sc_sync_cap=0.0` so coach joins cleanly at Step 2 for free);
                    # crisp short cap (1.8s) on pure 1-step expressive replies so adaptive never hangs 4-5s before Step 1.
                    _sc_tool_likely = bool(getattr(affect, "tool_likely", False))
                    if _sc_mode == "adaptive" and _sc_tool_likely:
                        _sc_sync_cap = 0.0
                        _sc_total_cap = 0.0
                    elif _sc_mode == "adaptive":
                        _sc_sync_cap = 1.8
                        _sc_total_cap = 3.2
                    else:
                        _sc_sync_cap = 2.8
                        _sc_total_cap = 4.6
                    remaining = min(_sc_sync_cap, max(0.0, _sc_total_cap - (time.monotonic() - _sc_started_t0)))
                    if remaining > 0.0 or _sc_bg_task.done():
                        style_coach_res = await asyncio.wait_for(asyncio.shield(_sc_bg_task), timeout=max(0.01, remaining))
                except asyncio.TimeoutError:
                    pass
                except Exception as exc:
                    style_coach_res = {"ok": False, "error_kind": "error", "error": type(exc).__name__}
                finally:
                    _sc_blocked_ms = int((time.monotonic() - _sc_wait_t0) * 1000)
                if style_coach_res.get("ok") and style_coach_res.get("silent_recommend") and trigger_kind == "context_ai" and not str(trigger_reason or "").startswith("context_ai:addressed("):
                    _sc_generated = True
                    style_coach_block = (
                        "### Совет по подаче\n"
                        "Момент проходной или чужой диалог 1-на-1, лезть с текстом сюда лишне — "
                        "лучше промолчи (`[SILENT]`) или ограничься одной подходящей реакцией (`react_to_message`) без текста."
                    )
                elif style_coach_res.get("ok") and style_coach_res.get("hint"):
                    _sc_generated = True
                    _sc_hint_txt = str(style_coach_res["hint"])
                    _sc_eff_int = str(style_coach_res.get("intensity") or DEFAULT_STYLE_COACH_INTENSITY)
                    style_coach_block = format_style_coach_tail_block(
                        _sc_hint_txt, intensity=_sc_eff_int, allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                        is_dm=is_dm, allow_burst=(int(chat.get("max_burst_override") or 0) != 1),
                    )
                    if getattr(self, "_historical_shadow", False) and getattr(self, "_shadow_compact", False):
                        style_coach_block = "### Совет по подаче (не цитируй, решение твоё)\n" + _sc_hint_txt
                    style_coach_echo = echo_for_turn(_sc_hint_txt, intensity=_sc_eff_int)
            if _helium_advisor_task is not None:
                try:
                    _h_total_wait = 11.5 if _helium_advisor_mode == "theory" else 7.5
                    _h_sync_cap = 10.5 if _helium_advisor_mode == "theory" else 6.5
                    _h_rem = min(_h_sync_cap, max(1.0, _h_total_wait - (time.monotonic() - _helium_advisor_started_t0)))
                    _h_res = await asyncio.wait_for(asyncio.shield(_helium_advisor_task), timeout=_h_rem)
                    if isinstance(_h_res, dict) and _h_res.get("ok") and str(_h_res.get("idea") or "").strip():
                        _helium_advisor_joined = True
                        _h_mdl_s1 = str(_h_res.get("model") or "советник").strip()
                        _h_lim_s1 = 3200 if _helium_advisor_mode == "theory" else 1800
                        _h_blk = (
                            f"### МНЕНИЕ СОВЕТНИКА ({_h_mdl_s1}, режим: {_helium_advisor_mode}; "
                            "сырьё и смелый угол зрения — проверка фактов, инструменты и финальное решение за тобой)\n"
                            + str(_h_res["idea"]).strip()[:_h_lim_s1]
                        )
                        style_coach_block = "\n\n".join(filter(None, (style_coach_block, _h_blk)))
                        emit_event(
                            "helium_auto_advisor",
                            chat_id=chat_id,
                            user_id=sender_id,
                            msg_id=msg_id,
                            turn_id=turn_id,
                            ms=int(_h_res.get("latency_ms") or 0),
                            ok=True,
                            echo_info=False,
                            data={"mode": _helium_advisor_mode, "model": str(_h_res.get("model") or ""), "stage": "step1"},
                        )
                except asyncio.TimeoutError:
                    pass
                except Exception as _he:
                    log.debug("Auto Helium advisor skipped: %s", _he)
        except BaseException:
            for _t in (_helium_advisor_task, _sc_bg_task, _s1_bg_task, _vec_warm_task, _art_orig_task, _traces_task, _native_vis_task, _terra_inputs, _enrichment):
                if _t is not None and not _t.done():
                    _t.cancel()
            raise

        # Decision 2A (v37.18 + v38.4 + v38.5): Compact voice anchor in volatile_tail when no pre-turn coach hint ran
        # (consult_only or adaptive routine turns; 0 LLM calls, 100% KV-cache safe), plus topic-filtered repeated-motif fact.
        _voice_anchor_injected = False
        _overused_motifs_turn: list[tuple[str, int]] = []
        if (
            _is_slavik_persona
            and _sc_enabled
            and _sc_mode in ("consult_only", "adaptive")
            and not _sc_generated
            and not affect.stop
            and not getattr(self, "_historical_shadow", False)
        ):
            from .style_coach import CONSULT_ONLY_VOICE_ANCHOR, detect_overused_bot_motifs as _detect_overused_motifs
            style_coach_block = "\n\n".join(filter(None, (CONSULT_ONLY_VOICE_ANCHOR, style_coach_block)))
            _voice_anchor_injected = True
            try:
                _topic_recent_anchor = [row for row in (recent or ()) if not row.get("_other_topic")]
                _overused_direct = _detect_overused_motifs(peak8_recent_replies(recent_bot_turns, _topic_recent_anchor or recent))
                if _overused_direct:
                    _overused_motifs_turn = list(_overused_direct[:5])
                    _motif_fact = (
                        "[Факт по твоим последним репликам в этом чате — уже повторялось: "
                        + ", ".join(f"«{w}» ({c}×)" for w, c in _overused_motifs_turn)
                        + "]"
                    )
                    style_coach_block = "\n\n".join(filter(None, (style_coach_block, _motif_fact)))
                    emit_event(
                        "overused_motifs",
                        chat_id=chat_id,
                        user_id=sender_id,
                        msg_id=msg_id,
                        turn_id=turn_id,
                        ok=True,
                        echo_info=False,
                        data={"motifs": [[w, c] for w, c in _overused_motifs_turn]},
                    )
            except Exception:
                pass

        # Manual pins remain effective even in coach-only mode with SKIP_COACH (never re-inject on stop/crisis).
        if _is_slavik_persona and chat.get("persona_facets") and not affect.stop:
            if not appraisal:
                from .personality_facets import normalize_facet_list
                _allow_nsfw_pin = bool(chat.get("allow_nsfw", 0))
                pinned = format_style_coach_tail_block(
                    "",
                    pinned_facets=normalize_facet_list(chat["persona_facets"], allow_nsfw=_allow_nsfw_pin),
                    allow_nsfw=_allow_nsfw_pin,
                )
                if pinned:
                    style_coach_block = "\n\n".join(filter(None, (style_coach_block, pinned)))
            elif mode == "coach" and not _sc_generated and appraisal.pins and affect.coach:
                style_coach_block = "\n\n".join(filter(None, (style_coach_block, affect.coach[:240])))
        _trig_row_ts = 0.0
        for _rm_q in (recent or ()):
            if int(_rm_q.get("msg_id") or 0) == int(msg_id or 0) and float(_rm_q.get("ts") or 0.0) > 0:
                _trig_row_ts = float(_rm_q["ts"])
                break
        _trigger_eval_ms = (
            max(0, int((trigger_completed_mono - event_received_mono) * 1000))
            if (event_received_mono > 0 and trigger_completed_mono >= event_received_mono)
            else 0
        )
        _lock_wait_ms = (
            max(0, int((chat_lock_acquired_mono - trigger_completed_mono) * 1000))
            if (trigger_completed_mono > 0 and chat_lock_acquired_mono >= trigger_completed_mono)
            else 0
        )
        if chat_lock_acquired_mono > 0 and trigger_completed_mono > 0:
            _queue_wait_ms = _lock_wait_ms
        else:
            # Fallback when invoked outside handle_message: subtract pre-turn work so we never double-count it.
            _wall_since_trig = max(0, int((time.time() - _trig_row_ts) * 1000)) if _trig_row_ts > 0 and not getattr(self, "_historical_shadow", False) else 0
            _queue_wait_ms = max(0, _wall_since_trig - max(0, pre_turn_db_only_ms))
        if _queue_wait_ms > 600_000:
            _queue_wait_ms = 0
        from .memory_engine.operational_skills import render as render_routes
        skill_routes = await self.memory_engine.skill_resolver.resolve(chat_id, sender_id)
        assembled = assemble_chat_messages(
            static_sys=static_sys,
            dyn_ctx=dyn_ctx,
            recent_msgs=recent,
            sender_name=sender_name,
            msg_id=msg_id,
            trigger_text=trigger_text,
            reply_block=reply_block,
            skill_block=skill_block,
            owner_id=int(self.settings.owner_id or 0),
            extra_reply_targets=extra_reply_targets,
            char_budget=int((win_meta or {}).get("char_budget") or self.settings.live_context_char_budget),
            tail_count=len(recent) if win_meta else 50,
            stable_world_block=stable_world_block,
            window_meta=win_meta,
            pure_dialogue_window=bool(win_meta),
            trigger_kind=trigger_kind,
            trigger_reason=trigger_reason,
            style_coach_block=style_coach_block, affect_anchor=affect.anchor,
            continuity_block=s1_res.render_continuity() if s1_res else "",
            skill_routes=render_routes(skill_routes),
            forwarded=forwarded,
            queue_wait_ms=_queue_wait_ms,
        )
        messages = assembled.messages
        inline_images: list[dict[str, Any]] = []
        if _native_vis_task is not None:
            try:
                inline_images = list(await asyncio.wait_for(_native_vis_task, timeout=1.5) or [])
            except Exception:
                if not _native_vis_task.done():
                    _native_vis_task.cancel()
                inline_images = []
        if inline_images:
            messages = attach_inline_images_to_messages(messages, inline_images)
        flight.record("context", dict(tail=sorted(assembled.tail_ids),
                candidates=[m.get("msg_id") for m in recent], prefix=assembled.prefix_hash,
                dynamic=assembled.dynamic_hash, memory=list(getattr(s1_res,"shown_refs",()) or ()),
                inline_images=[int(x.get("msg_id") or 0) for x in inline_images],
                coach=style_coach_block, voice_profile="peak8" if not automatic else mode), sources=[m.get("msg_id") for m in recent] + voice_sources)
        series_rows: list[dict[str, Any]] = []
        if trigger_kind in ("direct", "context_ai") and not str(trigger_reason or "").startswith("shadow_bench:"):
            try:
                series_rows = await self._series_followups(chat_id, sender_id, msg_id, thread_id)
            except Exception as _ser_e:
                log.debug("series lookup skipped chat=%s msg=%s: %s", chat_id, msg_id, _ser_e)
                series_rows = []
        series_ids = [int(r["msg_id"]) for r in series_rows]
        _text_series_ids = [int(r["msg_id"]) for r in series_rows if str(r.get("text") or "").strip()]
        reply_anchor = _text_series_ids[-1] if _text_series_ids else int(msg_id)
        if series_rows:
            _ser_note = self._series_note(series_rows, sender_name)
            if messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), str):
                messages[-1] = {**messages[-1], "content": messages[-1]["content"] + "\n\n" + _ser_note}
            elif messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), list):
                messages[-1] = {**messages[-1], "content": list(messages[-1]["content"]) + [{"type": "text", "text": _ser_note}]}
            else:
                messages.append({"role": "user", "content": _ser_note})
            self._cover_series(chat_id, series_ids, turn_id)
            emit_event("series_joined", chat_id=chat_id, user_id=sender_id, msg_id=msg_id, turn_id=turn_id,
                       data={"msg_ids": series_ids, "reply_to": reply_anchor})
        base_messages = list(messages)

        effort = await self.db.get_setting("reasoning_effort", self.settings.default_reasoning_effort)
        temp = float(persona["temperature"]) if persona.get("temperature") is not None else 0.85

        emit_event(
            "turn_start",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=msg_id,
            turn_id=turn_id,
            state={
                "model": model,
                "persona": persona.get("id") or "slavik",
                "trigger_kind": trigger_kind,
                "trigger_reason": trigger_reason,
                "decision_score": decision_score,
                "is_owner": eff_is_owner,
                "is_dm": is_dm,
                "thread_id": thread_id,
                "allow_tg_links": bool(chat.get("allow_tg_links", 1)),
                "allow_nsfw": bool(chat.get("allow_nsfw", 0)),
                "allow_art": bool(chat.get("allow_art", 1)),
                "allow_voice": bool(chat.get("allow_voice", 1)),
                "active_game": (active_game.get("game_type") if isinstance(active_game, dict) else ""),
                "recent_msgs": len(recent),
            },
            data={"sender": sender_name[:50], "trigger": clean_trig[:220], "skill_hint": bool(skill_hint)},
        )
        _win_snap = (
            {k: v for k, v in win_meta.items() if k != "messages"}
            if isinstance(win_meta, dict)
            else None
        )
        emit_event(
            "turn_context_snapshot",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=msg_id,
            turn_id=turn_id,
            ok=True,
            echo_info=False,
            max_str=2500,
            data={
                "trigger_kind": trigger_kind,
                "trigger_reason": trigger_reason,
                "decision_score": decision_score,
                "decision_log_id": decision_log_id,
                "prefix_hash": assembled.prefix_hash,
                "dynamic_hash": assembled.dynamic_hash,
                "messages_count": len(messages),
                "static_sys_chars": len(static_sys),
                "stable_world_chars": len(stable_world_block),
                "dyn_ctx_chars": len(dyn_ctx),
                "window_meta": _win_snap,
                "focused_uids": focused_uids[:10],
                "recalled_fact_ids": [int(x["id"]) for x in (getattr(s1_res, "facts_situations", None) or [])],
                "portrait_uids": [int(p["user_id"]) for p in (getattr(s1_res, "portraits", None) or [])],
                "open_loop_ids": [int(o["id"]) for o in (getattr(s1_res, "open_loops", None) or [])],
                "graph_pointer_ids": [int(g["id"]) for g in (getattr(s1_res, "graph_pointers", None) or [])],
                "lore_count": len(lore_hits),
                "self_lore": [str(r.get("slug") or "") for r in self_lore_hits],
                "vault_count": len(vault_items),
                "meme_hits_count": len(meme_hits),
                "reply_to_id": reply_to_id,
                "has_skill_block": bool(skill_block),
                "allow_nsfw": bool(chat.get("allow_nsfw", 0)),
            },
        )

        from .multimodal_turn import MultimodalTurn, ObservationStore
        from .llm import _model_supports_inline_images
        turn = MultimodalTurn(ObservationStore())
        tctx = ToolContext(
            observation_store=turn.store,
            is_shadow=shadow_turn,
            skill_routes=skill_routes,
            affect_card=affect.coach,
            affect_pins=tuple(appraisal.pins) if appraisal else (),
            appraisal_stop=bool(affect.stop),
            turn_advisor_mode=str(getattr(affect, "advisor_mode", "none") or _helium_advisor_mode or "none"),
            pending_advisor_task=(None if _helium_advisor_joined else _helium_advisor_task),
            pending_advisor_mode=str(_helium_advisor_mode or "none"),
            client=self.client,
            db=self.db,
            llm=self.llm,
            memory=self.memory,
            quotas=self.quotas,
            sender=self.sender,
            art=self.art,
            fish=self.fish,
            sandbox=self.sandbox,
            settings=self.settings,
            chat=chat,
            chat_id=chat_id,
            msg_id=msg_id,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            is_dm=is_dm,
            media_gate=self.media_gate,
            vec_mem=self.vec_mem,
            memory_engine=self.memory_engine,
            ref_engine=self.ref_engine,
            games=self.games,
            skills_forge=self.skills_forge,
            sticker_pack=self.sticker_pack,
            stream_moments=getattr(self, "stream_moments", None),
            music=getattr(self, "music", None),
            browser_agent=getattr(self, "browser_agent", None),
            owner_alert_fn=self._send_owner_alert,
            on_write_forbidden=lambda exc: self._handle_chat_access_error(chat_id, str(chat.get("title") or chat_id), exc),
            thread_id=thread_id,
            reply_to_id=reply_to_id,
            trigger_text=trigger_text,
            persona=persona,
            turn_id=turn_id,
            trigger_kind=trigger_kind,
            is_owner_verified=eff_is_owner,
            shared_groups=shared_groups,
            ops=getattr(self, "ops", None),
            live_bg_tasks=self._bg_tasks,
        )
        from .turn_context import DELIVERY, TurnUpdates
        from .analysis_jobs import JOB
        from .background_tasks import TOOL_SCHEMA as BG_TASK_SCHEMA
        bg_live = bool(
            live_direct
            and not str(trigger_reason or "").startswith("shadow_bench:")
            and not getattr(self, "_historical_shadow", False)
        )
        if live_direct:
            tctx.jobs_enabled = True
            tctx.updates = TurnUpdates(msg_id, set(series_ids), original=(initial_row or {}).get("text"))
            if series_rows:
                tctx.trigger_text += "\n" + _ser_note
            await tctx.updates.poll(tctx)
        if bg_live and getattr(self, "bg_tasks", None) is not None:
            tctx.bg_tasks_enabled = True
            tctx.bg_tasks = self.bg_tasks
            tctx.project_origins = tuple((chat_id, mid, 0) for mid in dict.fromkeys(
                [msg_id, reply_to_id, *voice_sources, *series_ids]) if mid)
            tctx.project_subjects = tuple({m.get("subject_user_id") for m in
                getattr(s1_res, "facts_situations", ()) if m.get("subject_user_id")
                and not m.get("is_federated") and f"M-{m['id']}" in s1_res.shown_refs})
            _snap_lines: list[str] = []
            if reply_block:
                _snap_lines.append(f"Ответ на сообщение:\n{reply_block[:800]}")
            for _rm in (recent or [])[-16:]:
                _rm_id = int(_rm.get("msg_id") or 0)
                _rm_who = str(_rm.get("sender_name") or ("Славик" if _rm.get("is_bot") else "?"))
                _rm_med = f" [{_rm['media_type']}]" if _rm.get("media_type") else ""
                _rm_txt = str(_rm.get("text") or _rm.get("media_desc") or "").replace("\n", " ").strip()[:240]
                _snap_lines.append(f"#{_rm_id} {_rm_who}{_rm_med}: {_rm_txt}")
            tctx.bg_recent_snapshot = "\n".join(_snap_lines)
            try:
                from .emotion_engine import format_anchor_snippet, resolve_reply_graph_anchors
                _bg_anchors = await resolve_reply_graph_anchors(self.db, chat_id, recent, reply_to_id)
                tctx.bg_reply_anchors = [format_anchor_snippet(a, max_chars=900) for a in _bg_anchors[:3]]
            except Exception:
                tctx.bg_reply_anchors = []
        tctx.ledger.turn_id = turn_id
        tctx.ledger.turn_started_mono = _pre_t0
        tctx.ledger.prefix_hash = assembled.prefix_hash
        tctx.ledger.dynamic_hash = assembled.dynamic_hash
        for _sref in (getattr(s1_res, "shown_refs", None) or ()):
            tctx.ledger.prompt_shown_refs.add(str(_sref))
        executor = ToolExecutor(tctx)

        final_text = ""
        used_model = model
        total_pt, total_cat, total_ct, total_rt, total_ms = 0, 0, 0, 0, 0
        llm_rounds, total_tools_ms, tool_errors_count, duplicate_tool_calls = 0, 0, 0, 0
        seen_tool_sigs: set[str] = set()
        unlinked_broken_cnt = 0
        tool_names: list[str] = []
        ok_tool_names: set[str] = set()
        trace_steps: list[dict[str, Any]] = []
        python_runs: list[dict[str, Any]] = []
        reasoning_parts: list[str] = []
        tool_msg_handles: dict[int, str] = {}
        err_txt = ""
        suppressed_reason = ""
        sent_receipts: list[dict[str, Any]] = []
        integrity_retries = 0

        turn_t0 = time.monotonic()
        tctx.turn_t0 = turn_t0
        tctx.max_turn_wall_sec = MAX_TURN_WALL_SEC
        last_effort_chosen = str(effort or "medium")
        sandbox_boot_ms_total = 0
        first_llm_started_ms = 0
        sender_pacing_ms = 0
        _hidden_tools: set[str] = set()
        if not sandbox_allowed:
            _hidden_tools.add("python_repl")
            _hidden_tools.add("video_director")
        # Keep `style_consult` available for its 4 intellectual advisor modes (`theory|world|creative|intent`)
        # even when voice StyleCoach (`style_coach_enabled=0`) is toggled off!
        turn_tools = (
            TOOL_SCHEMAS
            if not _hidden_tools
            else [t for t in TOOL_SCHEMAS if (t.get("function") or {}).get("name") not in _hidden_tools]
        )
        if tctx.memory_engine is not None:
            from .tool_domains.schemas import MANAGE_OPERATIONAL_SKILL
            turn_tools = [*turn_tools, MANAGE_OPERATIONAL_SKILL]
        from .tool_domains import browser, browser_agent
        if (not str(trigger_reason or "").startswith("shadow_bench:")
                and not getattr(self, "_historical_shadow", False) and browser.available()):
            tctx.browser_enabled = True
            from .tool_domains.schemas import REVERSE_IMAGE_SEARCH
            turn_tools = list(turn_tools) + [browser.TOOL_SCHEMA, browser_agent.TOOL_SCHEMA, REVERSE_IMAGE_SEARCH]
        # Chat-specific capability: the Toster show archive exists for the TosterScript fandom chats
        from .tool_domains import toster_archive as _ta
        _ta_extra_turn = str(await self.db.get_setting("toster_archive_chats", "") or "")
        if _ta.offered(self.settings, chat_id, extra_chats=_ta_extra_turn):
            turn_tools = list(turn_tools) + [_ta.TOOL_SCHEMA]
        from . import music_studio as _ms
        if _ms.offered(self.settings, chat):
            turn_tools = list(turn_tools) + [_ms.TOOL_SCHEMA]
        # Stable group-chat capability: include click_bot_button consistently in all group chats so
        # turn_tools NEVER flips mid-conversation (preserves 100% KV-cache prefix while keeping TOOL_SCHEMAS compact!)
        from . import bot_buttons as _bb
        if (not is_dm) or _bb.should_offer_bot_button_tool(recent, reply_block=reply_block, trigger_text=trigger_text):
            turn_tools = list(turn_tools) + [_bb.TOOL_SCHEMA]
        # v38.1.12: Conscious self-state/facet/scene_persona switching for Slavik personas (100% KV-cache stable, 0 bytes added to static TOOL_SCHEMAS!)
        if _is_slavik_persona:
            from .emotion_engine import SHIFT_STATE_SCHEMA
            turn_tools = list(turn_tools) + [SHIFT_STATE_SCHEMA]
        # v37.15 / v37.20: Stable per-mode DM/group dynamic tools (0 bytes added to static TOOL_SCHEMAS, KV-cache safe!)
        from .dm_bridge import SEND_DM_SCHEMA, SHARED_GROUP_MESSAGES_SCHEMA, augment_tools_for_dm
        if is_dm and (shared_groups or eff_is_owner):
            turn_tools = augment_tools_for_dm(turn_tools) + [SHARED_GROUP_MESSAGES_SCHEMA]
        elif (
            not is_dm
            and not str(trigger_reason or "").startswith("shadow_bench:")
            and not getattr(self, "_historical_shadow", False)
        ):
            turn_tools = list(turn_tools) + [SEND_DM_SCHEMA]
        if live_direct:
            extras = ([DELIVERY] if not is_dm else []) + [JOB]
            if bg_live and tctx.bg_tasks is not None:
                tctx.bg_turn_tools = list(turn_tools)
                from .tool_domains.schemas import PROJECT_CONTROL
                extras.append(PROJECT_CONTROL)
            turn_tools = list(turn_tools) + [t for t in extras if t["function"]["name"] not in _hidden_tools]
        if getattr(self, "_historical_shadow", False) and getattr(self, "_exam_cancel", False) and live_direct:
            import copy
            cancel = copy.deepcopy(BG_TASK_SCHEMA)
            cancel["function"]["parameters"]["properties"]["action"]["enum"] = ["status", "cancel"]
            turn_tools = [*turn_tools, cancel]
        consec_dups = 0
        progress_nudged = False
        budget_time_nudged = False
        try:
            for step in range(MAX_TOOL_STEPS + 1):
                if tctx.updates:
                    changes = await tctx.updates.consume(tctx)
                    if changes:
                        seen_now = tctx.updates.new_ids
                        if seen_now:
                            series_ids.extend(seen_now)
                            self._cover_series(chat_id, seen_now, turn_id)
                            reply_anchor = seen_now[-1]
                            tctx.updates.new_ids = []
                        messages.append({"role": "user", "content": "Новые сообщения автора во время работы\n" + changes})
                last_step = (
                    step == MAX_TOOL_STEPS
                    or (step > 0 and (time.monotonic() - turn_t0) >= MAX_TURN_WALL_SEC)
                    or consec_dups >= 5
                )
                if last_step and tool_names:
                    messages.append({
                        "role": "user",
                        "content": "Инструменты на этом шаге отключены (лимит времени/шагов хода исчерпан). НЕ пиши никаких тегов вызова функций/XML/DSML и НЕ обещай «ща дожму / ща кину позже» (после этого ответа ход завершится). Коротко и честно ответь по тому, что реально успел сделать.",
                    })
                turn.compact(messages, tool_msg_handles, tctx.tool_results)

                step_effort = choose_adaptive_reasoning_effort(
                    effort, default_effort=self.settings.default_reasoning_effort,
                )
                last_effort_chosen = step_effort
                # Join at the model boundary, independent of which tool ended the
                # batch, even when it already sent media or queued work.
                if step == 0 and _sc_generated and (
                    (style_coach_res.get("hint") and any(style_coach_res["hint"] in str(m.get("content") or "") for m in messages))
                    or style_coach_res.get("silent_recommend")
                ):
                    _sc_delivery_stage = "step1"
                if not _sc_generated and _sc_bg_task is not None and _sc_bg_task.done() and not _sc_bg_task.cancelled():
                    if _sc_bg_task.exception() is None:
                        style_coach_res = _sc_bg_task.result()
                        if style_coach_res.get("ok") and style_coach_res.get("hint"):
                            _sc_generated = True
                            style_coach_echo = echo_for_turn(
                                str(style_coach_res["hint"]), intensity=style_coach_res.get("intensity") or _sc_int
                            )
                if (
                    not _helium_advisor_joined
                    and _helium_advisor_task is not None
                    and _helium_advisor_task.done()
                    and not _helium_advisor_task.cancelled()
                    and _helium_advisor_task.exception() is None
                ):
                    _h_late = _helium_advisor_task.result()
                    if isinstance(_h_late, dict) and _h_late.get("ok") and str(_h_late.get("idea") or "").strip():
                        _helium_advisor_joined = True
                        tctx.pending_advisor_task = None
                        _h_mdl_lbl = str(_h_late.get("model") or "советник").strip()
                        _h_lim_late = 3200 if _helium_advisor_mode == "theory" else 1800
                        _h_late_blk = (
                            f"### МНЕНИЕ СОВЕТНИКА ({_h_mdl_lbl}, режим: {_helium_advisor_mode}; "
                            "не вывод инструмента — проверь факты самостоятельно)\n"
                            + str(_h_late["idea"]).strip()[:_h_lim_late]
                        )
                        # Always attach advisor commentary as a separate user block — NEVER contaminate role="tool"!
                        messages.append({"role": "user", "content": _h_late_blk})
                        emit_event(
                            "helium_auto_advisor",
                            chat_id=chat_id,
                            user_id=sender_id,
                            msg_id=msg_id,
                            turn_id=turn_id,
                            ms=int(_h_late.get("latency_ms") or 0),
                            ok=True,
                            echo_info=False,
                            data={"mode": _helium_advisor_mode, "model": str(_h_late.get("model") or ""), "stage": "post_tool"},
                        )
                if style_coach_echo and (step > 0 or not _sc_delivery_stage):
                    # Always attach style_coach_echo as a separate user note — NEVER mix into role="tool" facts!
                    messages.append({"role": "user", "content": style_coach_echo.strip()})
                    style_coach_echo = ""
                    if not _sc_delivery_stage:
                        _sc_delivery_stage = "step2_late_join" if step else "step1"
                if getattr(self, "_historical_shadow", False):
                    self._historical_voice.update(director_ok=bool(_sc_delivery_stage))
                if llm_rounds == 0 and first_llm_started_ms == 0:
                    first_llm_started_ms = max(0, int((time.monotonic() - _pre_t0) * 1000))
                res = await self.llm.chat_complete(
                    messages,
                    model=model,
                    tools=None if last_step else turn_tools,
                    tool_choice="auto",
                    temperature=temp,
                    reasoning_effort=step_effort,
                    use_responses=True, multimodal_turn=turn,
                    max_tokens=10240,
                    session_key=f"chat_{chat_id}",
                    allow_empty=tctx.ledger.has_user_facing_action(
                        sent_voice=bool(tctx.sent_voice_in_turn),
                        sent_media=bool(tctx.sent_media_in_turn),
                        replied=bool(tctx.replied_in_turn),
                        sent_texts=bool(tctx.sent_texts_in_turn),
                        progress_art=bool(
                            tctx.progress_sent_in_turn
                            and ("generate_art" in ok_tool_names or "generate_sticker_set" in ok_tool_names)
                        ),
                    ),
                )
                used_model = res.get("model") or model
                if llm_rounds == 0:
                    self._spawn_bg(
                        self.diag.note_chat_model(wanted=model, used=used_model, alert_fn=self._send_owner_alert)
                    )
                # Pin working model after a fallback so subsequent steps in this turn reuse it & its prompt cache!
                if used_model and used_model != model:
                    model = used_model
                total_pt += res["prompt_tokens"]
                total_cat += res.get("cached_tokens", 0)
                total_ct += res["completion_tokens"]
                total_rt += int(res.get("reasoning_tokens") or 0)
                total_ms += res["latency_ms"]
                llm_rounds += 1

                tcalls = res.get("tool_calls") or []
                step_reasoning = str(res.get("reasoning") or "").strip()
                if step_reasoning:
                    reasoning_parts.append(f"[s{step + 1}] {step_reasoning[:900]}")
                emit_event(
                    "llm_call",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=turn_id,
                    ms=int(res["latency_ms"]),
                    max_str=2500,
                    data={
                        "step": step + 1,
                        "model": used_model,
                        "prompt_tokens": res["prompt_tokens"],
                        "cached_tokens": res.get("cached_tokens_opt") if res.get("cached_tokens_reported") else None,
                        "cached_tokens_reported": bool(res.get("cached_tokens_reported", False)),
                        "prefix_hash": tctx.ledger.prefix_hash,
                        "completion_tokens": res["completion_tokens"],
                        "finish_reason": str(res.get("finish_reason") or ""),
                        "tool_calls": [((tc.get("function") or {}).get("name", "")) for tc in tcalls],
                        "tool_calls_detail": [
                            {
                                "name": (tc.get("function") or {}).get("name", ""),
                                "args": str((tc.get("function") or {}).get("arguments", ""))[:400],
                            }
                            for tc in tcalls[:8]
                        ],
                        "content_len": len(res.get("content") or ""),
                        "draft_preview": (res.get("content") or "")[:600],
                        "reasoning_len": len(step_reasoning),
                        "reasoning_preview": step_reasoning[:1500],
                    },
                )
                if not tcalls or last_step:
                    draft_text = (res.get("content") or "").strip()
                    integ = (
                        self._text_integrity_issue(draft_text, trigger_text)
                        if (not tcalls and not last_step and integrity_retries < 1)
                        else ""
                    )
                    if integ:
                        integrity_retries += 1
                        emit_event(
                            "text_integrity_retry",
                            chat_id=chat_id, user_id=sender_id, msg_id=msg_id, turn_id=turn_id, ok=False,
                            data={"step": step + 1, "issue": integ, "draft_preview": draft_text[:180]},
                        )
                        messages.append(res.get("raw_message") or {"role": "assistant", "content": draft_text})
                        messages.append({"role": "user", "content": (
                            f"[ПРОВЕРКА ТЕКСТА]: в черновике битые символы ({integ}). Перепиши ту же реплику чистым русским текстом."
                        )})
                        continue
                    if tctx.updates and not last_step and await tctx.updates.poll(tctx):
                        continue
                    # v38.1: Direct permissive 18+ voice delivery pass when AI Appraisal or Slavik's own `shift_state`
                    # detects/activates live `horny_spark`/`lust`/`flirty` on a passive-tool conversational turn from a PG-13 primary model.
                    _eff_affect = tctx.affect_override or affect
                    _eff_spark_direct_voice = (
                        bool(chat.get("allow_nsfw", 0))
                        and _is_slavik_persona
                        and getattr(_eff_affect, "spark_live", False)
                        and not _eff_affect.stop
                        and trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous")
                        and not _eff_primary_now.strip().lower().startswith("custom/")
                        and not getattr(self, "_historical_shadow", False)
                    )
                    _spark_passive_tools = {
                        "send_sticker", "react_to_message", "delivery_target",
                        "shift_state", "style_consult",
                    }
                    _eff_turn_adv_mode = str(getattr(_eff_affect, "advisor_mode", "") or _helium_advisor_mode or "none").strip().lower()
                    if (
                        _eff_spark_direct_voice
                        and _eff_turn_adv_mode not in ("theory", "world")
                        and not tctx.used_factual_consult
                        and not tctx.started_bg_job_ids
                        and draft_text
                        and draft_text.strip() != "[SILENT]"
                        and len(draft_text) <= 480
                        and "```" not in draft_text
                        and "[expand]" not in draft_text
                        and "http://" not in draft_text
                        and "https://" not in draft_text
                        and not tctx.sent_media_in_turn
                        and not tctx.sent_voice_in_turn
                        and all(str(tn) in _spark_passive_tools for tn in tool_names)
                        and not str(used_model or model or "").strip().lower().startswith("custom/")
                        and (time.monotonic() - turn_t0) < (MAX_TURN_WALL_SEC - 10.0)
                    ):
                        from .style_coach import deliver_nsfw_spark_voice
                        _sv_t0 = time.monotonic()
                        _sv_res: dict[str, Any] = {"ok": False, "text": "", "model": "", "error": ""}
                        _sv_accepted = False
                        try:
                            _sv_res = await deliver_nsfw_spark_voice(
                                self.llm,
                                chat_id=chat_id,
                                chat_title=str(chat.get("title") or chat_id),
                                sender_name=sender_name,
                                trigger_text=trigger_text,
                                recent_msgs=recent,
                                terra_draft=draft_text,
                                affect_anchor=_eff_affect.anchor,
                                preferred_model=_sc_chat_override,
                                allow_nsfw=True,
                                allow_burst=(int(chat.get("max_burst_override") or 0) != 1),
                                is_dm=is_dm,
                                is_owner=eff_is_owner,
                                owner_id=int(self.settings.owner_id or 0),
                                reply_to_msg_id=int(reply_to_id or 0),
                                extra_reply_targets=extra_reply_targets,
                                timeout=11.0,
                            )
                            _sv_txt = str(_sv_res.get("text") or "").strip()
                            if _sv_res.get("ok") and _sv_txt and not self._text_integrity_issue(_sv_txt, trigger_text):
                                # Preserve inline [sticker:...]/[gif:...]/[react:...] tags Terra added if voice didn't include them
                                _inline_tags = re.findall(r"\[(?:sticker|gif|react(?:\s+#\d+)?)\s*:[^\]]+\]", draft_text, re.I)
                                for _tg in _inline_tags:
                                    if _tg not in _sv_txt:
                                        _sv_txt = f"{_sv_txt} {_tg}".strip()
                                draft_text = _sv_txt
                                _sv_accepted = True
                        except Exception as _sv_e:
                            log.debug("NSFW spark voice pass skipped: %s", _sv_e)
                        emit_event(
                            "nsfw_spark_voice",
                            chat_id=chat_id,
                            user_id=sender_id,
                            msg_id=msg_id,
                            turn_id=turn_id,
                            ms=int((time.monotonic() - _sv_t0) * 1000),
                            ok=_sv_accepted,
                            echo_info=False,
                            data={
                                "model": str(_sv_res.get("model") or ""),
                                "accepted": _sv_accepted,
                                "error": str(_sv_res.get("error") or "")[:120],
                            },
                        )
                    # GLM sees everything the tools found and directs the wording; Terra writes it once more.
                    if (
                        _sc_enabled and _is_slavik_persona and _sc_mode != "consult_only" and draft_text
                        and trigger_kind != "bot_callback_prompt"
                        and (time.monotonic() - turn_t0) < (MAX_TURN_WALL_SEC - 14.0)
                        and not should_skip_post_tool_style(draft_text, tool_names)
                        and str(await self.db.get_setting("style_post_tool_enabled", "0") or "0").strip() == "1"
                    ):
                        _pt0 = time.monotonic()
                        _pt: dict[str, Any] = {"decision": "keep", "draft": draft_text}
                        try:
                            _pt = await edit_draft(
                                self.llm, chat_id=chat_id, chat_title=str(chat.get("title") or chat_id),
                                sender_name=sender_name, trigger_text=trigger_text, recent_msgs=recent,
                                tool_evidence=[f"{s['tool']}: {s['out']}" for s in trace_steps
                                               if s.get("out") and s.get("tool") not in ("chat_update", "delivery_target")],
                                gpt_draft=draft_text, affect_card=_eff_affect.coach, model=_sc_mdl, intensity=_sc_int, custom_prompt=_sc_prm,
                                allow_nsfw=bool(chat.get("allow_nsfw", 0)), is_owner=eff_is_owner,
                                is_dm=is_dm,
                                owner_id=int(self.settings.owner_id or 0), timeout=9.0,
                            )
                            if _pt["decision"] == "rewrite":
                                res_pol = await self.llm.chat_complete(
                                    [*messages, {"role": "assistant", "content": draft_text},
                                     {"role": "user", "content": format_post_tool_director_note(_pt["suggestion"], intensity=_sc_int)}],
                                    model=model, tools=None, temperature=temp, reasoning_effort="low",
                                    max_tokens=3072, session_key=f"chat_{chat_id}", allow_empty=False,
                                )
                                total_pt += int(res_pol.get("prompt_tokens") or 0)
                                total_cat += int(res_pol.get("cached_tokens") or 0)
                                total_ct += int(res_pol.get("completion_tokens") or 0)
                                total_rt += int(res_pol.get("reasoning_tokens") or 0)
                                total_ms += int(res_pol.get("latency_ms") or 0)
                                llm_rounds += 1
                                pol_txt = (res_pol.get("content") or "").strip()
                                _pt["accepted"] = bool(polish_keeps_answer(draft_text, pol_txt)
                                                       and not self._text_integrity_issue(pol_txt, trigger_text))
                                if _pt["accepted"]:
                                    draft_text, res = pol_txt, res_pol
                        except Exception as _pt_e:
                            log.debug("Closing style pass skipped: %s", _pt_e)
                        flight.record("style.edit", dict(original=_pt["draft"], **_pt))
                        emit_event(
                            "style_coach_post_tool", chat_id=chat_id, user_id=sender_id, msg_id=msg_id, turn_id=turn_id,
                            ms=int((time.monotonic() - _pt0) * 1000), echo_info=False,
                            data={"decision": _pt["decision"], "accepted": _pt.get("accepted"), "tools": tool_names[-8:],
                                  "hint_preview": str(_pt.get("suggestion") or "")[:900]},
                        )
                    flight.record("answer.choice", dict(
                        silent=draft_text.strip() == "[SILENT]", length=len(draft_text),
                        queued=any(o.status == "queued" for o in tctx.ledger.outcomes),
                        progress=bool(tctx.progress_sent_in_turn),
                        sent_ids=list(tctx.sent_msg_ids_in_turn)))
                    final_text = draft_text
                    trace_steps.append({
                        "step": step + 1, "tool": "final_answer", "ms": res["latency_ms"],
                        "ok": bool(final_text or tctx.sent_media_in_turn or tctx.sent_texts_in_turn), "out_len": len(final_text),
                        "pt": int(res.get("prompt_tokens") or 0),
                        "cat": int(res.get("cached_tokens") or 0),
                        "ct": int(res.get("completion_tokens") or 0),
                        "rt": int(res.get("reasoning_tokens") or 0),
                    })
                    break

                turn.add_output(res)
                tctx.round_index = step
                tctx.native_vision_active = _use_native_vis and _model_supports_inline_images(used_model)
                messages.append(res["raw_message"])

                # Parse tool_calls and execute contiguous read-only runs in parallel (asyncio.gather) while
                # preserving exact tool_call_id response ordering and keeping mutating calls strictly sequential!
                prepared_calls: list[dict[str, Any]] = []
                for tc in tcalls:
                    fn = (tc.get("function") or {}).get("name", "")
                    raw_args = (tc.get("function") or {}).get("arguments", "{}")
                    parse_err = ""
                    parsed_args: dict[str, Any] = {}
                    try:
                        pa = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else (raw_args or {})
                        parsed_args = pa if isinstance(pa, dict) else {}
                    except json.JSONDecodeError as e:
                        parse_err = f"Ошибка: аргументы {fn} — невалидный JSON ({e.msg}). Повтори вызов с корректным JSON."
                    prepared_calls.append({
                        "tc": tc,
                        "fn": fn,
                        "raw_args": raw_args,
                        "parsed_args": parsed_args,
                        "parse_err": parse_err,
                        "read_only": (not parse_err) and ToolExecutor.is_read_only_call(fn, parsed_args),
                    })

                ro_sem = asyncio.Semaphore(6)

                async def _run_one_tc(
                    item: dict[str, Any], *, parallel_batch: int = 1, sem: Optional[asyncio.Semaphore] = None
                ) -> tuple[str, str, int, bool]:
                    if item["parse_err"]:
                        return item["parse_err"], item["parse_err"], 0, False
                    tc_t0 = time.monotonic()
                    sent_before = set(tctx.sent_msg_ids_in_turn)
                    item["parallel_batch"] = parallel_batch
                    base_to = 600.0 if item["fn"] == "video_director" else (420.0 if item["fn"] == "python_repl" else 150.0)
                    if item["fn"] == "toster_archive" and str((item.get("parsed_args") or {}).get("action") or "").lower() in ("mashup", "scan"):
                        base_to = 420.0      # words + build + ear check + send in one call; scan waits 240 s of its reading
                    rem_wall = MAX_TURN_WALL_SEC - (time.monotonic() - turn_t0)
                    _tc_to = max(8.0, min(base_to, rem_wall + 12.0))
                    raw_val = ""
                    finding = None
                    tc_ok = False
                    try:
                        if sem is not None:
                            async with sem:
                                outcome = await asyncio.wait_for(
                                    executor.execute_outcome(item["fn"], item["parsed_args"], call_id=item["tc"]["id"]), timeout=_tc_to
                                )
                        else:
                            outcome = await asyncio.wait_for(
                                executor.execute_outcome(item["fn"], item["parsed_args"], call_id=item["tc"]["id"]), timeout=_tc_to
                            )
                        out_val, raw_val, tc_ok = outcome.display_out, outcome.raw_out, outcome.ok
                        item["observations"] = outcome.observations
                        item["status"] = outcome.status
                        item["effects"] = dict(outcome.side_effects or {})
                        finding = outcome.side_effects.get("finding")
                        if not item.get("read_only"):
                            item["sent_ids"] = sorted(set(tctx.sent_msg_ids_in_turn) - sent_before)
                            _fn_dst = str(item.get("fn") or "")
                            _pa_dst = item.get("parsed_args") if isinstance(item.get("parsed_args"), dict) else {}
                            if _fn_dst == "reply_to_message":
                                _exp_rep = outcome.side_effects.get("reply_parent") or _pa_dst.get("message_id")
                                _exp_rep = int(_exp_rep) if str(_exp_rep).isdigit() else None
                            elif _fn_dst == "forward_messages":
                                _exp_rep = None
                            elif _fn_dst in ("click_bot_button", "chat_update", "telegram_poll", "send_dice"):
                                # These tools intentionally do not pin to trigger_msg_id (still audit topic & chat!)
                                _exp_rep = None
                            elif "reply_to_msg_id" in _pa_dst:
                                _raw_rt = _pa_dst.get("reply_to_msg_id")
                                _exp_rep = int(_raw_rt) if str(_raw_rt or "").isdigit() and int(_raw_rt) > 0 else None
                            else:
                                _exp_rep = tctx.delivery_reply
                            _exp_top = outcome.side_effects.get("target_topic_id") if _fn_dst in ("forward_messages", "reply_to_message") else tctx.delivery_topic
                            item["destination"] = {"topic": int(_exp_top or 0) if _exp_top is not None else tctx.delivery_topic, "reply": _exp_rep}
                        out_val = str(out_val)
                        raw_val = str(raw_val or out_val)
                        if tc_ok and hasattr(self, "meme_tracker"):
                            _fn_m = str(item.get("fn") or "")
                            _pa_m = item.get("parsed_args") or {}
                            if _fn_m == "send_saved_media" or (_fn_m == "media_vault" and str(_pa_m.get("action") or "").lower() == "send"):
                                _sent_mid_v = int(_pa_m.get("media_id") or 0)
                                if _sent_mid_v > 0:
                                    self.meme_tracker.record_use(chat_id, f"vault:{_sent_mid_v}")
                    except asyncio.TimeoutError:
                        item["status"] = "failed" if item.get("read_only") else "uncertain"
                        out_val = f"Ошибка инструмента {item['fn']}: превышен таймаут выполнения ({int(_tc_to)}с)."
                        if item["fn"] == "python_repl":
                            _get_env_st = getattr(self.sandbox, "get_env_status_text", None)
                            if callable(_get_env_st):
                                try:
                                    _env_after = _get_env_st(chat_id, is_owner=eff_is_owner, max_turn_sec=MAX_TURN_WALL_SEC)
                                    out_val += f"\n[СРЕДА КОНТЕЙНЕРА: ⚠️ контейнер перезапущен (переменные RAM сброшены, файлы /workspace сохранены) | {_env_after}]"
                                except Exception:
                                    pass
                        raw_val = out_val
                        tc_ok = False
                    except Exception as te:
                        log.warning("Tool %s unexpected crash: %s", item["fn"], te)
                        out_val = f"Ошибка инструмента {item['fn']}: {type(te).__name__}: {str(te)[:200]}"
                        raw_val = out_val
                        tc_ok = False
                    dur_ms = int((time.monotonic() - tc_t0) * 1000)
                    status = item.get("status", "failed")
                    from .search_notebook import RESEARCH_TOOLS, research_step
                    if live_direct and item["fn"] in RESEARCH_TOOLS and not getattr(self, "_historical_shadow", False):
                        try:
                            info = await research_step(tctx, item["fn"], item["parsed_args"], raw_val, status, finding=finding)
                            out_val += "\n[" + info + "]"
                        except Exception as err:
                            log.debug("Research unavailable: %s", type(err).__name__)
                    flight.record("tool." + item["fn"], dict(step=step+1, args=item["parsed_args"], status=status,
                                    sent_ids=item.get("sent_ids", []), destination=item.get("destination"),
                                    raw=raw_val, visible=out_val, parallel=parallel_batch), ms=dur_ms, ok=tc_ok)
                    emit_event(
                        "tool_exec",
                        chat_id=chat_id,
                        user_id=sender_id,
                        msg_id=msg_id,
                        turn_id=turn_id,
                        ok=tc_ok,
                        ms=dur_ms,
                        max_str=2500,
                        state={
                            "sent_media": tctx.sent_media_in_turn,
                            "sent_voice": tctx.sent_voice_in_turn,
                            "sent_texts_cnt": len(tctx.sent_texts_in_turn),
                            "replied_in_turn": tctx.replied_in_turn,
                            "replied_to_other": tctx.replied_to_other_in_turn,
                            "parallel_batch": parallel_batch,
                            "verified_msg_ids_cnt": len(tctx.verified_msg_ids),
                        },
                        data={
                            "step": step + 1,
                            "tool": item["fn"],
                            "args": item["parsed_args"],
                            "out_len": len(out_val),
                            "raw_len": len(raw_val),
                            "out_preview": out_val[:2000],
                        },
                    )
                    return out_val, raw_val, dur_ms, tc_ok

                # Priority-execute Slavik's explicit chat_update FIRST so the user sees immediate feedback before slow tools block!
                # Preserve exact tool_call_id response order in executed_results.
                # Pure AI agency: Slavik decides himself via chat_update when to narrate progress vs stay quiet (no blind watchdog).
                _result_by_idx: dict[int, tuple[dict[str, Any], str, str, int, bool]] = {}

                step_tools_start = time.monotonic()
                for _ci, _cit in enumerate(prepared_calls):
                    if _cit["fn"] == "chat_update":
                        out_s, raw_s, dur_ms, tc_ok = await _run_one_tc(_cit, parallel_batch=1)
                        _result_by_idx[_ci] = (_cit, out_s, raw_s, dur_ms, tc_ok)

                # Continuous Telegram typing pulse while remaining tools execute (started AFTER priority chat_update).
                _has_remaining_work = len(_result_by_idx) < len(prepared_calls)
                _stop_step_bg = asyncio.Event()

                async def _typing_pulse() -> None:
                    while not _stop_step_bg.is_set():
                        try:
                            if self.client and self.connected:
                                async with self.client.action(chat_id, "typing"):
                                    try:
                                        await asyncio.wait_for(_stop_step_bg.wait(), timeout=4.2)
                                    except asyncio.TimeoutError:
                                        pass
                            else:
                                break
                        except Exception:
                            break

                _bg_typing_task = (
                    asyncio.create_task(_typing_pulse())
                    if (self.client and self.connected and _has_remaining_work)
                    else None
                )

                try:
                    idx_p = 0
                    while idx_p < len(prepared_calls):
                        if idx_p in _result_by_idx:
                            idx_p += 1
                            continue
                        if prepared_calls[idx_p]["read_only"]:
                            # Gather contiguous read-only calls, skipping already-executed priority chat_update slots!
                            batch_idxs: list[int] = []
                            j = idx_p
                            while j < len(prepared_calls):
                                if j in _result_by_idx:
                                    j += 1
                                    continue
                                if prepared_calls[j]["read_only"]:
                                    batch_idxs.append(j)
                                    j += 1
                                else:
                                    break
                            batch = [prepared_calls[k] for k in batch_idxs]
                            if len(batch) >= 2:
                                uniq_items: list[dict[str, Any]] = []
                                key_to_uidx: dict[str, int] = {}
                                batch_map: list[int] = []
                                for it in batch:
                                    try:
                                        bkey = f"{it['fn']}:{json.dumps(it['parsed_args'], ensure_ascii=False, sort_keys=True, default=str)}"
                                    except Exception:
                                        bkey = f"{it['fn']}:{it['parsed_args']!r}"
                                    if bkey not in key_to_uidx:
                                        key_to_uidx[bkey] = len(uniq_items)
                                        uniq_items.append(it)
                                    batch_map.append(key_to_uidx[bkey])
                                raw_uniq = await asyncio.gather(
                                    *(_run_one_tc(it, parallel_batch=len(uniq_items), sem=ro_sem) for it in uniq_items),
                                    return_exceptions=True,
                                )
                                for orig_i, it, uidx in zip(batch_idxs, batch, batch_map):
                                    res_item = raw_uniq[uidx]
                                    if isinstance(res_item, BaseException):
                                        out_s = f"Ошибка инструмента {it['fn']}: {type(res_item).__name__}: {str(res_item)[:180]}"
                                        _result_by_idx[orig_i] = (it, out_s, out_s, 0, False)
                                    else:
                                        out_s, raw_s, dur_ms, tc_ok = res_item
                                        _result_by_idx[orig_i] = (it, out_s, raw_s, dur_ms, tc_ok)
                            else:
                                out_s, raw_s, dur_ms, tc_ok = await _run_one_tc(batch[0], parallel_batch=1)
                                _result_by_idx[batch_idxs[0]] = (batch[0], out_s, raw_s, dur_ms, tc_ok)
                            idx_p = j
                        else:
                            out_s, raw_s, dur_ms, tc_ok = await _run_one_tc(prepared_calls[idx_p], parallel_batch=1)
                            _result_by_idx[idx_p] = (prepared_calls[idx_p], out_s, raw_s, dur_ms, tc_ok)
                            idx_p += 1
                finally:
                    _stop_step_bg.set()
                    if _bg_typing_task is not None:
                        _bg_typing_task.cancel()
                        try:
                            await _bg_typing_task
                        except (asyncio.CancelledError, Exception):
                            pass

                total_tools_ms += int((time.monotonic() - step_tools_start) * 1000)
                executed_results: list[tuple[dict[str, Any], str, str, int, bool]] = [
                    _result_by_idx[k] for k in range(len(prepared_calls))
                ]

                step_tools_run: list[str] = []
                for idx_res, (item, out_s, raw_s, dur_ms, tc_ok) in enumerate(executed_results):
                    tc = item["tc"]
                    fn = item["fn"]
                    step_tools_run.append(fn)
                    raw_args = item["raw_args"]
                    if "уже выполнен в этом ходе" in out_s:
                        consec_dups += 1
                    else:
                        consec_dups = 0
                    tool_names.append(fn)
                    if tc_ok:
                        ok_tool_names.add(fn)
                    else:
                        tool_errors_count += 1
                    tsig = normalize_tool_signature(fn, item.get("parsed_args") if isinstance(item.get("parsed_args"), dict) else raw_args)
                    # Browser refs, polling background tasks, and repeating in-progress archive scans change state on identical args.
                    _is_archive_scan_poll = (
                        fn == "toster_archive"
                        and str((item.get("parsed_args") or {}).get("action") or "").strip().lower() == "scan"
                    )
                    is_dup_call = (
                        fn not in ("browser", "browser_agent", "background_task", "project_control", "analysis_job")
                        and not _is_archive_scan_poll
                        and tsig in seen_tool_sigs
                    )
                    if is_dup_call:
                        duplicate_tool_calls += 1
                    else:
                        seen_tool_sigs.add(tsig)
                    if fn == "python_repl":
                        _sb_fx = (item.get("effects") or {}).get("sandbox_timing") if isinstance(item.get("effects"), dict) else None
                        if isinstance(_sb_fx, dict):
                            sandbox_boot_ms_total += max(0, int(_sb_fx.get("boot_ms") or 0))
                        py_code = str((item.get("parsed_args") or {}).get("code") or "")
                        if py_code.strip():
                            python_runs.append({
                                "code": py_code[:4000],
                                "ok": tc_ok,
                                "out_preview": out_s[:400],
                            })
                    clean_out_tr = re.sub(r"⟦[^⟧]*⟧\s*", "", out_s or "").replace("\n", " ").strip()[:350]
                    trace_steps.append({
                        "step": step + 1,
                        "tool": fn,
                        "args": str(raw_args)[:600],
                        "args_obj": item.get("parsed_args") if isinstance(item.get("parsed_args"), dict) else {},
                        "out": clean_out_tr,
                        "ms": dur_ms,
                        "ok": tc_ok,
                        "status": item.get("status", "failed"),
                        "dup": is_dup_call,
                        "parallel_batch": item.get("parallel_batch", 1),
                        "sent_ids": item.get("sent_ids", []),
                        "operation_id": item["tc"].get("id", ""),
                        "default_destination": item.get("destination"),
                        "out_len": len(out_s),
                        "round_pt": int(res.get("prompt_tokens") or 0),
                        "round_ct": int(res.get("completion_tokens") or 0),
                    })
                    msg_idx = len(messages)
                    store_full = raw_s if len(raw_s) >= len(out_s) else out_s
                    rk_here = ""
                    if len(store_full) > 2000 and fn != "get_tool_result":
                        rk_here = f"res#{len(tctx.tool_results) + 1}"
                        tctx.tool_results[rk_here] = store_full
                        tctx.ledger.res_handles[rk_here] = fn
                        flight.record("tool_result", dict(handle=rk_here, tool=fn, length=len(store_full)))
                        tool_msg_handles[msg_idx] = rk_here
                    if ToolExecutor.is_read_only_call(fn, item.get("parsed_args") if isinstance(item.get("parsed_args"), dict) else None):
                        tctx.bg_turn_findings.append({
                            "tool": fn,
                            "args": str(raw_args)[:280],
                            "ok": bool(tc_ok),
                            "handle": rk_here,
                            "content": store_full[:6000],
                            "full_len": len(store_full),
                        })
                    if idx_res == len(executed_results) - 1:
                        _elapsed_turn = time.monotonic() - turn_t0
                        _rem_turn = MAX_TURN_WALL_SEC - _elapsed_turn
                        _meta_suffix, progress_nudged, budget_time_nudged = self._build_step_turn_meta(
                            step=step,
                            step_tools=step_tools_run,
                            elapsed_sec=_elapsed_turn,
                            remaining_sec=_rem_turn,
                            allow_progress_updates=bool(int(chat.get("allow_progress_updates", 1))),
                            progress_sent=tctx.progress_sent_in_turn,
                            sent_media=tctx.sent_media_in_turn,
                            sent_texts=bool(tctx.sent_texts_in_turn),
                            progress_nudged=progress_nudged,
                            budget_time_nudged=budget_time_nudged,
                        )
                        if _meta_suffix:
                            out_s = out_s + _meta_suffix
                        # Pure factual TurnLedger delivery state (zero imperative instructions in tool outputs)
                        _dlv_all = sorted(set(int(x) for x in (tctx.sent_msg_ids_in_turn or ()) if int(x or 0) > 0))
                        if item.get("sent_ids") and fn != "chat_update":
                            out_s += (
                                "\n[TurnLedger: в этом ходе уже доставлены в чат сообщения "
                                + str(_dlv_all or item["sent_ids"])
                                + "; повторная отправка того же содержания не требуется]"
                            )
                        elif item.get("status") == "queued":
                            out_s += "\n[TurnLedger: фоновая операция принята в очередь]"
                        _search_calls_so_far = sum(
                            1 for st_s in trace_steps
                            if str(st_s.get("tool") or "") in ("web_search", "web_image_search", "web_research", "chat_search", "chat_ant_search", "hybrid_search")
                        )
                        if _search_calls_so_far == 4 and _elapsed_turn >= 35.0:
                            out_s += f"\n[поиск: вызовов={_search_calls_so_far}, прошло {int(_elapsed_turn)}с]"
                    turn.add_tool(tc["id"], step, item.get("observations", ()))
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out_s})
                # v4.9+: No robotic auto_heartbeat — Slavik writes live chat_update himself in his own voice.
            self.diag.record_ok()
        except Exception as e:
            err_txt = str(e)[:300]
            log.warning("Reply generation failed chat=%s: %s", chat_id, e)
            await self.diag.record_llm_error(err_txt, alert_fn=self._send_owner_alert)
        finally:
            turn.close()
            if _helium_advisor_task is not None and not _helium_advisor_task.done() and not tctx.advisor_handed_off:
                _helium_advisor_task.cancel()
                try:
                    await _helium_advisor_task
                except BaseException:
                    pass
            if _sc_bg_task is not None:
                if not _sc_bg_task.done():
                    _sc_bg_task.cancel()
                try:
                    style_coach_res = await _sc_bg_task
                except asyncio.CancelledError:
                    _late_ms = int((time.monotonic() - _sc_started_t0) * 1000) if _sc_started_t0 > 0 else 0
                    style_coach_res = {
                        "ok": False,
                        "error_kind": "late_cancelled",
                        "latency_ms": _late_ms,
                        "model": _sc_mdl,
                        "intensity": _sc_int,
                    }
                except Exception as exc:
                    _err_ms = int((time.monotonic() - _sc_started_t0) * 1000) if _sc_started_t0 > 0 else 0
                    style_coach_res = {
                        "ok": False,
                        "error_kind": "error",
                        "error": type(exc).__name__,
                        "latency_ms": _err_ms,
                    }
            _sc_generated = bool(style_coach_res.get("ok") and style_coach_res.get("hint"))
            _sc_kind = str(style_coach_res.get("error_kind") or "")
            if _sc_kind in ("ok", "skip_coach", "empty_hint"):
                self._on_helper_state("director", True)
            elif _sc_kind in ("rate_limit_429", "http_error", "timeout", "error"):
                self._on_helper_state("director", False, str(style_coach_res.get("error") or ""))
            if _sc_bg_task is not None or style_coach_res.get("error_kind"):
                skipped = bool(style_coach_res.get("skipped"))
                missed = _sc_generated and not _sc_delivery_stage
                emit_event(
                    "style_coach", chat_id=chat_id, user_id=sender_id, msg_id=msg_id, turn_id=turn_id,
                    ms=int(style_coach_res.get("latency_ms") or 0), ok=bool(_sc_delivery_stage or skipped),
                    echo_info=False, data={
                        "model": style_coach_res.get("model") or _sc_mdl,
                        "requested_model": _sc_mdl,
                        "fallback_used": bool(style_coach_res.get("fallback_used", False)),
                        "primary_error": str(style_coach_res.get("primary_error") or "")[:140],
                        "intensity": style_coach_res.get("intensity") or _sc_int,
                        "error": style_coach_res.get("error") or ("missed_step1_window" if missed else ""),
                        "error_kind": "missed_step1" if missed else style_coach_res.get("error_kind", ""),
                        "skipped": skipped, "generated": _sc_generated, "delivered": bool(_sc_delivery_stage),
                        "delivery_stage": _sc_delivery_stage or ("finished_after_step1" if missed else
                            ("step1_skip" if skipped else "failed")),
                        "context_chars": _sc_ctx_chars, "profile": "peak8",
                        "hint_preview": str(style_coach_res.get("hint") or "")[:1200],
                    },
                )

        if tctx.turn_album is not None:
            # Turn is over: no more pictures will join, the album leaves as soon as its arts are ready.
            self._spawn_bg(tctx.turn_album.seal())

        delivery_thread = tctx.delivery_topic
        if tctx.destination_error:
            # The model can explain a failed address selection in the source conversation.
            delivery_thread = thread_id
            tctx.target = None
        if tctx.target:
            reply_anchor = tctx.delivery_reply
            # Explicit destination wins over stale quote tags generated from source history.
            final_text = strip_quote_tags(final_text)
        final_text = self._clean_final_text(final_text, trigger_text=trigger_text)
        from .tool_domains.batch_helpers import extract_inline_reactions, extract_inline_stickers
        final_text, inline_reacts = extract_inline_reactions(final_text, int(reply_anchor or msg_id or 0))
        final_text, inline_media_tags = extract_inline_stickers(final_text)
        has_inline_media = bool(not tctx.destination_error and inline_media_tags and bool((tctx.chat or chat).get("allow_stickers", 1)) and self.client is not None)
        _ir_known_ids = {int(msg_id or 0)} | set(series_ids) | {int(m.get("msg_id") or 0) for m in (recent or []) if m.get("msg_id")} | set(tctx.verified_msg_ids)
        if reply_to_id and int(reply_to_id) > 0:
            _ir_known_ids.add(int(reply_to_id))
        _ir_max_id = max(_ir_known_ids, default=int(msg_id or 0))
        sent_inline_reaction = False
        if inline_reacts and bool((tctx.chat or chat).get("allow_reactions", 1)) and self.client is not None:
            for _ir_mid, _ir_em in inline_reacts[:2]:
                if _ir_mid <= 0 or (_ir_max_id > 0 and _ir_mid > _ir_max_id):
                    continue
                _this_ir_ok = False
                _ir_is_remove = (_ir_em == "")
                try:
                    _rx_payload = [] if _ir_is_remove else [ReactionEmoji(emoticon=_ir_em)]
                    await self.sender.run_action_safe(
                        chat_id,
                        lambda m_i=_ir_mid, p_i=_rx_payload: self.client(
                            SendReactionRequest(peer=chat_id, msg_id=m_i, reaction=p_i)
                        ),
                        remember_own=False,
                    )
                    _this_ir_ok = True
                except Exception as ir_err:
                    if (not _ir_is_remove) and "REACTION_INVALID" in str(ir_err).upper() and _ir_em != "👍":
                        try:
                            _ir_em = "👍"
                            await self.sender.run_action_safe(
                                chat_id,
                                lambda m_i=_ir_mid: self.client(
                                    SendReactionRequest(peer=chat_id, msg_id=m_i, reaction=[ReactionEmoji(emoticon="👍")])
                                ),
                                remember_own=False,
                            )
                            _this_ir_ok = True
                        except Exception:
                            pass
                if _this_ir_ok:
                    sent_inline_reaction = True
                    trace_steps.append({
                        "step": len(trace_steps) + 1,
                        "tool": "inline_react",
                        "args": f"#{_ir_mid} {'remove' if _ir_is_remove else _ir_em}",
                        "out": "OK",
                        "ms": 0,
                        "ok": True,
                    })
                    if _ir_is_remove:
                        emit_event("reaction_removed", chat_id=chat_id, user_id=sender_id, msg_id=_ir_mid, turn_id=turn_id, data={"inline": True})
                        if hasattr(self.db, "remove_bot_reaction"):
                            try:
                                await self.db.remove_bot_reaction(chat_id=chat_id, msg_id=_ir_mid)
                            except Exception:
                                pass
                    else:
                        emit_event("reaction_sent", chat_id=chat_id, user_id=sender_id, msg_id=_ir_mid, turn_id=turn_id, data={"emoji": _ir_em, "inline": True})
                        if hasattr(self.db, "upsert_message_reactions"):
                            try:
                                me_uid_ir = int(getattr(self.me, "id", 0) or 0)
                                await self.db.upsert_message_reactions(
                                    chat_id=chat_id,
                                    msg_id=_ir_mid,
                                    peers=[{"uid": me_uid_ir, "name": self.settings.bot_name, "emoji": _ir_em, "is_bot_self": True}],
                                )
                            except Exception:
                                pass
        # The same text already sent by a tool in this turn must not go out twice. Only an exact repeat counts:
        # whether a similar line is worth saying is Slavik's own decision.
        if final_text and tctx.sent_texts_in_turn:
            if self._is_duplicate_of_sent(final_text, tctx.sent_texts_in_turn):
                suppressed_reason = "duplicate_of_tool_sent"
                log.info("Suppressed an exact repeat of an already sent text chat=%s: %r", chat_id, final_text[:90])
                emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:140]})
                final_text = ""
        if final_text and tctx.progress_texts_in_turn and self._is_duplicate_of_sent(final_text, tctx.progress_texts_in_turn):
            suppressed_reason = "duplicate_of_progress"
            emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:140]})
            final_text = ""
        if final_text and (tctx.sent_media_in_turn or tctx.sent_voice_in_turn) and self._is_leaked_media_history_echo(final_text):
            suppressed_reason = "leaked_media_echo"
            log.info("Suppressed leaked media history echo after tool delivery chat=%s: %r", chat_id, final_text[:120])
            emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:160]})
            final_text = ""
        # Silence, a reaction, a sticker or a message sent by a tool IS his answer. The code asks once more only when
        # nothing at all came out: an empty or broken reply to a person who was waiting for one.
        _unasked = trigger_kind in ("context_ai", "spontaneous", "bot_callback_prompt")

        def _already_answered() -> bool:
            return bool(
                sent_inline_reaction
                or inline_reacts
                or has_inline_media
                or tctx.clicked_bot_button_in_turn
                or tctx.ledger.has_reaction()
                or tctx.sent_media_in_turn
                or tctx.sent_voice_in_turn
                or tctx.sent_texts_in_turn
                or tctx.replied_in_turn
                or (tctx.progress_sent_in_turn and ("generate_art" in ok_tool_names or "generate_sticker_set" in ok_tool_names))
            )

        retry_err_detail = ""

        async def _answer_again(note: str) -> str:
            """One more call in the same context after a technical failure; [SILENT], a reaction or a sticker are fine too."""
            nonlocal total_pt, total_cat, total_ct, total_ms, inline_reacts, inline_media_tags, has_inline_media, sent_inline_reaction, retry_err_detail
            # After an exception the loop may have stopped on unanswered tool calls: go back to the clean start of the turn.
            msgs = list(base_messages if err_txt else messages)
            if msgs and msgs[-1].get("role") == "user" and isinstance(msgs[-1].get("content"), str):
                msgs[-1] = {"role": "user", "content": msgs[-1]["content"] + "\n\n" + note}
            else:
                msgs.append({"role": "user", "content": note})
            try:
                res_fix = await self.llm.chat_complete(
                    msgs, model=model, tools=None, temperature=temp, reasoning_effort="low", max_tokens=3072,
                    session_key=f"chat_{chat_id}", allow_empty=True,
                )
            except Exception as e_fix:
                retry_err_detail = f"empty_reply_retry:{type(e_fix).__name__}:{str(e_fix)[:140]}"
                log.warning("Second try after an empty reply failed chat=%s: %s", chat_id, e_fix)
                return ""
            total_pt += int(res_fix.get("prompt_tokens") or 0)
            total_cat += int(res_fix.get("cached_tokens") or 0)
            total_ct += int(res_fix.get("completion_tokens") or 0)
            total_ms += int(res_fix.get("latency_ms") or 0)
            raw_fix = str(res_fix.get("content") or "")
            txt = self._clean_final_text(raw_fix, trigger_text=trigger_text)
            txt, fix_reacts = extract_inline_reactions(txt, int(msg_id or 0))
            txt, fix_media = extract_inline_stickers(txt)
            if fix_media and not inline_media_tags:
                inline_media_tags = fix_media
                has_inline_media = bool(bool((tctx.chat or chat).get("allow_stickers", 1)) and self.client is not None)
            if fix_reacts and bool(chat.get("allow_reactions", 1)) and self.client is not None:
                inline_reacts = fix_reacts
                for fr_mid, fr_em in fix_reacts[:2]:
                    try:
                        _is_rm = (fr_em == "") or (fr_em == "__remove__")
                        await executor.execute(
                            "react_to_message",
                            {"message_id": fr_mid, "emoji": ("" if _is_rm else fr_em), "remove": _is_rm},
                        )
                        sent_inline_reaction = True
                    except Exception:
                        pass
            return txt

        if not final_text and not _already_answered() and not _unasked:
            emit_event(
                "empty_reply_retry", chat_id=chat_id, user_id=sender_id, msg_id=msg_id, turn_id=turn_id, ok=False,
                data={"error": err_txt[:160], "ok_tools": sorted(ok_tool_names)},
            )
            final_text = await _answer_again(
                (
                    f"[СБОЙ]: твой ход оборвался из-за технической ошибки ({err_txt[:120]}), в чат ничего не ушло. "
                    if err_txt
                    else "[СБОЙ]: твой ответ пришёл пустым, в чат ничего не ушло. "
                )
                + (f"Инструменты уже отработали: {', '.join(sorted(ok_tool_names)[:8])}. " if ok_tool_names else "")
                + f"Ответь на сообщение #{msg_id} («{clean_trig[:140]}») сейчас, своими словами и без инструментов: "
                "текстом, реакцией, стикером или `[SILENT]`. Чего не сделал, того не обещай."
            )
            if not final_text and not _already_answered():
                suppressed_reason = "empty_reply"
                if not err_txt:
                    err_txt = retry_err_detail or f"empty_reply_after_retry({used_model or model})"
                emit_event(
                    "outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, ok=False,
                    data={"reason": suppressed_reason, "trigger_kind": trigger_kind, "error": err_txt[:160]},
                )
        _is_silent_opt_out = False
        if _is_silent_token(final_text):
            # Never leak the literal tag into the chat
            final_text = ""
            if not _already_answered():
                _is_silent_opt_out = True
                suppressed_reason = "silent_opt_out"
                log.info("Slavik chose silence (%s) chat=%s trig=#%s", trigger_kind, chat_id, msg_id)
                emit_event(
                    "outbound_suppressed",
                    chat_id=chat_id,
                    msg_id=msg_id,
                    turn_id=turn_id,
                    data={"reason": suppressed_reason, "trigger_kind": trigger_kind, "decision_score": decision_score},
                )
                if hasattr(self.db, "log_chat_feedback"):
                    self._spawn_bg(
                        self.db.log_chat_feedback(
                            chat_id=chat_id,
                            turn_id=turn_id,
                            trigger_kind=trigger_kind,
                            bot_msg_id=0,
                            actor_user_id=int(sender_id or 0),
                            actor_name=sender_name,
                            feedback_kind="silent_opt_out",
                            sentiment="neutral",
                            preview=clean_trig[:200],
                            meta={"decision_score": decision_score},
                        )
                    )
        if final_text:
            # Re-read fresh chat config in case manage_self_settings changed allow_tg_links/typos mid-turn!
            cur_chat = tctx.chat or chat
            quote_lookup = {int(m["msg_id"]): (m.get("text") or "") for m in recent if m.get("msg_id")}
            quote_lookup[int(msg_id)] = trigger_text or quote_lookup.get(int(msg_id), "")
            for _ser_r in series_rows:
                quote_lookup[int(_ser_r["msg_id"])] = str(_ser_r.get("text") or "")
            if tgt_for_recall and tgt_for_recall.get("msg_id"):
                quote_lookup[int(tgt_for_recall["msg_id"])] = tgt_for_recall.get("text") or ""
            chat_un = str(cur_chat.get("username") or "")
            allow_links = bool(cur_chat.get("allow_tg_links", 1))

            # Layer 3 + Layer 4 message-link verification: never render broken/future/deleted #msg_id links!
            turn_verified_ids: set[int] = set(tctx.verified_msg_ids)
            if int(msg_id or 0) > 0:
                turn_verified_ids.add(int(msg_id))
            if reply_to_id and int(reply_to_id) > 0:
                turn_verified_ids.add(int(reply_to_id))
            db_known_ids: set[int] = {int(m["msg_id"]) for m in recent if m.get("msg_id")}
            db_known_ids.update(int(k) for k in (extra_reply_targets or {}).keys() if int(k or 0) > 0)
            max_known_id = max(turn_verified_ids | db_known_ids, default=int(msg_id or 0))

            # Minimal safety guard on inline [reply #id] & [quote #id: ...]: block self-reply, impossible IDs, and ignored targets!
            async def _is_ignored_msg_target(tid: int, row_hint: Optional[dict[str, Any]]) -> bool:
                if eff_is_owner or tid <= 0 or not hasattr(self.db, "is_user_ignored"):
                    return False
                r_ig = row_hint
                if r_ig is None:
                    r_ig = await self.db.get_message_by_id(chat_id, tid)
                ig_uid = int((r_ig or {}).get("sender_id") or 0)
                ig_un = str((r_ig or {}).get("sender_username") or "")
                if r_ig is None and self.client is not None:
                    try:
                        lm = await self.client.get_messages(chat_id, ids=tid)
                        if isinstance(lm, list):
                            lm = lm[0] if lm else None
                        if lm is not None:
                            ig_uid = int(getattr(lm, "sender_id", 0) or 0)
                            ig_un = str(getattr(getattr(lm, "sender", None), "username", "") or "")
                    except Exception:
                        pass
                return bool((ig_uid or ig_un) and await self.db.is_user_ignored(ig_uid, ig_un))

            _m_ro = re.match(r"^\s*\[\s*reply\s*#?\s*(\d+)\s*\]\s*", final_text, flags=re.I)
            if _m_ro:
                _ro_id = int(_m_ro.group(1))
                _ro_row = next((m for m in recent if int(m.get("msg_id") or 0) == _ro_id), None)
                if _ro_row is None and _ro_id != int(msg_id) and _ro_id > 0:
                    _ro_row = await self.db.get_message_by_id(chat_id, _ro_id)
                _is_self_or_impossible = bool(
                    _ro_id <= 0
                    or (max_known_id > 0 and _ro_id > max_known_id)
                    or (_ro_row and _ro_row.get("is_bot"))
                    or await _is_ignored_msg_target(_ro_id, _ro_row)
                )
                if _is_self_or_impossible:
                    log.info("Stripped invalid/ignored inline [reply #%s] chat=%s trig=#%s", _ro_id, chat_id, msg_id)
                    final_text = final_text[_m_ro.end() :].lstrip()
            for _qm in list(re.finditer(r"\[\s*quote\s+#?(\d+)\s*:[^\]]*\]", final_text, flags=re.I)):
                _q_tid = int(_qm.group(1))
                _q_row = next((m for m in recent if int(m.get("msg_id") or 0) == _q_tid), None)
                if await _is_ignored_msg_target(_q_tid, _q_row):
                    log.info("Stripped ignored inline [quote #%s] chat=%s trig=#%s", _q_tid, chat_id, msg_id)
                    final_text = final_text.replace(_qm.group(0), "", 1).strip()

            cand_link_ids = extract_candidate_msg_ids(final_text, chat_id=chat_id, chat_username=chat_un)
            valid_link_ids: set[int] = set(turn_verified_ids)
            # v11.1 P2-7: Track each cited message's true forum topic ID so cross-topic links never get current reply's thread_id
            msg_thread_map: dict[int, int] = {}
            if cand_link_ids:
                for _rm in recent:
                    _rmid = int(_rm.get("msg_id") or 0)
                    if _rmid > 0:
                        msg_thread_map[_rmid] = int(_rm.get("thread_id") or 0)
                if msg_id > 0:
                    msg_thread_map[int(msg_id)] = int(thread_id or 0)
                _missing_tids = [int(m_i) for m_i in cand_link_ids if int(m_i) not in msg_thread_map and int(m_i) > 0]
                if _missing_tids:
                    try:
                        _tid_rows = await self.db.get_messages_by_ids(chat_id, _missing_tids[:40])
                        for _mid_k, _row_v in _tid_rows.items():
                            msg_thread_map[int(_mid_k)] = int(_row_v.get("thread_id") or 0)
                    except Exception:
                        pass
                future_bad = [cid_m for cid_m in sorted(cand_link_ids) if cid_m <= 0 or (max_known_id > 0 and cid_m > max_known_id)]
                suspect_ids = [
                    cid_m for cid_m in sorted(cand_link_ids)
                    if cid_m not in valid_link_ids and 1 <= cid_m and (max_known_id <= 0 or cid_m <= max_known_id)
                ][:25]
                deleted_or_missing: list[int] = []
                if suspect_ids:
                    if self.client is not None and hasattr(self.client, "get_messages"):
                        try:
                            fetched_m = await asyncio.wait_for(
                                self.client.get_messages(chat_id, ids=suspect_ids), timeout=4.0
                            )
                            if not isinstance(fetched_m, list):
                                fetched_m = [fetched_m]
                            found_here: set[int] = set()
                            for sid_chk, m_obj in zip(suspect_ids, fetched_m):
                                if m_obj is not None and getattr(m_obj, "id", None):
                                    found_here.add(int(m_obj.id))
                                    valid_link_ids.add(int(m_obj.id))
                                    msg_thread_map[int(m_obj.id)] = self._extract_thread_id(m_obj)
                                else:
                                    deleted_or_missing.append(int(sid_chk))
                            # If telethon returned fewer items than requested, mark unreturned ones missing
                            for sid_chk in suspect_ids[len(fetched_m):]:
                                if int(sid_chk) not in found_here:
                                    deleted_or_missing.append(int(sid_chk))
                            if deleted_or_missing:
                                # Layer 4: purge confirmed deleted messages from DB + vec_index + vec_fts!
                                self._spawn_bg(self.db.delete_messages_by_ids(chat_id, deleted_or_missing))
                        except Exception as _lve:
                            log.debug("Batch msg_id link verification fallback chat=%s: %s", chat_id, _lve)
                            for sid_chk in suspect_ids:
                                if sid_chk in db_known_ids:
                                    valid_link_ids.add(sid_chk)
                    else:
                        db_found = await self.db.get_messages_by_ids(chat_id, suspect_ids)
                        for sid_chk in suspect_ids:
                            if sid_chk in db_known_ids or sid_chk in db_found:
                                valid_link_ids.add(sid_chk)
                            else:
                                deleted_or_missing.append(int(sid_chk))
                unlinked_ids = sorted(cid_m for cid_m in cand_link_ids if cid_m not in valid_link_ids)
                unlinked_broken_cnt += len(unlinked_ids)
                if unlinked_ids:
                    log.info("Unlinked unverified/nonexistent #msg_ids chat=%s: %s", chat_id, unlinked_ids[:12])
                emit_event(
                    "link_verify",
                    chat_id=chat_id,
                    msg_id=msg_id,
                    turn_id=turn_id,
                    ok=(not unlinked_ids),
                    echo_info=bool(unlinked_ids),
                    data={
                        "candidates": sorted(cand_link_ids)[:20],
                        "verified_count": len(cand_link_ids) - len(unlinked_ids),
                        "batch_checked": len(suspect_ids),
                        "unlinked_ids": unlinked_ids[:15],
                        "future_ids": future_bad[:10],
                        "purged_deleted_ids": deleted_or_missing[:10],
                    },
                )
            chat_burst_cap = int(cur_chat.get("max_burst_override") or 0)
            base_max_burst = int(persona.get("max_burst") or self.settings.max_burst_messages)
            if chat_burst_cap > 0:
                base_max_burst = min(base_max_burst, chat_burst_cap)
            eff_max_burst = base_max_burst
            try:
                from .typos import sanitize_stray_foreign_tokens
                final_text = sanitize_stray_foreign_tokens(final_text, context_text=trigger_text or "")
            except Exception:
                pass
            _send_t0 = time.monotonic()
            _already_typed_ms = int(total_ms + total_tools_ms)
            try:
                sent_receipts = await self.sender.send_burst(
                    self.client,
                    chat_id,
                    final_text,
                    reply_to=reply_anchor,
                    burst_enabled=(bool(persona.get("burst_enabled", 1)) and eff_max_burst > 1),
                    max_burst=eff_max_burst,
                    hard_max_burst=(chat_burst_cap if chat_burst_cap > 0 else 0),
                    human_typos=bool(cur_chat.get("human_typos", 0)),
                    quote_lookup=quote_lookup,
                    chat_username=chat_un,
                    auto_collapse=False,  # Slavik decides himself what goes into [expand] (Embro, 20.12)
                    allow_tg_links=allow_links,
                    thread_id=delivery_thread,
                    msg_thread_map=(msg_thread_map if cand_link_ids else None),
                    return_receipts=True,
                    valid_msg_ids=(valid_link_ids if cand_link_ids else None),
                    already_typed_ms=_already_typed_ms,
                    is_dm=is_dm,
                )
                if sent_receipts:
                    tctx.ledger.mark_first_useful()
            except PartialSendError as pe:
                sent_receipts = list(pe.receipts)
                err_txt = f"PartialSendError: {pe.cause}"[:300]
                if isinstance(pe.cause, (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError)):
                    await self._handle_chat_access_error(chat_id, str(cur_chat.get("title") or ""), pe.cause)
                else:
                    log.warning("Partial burst send chat=%s (%d sent): %s", chat_id, len(sent_receipts), pe.cause)
            except FloodCooldownActive as fc:
                err_txt = str(fc)[:300]
                log.warning("Outbound skipped due to FloodCooldownActive chat=%s: %s", chat_id, fc)
            except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                err_txt = f"{type(ae).__name__}: {ae}"[:300]
                await self._handle_chat_access_error(chat_id, str(cur_chat.get("title") or ""), ae)
            sender_pacing_ms = int((time.monotonic() - _send_t0) * 1000)
            extra_out_n = len(sent_receipts) if tctx.sent_media_in_turn else max(0, len(sent_receipts) - 1)
            if extra_out_n > 0 and bool(cur_chat.get("strict_hard_limits")):
                try:
                    await self.quotas.record_extra_outgoing(chat_id, delta_msg=extra_out_n)
                except Exception:
                    pass
            for rc in sent_receipts:
                _rc_rep = int(rc.get("reply_to") or 0)
                if _rc_rep > int(msg_id or 0) and _rc_rep not in series_ids:
                    try:
                        _rep_row_cov = await self.db.get_message_by_id(chat_id, _rc_rep)
                        if (
                            _rep_row_cov
                            and not _rep_row_cov.get("is_bot")
                            and int(_rep_row_cov.get("sender_id") or 0) == int(sender_id or 0)
                            and int(_rep_row_cov.get("thread_id") or 0) == int(delivery_thread or 0)
                            and _rc_rep in getattr(tctx, "verified_msg_ids", set())
                        ):
                            series_ids.append(_rc_rep)
                            self._cover_series(chat_id, [_rc_rep], turn_id)
                    except Exception:
                        pass
                await self._save_bot_message(
                    chat_id,
                    int(rc["msg_id"]),
                    str(rc.get("clean_text") or rc.get("text") or ""),
                    rc.get("reply_to"),
                    thread_id=delivery_thread,
                )

        if tctx.started_bg_job_ids and getattr(self, "bg_tasks", None) is not None:
            _origin_ids = list(
                dict.fromkeys(
                    [int(rc["msg_id"]) for rc in (sent_receipts or ()) if int(rc.get("msg_id") or 0) > 0]
                    + [int(m) for m in (tctx.sent_msg_ids_in_turn or ()) if int(m or 0) > 0]
                )
            )[:8]
            _origin_parts = [
                str(rc.get("clean_text") or rc.get("text") or "").strip()
                for rc in (sent_receipts or ())
                if str(rc.get("clean_text") or rc.get("text") or "").strip()
            ]
            if not _origin_parts and tctx.sent_texts_in_turn:
                _origin_parts = [str(t).strip() for t in tctx.sent_texts_in_turn if str(t).strip()]
            _origin_txt = "\n".join(_origin_parts)
            if _origin_ids or _origin_txt:
                for _started_jid in list(tctx.started_bg_job_ids):
                    try:
                        await self.bg_tasks.record_origin_reply(_started_jid, _origin_ids, _origin_txt)
                    except Exception:
                        pass

        # Zero-roundtrip inline `[sticker: ...]` / `[gif: ...]` delivery (autonomous expressive stickers/GIFs!)
        if has_inline_media and inline_media_tags and not tctx.sent_media_in_turn:
            im_kind, im_val = inline_media_tags[0]
            if sent_receipts:
                await asyncio.sleep(0.35)
            _im_t0 = time.monotonic()
            _im_doc_id = int(im_val) if (im_val.isdigit() and len(im_val) >= 5) else 0
            _im_is_em = bool(not _im_doc_id and len(im_val) <= 8 and not re.search(r"[A-Za-zА-Яа-яЁё0-9]", im_val))
            _im_query = "" if (_im_doc_id or _im_is_em) else im_val
            _im_emoji = im_val if _im_is_em else ""
            try:
                # _send_sticker_by_id already falls back to live search on miss / weak local match — no double live call!
                _im_out = await executor._send_sticker_by_id(
                    doc_id=_im_doc_id,
                    query=_im_query,
                    emoji=_im_emoji,
                    kind=im_kind,
                )
                trace_steps.append({
                    "step": len(trace_steps) + 1,
                    "tool": f"inline_{im_kind}",
                    "args": im_val[:80],
                    "out": str(_im_out or "")[:160],
                    "ms": int((time.monotonic() - _im_t0) * 1000),
                    "ok": bool(tctx.sent_media_in_turn),
                })
            except Exception as _im_err:
                log.warning("Inline %s delivery failed chat=%s val=%r: %s", im_kind, chat_id, im_val[:40], _im_err)
                trace_steps.append({
                    "step": len(trace_steps) + 1,
                    "tool": f"inline_{im_kind}",
                    "args": im_val[:80],
                    "out": f"error: {_im_err}"[:160],
                    "ms": int((time.monotonic() - _im_t0) * 1000),
                    "ok": False,
                })
            # The sticker/GIF was his whole answer and did not go out: tell him the fact, he decides what to say instead.
            if (
                not tctx.sent_media_in_turn
                and not sent_receipts
                and not sent_inline_reaction
                and not tctx.replied_in_turn
                and not _unasked
            ):
                inline_reacts = []
                final_text = await _answer_again(
                    f"[СБОЙ]: {'GIF' if im_kind == 'gif' else 'стикер'} по запросу «{im_val[:60]}» не нашёлся и не отправлен, "
                    f"это был весь твой ответ на #{msg_id}. Ответь иначе: текстом, реакцией или `[SILENT]`, без тегов стикеров."
                )
                if _is_silent_token(final_text):
                    final_text = ""
                if final_text:
                    try:
                        _fb_chat = tctx.chat or chat
                        _fb_cap = int(_fb_chat.get("max_burst_override") or 0)
                        _fb_max = int(persona.get("max_burst") or self.settings.max_burst_messages)
                        if _fb_cap > 0:
                            _fb_max = min(_fb_max, _fb_cap)
                        for rc in await self.sender.send_burst(
                            self.client, chat_id, final_text, reply_to=reply_anchor,
                            burst_enabled=(bool(persona.get("burst_enabled", 1)) and _fb_max > 1),
                            max_burst=_fb_max,
                            thread_id=delivery_thread, allow_tg_links=bool(_fb_chat.get("allow_tg_links", 1)),
                            return_receipts=True, is_dm=is_dm,
                        ):
                            sent_receipts.append(rc)
                            await self._save_bot_message(
                                chat_id, int(rc["msg_id"]), str(rc.get("clean_text") or rc.get("text") or ""),
                                rc.get("reply_to"), thread_id=delivery_thread,
                            )
                    except Exception as _fb_e:
                        log.warning("Reply after a missing sticker was not sent chat=%s: %s", chat_id, _fb_e)

        # v6.0 Verified-Use Feedback & Phase 4 Association Cooldown (strictly AFTER delivery!)
        verified_ids: dict[int, str] = {}
        if sent_receipts or tctx.sent_media_in_turn or tctx.replied_in_turn:
            if hasattr(self, "associations") and not str(trigger_reason or "").startswith("shadow_bench:"):
                try:
                    _delivered_agg = "\n".join(
                        str(rc.get("clean_text") or rc.get("text") or "") for rc in (sent_receipts or ())
                    ).strip() or (final_text or "")
                    self.associations.mark_used(
                        chat_id,
                        assoc_res,
                        self_lore_hits=(self_lore_hits if _is_slavik_persona else None),
                        delivered_text=_delivered_agg,
                        opened_refs=list(getattr(tctx.ledger, "read_refs", ()) or ()),
                    )
                except Exception:
                    pass
            for rref in getattr(tctx.ledger, "read_refs", ()) or ():
                rref_s = str(rref or "").strip()
                # Strictly isolate ID spaces: NEVER map E-<id> (self_evolution) or F-<id> (search_findings) into memory_items IDs!
                m_mem_ref = re.fullmatch(r"(?:[MSLOP]-|#)?(\d+)", rref_s)
                if m_mem_ref and int(m_mem_ref.group(1)) > 0:
                    verified_ids[int(m_mem_ref.group(1))] = "opened_and_delivered"
            # Credit recalled memory items ONLY when explicitly cited ([M-id]/[S-id]/[L-id]/[O-id]/[P-id])
            # — NOT on accidental 2-word overlap (prevents self-reinforcing half-life inflation in equations.py!)
            if s1_res is not None and final_text:
                recalled_pool: list[dict[str, Any]] = (
                    list(getattr(s1_res, "facts_situations", ()) or ())
                    + list(getattr(s1_res, "open_loops", ()) or ())
                )
                cited_m_ids = {int(x) for x in re.findall(r"\b[MSLOP]-(\d+)\b", final_text)}
                for r_it in recalled_pool:
                    rid = int(r_it.get("id") or 0)
                    if rid <= 0 or rid in verified_ids:
                        continue
                    if rid in cited_m_ids:
                        verified_ids[rid] = "cited_and_delivered"
            if verified_ids:
                for vid, ukind in list(sorted(verified_ids.items()))[:12]:
                    try:
                        if not await self.memory_engine.citation_eligible(vid):
                            continue
                        await self.memory_engine.record_verified_use(
                            turn_id=turn_id, item_version_id=vid, use_kind=ukind
                        )
                    except Exception:
                        pass

        _failed_steps = [
            st for st in (trace_steps or [])
            if isinstance(st, dict) and st.get("ok") is False and st.get("tool") not in ("final_answer",)
        ]

        tool_errors_count = len(_failed_steps)
        from .turn_context import Target, audit_receipts
        for st in list(trace_steps):
            dest = st.get("default_destination")
            if not dest or not st.get("sent_ids"):
                continue
            receipt = await audit_receipts(self.client, chat_id, st["sent_ids"], Target(dest["topic"], dest["reply"]))
            st["receipt"] = receipt
            if receipt["ok"] is False and st.get("ok") is not False:
                st["ok"] = False
                _failed_steps.append(st)
                tool_errors_count += 1
        if sent_receipts and (tctx.target or int(delivery_thread or 0) > 1):
            # A deleted parent may legitimately fall back to its topic root.
            target = tctx.target or Target(int(delivery_thread), None)
            evidence = await audit_receipts(self.client, chat_id, [r["msg_id"] for r in sent_receipts], target)
            evidence["requested_reply"] = sent_receipts[0].get("reply_to")
            trace_steps.append({"tool": "delivery_receipt", "step": len(trace_steps)+1, **evidence})
            if evidence["ok"] is False:
                _failed_steps.append(trace_steps[-1])
                tool_errors_count += 1
        if (getattr(message_charge, "msg_window_id", 0) and getattr(tctx, "managed_own_work", False)
                and not getattr(tctx, "non_control_work_in_turn", False)
                and not chat.get("strict_hard_limits") and bool(tool_names)
                and set(tool_names) <= {"background_task", "project_control", "delete_my_message"} and not tctx.art_jobs_spawned_in_turn):
            try:
                await self.db.refund_control_message(message_charge.charged_day, chat_id, sender_id, message_charge.msg_window_id)
            except Exception:
                log.exception("Control message refund failed")
        elif (
            getattr(message_charge, "msg_window_id", 0)
            and hasattr(self.db, "refund_silent_turn_message")
            and not sent_receipts
            and not tctx.sent_media_in_turn
            and not tctx.sent_voice_in_turn
            and not tctx.clicked_bot_button_in_turn
            and not tctx.art_jobs_spawned_in_turn
            and not getattr(tctx, "non_control_work_in_turn", False)
            and (sent_inline_reaction or suppressed_reason == "silent_opt_out")
            and (not tool_names or set(tool_names) <= {"react_to_message"})
        ):
            try:
                await self.db.refund_silent_turn_message(
                    message_charge.charged_day, chat_id, sender_id, message_charge.msg_window_id
                )
            except Exception:
                log.exception("Silent/reaction-only message refund failed")
        flight.record("ledger",dict(read=tctx.ledger.read_refs,shown=tctx.ledger.prompt_shown_refs,
               written=tctx.ledger.written_refs,reactions=tctx.ledger.reactions_sent,
               effects=[dict(tool=o.tool,call_id=o.call_id,ok=o.ok,status=o.status,effects=o.side_effects) for o in tctx.ledger.outcomes]))
        all_sent_ids = list(
            dict.fromkeys(
                [int(x) for x in (getattr(tctx, "sent_msg_ids_in_turn", None) or ()) if int(x) > 0]
                + [int(r["msg_id"]) for r in sent_receipts if int(r.get("msg_id") or 0) > 0]
            )
        )
        if all_sent_ids:
            self._register_bot_turn(
                chat_id=chat_id,
                bot_msg_ids=all_sent_ids,
                turn_id=turn_id,
                trigger_kind=trigger_kind,
                trigger_msg_id=msg_id,
                thread_id=thread_id,
            )

        recall_summary: dict[str, Any] = {}
        if s1_res is not None:
            _s1_facts = list(getattr(s1_res, "facts_situations", None) or ())
            _s1_ports = list(getattr(s1_res, "portraits", None) or ())
            _s1_loops = list(getattr(s1_res, "open_loops", None) or ())
            _s1_graph = list(getattr(s1_res, "graph_pointers", None) or ())
            _s1_tr = getattr(s1_res, "trace", None) or {}
            recall_summary = {
                "mode": str(getattr(s1_res, "mode", "") or ""),
                "elapsed_ms": round(float(getattr(s1_res, "elapsed_ms", 0.0) or 0.0), 2),
                "timed_out": bool(getattr(s1_res, "timed_out", False)),
                "graph_skipped_deadline": bool(_s1_tr.get("graph_skipped_deadline")),
                "shown_refs": sorted(tctx.ledger.prompt_shown_refs),
                "admitted_ids": [int(x["id"]) for x in _s1_facts],
                "admitted_previews": [
                    {
                        "id": int(x["id"]),
                        "family": x["family"],
                        "tier": x.get("tier"),
                        "score": round(
                            float(
                                x["_score"]
                                if x.get("_score") is not None
                                else (
                                    x["score"]
                                    if x.get("score") is not None
                                    else max(
                                        float(x.get("score_dense") or 0.0),
                                        float(x.get("score_lex") or 0.0),
                                    )
                                )
                            ),
                            4,
                        ),
                        "score_lex": x.get("score_lex"),
                        "score_dense": x.get("score_dense"),
                        "p_lex": x.get("p_lex"),
                        "p_dense": x.get("p_dense"),
                        "exact": bool(x.get("exact_hit")),
                        "stmt": str(x["statement"])[:140],
                    }
                    for x in _s1_facts[:10]
                ],
                "portrait_uids": [int(p["user_id"]) for p in _s1_ports],
                "open_loop_ids": [int(o["id"]) for o in _s1_loops],
                "graph_pointer_ids": [int(g["id"]) for g in _s1_graph],
                "lex_candidates": _s1_tr.get("lex_candidates", 0),
                "dense_candidates": _s1_tr.get("dense_candidates", 0),
                "admitted_count": int(_s1_tr.get("admitted_count", len(_s1_facts))),
                "author_lessons_lifted": int(_s1_tr.get("author_lessons_lifted", 0)),
                "author_lesson_ids": list(_s1_tr.get("author_lesson_ids") or ()),
                "dossiers_hit": int(_s1_tr.get("dossiers_hit", 0)),
                "vec_semantic_added": len(_s1_tr.get("vec_semantic_ids") or ()),
                "rejected_count": len(_s1_tr.get("rejected_sample") or ()),
                "rejected_sample": list(_s1_tr.get("rejected_sample") or ())[:5],
                "federated_peers": [int(p["chat_id"]) for p in (_s1_tr.get("federated_peers") or ())],
            }
        reasoning_joined = "\n---\n".join(reasoning_parts)[:2000]
        effective_final_preview = final_text or (" | ".join(tctx.sent_texts_in_turn)[:4000] if tctx.sent_texts_in_turn else "")

        if all_sent_ids or tctx.sent_media_in_turn or tctx.sent_voice_in_turn or tctx.replied_in_turn or sent_inline_reaction or tctx.ledger.has_reaction() or tctx.clicked_bot_button_in_turn:
            delivery_status = "delivered"
        elif tctx.progress_sent_in_turn and ("generate_art" in ok_tool_names or "generate_sticker_set" in ok_tool_names):
            delivery_status = "queued_bg"
        elif suppressed_reason == "silent_opt_out":
            delivery_status = "silent_opt_out"
        elif suppressed_reason == "empty_reply":
            delivery_status = "failed_empty_reply"
        elif suppressed_reason:
            delivery_status = f"suppressed:{suppressed_reason}"
        elif err_txt:
            delivery_status = "failed"
        else:
            delivery_status = "not_delivered"
        turn_ok = (not err_txt) and (suppressed_reason != "empty_reply")

        total_wall_ms = int((time.monotonic() - _pre_t0) * 1000)
        recall_ms_int = int(round(float(recall_summary.get("elapsed_ms") or 0.0)))
        turn_phases = {
            "delivery_status": delivery_status,
            **tctx.ledger.delivery_facts(
                trace_steps, text=bool(sent_receipts), reaction=sent_inline_reaction,
                media=tctx.sent_media_in_turn, voice=tctx.sent_voice_in_turn,
                clicked=tctx.clicked_bot_button_in_turn,
            ),
            "pre_turn_db_ms": max(0, pre_turn_db_only_ms),
            "pre_steps_ms": pre_steps_ms,
            "gather_branch_ms": gather_branch_ms,
            "gather_branch_status": gather_branch_status,
            "gather_slow_branches": gather_slow_branches,
            "gather_unavailable": gather_unavailable,
            "recall_ms": recall_ms_int,
            **({"emotion_v35": appraisal.metrics} if appraisal else {}),
            "style_coach_ms": int(style_coach_res.get("latency_ms") or 0),
            "style_coach_ok": bool(_sc_delivery_stage),
            "style_coach_generated": _sc_generated,
            "style_coach_delivery_stage": _sc_delivery_stage,
            "style_coach_overlap_ms": min(_sc_overlap_ms, int(style_coach_res.get("latency_ms") or _sc_overlap_ms)),
            "style_coach_blocked_ms": int(_sc_blocked_ms),
            "style_coach_step1_injected": (_sc_delivery_stage == "step1"),
            "voice_anchor_injected": bool(_voice_anchor_injected),
            **({"overused_motifs": [[w, c] for w, c in _overused_motifs_turn]} if _overused_motifs_turn else {}),
            "queue_wait_ms": int(_queue_wait_ms),
            "trigger_eval_ms": int(_trigger_eval_ms),
            "lock_wait_ms": int(_lock_wait_ms),
            "total_perceived_ms": int(_trigger_eval_ms) + int(_queue_wait_ms) + int(total_wall_ms),
            "pre_turn_completed_ms": max(0, pre_turn_db_only_ms),
            "first_llm_started_ms": int(first_llm_started_ms),
            "first_useful_delivery_ms": int(getattr(tctx.ledger, "first_useful_ms", 0) or total_wall_ms),
            "ttfr_ms": int(getattr(tctx.ledger, "first_useful_ms", 0) or total_wall_ms),
            "media_funnel": {
                "stickers_shown": len(matched_stickers),
                "gifs_shown": len(matched_gifs),
                "inline_images_count": len(inline_images),
                "inline_media_parsed": len(inline_media_tags),
                "inline_react_sent": sum(
                    1 for st_m in trace_steps
                    if str(st_m.get("tool") or "") == "inline_react" and st_m.get("ok")
                ),
                "inline_sticker_sent": sum(
                    1 for st_m in trace_steps
                    if str(st_m.get("tool") or "") == "inline_sticker" and st_m.get("ok")
                ),
                "inline_gif_sent": sum(
                    1 for st_m in trace_steps
                    if str(st_m.get("tool") or "") == "inline_gif" and st_m.get("ok")
                ),
                "inline_media_sent": sum(
                    1 for st_m in trace_steps
                    if str(st_m.get("tool") or "").startswith("inline_") and st_m.get("ok")
                ),
                "tool_media_sent": sum(
                    1 for st_m in trace_steps
                    if str(st_m.get("tool") or "") in ("send_sticker", "send_sticker_file", "media_vault") and st_m.get("ok")
                ),
                "burst_separator_present": "||" in str(final_text or ""),
                "burst_msgs_sent": len(sent_receipts),
            },
            "style_coach_error_kind": str(style_coach_res.get("error_kind") or ""),
            "llm_ms": int(total_ms),
            "tools_ms": int(total_tools_ms),
            "tool_call_sum_ms": sum(int(st.get("ms") or 0) for st in trace_steps if st.get("tool") != "final_answer"),
            "joined_ids": list(series_ids),
            "source_topic": thread_id,
            "delivery_topic": delivery_thread,
            "sandbox_boot_ms": int(sandbox_boot_ms_total),
            "sender_pacing_ms": int(sender_pacing_ms),
            "effort": last_effort_chosen,
        }
        bot_ver = get_bot_version()
        try:
            pcfg_turn = await self.db.get_pricing_config()
        except Exception:
            pcfg_turn = None
        turn_cost_usd, turn_cost_rub = estimate_usage_cost(
            model=used_model,
            input_tokens=total_pt,
            cached_tokens=total_cat,
            output_tokens=total_ct,
            pricing_cfg=pcfg_turn,
        )
        turn_flags, turn_anomaly_score, turn_efficiency = evaluate_turn_anomalies(
            tool_steps=trace_steps,
            prompt_tokens=total_pt,
            cached_tokens=total_cat,
            completion_tokens=total_ct,
            reasoning_tokens=total_rt,
            total_ms=total_wall_ms,
            llm_ms=total_ms,
            tools_ms=total_tools_ms,
            recall_ms=recall_ms_int,
            llm_rounds=llm_rounds,
            tool_calls_count=len(tool_names),
            tool_errors_count=tool_errors_count,
            duplicate_tool_calls=duplicate_tool_calls,
            tool_names=tool_names,
            unlinked_broken=unlinked_broken_cnt,
            trigger_kind=trigger_kind,
            suppressed_reason=suppressed_reason,
            final_text_len=len(effective_final_preview),
            final_text=effective_final_preview,
            sent_media_or_voice=bool(tctx.sent_media_in_turn or tctx.sent_voice_in_turn),
            error=err_txt,
        )
        flight.record("answer.result", dict(
            final=effective_final_preview, sent_ids=all_sent_ids, suppressed=suppressed_reason,
            delivery_status=delivery_status,
            target=dict(topic=tctx.delivery_topic, reply=tctx.delivery_reply),
            duplicates=duplicate_tool_calls, anomalies=turn_efficiency.get("anomalies"),
            receipts=[st.get("receipt") or st for st in trace_steps
                      if st.get("receipt") or st.get("tool") == "delivery_receipt"],
            used=verified_ids,
        ), ms=total_wall_ms, ok=turn_ok)
        emit_event(
            "turn_end",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=msg_id,
            turn_id=turn_id,
            ok=turn_ok,
            ms=total_wall_ms,
            max_str=2000,
            state={
                "trigger_kind": trigger_kind,
                "delivery_status": delivery_status,
                "sent_final_ids": all_sent_ids,
                "sent_media": tctx.sent_media_in_turn,
                "sent_voice": tctx.sent_voice_in_turn,
                "replied_in_turn": tctx.replied_in_turn,
                "suppressed_reason": suppressed_reason,
                "flags": turn_flags,
                "anomaly_score": turn_anomaly_score,
            },
            data={
                "model": used_model,
                "bot_version": bot_ver,
                "llm_rounds": llm_rounds,
                "tool_calls_count": len(tool_names),
                "tool_errors_count": tool_errors_count,
                "duplicate_tool_calls": duplicate_tool_calls,
                "tools": tool_names[:16],
                "prompt_tokens": total_pt,
                "cached_tokens": total_cat,
                "completion_tokens": total_ct,
                "reasoning_tokens": total_rt,
                "recall_ms": recall_ms_int,
                "llm_ms": total_ms,
                "tools_ms": total_tools_ms,
                "phases": turn_phases,
                "cost_usd": turn_cost_usd,
                "cost_rub": turn_cost_rub,
                "final_len": len(effective_final_preview),
                "final_preview": effective_final_preview[:600],
                "decision_score": decision_score,
            },
            error=err_txt,
        )

        await self.db.log_audit(
            "chat_reply",
            chat_id=chat_id,
            user_id=sender_id,
            model=used_model,
            prompt_tokens=total_pt,
            cached_tokens=total_cat,
            completion_tokens=total_ct,
            latency_ms=total_ms,
            summary=((effective_final_preview or "[media only]")[:150] + (f" | tools: {','.join(tool_names[:8])}" if tool_names else ""))[:300],
            error=err_txt,
        )
        try:
            await self.diag.record_turn_trace(
                chat_id=chat_id,
                user_id=sender_id,
                trigger_msg_id=msg_id,
                model=used_model,
                steps=trace_steps,
                prompt_tokens=total_pt,
                cached_tokens=total_cat,
                completion_tokens=total_ct,
                total_ms=total_wall_ms,
                error=err_txt,
                turn_id=turn_id,
                trigger_kind=trigger_kind,
                trigger_text=clean_trig,
                final_text=effective_final_preview[:4000],
                sent_msg_ids=all_sent_ids,
                recall_summary=recall_summary,
                decision_score=decision_score,
                reasoning_preview=reasoning_joined,
                suppressed_reason=suppressed_reason,
                llm_rounds=llm_rounds,
                tool_calls_count=len(tool_names),
                tool_errors_count=tool_errors_count,
                duplicate_tool_calls=duplicate_tool_calls,
                reasoning_tokens=total_rt,
                recall_ms=recall_ms_int,
                llm_ms=total_ms,
                tools_ms=total_tools_ms,
                cost_usd=turn_cost_usd,
                cost_rub=turn_cost_rub,
                bot_version=bot_ver,
                flags=turn_flags,
                anomaly_score=turn_anomaly_score,
                efficiency=turn_efficiency,
                phases=turn_phases,
            )
            self._spawn_bg(self._maybe_notify_ai_reviewer())
        except Exception as e:
            log.debug("record_turn_trace skipped: %s", e)

        # v37.18 (#8668/#8669): If Terra explicitly inspected a follow-up media message from the same sender
        # during this turn, mark it covered in _series_map so its queued follow-up turn does not double-reply.
        if msg_id and sender_id and trace_steps:
            _insp_follow_mids: list[int] = []
            for _st_s in trace_steps:
                if not isinstance(_st_s, dict) or _st_s.get("ok") is False:
                    continue
                if str(_st_s.get("tool") or "") not in ("chat_inspect_image", "inspect_video"):
                    continue
                _ao = _st_s.get("args_obj") or {}
                _cands_m: list[int] = []
                if isinstance(_ao, dict):
                    if _ao.get("message_id"):
                        _cands_m.append(int(_ao["message_id"]))
                    for _xid in (_ao.get("message_ids") or ()):
                        if int(_xid or 0) > 0:
                            _cands_m.append(int(_xid))
                for _cm in _cands_m:
                    if _cm > int(msg_id) and _cm not in series_ids and _cm not in _insp_follow_mids:
                        try:
                            _frow = await self.db.get_message_by_id(chat_id, _cm)
                            if (
                                _frow
                                and not _frow.get("is_bot")
                                and int(_frow.get("sender_id") or 0) == int(sender_id)
                                and int(_frow.get("thread_id") or 0) == int(thread_id or 0)
                            ):
                                _insp_follow_mids.append(_cm)
                        except Exception:
                            pass
            if _insp_follow_mids:
                series_ids.extend(_insp_follow_mids)
                self._cover_series(chat_id, _insp_follow_mids, turn_id)

        if series_ids:
            _series_done = bool(
                sent_receipts or tctx.sent_media_in_turn or tctx.sent_voice_in_turn or sent_inline_reaction
                or tctx.replied_in_turn or _is_silent_opt_out
            ) and suppressed_reason != "empty_reply"
            self._close_series(chat_id, series_ids, _series_done)
            emit_event("series_closed", chat_id=chat_id, user_id=sender_id, msg_id=msg_id, turn_id=turn_id,
                       ok=_series_done, data={"msg_ids": series_ids, "answered": _series_done})

        # Unified AI-Driven Post-Episode Reflector (background; zero keyword-regex crutches!)
        if not _is_silent_opt_out and suppressed_reason != "empty_reply":
            _reflect_actions: list[str] = []
            _ACTION_TOOLS = frozenset({
                "send_voice", "send_photo", "send_album", "send_file", "send_video",
                "send_sticker", "send_sticker_file", "send_web_image", "generate_art",
                "generate_music", "generate_sticker_set", "react_to_message",
                "reply_to_message", "forward_messages", "media_vault", "send_message", "python_repl",
                "video_director",
            })
            for _st in trace_steps:
                if not isinstance(_st, dict):
                    continue
                _tn = str(_st.get("tool") or "").strip()
                if _tn not in _ACTION_TOOLS:
                    continue
                _sids = _st.get("sent_ids") or []
                _sid_tag = f" msg_ids={_sids[:4]}" if _sids else ""
                _ok_flag = bool(_st.get("ok"))
                _st_tag = str(_st.get("status") or ("ok" if _ok_flag else "failed"))
                _deliv_mark = "DELIVERED" if _ok_flag else "FAILED/NOT_DELIVERED"
                _out_prev = re.sub(r"\s+", " ", str(_st.get("out") or "")).strip()[:200]
                _reflect_actions.append(f"{_tn} [{_deliv_mark}] ({_st_tag}{_sid_tag}): {_out_prev}")
            if sent_inline_reaction and not any(a.startswith("react_to_message") for a in _reflect_actions):
                _reflect_actions.append("react_to_message (ok): поставлена реакция")
            self._spawn_bg(
                self.memory.maybe_reflect_episode(
                    chat_id=chat_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    trigger_text=trigger_text,
                    bot_reply=final_text,
                    recent_msgs=recent,
                    is_owner=eff_is_owner,
                    owner_id=self.settings.owner_id,
                    had_error=bool(err_txt),
                    failed_steps=_failed_steps[:5],
                    executed_actions=_reflect_actions[:6],
                    msg_id=msg_id,
                    aux_model=chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model),
                    source_turn_id=turn_id,
                )
            )
        if not err_txt and python_runs and self.skills_forge.should_reflect_turn(trace_steps, python_runs, tool_names):
            self._spawn_bg(
                self.skills_forge.maybe_reflect_turn(
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=turn_id,
                    user_request=trigger_text,
                    trace_steps=trace_steps,
                    python_runs=python_runs,
                    tool_names=tool_names,
                    final_answer=final_text,
                )
            )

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
