"""SlavikUserbot layer: TgCore (extracted from tg_client.py in v40.5 W2b)."""
from __future__ import annotations

from .tg_base import (
    Any,
    ChannelPrivateError,
    DEFAULT_PERSONAS,
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    IngressReceipt,
    MAX_TOOL_STEPS,
    MessageMediaDice,
    MessageMediaDocument,
    MessageMediaPhoto,
    Optional,
    OrderedDict,
    UserBannedInChannelError,
    _ECHO_PREFIX_RE,
    _permissions_allow_send,
    asyncio,
    build_dynamic_context_block,
    build_static_system_prompt,
    deque,
    emit_event,
    extract_poll_snapshot,
    extract_text_with_entity_urls,
    extract_webpage_preview,
    format_dice_desc,
    format_poll_media_desc,
    is_slavik_family_persona,
    log,
    re,
    real_reply_to_msg_id,
    self_core_for,
    strip_quote_tags,
    time,
)


class TgCore:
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
        if getattr(self, "outcome_window", None):
            try:
                await self.outcome_window.ingress(receipt, text, real_reply_to_msg_id(event.message))
            except Exception as exc:
                log.debug("owner outcome_window.ingress skipped chat=%s msg=%s: %s", chat_id, mid, exc)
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
        workspace_files_count: int = 0,
        bg_tasks_enabled: bool = False,
        started_bg_jobs: int = 0,
    ) -> tuple[str, bool, bool]:
        """Return (meta_suffix, new_progress_nudged, new_budget_time_nudged) for the last tool output of a step."""
        notes: list[str] = []
        used_py = "python_repl" in step_tools
        used_art = "generate_art" in step_tools
        if used_py and remaining_sec > 0:
            ws_note = f", workspace_files={int(workspace_files_count)}" if workspace_files_count > 0 else ""
            notes.append(f"step={step + 1}/{MAX_TOOL_STEPS}, elapsed_sec={int(max(0, elapsed_sec))}, remaining_sec={int(remaining_sec)}{ws_note}")

        if step + 1 in (12, 18, 24):
            notes.append(f"шаг {step + 1}/{MAX_TOOL_STEPS}, прошло {int(max(0, elapsed_sec))}с")
        elif not budget_time_nudged and remaining_sec <= 180 and step >= 2:
            budget_time_nudged = True
            handoff_part = ""
            if bg_tasks_enabled and not started_bg_jobs:
                ws_part = f", workspace_files={int(workspace_files_count)}" if workspace_files_count > 0 else ""
                handoff_part = f"{ws_part}, warm_handoff=project_control(action='start', handoff=...)"
            notes.append(f"осталось ~{int(max(1, remaining_sec))}с до лимита хода{handoff_part}")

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
                    f"progress_sent=false, elapsed={int(max(0, elapsed_sec))}s, chat_update доступен для промежуточного статуса"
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
        from .llm_base import choose_step_effort
        from .tool_domains.work_plan import configured_effort
        effort = choose_step_effort(await configured_effort(self.db, self.settings, fake_chat))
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

