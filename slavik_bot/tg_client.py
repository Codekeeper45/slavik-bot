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
from typing import Any, Optional

from collections import OrderedDict

from PIL import Image, ImageOps
from telethon import TelegramClient, events, utils as tl_utils
from telethon.errors import (
    ChannelPrivateError,
    ChatWriteForbiddenError,
    SessionPasswordNeededError,
    UserBannedInChannelError,
)
from telethon.tl.functions.messages import GetStickerSetRequest
from telethon.tl.functions.updates import GetStateRequest
from telethon.tl.types import (
    Channel,
    UpdateMessageReactions,
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    InputStickerSetShortName,
    MessageMediaDocument,
    MessageMediaPhoto,
    PeerChannel,
    User,
)

from .art_pipeline import ArtPipeline
from .burst_sender import (
    AntiBanSender,
    FloodCooldownActive,
    PartialSendError,
    render_telegram_html,
    split_into_burst,
    strip_html_tags,
    strip_quote_tags,
)
from .commands import CommandHandler
from .config import Settings
from .db import Database
from .media_utils import download_best_visual
from .diagnostics import DiagnosticsMonitor, compute_next_recurrence
from .fish_voice import FishVoiceCatalog
from .games import ChatGameManager
from .llm import LLMClient
from .media_gate import MediaEgressGate, compute_dhash
from .memory import MemoryManager, build_multiturn_messages, format_history_lines, normalize_owner_name
from .memory_engine import MemoryEngine
from .prompt_assembler import assemble_chat_messages
from .ref_engine import RefEngine
from .persona import (
    DEFAULT_LORE,
    DEFAULT_PERSONAS,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from .quotas import QuotaManager
from .sandbox_repl import SandboxManager
from .skills_forge import SkillsForge
from .sticker_pack import SlavikStickerPackManager
from .living_engine import LivingEngine
from .telemetry import emit_event
from .tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from .vector_memory import HybridVectorMemory

log = logging.getLogger("slavik.tg")
TZ_LOCAL = timezone(timedelta(hours=5))

MAX_TOOL_STEPS = 50
MAX_TURN_WALL_SEC = 600.0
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
    s = (spec or "").strip()
    if not s or "-" not in s:
        return True
    try:
        a, b = s.split("-", 1)
        ah, am = map(int, a.strip().split(":"))
        bh, bm = map(int, b.strip().split(":"))
        now = datetime.now(TZ_LOCAL)
        cur = now.hour * 60 + now.minute
        start = ah * 60 + am
        end = bh * 60 + bm
        if start <= end:
            return start <= cur <= end
        return cur >= start or cur <= end
    except Exception:
        return True


class SlavikUserbot:
    def __init__(self, settings: Settings, db: Database, llm: LLMClient):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.vec_mem = HybridVectorMemory(db, llm)
        self.memory_engine = MemoryEngine(db, vec_mem=self.vec_mem)
        self.ref_engine = RefEngine(db, llm, self.memory_engine)
        self.memory = MemoryManager(db, llm, vec_mem=self.vec_mem, memory_engine=self.memory_engine)
        self.quotas = QuotaManager(db, settings.owner_id)
        self.sender = AntiBanSender(
            max_msgs_per_min=settings.global_max_msgs_per_min,
            min_cross_chat_gap_sec=settings.min_cross_chat_gap_sec,
        )
        self.media_gate = MediaEgressGate(db, llm)
        self.games = ChatGameManager(db, llm)
        self.skills_forge = SkillsForge(db, Path(__file__).resolve().parent.parent / "skills", llm=llm)
        self.sticker_pack = SlavikStickerPackManager(db)
        self.diag = DiagnosticsMonitor(db, settings.owner_id)
        self.art = ArtPipeline(
            settings, db, llm, self.sender,
            media_gate=self.media_gate, sticker_pack=self.sticker_pack, vec_mem=self.vec_mem, quotas=self.quotas,
        )
        self.fish = FishVoiceCatalog(settings.fish_audio_api_key)
        self.sandbox = SandboxManager(settings.db_path.parent, Path(__file__).resolve().parent / "sandbox_worker.py")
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
        self._bg_tasks: set[asyncio.Task] = set()
        # Anti-flood "скорострел" tracker: (chat_id, user_id) -> {"count": int, "warned": bool}
        self._user_inflight: dict[tuple[int, int], dict[str, Any]] = {}
        # Telegram media album coalescing buffer: (chat_id, grouped_id) -> {"items": [...]}
        self._album_buf: dict[tuple[int, int], dict[str, Any]] = {}
        # Incoming message de-dup against Telethon reconnect replays
        self._seen_msg_ids: "OrderedDict[tuple[int, int], float]" = OrderedDict()
        # Reaction de-dup: UpdateMessageReactions re-sends the whole recent list on every change
        self._seen_reactions: "OrderedDict[tuple[int, int, int, str], float]" = OrderedDict()
        self._last_proactive: dict[int, float] = {}
        self._last_ctx_decision_ts: dict[int, float] = {}
        self._ctx_decision_inflight: set[int] = set()
        # Maps (chat_id, msg_id) -> trigger kind ('direct' | 'spontaneous' | 'context_ai')
        self._trigger_kinds: "OrderedDict[tuple[int, int], str]" = OrderedDict()
        self._last_gallery_ts: dict[int, float] = {}
        self._msg_since_compress: dict[int, int] = {}
        self._last_sleep_day: str = ''
        self._sleep_days_mem: dict[int, str] = {}
        self._kick_alerted: set[int] = set()
        self._gallery_dir = settings.db_path.parent / "media_vault"
        self._gallery_dir.mkdir(parents=True, exist_ok=True)

    def _on_chat_enabled_cb(self, cid: int) -> None:
        self._kick_alerted.discard(int(cid))
        emit_event("state_change", chat_id=int(cid), state={"enabled": True})
        self._spawn_bg(self.backfill_chat_history(int(cid), limit=150))

    def _spawn_bg(self, coro) -> None:
        task = asyncio.create_task(coro)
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

    def _chat_lock(self, chat_id: int) -> asyncio.Lock:
        if chat_id not in self._chat_locks:
            self._chat_locks[chat_id] = asyncio.Lock()
        return self._chat_locks[chat_id]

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
            elif p["id"] == "slavik" and existing_p.get("system_prompt") != p["system_prompt"]:
                cur_db_hash = hashlib.sha256(str(existing_p.get("system_prompt") or "").encode("utf-8")).hexdigest()[:16]
                is_stock = (prev_hash and cur_db_hash == prev_hash) or (
                    not prev_hash and str(existing_p.get("system_prompt") or "").startswith("Ты — Славик (иногда тебя называют Слава")
                )
                if is_stock:
                    await self.db.upsert_persona(
                        p["id"], p["name"], p["description"], p["system_prompt"],
                        p["burst_enabled"], p["max_burst"], p["temperature"], p["is_default"],
                        voice_id=str(existing_p.get("voice_id") or p.get("voice_id") or ""),
                        tts_provider=str(existing_p.get("tts_provider") or p.get("tts_provider") or ""),
                    )
                    await self.db.set_setting(hash_key, code_hash)
                    log.info("Auto-synced stock persona 'slavik' to latest HuntYourMind prompt (%s)", code_hash)
        existing_lore = {r["slug"] for r in await self.db.list_lore()}
        for item in DEFAULT_LORE:
            if item["slug"] not in existing_lore:
                await self.db.upsert_lore(item["slug"], item["title"], item["aliases"], item["content"], "", item["scope"])

        defaults = {
            "chat_model": self.settings.default_chat_model,
            "aux_model": self.settings.default_aux_model,
            "image_model": self.settings.default_image_model,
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
        try:
            await self.memory_engine.ensure_schema()
        except Exception as e:
            log.warning("Memory 3.0 ensure_schema failed: %s", e)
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
        # Sandbox hygiene: kill containers orphaned by a previous crash/restart and start the idle reaper
        try:
            await self.sandbox.cleanup_orphans()
        except Exception as e:
            log.debug("Sandbox orphan cleanup skipped: %s", e)
        self.sandbox.start_reaper()
        try:
            await self.sync_dialogs()
        except Exception as e:
            log.warning("Initial sync_dialogs failed: %s", e)
        try:
            fed_res = await self.memory_engine.recompute_chat_federation(bot_self_id=int(getattr(self.me, "id", 0) or 0))
            log.info("Startup cross-chat federation scan: %s", fed_res)
        except Exception as e:
            log.debug("Startup cross-chat federation skipped: %s", e)
        await self._warm_active_channels()
        try:
            if self.client and self.authorized:
                await self.art.resume_interrupted_jobs(self.client)
        except Exception as e:
            log.warning("Resume interrupted art jobs skipped: %s", e)
        if not getattr(self, "_pts_keepalive_started", False):
            self._pts_keepalive_started = True
            self._spawn_bg(self._channel_pts_keepalive())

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
        # 1. Gracefully drain active art/sticker jobs while Telegram client & LLM are still live!
        if hasattr(self.art, "drain_active_jobs"):
            try:
                await self.art.drain_active_jobs(timeout=25.0)
            except Exception as e:
                log.warning("Art drain on stop failed: %s", e)
        all_tasks = list(self._bg_tasks) + list(getattr(self.commands, "_auto_del_tasks", set())) + list(getattr(self.art, "_tasks", set()))
        for t in all_tasks:
            t.cancel()
        if all_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*all_tasks, return_exceptions=True), timeout=5.0)
            except Exception:
                pass
        await self.sandbox.stop_all()
        if self.client and self.connected:
            await self.client.disconnect()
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
            for m in reversed(msgs):
                if not m:
                    continue
                if getattr(m, "action", None) is not None and not (m.raw_text or "").strip() and not m.media:
                    continue
                if await self.db.get_message_by_id(chat_id, int(m.id)):
                    continue
                await self._cache_single_message(m, chat_id, {"chat_id": chat_id}, describe_media=False, commit=False)
                saved += 1
            if saved:
                await self.db.conn.commit()
                self._spawn_bg(self.vec_mem.sync_chat_index(chat_id))
            log.info("Backfilled %d recent messages for chat=%s", saved, chat_id)
        except Exception as e:
            log.warning("backfill_chat_history failed chat=%s: %s", chat_id, e)
        return saved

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

    # ---- Telegram Incoming Event Loop ----
    def _register_handlers(self) -> None:
        if getattr(self.client, "_slavik_handlers_registered", False):
            return
        self.client._slavik_handlers_registered = True

        @self.client.on(events.NewMessage(incoming=True))
        async def on_new_message(event):
            try:
                await self._handle_incoming(event)
            except Exception:
                log.exception("Unhandled error in on_new_message")

        # These handlers existed as methods but were never subscribed -> deletion/reaction awareness was dead code
        @self.client.on(events.ChatAction())
        async def on_chat_action(event):
            try:
                if not self.me or not event.chat_id:
                    return
                uids = [int(u.id) for u in (await event.get_users() or [])]
                if self.me.id not in uids:
                    return
                cid = int(event.chat_id)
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
                    await self.db.update_message_text(int(event.chat_id), int(event.id), event.raw_text or "")
            except Exception as e:
                log.debug("edit sync failed: %s", e)

        @self.client.on(events.Raw(types=UpdateMessageReactions))
        async def on_reactions(upd):
            try:
                await self._handle_reaction_update(upd)
            except Exception:
                log.exception("Unhandled error in on_reactions")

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
            if mime.startswith("image/"):
                return "картинка-файл", (f"файл: {fname}" if fname else "")
            return f"файл:{mime or 'unknown'}", (f"файл: {fname}" if fname else "")
        return type(media).__name__, ""

    @staticmethod
    def _extract_thread_id(msg) -> int:
        """Extract Telegram Forum Topic ID (reply_to_top_id) when message lives in a forum topic, else 0."""
        rt = getattr(msg, "reply_to", None)
        if not rt or not getattr(rt, "forum_topic", False):
            return 0
        return int(getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None) or 0)

    async def _send_owner_alert(self, text: str) -> None:
        if not self.client or not self.authorized or not self.settings.owner_id:
            return
        try:
            await self.sender.send_burst(
                self.client, int(self.settings.owner_id), text, burst_enabled=False
            )
        except Exception as e:
            log.debug("Owner DM alert skipped: %s", e)

    async def _handle_chat_access_error(self, chat_id: int, chat_title: str, exc: BaseException) -> None:
        """Gracefully handle kicks/bans/mutes (ChannelPrivateError / UserBannedInChannelError / ChatWriteForbiddenError)
        without noisy tracebacks: auto-disable the kicked chat and alert Owner once in DM."""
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
            if cid not in self._kick_alerted:
                self._kick_alerted.add(cid)
                await self._send_owner_alert(
                    f"⚠️ В чате «{title}» (`{cid}`) запрещена отправка сообщений (`{ename}` — мут или нет прав)."
                )

    @staticmethod
    def _match_skill_hint(trigger_text: str) -> str:
        """Return at most 1 optional, non-steering skill/tool reference pointer (never overrides the agent's plan)."""
        low = (trigger_text or "").lower()
        if not low or len(low) < 6:
            return ""
        rules = (
            (r"\b(график\w*|диаграмм\w*|статистик\w*|стат[уы]|гонк\w*\s+лидеров|активност\w*|флудер\w*|облако\s+слов|чарт\w*|аналитик\w*\s+чат\w*|сколько\s+сообщений)\b",
             "Справка: если пойдёшь в `python_repl`, там есть готовые рецепты `read_skill('chat_analytics')` (графики/таблицы) и `read_skill('chat_leader_race_gif')` (плавная анимированная гонка лидеров PIL+ffmpeg MP4/GIF)."),
            (r"\b(демотиватор\w*|коллаж\w*|подпись\s+на\s+(?:фот\w*|картинк\w*)|наложи\s+текст|мем\s+из\s+(?:фот\w*|ав\w*)|склей\s+ав\w*)\b",
             "Справка: если пойдёшь в `python_repl`, там есть рецепт `read_skill('memes_and_collages')` (Pillow + FONT_BOLD)."),
            (r"\b(кружок|кружоч\w*|видео-?стикер\w*|субтитр\w*|с\s+тем\s*,?\s*что\s+он\s+(?:там\s+)?сказал|гифк\w*\s+из\s+(?:кружк|видео)|стикер\w*\s+из\s+(?:кружк|видео))\b",
             "Справка: для кружка/видео с субтитрами есть готовый инструмент `video_to_meme` (или ручная сборка в `python_repl` по рецепту `read_skill('video_and_stickers')`)."),
            (r"\b(гифк\w*|gif|видео-?мем\w*|обреж\w*\s+видео|ускор\w*\s+видео|выреж\w*\s+стикер\w*|преврати\s+в\s+гиф\w*)\b",
             "Справка: для видео/гифок есть `video_to_meme`, а в `python_repl` — рецепт `read_skill('video_and_stickers')`."),
            (r"\b(qr[-\s]?код\w*|уравнени\w*|интеграл\w*|производн\w*|матриц\w*|симуляц\w*|вероятност\w*|sympy|реши\s+задач\w*)\b",
             "Справка: если пойдёшь в `python_repl`, там есть рецепт `read_skill('math_qr_code')` (sympy + numpy + qrcode)."),
            (r"\b(опрос\w*|голосован\w*|викторин\w*|розыгрыш\w*|рандомайзер\w*|кинь\s+кубик|слоты|дартс)\b",
             "Справка: если пойдёшь в `python_repl`, там есть рецепт `read_skill('chat_games_and_polls')` (send_poll + send_dice)."),
            (r"(не\s+добавил\w*|не\s+найден\w*|ссылк\w*\s+не\s+работ\w*|не\s+удалил\w*|ты\s+(?:соврал|вр[её]ш|наврал))",
             "Справка: не придумывай отмазки — реальное состояние всегда можно проверить через `sticker_pack(action='info')` или `chat_read_history`."),
            (r"\b(стикер\w*|стикерпак\w*|нарисуй|арт\w*|наделай\s+стикер\w*)\b",
             "Справка: для стикеров/артов доступны `find_chat_references` / `pinterest` / `web_image_search`; в `generate_sticker_set` пустой `custom_pack_title` добавляет в общий стикерпак."),
            (r"\b(истори\w*\s+чат\w*|перв\w+\s+сообщени\w*|все\s+раздел\w*|разных\s+раздел\w*|сколько\s+(?:всего|раз|человек)|за\s+вс[её]\s+время|найди\s+(?:все|вс[её]|когда|кто)|собери\s+(?:инф|факт|все))\b",
             "Справка: если пойдёшь в `python_repl` за сложными срезами истории — есть рецепт `read_skill('deep_research_and_context')`."),
            (r"\b(погугли\w*|загугли\w*|найди\s+в\s+(?:инете|интернете|сети)|проверь\s+в\s+(?:инете|интернете|сети)|свеж\w+\s+новост\w*|последн\w+\s+(?:новост\w*|верси\w*|релиз\w*)|документаци\w*\s+сайт\w*|обойди\s+сайт|карта\s+сайта|сравни\s+альтернатив\w*|бенчмарк\w*)\b",
             "Справка: если понадобится пакетный веб-ресёрч в `python_repl` — есть рецепт `read_skill('web_and_files')` (`tavily_api`)."),
        )
        for pat, hint in rules:
            if re.search(pat, low):
                return hint
        return ""

    @staticmethod
    def _detect_ungrounded_claim(draft: str, ok_tools: set[str]) -> str:
        """Detect when the model claims to have executed a mutating action or deep lookup WITHOUT calling the tool."""
        txt = (draft or "").strip()
        if not txt:
            return ""
        low = txt.lower()
        # Ignore honest negative statements ("не смог добавить", "не вышло удалить", "не нашёл в истории")
        if re.search(r"\bне\s+(?:смог|вышл\w*|получил\w*|удал\w*|добав\w*|залил\w*|сохран\w*|наш[её]л\w*|поставил\w*|сработал\w*)", low):
            return ""
        art_tools = {"generate_art", "generate_sticker_set", "sticker_pack", "add_to_sticker_pack", "video_to_meme", "python_repl"}
        if not (ok_tools & art_tools):
            if re.search(
                r"(?:залил\w*|добавил\w*|докинул\w*)\s+(?:(?:все|их|нов\w+|эт\w+|стикер\w*)\s+){0,3}в\s+(?:сво[йеё]\s+|общ\w+\s+|официальн\w+\s+)?(?:стикер)?пак\b"
                r"|\bсет\s+варится\b"
                r"|\b(?:нарисовал|нарезал)\s+(?:и\s+нарезал|сет|стикер\w*)\b",
                low,
            ):
                return "заявлена генерация/заливка в стикерпак без вызова generate_art/generate_sticker_set/sticker_pack"
        if not (ok_tools & {"delete_my_message", "python_repl"}):
            if re.search(r"\b(?:удалил|убрал|ст[её]р)\s+(?:(?:сво[иё]|последн\w+|прошл\w+|эт\w+|\d+)\s+){0,3}сообщени\w*", low):
                return "заявлено удаление сообщений без вызова delete_my_message"
        if not (ok_tools & {"reminders", "schedule_followup", "python_repl"}):
            if re.search(r"\b(?:поставил|запланировал|создал)\s+напоминани\w*", low):
                return "заявлена установка напоминания без вызова reminders"
        read_tools = {
            "chat_read_history", "chat_search", "chat_read_context", "chat_ant_search",
            "get_chat_digest", "hybrid_search", "find_chat_references", "recall", "memory_open",
            "web_search", "web_image_search", "fetch_url", "web_research",
            "web_digest_link", "pinterest", "python_repl",
        }
        if not (ok_tools & read_tools):
            if re.search(
                r"\b(?:поискал|порылся|проверил|наш[её]л)\s+(?:по\s+|в\s+)?(?:истори\w+\s+чат\w*|архив\w+\s+чат\w*|интернет\w*|сет[иь]|гугл\w*)",
                low,
            ):
                return "заявлен поиск по истории чата/интернету без вызова инструментов поиска"
        return ""

    @staticmethod
    def _detect_lazy_analytics(trigger_text: str, ok_tools: set[str]) -> str:
        """Agentic Pre-Flight Gate: catch lazy top-of-head answers on complex analytical/search queries
        about the chat or chatters when ZERO search/history/digest/python tools were called!"""
        read_tools = {
            "chat_read_history", "chat_search", "chat_read_context", "chat_ant_search",
            "get_chat_digest", "hybrid_search", "find_chat_references", "recall", "memory_open",
            "web_search", "web_image_search", "fetch_url", "web_research",
            "web_digest_link", "pinterest", "python_repl",
        }
        if ok_tools & read_tools:
            return ""
        low = (trigger_text or "").strip().lower()
        if len(low) < 16:
            return ""
        patterns = (
            (r"\b(?:проанализируй|разбери|изучи|исследуй)\s+(?:весь\s+|этот\s+)?(?:чат|участник\w*|чатер\w*|активност\w*|переписк\w*|истори\w*)",
             "аналитический запрос по чату/участникам без вызова инструментов чтения истории"),
            (r"\b(?:кто\s+(?:чаще|больше|меньше|перв\w+|активн\w+)|топ[\s-]?\d*\s+(?:участник\w*|флудер\w*|чатер\w*|активн\w*)|статистик\w*\s+(?:по\s+)?чат\w*)",
             "статистический/сравнительный запрос по чату без поиска по истории"),
            (r"\b(?:собери|вытащи|найди)\s+(?:все|вс[её]|список)\s+(?:сообщени\w*|упоминани\w*|спор\w*|мем\w*|цитат\w*|угадайк\w*|арт\w*|рефер\w*)",
             "поисковый запрос «собери все...» без инструментов поиска"),
            (r"\b(?:что\s+(?:ты\s+)?думаешь\s+о\s+каждом|характеристик\w*\s+(?:всех|каждого)\s+(?:участник\w*|чатер\w*)|за\s+(?:вс[её]\s+время|месяц|недел\w+|год)\s+(?:в\s+чате|писал|было))",
             "обзор участников/периода чата без сбора реального контекста"),
        )
        for pat, reason in patterns:
            if re.search(pat, low):
                return reason
        return ""

    @staticmethod
    def _detect_lazy_shrug(
        trigger_text: str, draft: str, ok_tools: set[str], *, has_reply: bool = False
    ) -> str:
        """Epistemic Anti-Shrug Gate: catch unverified 'хз / не знаю / не помню / не говорили' replies
        when ZERO chat/memory/web lookup tools were called yet."""
        read_tools = {
            "chat_read_history", "chat_search", "chat_read_context", "chat_ant_search",
            "get_chat_digest", "hybrid_search", "find_chat_references", "recall", "memory_open",
            "web_search", "web_image_search", "web_extract", "fetch_url", "web_research",
            "web_digest_link", "pinterest", "python_repl", "count_mentions", "chat_topics",
            "chat_inspect_image", "media_vault", "check_my_quota", "sticker_pack",
        }
        if ok_tools & read_tools:
            return ""
        d_txt = (draft or "").strip()
        if len(d_txt) < 6 or len(d_txt) > 480:
            return ""
        d_low = d_txt.lower().replace("ё", "е")
        shrug_re = re.search(
            r"(?:\bхз\s+(?:что|кто|где|когда|про\s+что|че|чего)\b"
            r"|\bне\s+знаю(?:,|\s)+(?:что|кто|где|когда|про\s+что|че|чего)\b"
            r"|\bмы\s+(?:про|об?)\s+[^.!?\n]{1,35}\s+не\s+говорили\b"
            r"|\bне\s+помню\b|\bпонятия\s+не\s+имею\b|\bбез\s+понятия\b|\bне\s+в\s+курсе\b)",
            d_low,
        )
        if not shrug_re:
            return ""
        t_low = (trigger_text or "").strip().lower().replace("ё", "е")
        # Never gate pure casual greetings/smalltalk
        if re.fullmatch(r"(?:славик[,!\s]*)?(?:(?:привет|ку|здаров\w*|хай|йоу|как\s+(?:дела|сам|жизнь|ты)|че\s+(?:как|делаешь)|ты\s+тут|живой|ок|ага|понял|спасиб\w*|пасиб)[,?!.\s]*)+", t_low):
            return ""
        looks_checkable = bool(
            has_reply
            or "?" in t_low
            or len(t_low) >= 14
            or re.search(
                r"(?:снова|опять|еще\s+раз|помнишь|напомни|выше|раньше|кто|что|где|когда|почему|сколько|какой|какая|какие|откуда|про\s+[a-zа-я0-9])",
                t_low,
            )
            or re.search(r'[«"\x27][^«»"\x27]{2,30}[»"\x27]', trigger_text or "")
        )
        if not looks_checkable:
            return ""
        return "ответ «хз / не знаю / не помню» без предварительной проверки чата или сети"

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

    async def _auto_archive_chat_media(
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

            if media_label not in ("фото", "картинка-файл", "стикер"):
                return
            size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
            if size > 6_000_000:
                return

            pack_short = ""
            st_emoji = ""
            is_sticker = (media_label == "стикер")
            if is_sticker and isinstance(getattr(msg, "media", None), MessageMediaDocument) and msg.media.document:
                attrs = msg.media.document.attributes or []
                st_attr = next((a for a in attrs if isinstance(a, DocumentAttributeSticker)), None)
                if st_attr:
                    st_emoji = (getattr(st_attr, "alt", "") or "").strip()[:4]
                    ss = getattr(st_attr, "stickerset", None)
                    pack_short = str(getattr(ss, "short_name", "") or getattr(ss, "id", "") or "").strip()[:48]
                if pack_short and await self.db.count_chat_auto_pack_stickers(chat_id, pack_short) >= 3:
                    return

            raw, _ = await download_best_visual(self.client, msg, max_bytes=12_000_000)
            if not raw or len(raw) < 400:
                return

            dh = compute_dhash(raw)
            if not dh:
                return
            dup_item = await self.db.find_media_by_dhash(chat_id, dh)
            if dup_item:
                dup_desc = str(dup_item.get("vision_desc") or "").strip()
                if dup_desc:
                    try:
                        await self.db.update_message_media_desc(chat_id, int(msg.id), dup_desc[:500])
                    except Exception:
                        pass
                return

            # Fail-closed NSFW safety gate BEFORE saving into gallery!
            if not chat.get("allow_nsfw", 0):
                _aux_g = chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                _main_g = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                verdict = await self.media_gate.check_bytes(
                    raw,
                    mime_hint=mime or "image/jpeg",
                    vision_model=(chat.get("vision_model_override") or _aux_g),
                    fallback_models=[m for m in (_aux_g, _main_g) if m],
                    chat_id=chat_id,
                    user_id=sender_id,
                    label=f"auto_gallery:{media_label}",
                )
                if not verdict.get("safe"):
                    return

            # Compact resize so disk stays lean (~40-120 KB per item)
            def _compress_sync(b: bytes, as_webp: bool) -> tuple[bytes, str, str]:
                with Image.open(io.BytesIO(b)) as im_raw:
                    im = ImageOps.exif_transpose(im_raw)
                    if as_webp:
                        im = im.convert("RGBA")
                        im.thumbnail((512, 512), Image.Resampling.LANCZOS)
                        out = io.BytesIO()
                        im.save(out, format="WEBP", quality=85, method=4)
                        return out.getvalue(), "image/webp", "webp"
                    im = im.convert("RGB")
                    im.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
                    out = io.BytesIO()
                    im.save(out, format="JPEG", quality=82, optimize=True)
                    return out.getvalue(), "image/jpeg", "jpg"

            comp_bytes, comp_mime, ext = await asyncio.to_thread(_compress_sync, raw, is_sticker)

            desc = (existing_desc or "").strip()
            if not desc or len(desc) < 12:
                vis_mdl = chat.get("vision_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                v_prompt = (
                    "Кратко (1-2 предложения на русском) опиши стиль, персонажа, эмоции и текст этого стикера для базы референсов чата."
                    if is_sticker else
                    "Кратко (1-2 предложения на русском) опиши кто/что изображено, стиль и текст на этой картинке для визуальной памяти чата."
                )
                try:
                    desc = (await self.llm.vision_describe(comp_bytes, mime_type=comp_mime, prompt=v_prompt, model=vis_mdl) or "").strip()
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
                (caption[:80] if caption.strip() else f"Фото от {sender_name}")
            )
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
                await self.vec_mem.index_items([{
                    "chat_id": chat_id,
                    "thread_id": 0,
                    "kind": "vault",
                    "ref_id": int(vid),
                    "ts": now,
                    "author": f"галерея #{vid} [{media_label} от {sender_name}]",
                    "text": f"{title} {tags_str} {desc} {caption}".strip(),
                }])
                # Ref Engine 2.0: separate caption_text, local Tesseract ocr_text (pixels!) & visual_desc
                try:
                    await self.ref_engine.index_media_record(
                        chat_id=chat_id,
                        source_kind="vault",
                        source_ref=str(vid),
                        media_kind=media_label,
                        file_path=str(fp),
                        caption_text=str(caption or ""),
                        visual_desc=str(desc or ""),
                    )
                except Exception as ocr_e:
                    log.debug("RefEngine OCR index skipped: %s", ocr_e)
                await self.db.rotate_chat_auto_gallery(chat_id, max_auto=160)
        except Exception as e:
            log.debug("auto_archive_chat_media skipped chat=%s msg=%s: %s", chat_id, getattr(msg, "id", 0), e)

    async def _describe_incoming_media(self, msg, chat: dict[str, Any]) -> tuple[str, str]:
        if not msg or not msg.media:
            return "", ""
        label, cheap_desc = self._media_label(msg)
        vis_mdl = chat.get("vision_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
        aud_mdl = chat.get("audio_model_override") or self.settings.default_audio_model
        size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
        try:
            if isinstance(msg.media, MessageMediaPhoto):
                raw = await self.client.download_media(msg, file=bytes)
                if raw:
                    return "фото", await self.llm.vision_describe(
                        raw,
                        mime_type="image/jpeg",
                        prompt=(
                            "Кратко и точно опиши на русском, что изображено на картинке (2–3 предложения). "
                            "Если это график, диаграмма или таблица — обязательно перечисли заголовок, цвета и значения ключевых сегментов/легенды."
                        ),
                        model=vis_mdl,
                    )
                return "фото", ""
            if isinstance(msg.media, MessageMediaDocument) and msg.media.document:
                doc = msg.media.document
                mime = doc.mime_type or ""
                if label == "стикер":
                    desc = cheap_desc
                    if mime == "image/webp" and size <= 1_000_000:
                        raw = await self.client.download_media(msg, file=bytes)
                        if raw:
                            vd = await self.llm.vision_describe(
                                raw, mime_type="image/webp",
                                prompt="Кратко (до 12 слов) опиши этот стикер и его эмоцию.",
                                model=vis_mdl,
                            )
                            if vd:
                                desc = vd
                    elif mime in ("video/webm", "application/x-tgsticker"):
                        thumb, t_mime = await download_best_visual(self.client, msg, max_bytes=8_000_000)
                        if thumb:
                            vd = await self.llm.vision_describe(
                                thumb, mime_type=t_mime or "image/png",
                                prompt="Кратко (до 12 слов) опиши этот стикер и его эмоцию.", model=vis_mdl,
                            )
                            desc = vd or desc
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
                    if size <= 12_000_000:
                        raw_v = await self.client.download_media(msg, file=bytes)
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
                            prompt="Кратко (1 предложение) опиши этот кадр кружка.", model=vis_mdl,
                        )
                        if vd:
                            parts_desc.append(f"Кадр: {vd}")
                    return label, " | ".join(parts_desc)
                if label in ("гифка", "видео"):
                    thumb, t_mime = await download_best_visual(self.client, msg, max_bytes=12_000_000)
                    if thumb:
                        vd = await self.llm.vision_describe(
                            thumb, mime_type=t_mime or "image/png",
                            prompt=f"Кратко (1 предложение) опиши этот кадр ({label}).", model=vis_mdl,
                        )
                        return label, vd
                    return label, ""
                if mime in ("image/jpeg", "image/png", "image/webp") and size <= MAX_IMAGE_BYTES:
                    raw = await self.client.download_media(msg, file=bytes)
                    if raw:
                        return "картинка-файл", await self.llm.vision_describe(raw, mime_type=mime, model=vis_mdl)
                return label, ""
        except Exception as e:
            log.debug("Media describe error: %s", e)
        return label or type(msg.media).__name__, cheap_desc

    async def _classify_trigger(self, event, text: str, chat: dict[str, Any], is_dm: bool) -> Optional[str]:
        """Classify why Slavik should reply: 'direct' | 'spontaneous' | 'context_ai' | None."""
        if is_dm:
            return "direct" if (event.sender_id == self.settings.owner_id or bool(chat.get("enabled"))) else None

        if not chat.get("enabled"):
            return None
        if not _in_active_hours(chat.get("active_hours", "")):
            return None

        low = (text or "").lower()
        # Do NOT butt in when someone explicitly starts a message with @mention of an ignored bot/user in DB
        stripped = low.lstrip()
        if stripped.startswith("@"):
            first_tok = stripped.split(None, 1)[0].rstrip(",:!?.;")
            if len(first_tok) >= 2 and await self.db.is_user_ignored(0, first_tok[1:]):
                return None

        # Independent combinable reply triggers (all enabled modes work together)
        allow_mentions = bool(chat.get("allow_mentions", 1))
        raw_mode = str(chat.get("reply_mode") or "").strip().lower()
        allow_random = bool(chat.get("allow_spontaneous"))
        allow_ctx_ai = bool(chat.get("allow_context_ai")) or (raw_mode == "context_ai")

        if allow_mentions:
            if event.is_reply:
                try:
                    rep = await event.get_reply_message()
                    if rep and self.me and rep.sender_id == self.me.id:
                        return "direct"
                except Exception:
                    pass

            if self.me and self.me.username and f"@{self.me.username.lower()}" in low:
                return "direct"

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
                    return "direct"

        if allow_random and len(low) >= 8:
            try:
                chance = max(0.0, min(1.0, float(chat.get("spontaneous_chance") or 0.0)))
            except (TypeError, ValueError):
                chance = 0.0
            if chance > 0 and random.random() < chance:
                return "spontaneous"

        if allow_ctx_ai:
            if await self._decide_context_reply(event, text, chat):
                return "context_ai"

        return None

    async def _is_triggered(self, event, text: str, chat: dict[str, Any], is_dm: bool) -> bool:
        kind = await self._classify_trigger(event, text, chat, is_dm)
        if kind:
            cid = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
            mid = int(getattr(event, "id", 0) or 0)
            if cid and mid:
                self._trigger_kinds[(cid, mid)] = kind
                while len(self._trigger_kinds) > 256:
                    self._trigger_kinds.popitem(last=False)
            return True
        return False

    async def _decide_context_reply(self, event, text: str, chat: dict[str, Any]) -> bool:
        """Context-aware trigger powered by Gemini Decision-1 (`decision_evaluate`).
        Evaluates recent chat context to decide whether Славик should naturally join the conversation.
        Fail-closed on errors/timeouts and guarded by per-chat cooldown + single-flight lock."""
        chat_id = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
        if not chat_id:
            return False
        raw_txt = (text or "").strip()
        has_media = bool(getattr(getattr(event, "message", None), "media", None))
        if len(raw_txt) < 4 and not has_media:
            return False
        # Avoid triggering on other bots in contextual mode
        try:
            snd = await event.get_sender()
            if snd and getattr(snd, "bot", False):
                return False
            sender_name = (
                " ".join(x for x in (getattr(snd, "first_name", ""), getattr(snd, "last_name", "")) if x).strip()
                or getattr(snd, "username", "")
                or "Участник"
            )
        except Exception:
            sender_name = "Участник"

        now = time.time()
        try:
            cooldown_sec = max(5, min(3600, int(chat.get("context_reply_cooldown_sec") or 25)))
        except (TypeError, ValueError):
            cooldown_sec = 25
        if now - self._last_ctx_decision_ts.get(chat_id, 0.0) < cooldown_sec:
            return False
        if chat_id in self._ctx_decision_inflight:
            return False

        try:
            threshold = max(0.40, min(0.95, float(chat.get("context_reply_threshold") or 0.68)))
        except (TypeError, ValueError):
            threshold = 0.68

        self._ctx_decision_inflight.add(chat_id)
        try:
            thread_id = self._extract_thread_id(getattr(event, "message", None))
            recent = await self.db.get_recent_messages(
                chat_id, limit=10, thread_id=thread_id if thread_id > 0 else None
            )
            cur_mid = int(getattr(event, "id", 0) or 0)
            lines: list[str] = []
            for r in recent:
                if int(r.get("msg_id") or 0) == cur_mid:
                    continue
                who = "Славик (я)" if r.get("is_bot") else (r.get("sender_name") or "Участник")
                body = (r.get("text") or "").strip()
                if not body and r.get("media_desc"):
                    body = f"[{r.get('media_type') or 'медиа'}: {str(r.get('media_desc'))[:120]}]"
                if body:
                    lines.append(f"{who}: {body[:260]}")
            latest_body = raw_txt[:400] or "[медиа без подписи]"
            state_str = (
                f"Чат: {chat.get('title') or chat_id}\n"
                f"Последние реплики:\n" + ("\n".join(lines[-9:]) if lines else "(тихо)") + "\n\n"
                f"[НОВОЕ СООБЩЕНИЕ] {sender_name}: {latest_body}"
            )
            q_map = {
                "should_reply": {
                    "type": "noul",
                    "question": (
                        "Есть ли в [НОВОЕ СООБЩЕНИЕ] и контексте содержательный повод живому участнику Славику "
                        "вклиниться прямо сейчас и принести в разговор что-то НОВОЕ (факт, аргумент, мнение, поворот темы)?"
                    ),
                    "true": (
                        "Новое сообщение поднимает предметную тему, спор, открытый вопрос в чат, новость или "
                        "продолжает недавний диалог со Славиком — и Славик может реально дополнить беседу новой мыслью, "
                        "фактом, контраргументом или неожиданным углом."
                    ),
                    "false": (
                        "Участники общаются строго 1-на-1 между собой, кидают односложную реакцию / короткий коммент "
                        "под мемом или видео без темы для развития, Славик только что говорил или единственное, что тут "
                        "можно сделать — поддакнуть и пересказать чужую фразу другими словами."
                    ),
                }
            }
            res = await self.llm.decision_evaluate(
                state=state_str,
                questions=q_map,
                model="gemini-decision-1",
                session_key=f"ctx_reply_{chat_id}",
                timeout=8.0,
            )
            ans = (res.get("answers") or {}).get("should_reply") or {}
            score = float(ans.get("noul") or 0.0)
            ok = score >= threshold
            # Record cooldown on every completed decision (slightly shorter when silent so busy chats still breathe)
            self._last_ctx_decision_ts[chat_id] = time.time() if ok else (time.time() - cooldown_sec * 0.5)
            emit_event(
                "context_decision",
                chat_id=chat_id,
                msg_id=cur_mid,
                state={"triggered": ok, "mode": "context_ai"},
                data={
                    "score": round(score, 3),
                    "threshold": round(threshold, 2),
                    "model": str(res.get("model") or "gemini-decision-1"),
                    "sender": sender_name[:50],
                },
                echo_info=ok,
            )
            return ok
        except Exception as e:
            log.debug("Context reply decision failed chat=%s (fail-closed): %s", chat_id, e)
            return False
        finally:
            self._ctx_decision_inflight.discard(chat_id)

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
        emit_event(
            "message_delete",
            chat_id=int(chat_id),
            data={"source": "telegram_event", "msg_ids": del_ids[:20], "count": len(del_ids)},
        )

        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled") or not chat.get("allow_deletion_react", 0):
            return
        if not _in_active_hours(chat.get("active_hours", "")):
            return
        _, hour, _ = self.living._today_local()
        if 1 <= hour < 9:
            return
        for row in cand_rows[:3]:
            if not row or row.get("is_bot"):
                continue
            age = time.time() - float(row.get("ts") or 0)
            txt = (row.get("text") or "").strip()
            if age > 180 or len(txt) < 6:
                continue
            # Roll the dice BEFORE consuming the cooldown (previously a failed roll still burned 10 minutes)
            if random.random() > 0.35:
                return
            if not self.living.can_react_to_deletion(chat_id, cooldown_sec=600.0):
                return
            sname = row.get("sender_name") or "кто-то"
            aux = chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
            res = await self.llm.chat_complete(
                [{"role": "user", "content": (
                    f"Ты Славик. Участник {sname} только что написал в чат и сразу удалил своё сообщение. "
                    "Скинь ОДНУ короткую ироничную живую реплику (до 10 слов, без кавычек), типа "
                    "'поздно, я уже видел ахаха' / 'эй, куда удалил'. СТРОГО не цитируй и не пересказывай "
                    "удалённый текст — человек мог удалить что-то личное."
                )}],
                model=aux, temperature=0.85, reasoning_effort="none", max_tokens=400, session_key=f"del_{chat_id}",
            )
            line = (res.get("content") or "").strip().strip('"«»')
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

    async def _handle_reaction_update(self, upd) -> None:
        if not self.me or not getattr(upd, "reactions", None):
            return
        try:
            chat_id = tl_utils.get_peer_id(upd.peer)
        except Exception:
            return
        msg_id = int(getattr(upd, "msg_id", 0) or 0)
        # Only reactions to SLAVIK's own messages say something about attitude towards him
        own = self.sender.is_own_message(chat_id, msg_id)
        if not own:
            row = await self.db.get_message_by_id(chat_id, msg_id)
            own = bool(row and row.get("is_bot"))
        if not own:
            return
        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled"):
            return
        recent_r = getattr(upd.reactions, "recent_reactions", None) or []
        for rr in recent_r[:5]:
            uid = getattr(getattr(rr, "peer_id", None), "user_id", None)
            if not uid or uid == self.me.id:
                continue
            em = getattr(getattr(rr, "reaction", None), "emoticon", "") or ""
            if not em:
                continue
            key = (chat_id, msg_id, int(uid), em)
            if key in self._seen_reactions:
                continue  # the same reaction is re-sent in every subsequent update
            self._seen_reactions[key] = time.time()
            while len(self._seen_reactions) > 5000:
                self._seen_reactions.popitem(last=False)
            _, r_delta, a_delta = self.living.classify_reaction(em)
            if r_delta or a_delta:
                try:
                    await self.memory_engine.nudge_portrait(
                        chat_id=chat_id,
                        user_id=int(uid),
                        trust_delta=(1 if r_delta > 0 else (-1 if r_delta < 0 else 0)),
                        friction_delta=(1 if a_delta > 0 else (-1 if a_delta < 0 else 0)),
                        only_if_exists=True,
                    )
                except Exception:
                    pass

    async def _save_bot_message(
        self, chat_id: int, msg_id: int, text: str, reply_to: Optional[int], thread_id: int = 0
    ) -> None:
        if not self.me:
            return
        clean_t = text.replace("||", "\n")
        await self.db.save_message(
            chat_id=chat_id,
            msg_id=msg_id,
            sender_id=self.me.id,
            sender_name=self.settings.bot_name,
            sender_username=self.me.username or "",
            reply_to_msg_id=reply_to,
            text=clean_t,
            is_bot=True,
            max_keep=self.settings.max_stored_msgs_per_chat,
            thread_id=thread_id,
        )
        self._spawn_bg(
            self.vec_mem.index_single_message(
                chat_id=chat_id, msg_id=msg_id, author=self.settings.bot_name, text=clean_t, thread_id=thread_id
            )
        )

    async def _agenda_ticker(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                if not self.client or not self.authorized:
                    continue
                _, hour, _ = self.living._today_local()
                now = time.time()
                due = await self.db.list_due_agenda(now, limit=8)
                for item in due:
                    iid = int(item["id"])
                    cid = int(item["chat_id"])
                    is_explicit = int(item.get("created_by") or 0) > 0
                    rec = str(item.get("recurrence") or "").strip()
                    tid = int(item.get("thread_id") or 0)
                    chat = await self.db.get_chat(cid)
                    if not chat or not chat.get("enabled"):
                        await self.db.mark_agenda_status(iid, "skipped")
                        await self.memory_engine.archive_slot(cid, f"agenda_{iid}")
                        continue
                    if not is_explicit and not chat.get("allow_proactive", 0):
                        await self.db.mark_agenda_status(iid, "skipped")
                        await self.memory_engine.archive_slot(cid, f"agenda_{iid}")
                        continue
                    if not is_explicit and 1 <= hour < 9:
                        # Defer night proactive items to 09:00 so they never starve explicit reminders in LIMIT 8!
                        await self.db.reschedule_agenda(iid, now + max(30, (9 - hour) * 60) * 60)
                        continue
                    if now - float(item["ping_at"]) > AGENDA_STALE_SEC:
                        nxt = compute_next_recurrence(float(item["ping_at"]), rec) if rec else None
                        if nxt:
                            await self.db.reschedule_agenda(iid, nxt)
                        else:
                            await self.db.mark_agenda_status(iid, "expired")
                            await self.memory_engine.archive_slot(cid, f"agenda_{iid}")
                        continue
                    if not is_explicit and (
                        not _in_active_hours(chat.get("active_hours", ""))
                        or (now - self._last_proactive.get(cid, 0.0) < PROACTIVE_MIN_GAP_SEC)
                    ):
                        # Outside the chat's hours or pinged recently: postpone instead of spamming
                        await self.db.reschedule_agenda(iid, now + 30 * 60)
                        continue
                    await self.db.mark_agenda_status(iid, "sending")
                    try:
                        mdl = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                        res = await self.llm.chat_complete(
                            [{"role": "user", "content": (
                                f"Ты Славик. Наступило время напоминания для {item['target_user']}: «{item['about']}». "
                                "Напиши короткое, естественное и понятное сообщение в чат (1–2 короткие фразы, как живой друг)."
                            )}],
                            model=mdl, temperature=0.8, reasoning_effort="none", max_tokens=400, session_key=f"agenda_{cid}",
                        )
                        txt = _ECHO_PREFIX_RE.sub("", (res.get("content") or "").strip()) or f"⏰ {item['target_user']}, напоминаю: {item['about']}"
                        sent = await self.sender.send_burst(
                            self.client, cid, txt,
                            reply_to=(tid if tid > 0 else None),
                            burst_enabled=False,
                            human_typos=bool(chat.get("human_typos", 0)),
                            allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                        )
                        if sent:
                            await self._save_bot_message(cid, sent[-1], txt, tid if tid > 0 else None, thread_id=tid)
                        if not is_explicit:
                            self._last_proactive[cid] = time.time()
                        nxt = compute_next_recurrence(float(item["ping_at"]), rec) if rec else None
                        if nxt:
                            await self.db.reschedule_agenda(iid, nxt)
                            await self.db.mark_agenda_status(iid, "pending")
                        else:
                            await self.db.mark_agenda_status(iid, "sent")
                            await self.memory_engine.archive_slot(cid, f"agenda_{iid}")
                    except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                        await self._handle_chat_access_error(cid, str(chat.get("title") or ""), ae)
                        await self.db.mark_agenda_status(iid, "skipped")
                        await self.memory_engine.archive_slot(cid, f"agenda_{iid}")
                    except Exception as e:
                        log.warning("agenda item %s failed: %s", iid, e)
                        await self.db.mark_agenda_status(iid, "failed")
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.debug("agenda_ticker error: %s", e)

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
        return f"[переслано от {src_label}] {raw_text}".strip()

    async def _handle_incoming(self, event) -> None:
        if not self.me:
            return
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
            if not is_owner and await self.db.is_user_ignored(sender_id, sender_username):
                return
            sender_name = (
                "Owner"
                if is_owner
                else (
                    f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip()
                    or getattr(sender, "title", "")
                    or str(sender_id)
                )
            )
        text = event.raw_text or ""

        thread_id = self._extract_thread_id(event.message)
        # In Telegram Forum supergroups, forum_topic=True with reply_to_top_id=None means "message in topic", NOT reply!
        rt_hdr = getattr(event, "reply_to", None)
        if rt_hdr and getattr(rt_hdr, "forum_topic", False) and getattr(rt_hdr, "reply_to_top_id", None) is None:
            reply_to_id = None
        else:
            reply_to_id = rt_hdr.reply_to_msg_id if rt_hdr else None

        if is_other_bot:
            if not chat.get("enabled") or is_dm:
                return
            bot_disp = f"{sender_name} [бот]" if "[бот]" not in sender_name else sender_name
            stored_bot_txt = self._format_forwarded_text(event.message, text)
            b_ml, b_mc = self._media_label(event.message) if event.media else ("", "")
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
            )
            if stored_bot_txt.strip() or b_mc.strip():
                self._spawn_bg(
                    self.vec_mem.index_single_message(
                        chat_id=chat_id, msg_id=event.id, author=bot_disp,
                        text=stored_bot_txt, media_desc=b_mc, thread_id=thread_id,
                    )
                )
            return

        try:
            if await self.commands.try_handle(
                self.client, event, text, sender_id, sender_name, is_dm, is_owner=is_owner
            ):
                return
        except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
            await self._handle_chat_access_error(chat_id, chat_title, ae)
            return

        if not chat.get("enabled") and not (is_dm and is_owner):
            return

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
        stored_text = self._format_forwarded_text(event.message, text)
        m_label, m_cheap = self._media_label(event.message) if event.media else ("", "")
        await self.db.save_message(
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
        )
        if stored_text.strip() or m_cheap.strip():
            self._spawn_bg(
                self.vec_mem.index_single_message(
                    chat_id=chat_id, msg_id=event.id, author=sender_name,
                    text=stored_text, media_desc=m_cheap, thread_id=thread_id,
                )
            )
        msg_cnt, p_cnt = self.memory.bump_user_cadence(chat_id, sender_id)

        if msg_cnt == 1 or msg_cnt >= 15:
            self._spawn_bg(self.memory.maybe_update_user_facts(chat_id, sender_id, sender_name, sender_username))
        if p_cnt == 1 or p_cnt >= 14:
            self._spawn_bg(
                self.memory.maybe_update_person_portrait(
                    chat_id, sender_id, sender_name, sender_username, owner_id=self.settings.owner_id
                )
            )
        _cc = self._msg_since_compress.get(chat_id, 0) + 1
        if _cc >= 15:
            self._msg_since_compress[chat_id] = 0
            self._spawn_bg(self.memory.maybe_compress_history(chat_id))
        else:
            self._msg_since_compress[chat_id] = _cc

        triggered = await self._is_triggered(event, text, chat, is_dm)
        trigger_kind = self._trigger_kinds.pop((chat_id, int(event.id)), "direct") if triggered else ""
        emit_event(
            "trigger_eval",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=event.id,
            state={
                "triggered": bool(triggered),
                "trigger_kind": trigger_kind,
                "enabled": bool(chat.get("enabled")),
                "is_dm": is_dm,
                "thread_id": thread_id,
            },
            data={"sender": sender_name[:50], "preview": text[:120]},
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
            items_a = (done_a or {}).get("items") or [a_item]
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
                    elif ev_i.media and ml_i in ("фото", "картинка-файл", "стикер"):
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
                ids_lbl = ", ".join(f"#{it['msg_id']}" for it in items_a[:10])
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
            elif event.media and m_label in ("фото", "картинка-файл", "стикер"):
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

        # Anti-flood "скорострел" check (Orbitum-style!) before spending tokens.
        # The in-flight slot is claimed synchronously (no await between check and set) so two messages
        # arriving at the same time can't both slip through.
        ukey = (chat_id, sender_id)
        st_inf = self._user_inflight.get(ukey)
        if st_inf is not None:
            _max_inf = 4 if int(sender_id) == int(self.settings.owner_id) else 2
            if st_inf["active"] >= _max_inf:
                st_inf["dropped"] = st_inf.get("dropped", 0) + 1
                emit_event(
                    "quota_check",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=event.id,
                    ok=False,
                    state={"reason": "inflight_flood", "active": st_inf["active"], "dropped": st_inf["dropped"]},
                )
                if not st_inf["warned"] and not bool(chat.get("silent_on_limit")):
                    st_inf["warned"] = True
                    try:
                        await self.sender.send_burst(
                            self.client, chat_id,
                            "Подожди, скорострел, я ещё на прошлое не ответил",
                            reply_to=event.id, burst_enabled=False,
                            allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                            thread_id=thread_id,
                        )
                    except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                        await self._handle_chat_access_error(chat_id, chat_title, ae)
                return
            st_inf["active"] += 1
        else:
            st_inf = {"active": 1, "dropped": 0, "warned": False}
            self._user_inflight[ukey] = st_inf

        try:
            q = await self.quotas.check_and_consume(chat_id, sender_id, kind="msg", is_dm=is_dm)
            emit_event(
                "quota_check",
                chat_id=chat_id,
                user_id=sender_id,
                msg_id=event.id,
                ok=bool(q.allowed),
                state={"kind": "msg", "allowed": bool(q.allowed), "reason": str(getattr(q, "reason", "") or "")},
                echo_info=(not q.allowed),
            )
            if not q.allowed:
                if q.should_warn and q.warning_text:
                    try:
                        await self.sender.send_burst(
                            self.client, chat_id, q.warning_text, reply_to=event.id, burst_enabled=False,
                            allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                            thread_id=thread_id,
                        )
                    except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                        await self._handle_chat_access_error(chat_id, chat_title, ae)
                return

            async with self._chat_lock(chat_id):
                # Re-read chat config after waiting for lock so /слвыкл or settings edits apply immediately!
                fresh_chat = await self.db.get_chat(chat_id)
                if fresh_chat:
                    chat = fresh_chat
                if not chat.get("enabled") and not (is_dm and is_owner):
                    emit_event("state_change", chat_id=chat_id, msg_id=event.id, state={"aborted": "chat_disabled_during_wait"})
                    return
                media_evs = [ev_a for ev_a in album_events if getattr(ev_a, "media", None)][:4]
                if media_evs:
                    descs_list = await asyncio.gather(
                        *(self._describe_incoming_media(ev_a.message, chat) for ev_a in media_evs),
                        return_exceptions=True,
                    )
                    for ev_a, d_res in zip(media_evs, descs_list):
                        if isinstance(d_res, BaseException):
                            continue
                        m_type, m_desc = d_res
                        ev_txt = self._format_forwarded_text(ev_a.message, ev_a.raw_text or "")
                        ev_rt = (ev_a.reply_to.reply_to_msg_id if getattr(ev_a, "reply_to", None) else reply_to_id)
                        if m_desc:
                            await self.db.save_message(
                                chat_id=chat_id, msg_id=ev_a.id, sender_id=sender_id,
                                sender_name=sender_name, sender_username=sender_username,
                                reply_to_msg_id=ev_rt, text=ev_txt,
                                media_type=m_type, media_desc=m_desc, is_bot=False,
                                thread_id=thread_id,
                            )
                            self._spawn_bg(
                                self.vec_mem.index_single_message(
                                    chat_id=chat_id, msg_id=ev_a.id, author=sender_name,
                                    text=ev_txt, media_desc=m_desc, thread_id=thread_id,
                                )
                            )
                        if m_type in ("фото", "картинка-файл", "стикер"):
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
                if event.is_reply and reply_to_id:
                    await self._ensure_reply_target_cached(event, chat_id, chat)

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
                )
        finally:
            cur_inf = self._user_inflight.get(ukey)
            if cur_inf is not None:
                cur_inf["active"] -= 1
                if cur_inf["active"] <= 0:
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
        rt, rd = ("", "")
        if msg.media:
            rt, rd = await self._describe_incoming_media(msg, chat) if need_desc else self._media_label(msg)
        r_sender = await msg.get_sender()
        rn = (
            f"{getattr(r_sender, 'first_name', '') or ''} {getattr(r_sender, 'last_name', '') or ''}".strip()
            or getattr(r_sender, "title", "") or str(msg.sender_id or 0)
        )
        ru = getattr(r_sender, "username", "") or ""
        txt = self._format_forwarded_text(msg, msg.raw_text or "")
        await self.db.save_message(
            chat_id=chat_id, msg_id=msg.id, sender_id=msg.sender_id or 0,
            sender_name=rn, sender_username=ru,
            reply_to_msg_id=(msg.reply_to.reply_to_msg_id if msg.reply_to else None),
            text=txt, media_type=rt, media_desc=rd,
            is_bot=bool(self.me and msg.sender_id == self.me.id),
            ts=msg.date.timestamp() if msg.date else None,
            commit=commit,
            thread_id=self._extract_thread_id(msg),
        )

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
        parent_id = rep.reply_to.reply_to_msg_id if rep.reply_to else None
        if parent_id and not await self.db.get_message_by_id(chat_id, int(parent_id)):
            try:
                gp = await self.client.get_messages(chat_id, ids=int(parent_id))
                if gp:
                    await self._cache_single_message(gp, chat_id, chat, describe_media=False)
            except Exception:
                pass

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
    ) -> None:
        turn_id = uuid.uuid4().hex[:10]
        eff_is_owner = (int(sender_id) == int(self.settings.owner_id)) if is_owner is None else bool(is_owner)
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
        summary_row = await self.db.get_summary(chat_id)
        tgt_for_recall = await self.db.get_message_by_id(chat_id, int(reply_to_id)) if reply_to_id else None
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
        trig_low_d = (trigger_text or "").lower()
        if trig_low_d:
            for m_r in reversed(recent):
                if len(focused_uids) >= 10:
                    break
                if m_r.get("is_bot"):
                    continue
                uid_r = int(m_r.get("sender_id") or 0)
                if uid_r <= 0 or uid_r in focused_uids:
                    continue
                sn_r = str(m_r.get("sender_name") or "").strip().lower()
                un_r = str(m_r.get("sender_username") or "").strip().lower()
                first_tok = sn_r.split()[0] if sn_r else ""
                if (un_r and len(un_r) >= 3 and un_r in trig_low_d) or (len(first_tok) >= 4 and first_tok[:4] in trig_low_d):
                    focused_uids.append(uid_r)
        # Hydrate out-of-window reply targets from the last 20 messages so old reply chains stay understandable
        recent_id_set = {int(m["msg_id"]) for m in recent if m.get("msg_id")}
        missing_rids: list[int] = []
        for m_r in reversed(recent[-20:]):
            rid_m = int(m_r.get("reply_to_msg_id") or 0)
            if rid_m > 0 and rid_m not in recent_id_set and rid_m not in missing_rids:
                missing_rids.append(rid_m)
                if len(missing_rids) >= 8:
                    break
        extra_reply_targets = await self.db.get_messages_by_ids(chat_id, missing_rids) if missing_rids else {}
        hist_lines = format_history_lines(
            recent,
            char_budget=self.settings.live_context_char_budget,
            owner_id=self.settings.owner_id,
            extra_reply_targets=extra_reply_targets,
        )
        recall_query = " ".join(filter(None, [
            trigger_text,
            quote_text,
            (tgt_for_recall.get("text") or "")[:300] if tgt_for_recall else "",
            " ".join(hist_lines[-3:]),
        ]))
        # Run independent read-only pre-turn DB queries together to cut round-trip overhead
        async def _empty_list() -> list[Any]:
            return []

        lore_hits, stickers, meme_hits_raw, v_recent, active_game, raw_traces = await asyncio.gather(
            self.db.search_lore(trigger_text + " " + " ".join(hist_lines[-6:]), limit=4, chat_id=chat_id),
            self.db.list_stickers(approved_only=True) if chat.get("allow_stickers", 1) else _empty_list(),
            self.db.search_media_vault(recall_query[:260], limit=6, chat_id=chat_id, exclude_generated=True) if recall_query.strip() else _empty_list(),
            self.db.list_chat_media_only(chat_id, limit=10, exclude_generated=True),
            self.games.get_active(chat_id),
            self.db.list_turn_traces(limit=25, chat_id=chat_id),
        )
        # Per-chat visual gallery & topic-matched local memes (strictly THIS chat + admin-global!)
        meme_hits = [vi for vi in meme_hits_raw if int(vi.get("chat_id") or 0) in (int(chat_id), 0)][:3]
        seen_v: set[int] = set()
        vault_items: list[dict[str, Any]] = []
        for vi in meme_hits_raw + v_recent:
            vid = int(vi["id"])
            if vid not in seen_v and int(vi.get("chat_id") or 0) in (int(chat_id), 0):
                seen_v.add(vid)
                vault_items.append(vi)
                if len(vault_items) >= 12:
                    break
        # Non-blocking daily life: NEVER freeze a live reply waiting 10-15s for Tavily + aux LLM!
        _get_cached_dl = getattr(self.living, "get_cached_daily_life", None)
        if callable(_get_cached_dl):
            dl = _get_cached_dl()
            if not (dl or {}).get("blocks"):
                self._spawn_bg(self.living.get_or_generate_daily_life())
                dl_hint = ""
            else:
                dl_hint = self.living.format_daily_life_hint(dl)
        else:
            dl = await self.living.get_or_generate_daily_life()
            dl_hint = self.living.format_daily_life_hint(dl)

        active_art_jobs = self.art.get_active_jobs(chat_id)
        recent_actions = [
            tr for tr in raw_traces
            if any(s.get("tool") not in ("final_answer", "") for s in (tr.get("steps") or []))
        ][:5]
        live_tail_ids = {int(m.get("msg_id") or 0) for m in recent[-28:] if m.get("msg_id")}
        visible_bot_lines = sum(1 for ln in hist_lines if "Славик (ты)" in ln)
        recent_bot_turns: list[dict[str, Any]] = []
        if visible_bot_lines < 3:
            raw_bt = await self.db.get_recent_bot_interactions(
                chat_id, limit=8, thread_id=(thread_id or None)
            )
            # Never double-inject Slavik turns that are ALREADY in the live multi-turn assistant tail!
            recent_bot_turns = [bt for bt in raw_bt if int(bt.get("msg_id") or 0) not in live_tail_ids][:6]

        # Daily Sleep Cycle: unified consolidation (experience lessons + System 2 graph + cross-chat federation)
        today_s = datetime.now(TZ_LOCAL).strftime("%Y-%m-%d")
        for _sc in (0, int(chat_id)):
            if self._sleep_days_mem.get(_sc) != today_s:
                _db_key = f"sleep_done_{_sc}"
                _persisted = await self.db.get_setting(_db_key, "")
                self._sleep_days_mem[_sc] = today_s
                if _persisted != today_s:
                    await self.db.set_setting(_db_key, today_s)
                    self._spawn_bg(self.memory.consolidate_experiences(_sc))
                    if _sc != 0:
                        self._spawn_bg(self.memory_engine.consolidate_chat_system2(_sc))
                    else:
                        self._spawn_bg(self.memory_engine.recompute_chat_federation(bot_self_id=int(getattr(self.me, "id", 0) or 0)))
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
        # Cache-optimized split: static system prompt (cached 90%+) + volatile context in user msg
        static_sys = build_static_system_prompt(persona=persona, chat=chat, stickers=stickers)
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
        dyn_ctx = build_dynamic_context_block(
            chat=chat,
            owner_id=self.settings.owner_id,
            owner_username=self.settings.owner_username,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            summary_row=summary_row,
            matched_lore=lore_hits,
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
        )

        reply_block = ""
        if reply_to_id:
            tgt = tgt_for_recall or await self.db.get_message_by_id(chat_id, int(reply_to_id))
            if tgt:
                _tgt_mt = str(tgt.get("media_type") or "").strip().lower()
                _tgt_md = str(tgt.get("media_desc") or "").strip()
                if _tgt_mt in ("фото", "картинка-файл", "стикер", "photo", "sticker") and (
                    not _tgt_md or _tgt_md.startswith("эмодзи ") or len(_tgt_md) < 18
                ):
                    try:
                        _v_desc = await self.db.get_vault_desc_by_msg_id(chat_id, int(reply_to_id))
                        if not _v_desc and self.client is not None:
                            _r_msg = await self.client.get_messages(chat_id, ids=int(reply_to_id))
                            if _r_msg and getattr(_r_msg, "media", None):
                                _, _v_desc = await asyncio.wait_for(self._describe_incoming_media(_r_msg, chat), timeout=10.0)
                                _v_desc = (_v_desc or "").strip()
                        if _v_desc and not _v_desc.startswith("эмодзи "):
                            tgt = dict(tgt)
                            tgt["media_desc"] = _v_desc[:500]
                            await self.db.update_message_media_desc(chat_id, int(reply_to_id), _v_desc[:500])
                    except Exception as _ve:
                        log.debug("On-demand reply vision skipped chat=%s msg=%s: %s", chat_id, reply_to_id, _ve)
                who = "тебе (Славику)" if tgt.get("is_bot") else (tgt.get("sender_name") or "участнику")
                media = f" [{tgt.get('media_type')}: {tgt.get('media_desc')}]" if tgt.get("media_desc") else (
                    f" [{tgt.get('media_type')}]" if tgt.get("media_type") else ""
                )
                q_line = f"\nВыделенная цитата: «{quote_text[:300]}»" if quote_text else ""
                parent_line = ""
                if tgt.get("reply_to_msg_id"):
                    gp = await self.db.get_message_by_id(chat_id, int(tgt["reply_to_msg_id"]))
                    if gp:
                        gp_who = "Славик" if gp.get("is_bot") else (gp.get("sender_name") or "участник")
                        parent_line = (
                            f"\n(А сообщение #{reply_to_id} само было ответом на #{gp['msg_id']} от {gp_who}: "
                            f"{(gp.get('text') or gp.get('media_desc') or '').replace(chr(10), ' ')[:240]})"
                        )
                reply_block = (
                    f"\n\n### НА ЧТО ОТВЕЧАЕТ СОБЕСЕДНИК\n"
                    f"{sender_name} отвечает {who} на сообщение #{reply_to_id}:{media} "
                    f"{(tgt.get('text') or '').replace(chr(10), ' ')[:600]}{q_line}{parent_line}"
                )

        skill_hint = self._match_skill_hint(trigger_text) or self.skills_forge.match_approved_custom_skill(trigger_text)
        try:
            _trig_low = (trigger_text or "").lower()
            _is_chart_edit = (
                "создано в python_repl (" in (reply_block or "").lower()
                or bool(re.search(
                    r"\b(отсортируй\w*|перерисуй\w*|(?:поправ\w*|доработ\w*|измени\w*|обнови\w*)\s+(?:этот|прошл\w+|предыдущ\w+)?\s*(?:график\w*|диаграмм\w*|чарт\w*)|(?:этот|прошл\w+|предыдущ\w+)\s+(?:график\w*|диаграмм\w*|чарт\w*))\b",
                    _trig_low,
                ))
            )
            if _is_chart_edit:
                _lc_path = self.sandbox.workspace_for(chat_id, is_owner=eff_is_owner) / ".last_chart.py"
                _lc_in_sb = "/workspace/.last_chart.py"
                if not _lc_path.is_file() and eff_is_owner:
                    _alt_lc = self.sandbox.workspace_for(chat_id, is_owner=False) / ".last_chart.py"
                    if _alt_lc.is_file():
                        _lc_path = _alt_lc
                        _lc_in_sb = "/chat_workspace/.last_chart.py"
                if _lc_path.is_file() and (time.time() - _lc_path.stat().st_mtime) < 5400:
                    _lc_note = (
                        f"Если просят доработать/пересортировать именно прошлый график — его код лежит в `{_lc_in_sb}` "
                        "(можно прочитать и поправить, сохранив стиль и живые переменные `msgs`/`all_msgs`). Для новой темы рисуй свободно с нуля."
                    )
                    skill_hint = f"{skill_hint}\n{_lc_note}" if skill_hint else _lc_note
        except Exception:
            pass
        skill_block = f"\n\n### ПОДСКАЗКА ИНСТРУМЕНТА\n{skill_hint}" if skill_hint else ""
        clean_trig = (trigger_text or "").replace("\n", " ").strip()[:600]
        stable_world_block = ""
        try:
            s1_res = await self.memory_engine.recall_system1(
                chat_id=chat_id,
                query=recall_query,
                sender_id=sender_id,
                thread_id=thread_id,
                focused_user_ids=focused_uids,
                owner_id=int(self.settings.owner_id or 0),
            )
            stable_world_block = s1_res.stable_world_block or ""
            if s1_res.rendered_dynamic_block:
                dyn_ctx = dyn_ctx + "\n\n" + s1_res.rendered_dynamic_block
        except Exception as m3_e:
            log.debug("Memory3 System 1 recall skipped: %s", m3_e)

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
        )
        messages = assembled.messages

        model = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
        effort = await self.db.get_setting("reasoning_effort", self.settings.default_reasoning_effort)
        temp = float(persona.get("temperature") or 0.85)

        emit_event(
            "turn_start",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=msg_id,
            turn_id=turn_id,
            state={
                "model": model,
                "persona": persona.get("id") or "slavik",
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
            data={"sender": sender_name[:50], "trigger": clean_trig[:180], "skill_hint": bool(skill_hint)},
        )

        tctx = ToolContext(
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
            thread_id=thread_id,
            reply_to_id=reply_to_id,
            trigger_text=trigger_text,
            persona=persona,
            turn_id=turn_id,
            is_owner_verified=eff_is_owner,
        )
        tctx.ledger.turn_id = turn_id
        tctx.ledger.prefix_hash = assembled.prefix_hash
        tctx.ledger.dynamic_hash = assembled.dynamic_hash
        executor = ToolExecutor(tctx)

        final_text = ""
        used_model = model
        total_pt, total_cat, total_ct, total_ms = 0, 0, 0, 0
        tool_names: list[str] = []
        ok_tool_names: set[str] = set()
        trace_steps: list[dict[str, Any]] = []
        python_runs: list[dict[str, Any]] = []
        tool_msg_handles: dict[int, str] = {}
        res_counter = 0
        err_txt = ""
        suppressed_reason = ""
        sent_receipts: list[dict[str, Any]] = []
        grounding_retries = 0

        turn_t0 = time.monotonic()
        tctx.turn_t0 = turn_t0
        tctx.max_turn_wall_sec = MAX_TURN_WALL_SEC
        turn_tools = (
            TOOL_SCHEMAS
            if sandbox_allowed
            else [t for t in TOOL_SCHEMAS if (t.get("function") or {}).get("name") != "python_repl"]
        )
        consec_dups = 0
        progress_nudged = False
        budget_time_nudged = False
        try:
            for step in range(MAX_TOOL_STEPS + 1):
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
                # Smart res#N handle compaction (Claude #5 + M4): keep last 4 tool results intact, compact older ones with res#N pointers
                tool_idxs = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
                total_msg_chars = sum(len(str(m.get("content") or "")) for m in messages)
                if len(tool_idxs) > 4 or total_msg_chars > 60000:
                    keep_tail = 4 if len(tool_idxs) > 4 else 2
                    for ti in tool_idxs[:-keep_tail]:
                        raw_c = str(messages[ti].get("content") or "")
                        if len(raw_c) > 650:
                            # Never re-compact a get_tool_result slice into a brand-new res#N handle (prevents recursive res# loops!)
                            if raw_c.startswith("[res#"):
                                if len(raw_c) > 2200:
                                    messages[ti]["content"] = raw_c[:900] + "\n...[ранее прочитанный фрагмент обрезан]..."
                                continue
                            rk = tool_msg_handles.get(ti)
                            if not rk:
                                res_counter += 1
                                rk = f"res#{res_counter}"
                                tctx.tool_results[rk] = raw_c
                                tool_msg_handles[ti] = rk
                            messages[ti]["content"] = (
                                raw_c[:280]
                                + f"\n...[сжато для бюджета токенов; полный вывод сохранён в {rk} — прочитай через инструмент get_tool_result(handle='{rk}')]...\n"
                                + raw_c[-160:]
                            )

                res = await self.llm.chat_complete(
                    messages,
                    model=model,
                    tools=None if last_step else turn_tools,
                    tool_choice="auto",
                    temperature=temp,
                    reasoning_effort=effort,
                    max_tokens=6144,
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
                # Pin working model after a fallback so subsequent steps in this turn reuse it & its prompt cache!
                if used_model and used_model != model:
                    model = used_model
                total_pt += res["prompt_tokens"]
                total_cat += res.get("cached_tokens", 0)
                total_ct += res["completion_tokens"]
                total_ms += res["latency_ms"]

                tcalls = res.get("tool_calls") or []
                emit_event(
                    "llm_call",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=turn_id,
                    ms=int(res["latency_ms"]),
                    data={
                        "step": step + 1,
                        "model": used_model,
                        "prompt_tokens": res["prompt_tokens"],
                        "cached_tokens": res.get("cached_tokens_opt") if res.get("cached_tokens_reported") else None,
                        "cached_tokens_reported": bool(res.get("cached_tokens_reported", False)),
                        "prefix_hash": tctx.ledger.prefix_hash,
                        "completion_tokens": res["completion_tokens"],
                        "tool_calls": [((tc.get("function") or {}).get("name", "")) for tc in tcalls],
                        "content_len": len(res.get("content") or ""),
                    },
                )
                if not tcalls or last_step:
                    draft_text = (res.get("content") or "").strip()
                    ungrounded = (
                        self._detect_ungrounded_claim(draft_text, ok_tool_names)
                        if (not tcalls and not last_step and grounding_retries < 1)
                        else ""
                    )
                    lazy_analytics = (
                        self._detect_lazy_analytics(trigger_text, ok_tool_names)
                        if (not ungrounded and not tcalls and not last_step and grounding_retries < 1 and not tctx.sent_media_in_turn)
                        else ""
                    )
                    lazy_shrug = (
                        self._detect_lazy_shrug(trigger_text, draft_text, ok_tool_names, has_reply=bool(reply_to_id))
                        if (not ungrounded and not lazy_analytics and not tcalls and not last_step and grounding_retries < 1 and not tctx.sent_media_in_turn)
                        else ""
                    )
                    if ungrounded or lazy_analytics or lazy_shrug:
                        grounding_retries += 1
                        gate_reason = ungrounded or lazy_analytics or lazy_shrug
                        emit_event(
                            "grounding_retry" if ungrounded else "agentic_gate",
                            chat_id=chat_id,
                            user_id=sender_id,
                            msg_id=msg_id,
                            turn_id=turn_id,
                            ok=False,
                            data={
                                "step": step + 1,
                                "reason": gate_reason,
                                "ok_tools": sorted(ok_tool_names),
                                "draft_preview": draft_text[:180],
                            },
                        )
                        messages.append(res.get("raw_message") or {"role": "assistant", "content": draft_text})
                        if ungrounded:
                            nudge_msg = (
                                f"[СИСТЕМНАЯ ПРОВЕРКА]: В своём черновике ты написал о действии/проверке ({ungrounded}), "
                                "но НЕ вызвал нужный инструмент (или он не выполнился успешно). "
                                "НЕ выдумывай и НЕ обещай впустую — прямо сейчас вызови реальный инструмент для выполнения задачи "
                                "ИЛИ перепиши ответ честно, без вымышленных действий!"
                            )
                        elif lazy_shrug:
                            nudge_msg = (
                                f"[ПРОВЕРКА КОНТЕКСТА]: В черновике ты слился в «хз / не знаю / не помню» ({lazy_shrug}), "
                                "но ещё НЕ проверил ни историю/память чата, ни интернет! "
                                "Сделай 1 быстрый параллельный поиск (`chat_search` / `hybrid_search` и/или `web_search`). "
                                "Если после реальной проверки ничего не найдётся — тогда честно скажи."
                            )
                        else:
                            nudge_msg = (
                                f"[АГЕНТНАЯ ПРОВЕРКА]: Запрос требует реального сбора данных ({lazy_analytics}), "
                                "а ты попытался ответить по памяти без единого инструмента! "
                                "Прямо сейчас в одном параллельном шаге собери факты из чата: "
                                "`chat_search(deep=True)` / `get_chat_digest(limit=1000)` / `chat_read_history` / `hybrid_search` "
                                "(или `python_repl` для точной статистики), изучи реальные сообщения и дай обоснованный ответ со ссылками `#msg_id`!"
                            )
                        messages.append({"role": "user", "content": nudge_msg})
                        continue
                    final_text = draft_text
                    trace_steps.append({
                        "step": step + 1, "tool": "final_answer", "ms": res["latency_ms"],
                        "ok": bool(final_text or tctx.sent_media_in_turn or tctx.sent_texts_in_turn), "out_len": len(final_text),
                    })
                    break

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
                    base_to = 420.0 if item["fn"] == "python_repl" else 150.0
                    rem_wall = MAX_TURN_WALL_SEC - (time.monotonic() - turn_t0)
                    _tc_to = max(8.0, min(base_to, rem_wall + 12.0))
                    raw_val = ""
                    tc_ok = False
                    try:
                        if sem is not None:
                            async with sem:
                                out_val, raw_val, tc_ok = await asyncio.wait_for(
                                    executor.execute_detailed(item["fn"], item["parsed_args"]), timeout=_tc_to
                                )
                        else:
                            out_val, raw_val, tc_ok = await asyncio.wait_for(
                                executor.execute_detailed(item["fn"], item["parsed_args"]), timeout=_tc_to
                            )
                        out_val = str(out_val)
                        raw_val = str(raw_val or out_val)
                    except asyncio.TimeoutError:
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
                    emit_event(
                        "tool_exec",
                        chat_id=chat_id,
                        user_id=sender_id,
                        msg_id=msg_id,
                        turn_id=turn_id,
                        ok=tc_ok,
                        ms=dur_ms,
                        state={
                            "sent_media": tctx.sent_media_in_turn,
                            "sent_voice": tctx.sent_voice_in_turn,
                            "sent_texts_cnt": len(tctx.sent_texts_in_turn),
                            "replied_in_turn": tctx.replied_in_turn,
                            "replied_to_other": tctx.replied_to_other_in_turn,
                            "parallel_batch": parallel_batch,
                        },
                        data={
                            "step": step + 1,
                            "tool": item["fn"],
                            "args": item["parsed_args"],
                            "out_len": len(out_val),
                            "out_preview": out_val[:220],
                        },
                    )
                    return out_val, raw_val, dur_ms, tc_ok

                # Priority-execute chat_update FIRST so the user sees immediate feedback before slow tools block!
                # Preserve exact tool_call_id response order in executed_results.
                _result_by_idx: dict[int, tuple[dict[str, Any], str, str, int, bool]] = {}
                _step_fns = {it["fn"] for it in prepared_calls}
                _has_explicit_cu = "chat_update" in _step_fns
                _has_direct_delivery = bool(_step_fns.intersection({"send_voice", "generate_art", "reply_to_message", "send_sticker", "react_to_message", "delete_my_message", "forget_me"}))
                _has_work_tool = bool(_step_fns.intersection(self._WATCHDOG_WORK_TOOLS))

                for _ci, _cit in enumerate(prepared_calls):
                    if _cit["fn"] == "chat_update":
                        out_s, raw_s, dur_ms, tc_ok = await _run_one_tc(_cit, parallel_batch=1)
                        _result_by_idx[_ci] = (_cit, out_s, raw_s, dur_ms, tc_ok)

                # Arm continuous typing pulse + live contextual AI-written progress ack watchdog while slow work tools execute!
                _stop_step_bg = asyncio.Event()
                _live_ack_sent_text = ""
                _ack_sending = False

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

                async def _live_ack_watchdog() -> None:
                    nonlocal _live_ack_sent_text, _ack_sending
                    if (
                        not int(chat.get("allow_progress_updates", 1))
                        or trigger_kind in ("context_ai", "spontaneous")
                        or _has_explicit_cu
                        or _has_direct_delivery
                        or not _has_work_tool
                        or tctx.progress_sent_in_turn
                        or tctx.sent_media_in_turn
                        or tctx.sent_texts_in_turn
                        or tctx.sent_voice_in_turn
                        or tctx.replied_in_turn
                        or tctx.art_jobs_spawned_in_turn > 0
                    ):
                        return
                    elapsed_now = time.monotonic() - turn_t0
                    _is_heavy_now = bool(_step_fns.intersection(self._HEAVY_PROGRESS_TOOLS))
                    _target_s = self._WATCHDOG_HEAVY_DELAY_SEC if _is_heavy_now else self._WATCHDOG_WORK_DELAY_SEC
                    _min_step1 = min(0.5, _target_s)
                    wait_s = max(_min_step1, _target_s - elapsed_now) if step >= 1 else _target_s
                    try:
                        await asyncio.wait_for(_stop_step_bg.wait(), timeout=wait_s)
                        return  # Tool batch finished quickly — no ack needed!
                    except asyncio.TimeoutError:
                        pass
                    if (
                        _stop_step_bg.is_set()
                        or tctx.progress_sent_in_turn
                        or tctx.sent_media_in_turn
                        or tctx.sent_texts_in_turn
                        or tctx.sent_voice_in_turn
                        or tctx.replied_in_turn
                        or tctx.art_jobs_spawned_in_turn > 0
                    ):
                        return
                    # Claim progress slot synchronously before awaiting Slavik's LLM so nothing else double-sends
                    tctx.progress_sent_in_turn = True
                    try:
                        _recent_snip = "\n".join(
                            f"{m.get('sender_name', '?')}: {(m.get('text') or '')[:100]}"
                            for m in (recent[-4:] if isinstance(recent, list) else [])
                            if (m.get("text") or "").strip()
                        )
                        _p_id = str(persona.get("id") or "slavik")
                        ack_txt = await self._generate_live_progress_ack(
                            trigger_text=trigger_text,
                            sender_name=sender_name,
                            recent_snip=_recent_snip,
                            tools_running=sorted(_step_fns.intersection(self._WATCHDOG_WORK_TOOLS)),
                            chat_model=model,
                            persona_name=str(persona.get("name") or self.settings.bot_name),
                            persona_style=(str(persona.get("system_prompt") or "")[:260] if _p_id != "slavik" else ""),
                        )
                        if not ack_txt or _stop_step_bg.is_set():
                            return
                        _ack_sending = True
                        sent_ack = await self.sender.send_burst(
                            self.client,
                            chat_id,
                            ack_txt,
                            reply_to=msg_id,
                            burst_enabled=False,
                            max_burst=1,
                            human_typos=bool(chat.get("human_typos", 0)),
                            chat_username=str(chat.get("username") or ""),
                            auto_collapse=False,
                            allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                            thread_id=thread_id,
                            return_receipts=True,
                        )
                        norm_ack = [
                            rc if isinstance(rc, dict) else {"msg_id": int(rc), "text": ack_txt}
                            for rc in (sent_ack or [])
                        ]
                        if norm_ack:
                            _live_ack_sent_text = ack_txt
                            tctx.progress_texts_in_turn.append(ack_txt)
                            for sr in norm_ack:
                                if sr.get("msg_id"):
                                    await self.db.save_message(
                                        chat_id=chat_id,
                                        msg_id=int(sr["msg_id"]),
                                        sender_id=self.me.id if self.me else 0,
                                        sender_name=self.settings.bot_name,
                                        sender_username=(getattr(self.me, "username", "") or "") if self.me else "",
                                        reply_to_msg_id=msg_id,
                                        text=str(sr.get("clean_text") or sr.get("text") or ack_txt),
                                        is_bot=True,
                                        thread_id=thread_id,
                                        max_keep=self.settings.max_stored_msgs_per_chat,
                                    )
                            if self.quotas is not None and hasattr(self.quotas, "record_extra_outgoing"):
                                try:
                                    await self.quotas.record_extra_outgoing(chat_id, delta_msg=1)
                                except Exception:
                                    pass
                            emit_event(
                                "chat_update",
                                chat_id=chat_id,
                                user_id=sender_id,
                                msg_id=msg_id,
                                turn_id=turn_id,
                                ok=True,
                                data={"preview": ack_txt[:120], "count": len(tctx.progress_texts_in_turn), "source": "live_progress_ack"},
                            )
                            trace_steps.append({
                                "step": step + 1,
                                "tool": "live_progress_ack",
                                "args": ",".join(sorted(_step_fns.intersection(self._WATCHDOG_WORK_TOOLS))),
                                "out": ack_txt[:120],
                                "ms": int((time.monotonic() - turn_t0) * 1000),
                                "ok": True,
                                "out_len": len(ack_txt),
                            })
                    except asyncio.CancelledError:
                        raise
                    except Exception as ae:
                        log.debug("Live progress ack send failed: %s", ae)
                    finally:
                        _ack_sending = False
                        if not _live_ack_sent_text:
                            tctx.progress_sent_in_turn = False

                _bg_typing_task = asyncio.create_task(_typing_pulse()) if (self.client and self.connected) else None
                _bg_ack_task = asyncio.create_task(_live_ack_watchdog()) if (self.client and self.connected and _has_work_tool) else None

                try:
                    idx_p = 0
                    while idx_p < len(prepared_calls):
                        if idx_p in _result_by_idx:
                            idx_p += 1
                            continue
                        if prepared_calls[idx_p]["read_only"]:
                            j = idx_p
                            while j < len(prepared_calls) and (j not in _result_by_idx) and prepared_calls[j]["read_only"]:
                                j += 1
                            batch_idxs = list(range(idx_p, j))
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
                    if _bg_ack_task is not None:
                        if _ack_sending:
                            try:
                                await asyncio.wait_for(_bg_ack_task, timeout=2.0)
                            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                                _bg_ack_task.cancel()
                                try:
                                    await _bg_ack_task
                                except (asyncio.CancelledError, Exception):
                                    pass
                        else:
                            _bg_ack_task.cancel()
                            try:
                                await _bg_ack_task
                            except (asyncio.CancelledError, Exception):
                                pass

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
                    if fn == "python_repl":
                        py_code = str((item.get("parsed_args") or {}).get("code") or "")
                        if py_code.strip():
                            python_runs.append({
                                "code": py_code[:4000],
                                "ok": tc_ok,
                                "out_preview": out_s[:400],
                            })
                    clean_out_tr = re.sub(r"⟦[^⟧]*⟧\s*", "", out_s or "").replace("\n", " ").strip()[:180]
                    trace_steps.append({
                        "step": step + 1,
                        "tool": fn,
                        "args": str(raw_args)[:260],
                        "out": clean_out_tr,
                        "ms": dur_ms,
                        "ok": tc_ok,
                        "out_len": len(out_s),
                    })
                    msg_idx = len(messages)
                    store_full = raw_s if len(raw_s) >= len(out_s) else out_s
                    if len(store_full) > 2000:
                        res_counter += 1
                        rk = f"res#{res_counter}"
                        tctx.tool_results[rk] = store_full
                        tool_msg_handles[msg_idx] = rk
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
                        if _live_ack_sent_text:
                            out_s = out_s + f"\n[статус: ты уже коротко отписал в чат «{_live_ack_sent_text}» — chat_update больше не дублируй, доделай задачу и дай итог]"
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out_s})
                # v4.9+: No robotic auto_heartbeat — Slavik writes live chat_update himself in his own voice.
            self.diag.record_ok()
        except Exception as e:
            err_txt = str(e)[:300]
            log.warning("Reply generation failed chat=%s: %s", chat_id, e)
            await self.diag.record_llm_error(err_txt, alert_fn=self._send_owner_alert)

        final_text = self._clean_final_text(final_text)
        # Anti-duplicate guard: if reply_to_message or python_repl send_message already sent a message in this turn,
        # suppress exact duplicates and robotic meta-reports ("*Ответил реплаем*", "Ответ отправлен реплаем"),
        # while ALLOWING cute human short sign-offs like "(готово)"!
        if final_text and tctx.sent_texts_in_turn:
            sup_reason = self._should_suppress_post_reply(
                final_text,
                tctx.sent_texts_in_turn,
                replied_to_trigger=tctx.replied_to_trigger_in_turn,
                replied_in_turn=tctx.replied_in_turn,
                replied_to_other=tctx.replied_to_other_in_turn,
                sent_media=tctx.sent_media_in_turn,
            )
            if sup_reason:
                suppressed_reason = sup_reason
                log.info("Suppressed post-reply final_answer (%s) chat=%s: %r", sup_reason, chat_id, final_text[:90])
                emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:140]})
                final_text = ""
        if final_text and tctx.progress_texts_in_turn and self._is_duplicate_of_sent(final_text, tctx.progress_texts_in_turn):
            suppressed_reason = "duplicate_of_progress"
            emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:140]})
            final_text = ""
        # Suppress 3rd redundant "ща рисую / по рефам / минуту" ack when background art is already running AND a status was already sent!
        if (
            final_text
            and tctx.progress_sent_in_turn
            and ("generate_art" in ok_tool_names or "generate_sticker_set" in ok_tool_names)
            and len(final_text) <= 170
            and final_text.count("\n") <= 1
            and re.search(r"(?:рису|реф|минут|секунд|щас?|погнал|в\s+работ|запустил|скоро\s+будет|стикер)", final_text.lower())
        ):
            suppressed_reason = "post_progress_art_ack_dup"
            log.info("Suppressed redundant post-progress art ack chat=%s: %r", chat_id, final_text[:90])
            emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:140]})
            final_text = ""
        # Suppress redundant short meta-ack / caption recap after send_file(..., caption=...)!
        if final_text and tctx.sent_media_in_turn and tctx.sent_media_caption_in_turn and not tctx.replied_to_other_in_turn:
            cur_c_cap = tctx.chat or chat
            strict_1msg = int(cur_c_cap.get("max_burst_override") or 0) == 1
            ft_low_m = final_text.lower()
            is_media_recap = (
                len(final_text) <= (360 if strict_1msg else 260)
                and final_text.count("\n") <= 2
                and (
                    strict_1msg
                    or bool(re.search(
                        r"(?:готов\w*|улетел\w*|отправил\w*|скинул\w*|пончик|график|диаграмм|картинк|файл|легенд)",
                        ft_low_m,
                    ))
                    or self._is_duplicate_of_sent(final_text, tctx.sent_texts_in_turn)
                )
            )
            if is_media_recap:
                suppressed_reason = "post_media_caption_dup"
                log.info("Suppressed redundant post-media caption recap chat=%s: %r", chat_id, final_text[:90])
                emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:140]})
                final_text = ""
        # Suppress redundant short meta-ack after send_voice ("Голосовое улетело...", "Записал войс...")
        if final_text and tctx.sent_voice_in_turn and len(final_text) <= 240 and final_text.count("\n") <= 2:
            if (
                not re.search(r"[a-zA-Zа-яА-ЯёЁ0-9]", final_text)
                or re.search(
                    r"(?:голосов\w*|войс\w*|озвуч\w*|записал\w*|наговорил\w*|улетел\w*|отправил\w*|скинул\w*|готов\w*|слушай|штук\w*\s+ушл\w*|тембр\w*|голос\w*\s+в\s+чате|voice\s+sent)",
                    final_text.lower(),
                )
            ):
                suppressed_reason = "post_voice_meta_ack"
                log.info("Suppressed redundant post-voice ack chat=%s: %r", chat_id, final_text[:90])
                emit_event("outbound_suppressed", chat_id=chat_id, msg_id=msg_id, turn_id=turn_id, data={"reason": suppressed_reason, "preview": final_text[:140]})
                final_text = ""
        _is_silent_opt_out = bool(
            trigger_kind in ("context_ai", "spontaneous")
            and not tctx.sent_media_in_turn
            and not tctx.sent_voice_in_turn
            and not tctx.sent_texts_in_turn
            and not tctx.replied_in_turn
            and re.fullmatch(r"\s*\[?\s*SILENT\s*\]?\s*\.?\s*", final_text or "", flags=re.I)
        )
        if _is_silent_opt_out:
            suppressed_reason = "silent_opt_out"
            log.info("Slavik opted out with [SILENT] (%s) chat=%s trig=#%s", trigger_kind, chat_id, msg_id)
            emit_event(
                "outbound_suppressed",
                chat_id=chat_id,
                msg_id=msg_id,
                turn_id=turn_id,
                data={"reason": suppressed_reason, "trigger_kind": trigger_kind},
            )
            final_text = ""
        elif trigger_kind == "direct" and re.fullmatch(r"\s*\[?\s*SILENT\s*\]?\s*\.?\s*", final_text or "", flags=re.I):
            # Never allow silent opt-out when someone directly addressed Slavik
            final_text = ""
        if (
            not final_text
            and not _is_silent_opt_out
            and not tctx.sent_media_in_turn
            and not tctx.sent_voice_in_turn
            and not tctx.sent_ack_in_turn
            and not tctx.sent_texts_in_turn
            and not tctx.replied_in_turn
            and not (tctx.progress_sent_in_turn and ("generate_art" in ok_tool_names or "generate_sticker_set" in ok_tool_names))
        ):
            if not err_txt:
                try:
                    messages.append({
                        "role": "user",
                        "content": "Ответь обычным человеческим текстом без каких-либо технических тегов и вызовов функций — кратко подведи итог по тому, что уже нашёл.",
                    })
                    res_fix = await self.llm.chat_complete(
                        messages, model=model, tools=None, temperature=temp, reasoning_effort="low", max_tokens=3072, session_key=f"chat_{chat_id}",
                    )
                    total_pt += int(res_fix.get("prompt_tokens") or 0)
                    total_cat += int(res_fix.get("cached_tokens") or 0)
                    total_ct += int(res_fix.get("completion_tokens") or 0)
                    total_ms += int(res_fix.get("latency_ms") or 0)
                    final_text = self._clean_final_text(res_fix.get("content") or "")
                except Exception as e_fix:
                    log.warning("Post-empty clean retry failed: %s", e_fix)
            if not final_text:
                final_text = "Чёт слегка тупанул на этом запросе, повтори ещё раз"
        if final_text and not (tctx.sent_ack_in_turn and len(final_text) < 25):
            # Re-read fresh chat config in case manage_self_settings changed allow_tg_links/typos mid-turn!
            cur_chat = tctx.chat or chat
            quote_lookup = {int(m["msg_id"]): (m.get("text") or "") for m in recent if m.get("msg_id")}
            quote_lookup[int(msg_id)] = trigger_text or quote_lookup.get(int(msg_id), "")
            if tgt_for_recall and tgt_for_recall.get("msg_id"):
                quote_lookup[int(tgt_for_recall["msg_id"])] = tgt_for_recall.get("text") or ""
            chat_un = str(cur_chat.get("username") or "")
            allow_links = bool(cur_chat.get("allow_tg_links", 1))
            # HuntYourMind voice hygiene (main 'slavik' persona only): remove AI '))' smilies & em-dash spam in short casual lines
            if str(persona.get("id") or "slavik") == "slavik":
                final_text = self._polish_slavik_voice(final_text)
            # Guard inline [reply #id]: never hijack a fresh question back to Slavik's own msg, an older msg from the SAME sender,
            # OR an ancient search-retrieved msg outside recent history unless the user explicitly asked to reply there!
            _m_ro = re.match(r"^\s*\[\s*reply\s*#?\s*(\d+)\s*\]\s*", final_text, flags=re.I)
            if _m_ro:
                _ro_id = int(_m_ro.group(1))
                _in_recent = next((m for m in recent if int(m.get("msg_id") or 0) == _ro_id), None)
                _ro_row = _in_recent
                if _ro_row is None and _ro_id != int(msg_id):
                    _ro_row = await self.db.get_message_by_id(chat_id, _ro_id)
                _explicit_reply_req = (
                    str(_ro_id) in (trigger_text or "")
                    or bool(re.search(
                        r"(?:ответь|реплай|reply|напиши\s+(?:ему|ей|им|админу|туда|под)|на\s+#\d+)",
                        (trigger_text or "").lower(),
                    ))
                )
                _is_bad_self_or_same = bool(
                    _ro_row and (
                        _ro_row.get("is_bot")
                        or (int(_ro_row.get("sender_id") or 0) == int(sender_id) and _ro_id != int(msg_id))
                    )
                )
                _is_unrequested_ancient = (_ro_id != int(msg_id) and _in_recent is None and not _explicit_reply_req)
                if _is_bad_self_or_same or _is_unrequested_ancient:
                    log.info(
                        "Stripped hijacked inline [reply #%s] (self_or_same=%s ancient=%s) chat=%s trig=#%s",
                        _ro_id, _is_bad_self_or_same, _is_unrequested_ancient, chat_id, msg_id,
                    )
                    final_text = final_text[_m_ro.end() :].lstrip()
            # Only force single bubble on pure 1-word minimal fillers when Slavik did NOT intentionally burst with `||`!
            _minimal_filler = bool(
                re.fullmatch(
                    r"(?:ок|окей|пон|понял|ага|угу|норм|ясно|ого|лол|кек|аха+х*|ха+х*|привет|ку|здарова|\+)",
                    clean_trig.lower().strip(".,!? )("),
                )
            )
            is_tiny_reaction = (
                _minimal_filler
                and "||" not in final_text
                and not tool_names
                and len(final_text) <= 110
                and "\n" not in final_text
            )
            chat_burst_cap = int(cur_chat.get("max_burst_override") or 0)
            base_max_burst = int(persona.get("max_burst") or self.settings.max_burst_messages)
            if chat_burst_cap > 0:
                base_max_burst = min(base_max_burst, chat_burst_cap)
            eff_max_burst = 1 if is_tiny_reaction else base_max_burst
            try:
                sent_receipts = await self.sender.send_burst(
                    self.client,
                    chat_id,
                    final_text,
                    reply_to=msg_id,
                    burst_enabled=(bool(persona.get("burst_enabled", 1)) and eff_max_burst > 1),
                    max_burst=eff_max_burst,
                    human_typos=bool(cur_chat.get("human_typos", 0)),
                    quote_lookup=quote_lookup,
                    chat_username=chat_un,
                    auto_collapse=True,
                    allow_tg_links=allow_links,
                    thread_id=thread_id,
                    return_receipts=True,
                )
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
            extra_out_n = len(sent_receipts) if tctx.sent_media_in_turn else max(0, len(sent_receipts) - 1)
            if extra_out_n > 0 and bool(cur_chat.get("strict_hard_limits")):
                try:
                    await self.quotas.record_extra_outgoing(chat_id, delta_msg=extra_out_n)
                except Exception:
                    pass
            for rc in sent_receipts:
                await self._save_bot_message(
                    chat_id,
                    int(rc["msg_id"]),
                    str(rc.get("clean_text") or rc.get("text") or ""),
                    rc.get("reply_to"),
                    thread_id=thread_id,
                )

        # v6.0 Verified-Use Feedback (strictly AFTER delivery; NEVER incremented by raw prompt injection!)
        if sent_receipts or tctx.sent_media_in_turn or tctx.replied_in_turn:
            verified_ids: set[int] = set()
            for rref in getattr(tctx.ledger, "read_refs", ()) or ():
                rid_s = re.sub(r"[^0-9]", "", str(rref or ""))
                if rid_s.isdigit() and int(rid_s) > 0:
                    verified_ids.add(int(rid_s))
            if verified_ids:
                for vid in sorted(verified_ids)[:12]:
                    try:
                        await self.memory_engine.record_verified_use(
                            turn_id=turn_id, item_version_id=vid, use_kind="opened_and_delivered"
                        )
                    except Exception:
                        pass

        _failed_steps = [
            st for st in (trace_steps or [])
            if isinstance(st, dict) and st.get("ok") is False and st.get("tool") not in ("final_answer",)
        ]

        total_wall_ms = int((time.monotonic() - turn_t0) * 1000)
        emit_event(
            "turn_end",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=msg_id,
            turn_id=turn_id,
            ok=(not err_txt),
            ms=total_wall_ms,
            state={
                "sent_final_ids": [int(r["msg_id"]) for r in sent_receipts],
                "sent_media": tctx.sent_media_in_turn,
                "sent_voice": tctx.sent_voice_in_turn,
                "replied_in_turn": tctx.replied_in_turn,
                "suppressed_reason": suppressed_reason,
            },
            data={
                "model": used_model,
                "tools": tool_names[:16],
                "prompt_tokens": total_pt,
                "cached_tokens": total_cat,
                "completion_tokens": total_ct,
                "final_len": len(final_text),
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
            summary=((final_text or "[media only]")[:150] + (f" | tools: {','.join(tool_names[:8])}" if tool_names else ""))[:300],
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
            )
        except Exception as e:
            log.debug("record_turn_trace skipped: %s", e)

        # Unified AI-Driven Post-Episode Reflector (background; zero keyword-regex crutches!)
        if not _is_silent_opt_out:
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
                    msg_id=msg_id,
                    aux_model=chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model),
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

    @staticmethod
    def _polish_slavik_voice(text: str) -> str:
        """HuntYourMind voice hygiene on casual Slavik replies:
        - Strips stray trailing '))' / ')))' smilies (keeps balanced '(готово)', quotes & URLs intact)
        - Softens overused AI em-dash ' — ' spam inside short casual bubbles (leaves code blocks, quotes & long reports untouched)."""
        s = (text or "").strip()
        if not s or "```" in s or len(s) > 520:
            return s
        # Protect quoted spans («...», "...", [quote: ...]) from any punctuation/dash rewriting!
        _quote_re = re.compile(r"(\[quote:[^\]]+\]|«[^»]{1,240}»|\"[^\"]{1,240}\")")
        segs = s.split("||")
        out_segs: list[str] = []
        for seg in segs:
            p = seg.strip()
            if not p:
                continue
            saved_quotes: list[str] = []
            def _stash_q(m: re.Match[str]) -> str:
                saved_quotes.append(m.group(0))
                return f"\x00Q{len(saved_quotes) - 1}\x00"
            p = _quote_re.sub(_stash_q, p)
            if p.count(")") > p.count("("):
                p = re.sub(r"\s*\){2,}(?=\s|$|[.,!?])", "", p)
            if len(p) <= 260 and not re.search(r"(?m)^\s*(?:•|\d+\.|\-|\*)\s+", p):
                p = re.sub(
                    r"^((?:А?хаха+|Та\s+(?:не|да|ладно|окей)|Ну\s+(?:да|ок|окей|ладно)|Ого|Ага|Короче|Ладно|В\s+целом|В\s+общем|По\s+сути|Да|Ну|Не))\s+—\s+",
                    r"\1, ",
                    p,
                )
                if p.count(" — ") >= 2:
                    first_i = p.find(" — ")
                    p = p[: first_i + 3] + p[first_i + 3 :].replace(" — ", ", ")
            for qi, qv in enumerate(saved_quotes):
                p = p.replace(f"\x00Q{qi}\x00", qv)
            out_segs.append(p.strip())
        return " || ".join(out_segs) if out_segs else s

    _WATCHDOG_HEAVY_DELAY_SEC = 2.5
    _WATCHDOG_WORK_DELAY_SEC = 4.5

    _HEAVY_PROGRESS_TOOLS = frozenset({
        "python_repl", "web_research", "web_crawl", "web_map",
        "find_chat_references", "video_to_meme", "generate_sticker_set",
        "get_chat_digest", "chat_ant_search", "chat_inspect_image", "web_inspect_image",
    })

    _WATCHDOG_WORK_TOOLS = frozenset({
        "python_repl", "get_chat_digest", "chat_ant_search", "find_chat_references",
        "video_to_meme", "web_crawl", "web_map", "generate_sticker_set",
        "chat_inspect_image", "web_inspect_image", "web_search", "web_extract",
        "web_digest_link", "pinterest", "web_image_search", "chat_search",
        "count_mentions", "hybrid_search",
    })

    _TOOL_ACTIVITY_HINTS = {
        "python_repl": "считаешь/собираешь графику или код",
        "get_chat_digest": "собираешь сводку по истории чата",
        "chat_ant_search": "ищешь эпизод по смыслу в истории чата",
        "chat_search": "прочёсываешь архив чата",
        "count_mentions": "подсчитываешь упоминания по истории чата",
        "hybrid_search": "ищешь по архиву и памяти чата",
        "find_chat_references": "ищешь нужный референс в чате и стикерпаках",
        "chat_inspect_image": "рассматриваешь картинку или анимацию глазами",
        "web_inspect_image": "проверяешь найденную картинку глазами",
        "video_to_meme": "нарезаешь видео в мем/гифку",
        "generate_sticker_set": "собираешь сет стикеров",
        "web_search": "ищешь свежие факты в интернете",
        "web_extract": "читаешь источник по ссылке",
        "web_crawl": "изучаешь страницы сайта",
        "web_map": "разбираешь структуру сайта",
        "web_digest_link": "разбираешь ссылку",
        "pinterest": "подбираешь референсы в Pinterest",
        "web_image_search": "ищешь картинку в интернете",
    }

    async def _generate_live_progress_ack(
        self,
        *,
        trigger_text: str,
        sender_name: str = "",
        recent_snip: str = "",
        tools_running: list[str],
        chat_model: str,
        persona_name: str = "Славик",
        persona_style: str = "",
    ) -> str:
        """Generate ONE short, 100% live contextual heads-up written by Slavik's own AI model
        (4–9 words, zero scripted templates, zero jargon) when a long task is running and Slavik
        hasn't posted a chat_update yet."""
        act_hints = [self._TOOL_ACTIVITY_HINTS[t] for t in tools_running if t in self._TOOL_ACTIVITY_HINTS]
        act_str = ", ".join(act_hints[:2]) or "разбираешь задачу"
        ctx_block = f"Последние реплики чата:\n{recent_snip}\n\n" if recent_snip else ""
        who = f" ({sender_name})" if sender_name else ""
        style_line = (
            f"Ты — {persona_name}. Стиль: {persona_style.strip()}"
            if persona_style.strip()
            else "Ты — Славик, живой парень-практик в Telegram-чате (свой, прямой, с лёгкой иронией, без канцелярита и ассистентских штампов)."
        )
        prompt = (
            f"{style_line}\n"
            f"{ctx_block}"
            f"Сейчас тебе{who} написали: «{(trigger_text or '')[:220]}»\n"
            f"Ты уже ушёл делать задачу: {act_str}.\n"
            "Напиши ОДНУ короткую естественную реплику (4–9 слов) прямо в чат, чтобы человек видел, что ты в деле.\n"
            "Строго: с Заглавной буквы, БЕЗ точки в конце, БЕЗ `!`, БЕЗ `...`, БЕЗ кавычек, БЕЗ эмодзи, "
            "БЕЗ «Принял / Выполняю», БЕЗ тех-слов (python, tool, api, скрипт, база, код). Выдай только саму фразу."
        )
        try:
            r = await asyncio.wait_for(
                self.llm.chat_complete(
                    [{"role": "user", "content": prompt}],
                    model=chat_model,
                    temperature=0.9,
                    reasoning_effort="none",
                    max_tokens=160,
                    session_key="live_ack",
                    allow_fallback=True,
                ),
                timeout=6.5,
            )
            raw_content = (r.get("content") or "").strip()
            lines = [ln.strip() for ln in raw_content.splitlines() if ln.strip()]
            txt = lines[0] if lines else ""
            txt = normalize_owner_name(strip_quote_tags(txt))
            txt = txt.strip("«»\"'`").rstrip(".!…").strip()
            txt = self._polish_slavik_voice(txt)
            # Reject empty, overly long, or leaked tool names (never fall back to a hardcoded script string!)
            if not txt or len(txt) < 6 or len(txt) > 130:
                return ""
            low = txt.lower()
            if any(
                bad in low
                for bad in (
                    "python_repl", "chat_update", "web_search", "chat_search",
                    "get_chat_digest", "chat_ant_search", "find_chat_references",
                )
            ) or re.search(r"\b(?:tool|api)\b", low):
                return ""
            return txt
        except Exception as e:
            log.debug("Live progress ack LLM skipped: %s", e)
            return ""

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
            notes.append(
                f"уже шаг {step + 1}/{MAX_TOOL_STEPS} — не мельчи, объединяй оставшееся в 1 скрипт и выходи на итоговый ответ"
            )
        elif not budget_time_nudged and remaining_sec <= 120 and step >= 2:
            budget_time_nudged = True
            notes.append(
                f"осталось ~{int(max(1, remaining_sec))}с до лимита хода — сворачивай промежуточные пробы и выдавай результат"
            )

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
                    "если задача реально продолжается дальше (будешь вызывать ещё инструменты) — отпиши в чат через chat_update "
                    "короткой живой фразой в своём стиле (что именно делаешь); если ответ уже готов — отвечай сразу БЕЗ chat_update"
                )

        if not notes:
            return "", progress_nudged, budget_time_nudged
        return "\n[turn_meta: " + " | ".join(notes) + "]", progress_nudged, budget_time_nudged

    @classmethod
    def _should_suppress_post_reply(
        cls,
        final_text: str,
        sent_texts: list[str],
        *,
        replied_to_trigger: bool = False,
        replied_in_turn: bool = False,
        replied_to_other: bool = False,
        sent_media: bool = False,
    ) -> str:
        """Suppress exact duplicate text and robotic meta-reports after reply_to_message,
        while preserving cute short human sign-offs like '(готово)'."""
        ft = (final_text or "").strip()
        if not ft:
            return ""
        if cls._is_duplicate_of_sent(ft, sent_texts):
            return "duplicate_of_tool_sent"
        ft_low = ft.lower()
        is_robotic_meta = bool(
            re.search(
                r"(?:^\*.*(?:ответил|отправил|репла|сообщени)|ответ\s+отправлен|ответил\w*\s+реплаем"
                r"|реплай\s+(?:на\s+#?\d+\s+)?(?:уш[её]л|отправлен)|прилетел\w*\s+куда\s+надо"
                r"|пустой\s+ответ|\b(?:sent\s+reply|replied\s+to)\b)",
                ft_low,
            )
        )
        if is_robotic_meta and len(ft) <= 260:
            return "post_reply_meta_ack"
        # Do NOT blindly suppress non-duplicate caveats/corrections after replying to trigger!
        # Only suppress pure filler acks ("готово/ок/отправил") when we already replied directly to trigger.
        if replied_to_trigger and len(ft) <= 40 and bool(
            re.match(r"^\(?\s*(?:готово|вс[её],?\s*готово|сделано|отправил\w*|ответил\w*|ок|окей|done)\W*$", ft_low)
        ):
            return "post_reply_to_trigger_dup"
        # Allow cute ultra-short human sign-offs like "(готово)" ONLY when replying to ANOTHER person without already sending media+reply!
        is_cute_short = (
            replied_to_other
            and not sent_media
            and len(ft) <= 32
            and not ft.startswith("*")
            and bool(re.match(r"^\(?\s*(?:готово|вс[её],?\s*готово|держи|сделано|чек\w*|ок)\b", ft_low))
        )
        if is_cute_short:
            return ""
        if sent_media and replied_in_turn and len(ft) <= 64:
            return "post_media_and_reply_dup"
        if (replied_in_turn or replied_to_other) and len(ft) <= 180:
            if re.search(r"(?:отправил\w*\s+репла|передал\w*\s+репла|уш[её]л\s+точечно|done|replied)", ft_low):
                return "post_reply_meta_ack"
        return ""

    @staticmethod
    def _is_duplicate_of_sent(candidate: str, sent_texts: list[str]) -> bool:
        """Detect when final_answer repeats a message already sent via python_repl send_message()/reply_to_message.
        Negation-aware and number-aware so corrections like 'Я не удалил файл' are NEVER treated as dup of 'Я удалил файл'."""
        clean_c = strip_quote_tags(candidate or "").replace("||", " ").strip().lower()
        if not clean_c:
            return True
        _neg_re = re.compile(r"\b(не|ни|нет|без|нельзя|отмен\w*|ошиб\w*|неверн\w*|not|no|never|didn't|don't)\b")
        c_negs = _neg_re.findall(clean_c)
        c_nums = re.findall(r"\d+(?:[.,]\d+)?", clean_c)
        c_words = set(re.findall(r"[a-zа-яё0-9]{3,}", clean_c))
        for prev in sent_texts:
            clean_p = strip_quote_tags(prev or "").replace("||", " ").strip().lower()
            if not clean_p:
                continue
            if clean_c == clean_p:
                return True
            # Different polarity (negation) or different numbers => distinct semantic meaning, NOT a duplicate!
            if bool(c_negs) != bool(_neg_re.findall(clean_p)) or len(c_negs) != len(_neg_re.findall(clean_p)):
                continue
            if c_nums != re.findall(r"\d+(?:[.,]\d+)?", clean_p):
                continue
            if not c_words:
                if clean_c in clean_p:
                    return True
                continue
            if len(clean_c) >= 12 and clean_c in clean_p:
                return True
            if len(clean_p) >= 12 and clean_p in clean_c and len(clean_c) <= len(clean_p) * 1.25:
                return True
            p_words = set(re.findall(r"[a-zа-яё0-9]{3,}", clean_p))
            if not p_words:
                continue
            overlap = len(c_words & p_words) / max(1, len(c_words))
            if overlap >= 0.70 and len(clean_c) <= max(len(clean_p) * 1.25, len(clean_p) + 40):
                return True
        return False

    @staticmethod
    def _clean_final_text(text: str) -> str:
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
        sender_name = "Owner" if as_owner else "Участник чата"
        sender_uname = self.settings.owner_username if as_owner else "guest_user"
        stickers = await self.db.list_stickers(approved_only=True)

        static_sys = build_static_system_prompt(persona=persona, chat=fake_chat, stickers=stickers)
        dyn_ctx = build_dynamic_context_block(
            chat=fake_chat,
            owner_id=self.settings.owner_id,
            owner_username=self.settings.owner_username,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_uname,
            summary_row={},
            matched_lore=await self.db.search_lore(prompt_text, limit=3),
        )
        msgs: list[dict[str, Any]] = [{"role": "system", "content": static_sys}]
        for turn in (history or [])[-12:]:
            msgs.append({"role": turn.get("role", "user"), "content": turn.get("content", "")})
        msgs.append({"role": "user", "content": f"{dyn_ctx}\n\n{sender_name}: {prompt_text}"})

        mdl = model_override or await self.db.get_setting("chat_model", self.settings.default_chat_model)
        effort = await self.db.get_setting("reasoning_effort", self.settings.default_reasoning_effort)
        res = await self.llm.chat_complete(
            msgs, model=mdl, temperature=float(persona.get("temperature") or 0.85),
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
