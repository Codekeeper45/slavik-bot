from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.tl.functions.messages import GetStickerSetRequest
from telethon.tl.types import (
    UpdateMessageReactions,
    DocumentAttributeAudio,
    DocumentAttributeSticker,
    InputStickerSetShortName,
    MessageMediaDocument,
    MessageMediaPhoto,
    User,
)

from .art_pipeline import ArtPipeline
from .burst_sender import AntiBanSender
from .commands import CommandHandler
from .config import Settings
from .db import Database
from .fish_voice import FishVoiceCatalog
from .llm import LLMClient
from .memory import MemoryManager, format_history_lines
from .persona import (
    DEFAULT_LORE,
    DEFAULT_PERSONAS,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from .quotas import QuotaManager
from .sandbox_repl import SandboxManager
from .living_engine import LivingEngine
from .tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

log = logging.getLogger("slavik.tg")
TZ_LOCAL = timezone(timedelta(hours=5))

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
        self.memory = MemoryManager(db, llm)
        self.quotas = QuotaManager(db, settings.owner_id)
        self.sender = AntiBanSender(
            max_msgs_per_min=settings.global_max_msgs_per_min,
            min_cross_chat_gap_sec=settings.min_cross_chat_gap_sec,
        )
        self.art = ArtPipeline(settings, db, llm, self.sender)
        self.fish = FishVoiceCatalog(settings.fish_audio_api_key)
        self.sandbox = SandboxManager(settings.db_path.parent, Path(__file__).resolve().parent / "sandbox_worker.py")
        self.living = LivingEngine(db, llm, settings.db_path.parent, settings.default_aux_model)
        self.started_at = time.time()
        self.commands = CommandHandler(
            db, llm, self.memory, self.quotas, self.sender, self.art, self.fish, settings, self.started_at
        )

        self.client: Optional[TelegramClient] = None
        self.me: Optional[User] = None
        self.connected = False
        self.authorized = False
        self._auth_phone_hash: Optional[str] = None
        self._auth_phone: Optional[str] = None
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        # Anti-flood "скорострел" tracker: (chat_id, user_id) -> {"inflight": int, "warned": bool}
        self._user_inflight: dict[tuple[int, int], dict[str, Any]] = {}

    def _spawn_bg(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _chat_lock(self, chat_id: int) -> asyncio.Lock:
        if chat_id not in self._chat_locks:
            self._chat_locks[chat_id] = asyncio.Lock()
        return self._chat_locks[chat_id]

    async def bootstrap_defaults(self) -> None:
        for p in DEFAULT_PERSONAS:
            if not await self.db.get_persona(p["id"]):
                await self.db.upsert_persona(
                    p["id"], p["name"], p["description"], p["system_prompt"],
                    p["burst_enabled"], p["max_burst"], p["temperature"], p["is_default"],
                )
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

    async def start(self) -> None:
        await self.bootstrap_defaults()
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
        self._spawn_bg(self._agenda_ticker())
        try:
            await self.sync_dialogs()
        except Exception as e:
            log.warning("Initial sync_dialogs failed: %s", e)

    async def stop(self) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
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

    async def _describe_incoming_media(self, msg, chat: dict[str, Any]) -> tuple[str, str]:
        if not msg or not msg.media:
            return "", ""
        vis_mdl = chat.get("vision_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
        aud_mdl = chat.get("audio_model_override") or self.settings.default_audio_model
        try:
            if isinstance(msg.media, MessageMediaPhoto):
                raw = await self.client.download_media(msg, file=bytes)
                if raw:
                    desc = await self.llm.vision_describe(raw, mime_type="image/jpeg", model=vis_mdl)
                    return "фото", desc
                return "фото", ""
            if isinstance(msg.media, MessageMediaDocument) and msg.media.document:
                doc = msg.media.document
                mime = doc.mime_type or ""
                is_sticker = any(isinstance(a, DocumentAttributeSticker) for a in (doc.attributes or []))
                is_audio = any(isinstance(a, DocumentAttributeAudio) for a in (doc.attributes or []))
                if is_sticker:
                    st = next(a for a in doc.attributes if isinstance(a, DocumentAttributeSticker))
                    desc = f"эмодзи {st.alt or ''}"
                    if mime == "image/webp":
                        raw = await self.client.download_media(msg, file=bytes)
                        if raw:
                            vd = await self.llm.vision_describe(
                                raw, mime_type="image/webp",
                                prompt="Кратко (до 12 слов) опиши этот стикер и его эмоцию.",
                                model=vis_mdl,
                            )
                            if vd:
                                desc = vd
                    return "стикер", desc
                if is_audio or "audio" in mime:
                    raw = await self.client.download_media(msg, file=bytes)
                    if raw and len(raw) < 4_000_000:
                        tr = await self.llm.transcribe_audio(raw, mime_type=mime or "audio/ogg", model=aud_mdl)
                        return "голосовое", tr
                    return "голосовое", ""
                return f"файл:{mime}", ""
        except Exception as e:
            log.debug("Media describe error: %s", e)
        return type(msg.media).__name__, ""

    async def _is_triggered(self, event, text: str, chat: dict[str, Any], is_dm: bool) -> bool:
        if is_dm:
            return event.sender_id == self.settings.owner_id or bool(chat.get("enabled"))

        if not chat.get("enabled"):
            return False
        if not _in_active_hours(chat.get("active_hours", "")):
            return False

        if event.is_reply:
            try:
                rep = await event.get_reply_message()
                if rep and self.me and rep.sender_id == self.me.id:
                    return True
            except Exception:
                pass

        low = (text or "").lower()
        if self.me and self.me.username and f"@{self.me.username.lower()}" in low:
            return True

        alias_str = await self.db.get_setting("trigger_aliases", ", ".join(self.settings.default_aliases))
        aliases = [a.strip().lower() for a in alias_str.split(",") if a.strip()]
        for al in aliases:
            if re.search(rf"(?<![а-яёa-z0-9]){re.escape(al)}(?![а-яёa-z0-9])", low):
                return True

        if chat.get("allow_spontaneous") and len(low) >= 18:
            chance = float(chat.get("spontaneous_chance") or 0.03)
            if random.random() < chance:
                return True

        return False


    async def _handle_deleted(self, event) -> None:
        chat_id = event.chat_id
        if not chat_id or not self.me:
            return
        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled") or not chat.get("allow_deletion_react", 1):
            return
        for mid in (event.deleted_ids or [])[:3]:
            row = await self.db.get_message_by_id(chat_id, int(mid))
            if not row or row.get("is_bot"):
                continue
            age = time.time() - float(row.get("ts") or 0)
            txt = (row.get("text") or "").strip()
            if age > 180 or len(txt) < 6:
                continue
            if not self.living.can_react_to_deletion(chat_id, cooldown_sec=600.0):
                return
            import random as _rnd
            if _rnd.random() > 0.35:
                return
            sname = row.get("sender_name") or "кто-то"
            aux = chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
            res = await self.llm.chat_complete(
                [{"role": "user", "content": (
                    f"Ты Славик. Участник {sname} только что написал в чат и сразу удалил сообщение: «{txt[:140]}». "
                    "Скинь ОДНУ короткую ироничную живую реплику (до 10 слов, без кавычек и без раскрытия точного текста если неловко, "
                    "типа 'поздно, я уже видел ахаха' / 'эй, куда удалил')."
                )}],
                model=aux, temperature=0.85, reasoning_effort="none", max_tokens=60, session_key=f"del_{chat_id}",
            )
            line = (res.get("content") or "").strip().strip('"«»')
            if line and len(line) < 120:
                await self.sender.send_burst(self.client, chat_id, line, burst_enabled=False, human_typos=bool(chat.get("human_typos", 0)))
            return

    async def _handle_reaction_update(self, upd) -> None:
        if not self.me or not getattr(upd, "reactions", None):
            return
        recent_r = getattr(upd.reactions, "recent_reactions", None) or []
        for rr in recent_r[:3]:
            uid = getattr(getattr(rr, "peer_id", None), "user_id", None)
            if not uid or uid == self.me.id:
                continue
            em = getattr(getattr(rr, "reaction", None), "emoticon", "") or ""
            if not em:
                continue
            _, r_delta, a_delta = self.living.classify_reaction(em)
            if r_delta or a_delta:
                await self.db.adjust_user_attitude(int(uid), r_delta, a_delta)

    async def _agenda_ticker(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                if not self.client or not self.authorized:
                    continue
                _, hour, _ = self.living._today_local()
                if 1 <= hour < 9:
                    continue  # Respect quiet night hours
                due = await self.db.list_due_agenda(time.time(), limit=3)
                for item in due:
                    chat = await self.db.get_chat(int(item["chat_id"]))
                    if not chat or not chat.get("enabled") or not chat.get("allow_proactive", 0):
                        await self.db.mark_agenda_status(int(item["id"]), "skipped")
                        continue
                    await self.db.mark_agenda_status(int(item["id"]), "sent")
                    aux = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                    res = await self.llm.chat_complete(
                        [{"role": "user", "content": (
                            f"Ты Славик. Ты раньше запомнил про {item['target_user']}: «{item['about']}». "
                            "Напиши короткое, естественное, не навязчивое сообщение в чат (1 короткая фраза, как живой друг, без пафоса и без напоминания про «будильник/напоминалку»)."
                        )}],
                        model=aux, temperature=0.85, reasoning_effort="none", max_tokens=80, session_key=f"agenda_{item['chat_id']}",
                    )
                    txt = (res.get("content") or "").strip()
                    if txt:
                        await self.sender.send_burst(
                            self.client, int(item["chat_id"]), txt, burst_enabled=False, human_typos=bool(chat.get("human_typos", 0))
                        )
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.debug("agenda_ticker error: %s", e)

    async def _handle_incoming(self, event) -> None:
        if not self.me:
            return
        sender = await event.get_sender()
        if not sender:
            return
        sender_id = sender.id
        if sender_id == self.me.id or getattr(sender, "bot", False):
            return

        chat_id = event.chat_id
        is_dm = bool(event.is_private)
        chat_entity = await event.get_chat()
        chat_title = getattr(chat_entity, "title", None) or (
            f"{getattr(sender, 'first_name', '')} {getattr(sender, 'last_name', '')}".strip()
        )
        chat_uname = getattr(chat_entity, "username", "") or ""
        ctype = "dm" if is_dm else "group"
        chat = await self.db.upsert_chat(chat_id, title=chat_title, username=chat_uname, chat_type=ctype)

        sender_name = f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip() or str(sender_id)
        sender_username = getattr(sender, "username", "") or ""
        text = event.raw_text or ""

        if await self.commands.try_handle(self.client, event, text, sender_id, sender_name, is_dm):
            return

        if not chat.get("enabled") and not (is_dm and sender_id == self.settings.owner_id):
            return

        reply_to_id = event.reply_to.reply_to_msg_id if event.reply_to else None
        media_type = type(event.media).__name__ if event.media else ""
        await self.db.save_message(
            chat_id=chat_id,
            msg_id=event.id,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            reply_to_msg_id=reply_to_id,
            text=text,
            media_type=media_type,
            is_bot=False,
            max_keep=self.settings.max_stored_msgs_per_chat,
        )
        msg_cnt = await self.db.touch_user(sender_id, sender_name, sender_username)

        if msg_cnt >= 15:
            self._spawn_bg(self.memory.maybe_update_user_dossier(chat_id, sender_id, sender_name, sender_username))
        if event.id % 25 == 0:
            self._spawn_bg(self.memory.maybe_compress_history(chat_id))

        triggered = await self._is_triggered(event, text, chat, is_dm)
        if not triggered:
            return

        # Anti-flood "скорострел" check (Orbitum-style!) before spending tokens
        ukey = (chat_id, sender_id)
        st_inf = self._user_inflight.get(ukey)
        if st_inf and st_inf["count"] >= 1:
            st_inf["count"] += 1
            if st_inf["count"] >= 3 and not st_inf["warned"]:
                st_inf["warned"] = True
                await self.sender.send_burst(
                    self.client, chat_id,
                    "Подожди, скорострел, я ещё на прошлое не ответил",
                    reply_to=event.id, burst_enabled=False,
                )
            return

        q = await self.quotas.check_and_consume(chat_id, sender_id, kind="msg", is_dm=is_dm)
        if not q.allowed:
            if q.should_warn and q.warning_text:
                await self.sender.send_burst(
                    self.client, chat_id, q.warning_text, reply_to=event.id, burst_enabled=False
                )
            return

        self._user_inflight[ukey] = {"count": 1, "warned": False}
        try:
            async with self._chat_lock(chat_id):
                if event.media:
                    m_type, m_desc = await self._describe_incoming_media(event.message, chat)
                    if m_desc:
                        await self.db.save_message(
                            chat_id=chat_id, msg_id=event.id, sender_id=sender_id,
                            sender_name=sender_name, sender_username=sender_username,
                            reply_to_msg_id=reply_to_id, text=text,
                            media_type=m_type, media_desc=m_desc, is_bot=False,
                        )
                elif event.is_reply:
                    rep = await event.get_reply_message()
                    if rep and rep.media:
                        cached = await self.db.get_message_by_id(chat_id, rep.id)
                        if not cached or not cached.get("media_desc"):
                            rt, rd = await self._describe_incoming_media(rep, chat)
                            if rd:
                                r_sender = await rep.get_sender()
                                rn = getattr(r_sender, "first_name", "") or str(rep.sender_id or 0)
                                ru = getattr(r_sender, "username", "") or ""
                                await self.db.save_message(
                                    chat_id=chat_id, msg_id=rep.id, sender_id=rep.sender_id or 0,
                                    sender_name=rn, sender_username=ru, reply_to_msg_id=None,
                                    text=rep.raw_text or "", media_type=rt, media_desc=rd,
                                    is_bot=(rep.sender_id == self.me.id),
                                )

                await self._generate_and_send_reply(
                    chat=chat,
                    chat_id=chat_id,
                    msg_id=event.id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    sender_username=sender_username,
                    trigger_text=text,
                    is_dm=is_dm,
                )
        finally:
            self._user_inflight.pop(ukey, None)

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
    ) -> None:
        persona = await self.db.get_persona(chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
        recent = await self.db.get_recent_messages(chat_id, limit=75)
        summary_row = await self.db.get_summary(chat_id)
        active_uids = list({int(m["sender_id"]) for m in recent if not m["is_bot"]})
        dossiers = await self.db.get_dossiers_for_users(active_uids)
        hist_lines = format_history_lines(recent, char_budget=self.settings.live_context_char_budget)
        lore_hits = await self.db.search_lore(trigger_text + " " + " ".join(hist_lines[-6:]), limit=4)
        stickers = await self.db.list_stickers(approved_only=True) if chat.get("allow_stickers", 1) else []
        vault_items = await self.db.list_media_vault(limit=12)
        dl = await self.living.get_or_generate_daily_life()
        dl_hint = self.living.format_daily_life_hint(dl)
        palace_hits = await self.living.recall_palace(chat_id, trigger_text, limit=5)

        # Cache-optimized split: static system prompt (cached 90%+) + volatile context in user msg
        static_sys = build_static_system_prompt(persona=persona, chat=chat, stickers=stickers)
        dyn_ctx = build_dynamic_context_block(
            chat=chat,
            owner_id=self.settings.owner_id,
            owner_username=self.settings.owner_username,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            summary_row=summary_row,
            dossiers=dossiers,
            matched_lore=lore_hits,
            vault_items=vault_items,
            daily_life_hint=dl_hint,
            palace_drawers=palace_hits,
        )

        user_block = (
            dyn_ctx
            + "\n\n### НЕДАВНЯЯ ИСТОРИЯ ЧАТА\n"
            + "\n".join(hist_lines)
            + f"\n\nСейчас к тебе обращается {sender_name} (сообщение #{msg_id}). Ответь живо в своём характере."
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": static_sys},
            {"role": "user", "content": user_block},
        ]

        model = chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
        effort = await self.db.get_setting("reasoning_effort", self.settings.default_reasoning_effort)
        temp = float(persona.get("temperature") or 0.85)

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
        )
        executor = ToolExecutor(tctx)

        final_text = ""
        total_pt, total_cat, total_ct, total_ms = 0, 0, 0, 0

        for _step in range(6):
            res = await self.llm.chat_complete(
                messages,
                model=model,
                tools=TOOL_SCHEMAS,
                temperature=temp,
                reasoning_effort=effort,
                max_tokens=1100,
                session_key=f"chat_{chat_id}",
            )
            total_pt += res["prompt_tokens"]
            total_cat += res.get("cached_tokens", 0)
            total_ct += res["completion_tokens"]
            total_ms += res["latency_ms"]

            tcalls = res.get("tool_calls") or []
            if not tcalls:
                final_text = (res.get("content") or "").strip()
                break

            messages.append(res["raw_message"])
            for tc in tcalls:
                fn = (tc.get("function") or {}).get("name", "")
                raw_args = (tc.get("function") or {}).get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    parsed_args = {}
                tool_out = await executor.execute(fn, parsed_args)
                messages.append(
                    {"role": "tool", "tool_call_id": tc.get("id", "call_0"), "content": str(tool_out)}
                )

        if final_text and not (tctx.sent_ack_in_turn and len(final_text) < 25):
            sent_ids = await self.sender.send_burst(
                self.client,
                chat_id,
                final_text,
                reply_to=msg_id,
                burst_enabled=bool(persona.get("burst_enabled", 1)),
                max_burst=int(persona.get("max_burst") or self.settings.max_burst_messages),
                human_typos=bool(chat.get("human_typos", 0)),
            )
            if sent_ids:
                await self.db.save_message(
                    chat_id=chat_id,
                    msg_id=sent_ids[-1],
                    sender_id=self.me.id,
                    sender_name=self.settings.bot_name,
                    sender_username=self.me.username or "",
                    reply_to_msg_id=msg_id,
                    text=final_text.replace("||", "\n"),
                    is_bot=True,
                )

        await self.db.log_audit(
            "chat_reply",
            chat_id=chat_id,
            user_id=sender_id,
            model=model,
            prompt_tokens=total_pt,
            cached_tokens=total_cat,
            completion_tokens=total_ct,
            latency_ms=total_ms,
            summary=(final_text or "[media only]")[:180],
        )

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
        sender_name = "владелец" if as_owner else "Участник чата"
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
            dossiers=[],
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
            reasoning_effort=effort, max_tokens=800, session_key="sandbox",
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
