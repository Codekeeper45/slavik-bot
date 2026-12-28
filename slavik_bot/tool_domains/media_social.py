from __future__ import annotations

from ._shared import *  # noqa: F401,F403


class MediaSocialMixin:
    async def _detect_media_meta(self, msg) -> tuple[str, str, str]:
        """Return (media_kind, ext, mime_type) for a Telethon message."""
        if isinstance(msg.media, MessageMediaPhoto):
            return "photo", "jpg", "image/jpeg"
        if isinstance(msg.media, MessageMediaDocument) and msg.media.document:
            doc = msg.media.document
            mime = doc.mime_type or "application/octet-stream"
            attrs = doc.attributes or []
            if any(isinstance(a, DocumentAttributeSticker) for a in attrs):
                ext = "webp" if "webp" in mime else ("tgs" if "tgsticker" in mime else "webm")
                return "sticker", ext, mime
            if any(isinstance(a, DocumentAttributeAnimated) for a in attrs) or mime == "image/gif":
                ext = "mp4" if "mp4" in mime else "gif"
                return "gif", ext, mime
            if any(isinstance(a, DocumentAttributeVideo) for a in attrs) or mime.startswith("video/"):
                return "video", "mp4", mime
            if any(isinstance(a, DocumentAttributeAudio) for a in attrs) or mime.startswith("audio/"):
                ext = "ogg" if "ogg" in mime else "mp3"
                return "voice", ext, mime
            if mime.startswith("image/"):
                ext = "png" if "png" in mime else ("webp" if "webp" in mime else "jpg")
                return "photo", ext, mime
            fname_attr = next((a for a in attrs if isinstance(a, DocumentAttributeFilename)), None)
            ext = Path(fname_attr.file_name).suffix.lstrip(".") if fname_attr and fname_attr.file_name else "bin"
            return "document", ext or "bin", mime
        return "document", "bin", "application/octet-stream"

    async def _do_save_media(
        self, source: int | str, title: str, tags: str = "", note: str = ""
    ) -> dict[str, Any]:
        uid_hex = uuid.uuid4().hex[:10]
        src_msg_id = 0
        vision_desc = ""

        if isinstance(source, int) or (isinstance(source, str) and source.isdigit()):
            src_msg_id = int(source)
            msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=src_msg_id)
            if not msg or not msg.media:
                raise ValueError(f"В сообщении #{src_msg_id} нет медиа")
            kind, ext, mime = await self._detect_media_meta(msg)
            f_sz = _msg_file_size(msg)
            if f_sz > MAX_FILE_BYTES:
                raise ValueError("Файл больше 25 МБ — слишком тяжёлый для сейфа")
            await self._check_vault_quota(f_sz)
            ext = _safe_fname(ext, "bin")[:8]
            dest = self.vault_dir / f"mv_{self.ctx.chat_id}_{src_msg_id}_{uid_hex}.{ext}"
            from ..media_cache import download_media_cached
            raw_mv = await download_media_cached(
                self.ctx.client, msg, chat_id=int(self.ctx.chat_id), msg_id=src_msg_id, timeout=35.0
            )
            if not raw_mv:
                raise RuntimeError(f"Не удалось скачать медиа из Telegram (таймаут или обрыв, #{src_msg_id})")
            dest.write_bytes(raw_mv)
            if dest.stat().st_size > MAX_FILE_BYTES:
                dest.unlink(missing_ok=True)
                raise ValueError("Файл больше 25 МБ — слишком тяжёлый для сейфа")
            try:
                await self._check_vault_quota(dest.stat().st_size)
            except Exception:
                dest.unlink(missing_ok=True)
                raise

            # Vision auto-description for images/stickers/video thumbnails
            try:
                from ..llm import resolve_vision_model
                vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
                if kind in ("photo", "sticker") and mime in ("image/jpeg", "image/png", "image/webp"):
                    vision_desc = await self.ctx.llm.vision_describe(
                        dest.read_bytes(), mime_type=mime,
                        prompt="Кратко (1-2 предложения) опиши что на картинке/меме и какая эмоция.",
                        model=vis_mdl,
                    )
                elif kind in ("gif", "video"):
                    pre_vid = dest.read_bytes() if dest.exists() and dest.stat().st_size <= 16_000_000 else None
                    thumb, t_mime = await download_best_visual(
                        self.ctx.client, msg, max_bytes=16_000_000, preloaded_video=pre_vid
                    )
                    if thumb:
                        vision_desc = await self.ctx.llm.vision_describe(
                            thumb, mime_type=t_mime or "image/png",
                            prompt="Кратко (1 предложение) опиши этот кадр из гифки/видео.",
                            model=vis_mdl,
                        )
            except Exception as e:
                log.debug("save_media vision description skipped: %s", e)
        else:
            src_fp, data = self._read_ws_file(str(source))
            await self._check_vault_quota(len(data))
            ext = _safe_fname(src_fp.suffix.lstrip(".").lower(), "bin")[:8]
            kind = "photo" if ext in ("jpg", "jpeg", "png", "webp") else ("gif" if ext == "gif" else ("video" if ext in ("mp4", "webm") else ("voice" if ext in ("ogg", "mp3") else "document")))
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif", "mp4": "video/mp4", "ogg": "audio/ogg"}.get(ext, "application/octet-stream")
            dest = self.vault_dir / f"mv_{self.ctx.chat_id}_ws_{uid_hex}.{ext}"
            dest.write_bytes(data)

        try:
            mid = await self.ctx.db.save_media_item(
                chat_id=self.ctx.chat_id,
                source_msg_id=src_msg_id,
                media_kind=kind,
                title=title.strip()[:120] or f"Медиа #{src_msg_id}",
                tags=tags.strip()[:200],
                note=note.strip()[:300],
                vision_desc=(vision_desc or "")[:300],
                file_path=str(dest),
                mime_type=mime,
                added_by=self.ctx.sender_id,
            )
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        return {"ok": True, "media_id": mid, "kind": kind, "title": title, "vision_desc": vision_desc}

    _UNSET = object()

    async def _record_bot_media(
        self, sent_id: Optional[int], media_type: str, media_desc: str, caption: str = "", reply_to: Any = _UNSET,
        topic: Optional[int] = None,
    ) -> None:
        if not sent_id:
            return
        try:
            sid_i = int(sent_id)
            if sid_i > 0 and sid_i not in self.ctx.sent_msg_ids_in_turn:
                self.ctx.sent_msg_ids_in_turn.append(sid_i)
        except Exception:
            pass
        try:
            me = await self.ctx.client.get_me()
            me_id = me.id if me else 0
            me_un = (getattr(me, "username", "") or "") if me else ""
            resolved_reply = self.ctx.delivery_reply if reply_to is self._UNSET else (int(reply_to) if reply_to else None)
            tid = int(self.ctx.delivery_topic or 0) if topic is None else topic
            cap_clean = (caption or "").strip()
            md_clean = (media_desc or "")[:360]
            await self.ctx.db.save_message(
                chat_id=self.ctx.chat_id,
                msg_id=int(sent_id),
                sender_id=me_id,
                sender_name=self.ctx.settings.bot_name,
                sender_username=me_un,
                reply_to_msg_id=resolved_reply,
                text=cap_clean,
                media_type=media_type,
                media_desc=md_clean,
                is_bot=True,
                max_keep=self.ctx.settings.max_stored_msgs_per_chat,
                thread_id=tid,
            )
            if self.ctx.vec_mem is not None and (cap_clean or md_clean):
                async def _idx_bot_media() -> None:
                    try:
                        await self.ctx.vec_mem.index_single_message(
                            chat_id=self.ctx.chat_id,
                            msg_id=int(sent_id),
                            author=self.ctx.settings.bot_name,
                            text=cap_clean,
                            media_desc=md_clean,
                            thread_id=tid,
                        )
                    except Exception:
                        pass
                try:
                    asyncio.create_task(_idx_bot_media())
                except RuntimeError:
                    pass
        except Exception as e:
            log.debug("Failed to record bot media #%s: %s", sent_id, e)

    async def _do_reply_to_message(
        self,
        *,
        message_id: Any = None,
        target_user: str = "",
        text: str = "",
        quote_text: str = "",
    ) -> dict[str, Any]:
        """Send a reply DIRECTLY targeting another message (#msg_id, 'replied', or latest msg of target_user/admin).
        Strictly blocks replying to Slavik's own bot message and supports anonymous/channel chat admins."""
        c = self.ctx
        txt = str(text or "").strip()[:3800]
        if not txt:
            raise ValueError("Пустой текст для реплая")

        me_id = 0
        if c.client is not None:
            try:
                me_obj = await c.client.get_me()
                me_id = int(me_obj.id) if me_obj else 0
            except Exception:
                me_id = 0

        async def _is_bot_msg(mid_chk: int) -> bool:
            if mid_chk <= 0:
                return False
            is_own_fn = getattr(c.sender, "is_own_message", None)
            if callable(is_own_fn) and is_own_fn(c.chat_id, mid_chk):
                return True
            row_chk = await c.db.get_message_by_id(c.chat_id, mid_chk)
            if row_chk is not None:
                if row_chk.get("is_bot"):
                    return True
                if me_id and int(row_chk.get("sender_id") or 0) == me_id:
                    return True
                return False
            if c.client is not None:
                try:
                    tm_c = await c.client.get_messages(c.chat_id, ids=mid_chk)
                    if tm_c and me_id and int(getattr(tm_c, "sender_id", 0) or 0) == me_id:
                        return True
                except Exception:
                    pass
            return False

        target_id = 0
        raw_mid = str(message_id or "").strip().lstrip("#").lower()
        explicit_mid = bool(raw_mid.isdigit() and int(raw_mid) > 0)
        if explicit_mid:
            target_id = int(raw_mid)
        elif raw_mid in ("replied", "reply", "parent", "реплай", "") and not (target_user or "").strip():
            # Check what the requester replied to!
            from ..context_enrichment import real_reply_to_msg_id
            cur = await c.client.get_messages(c.chat_id, ids=c.msg_id) if c.client else None
            _cur_rep = real_reply_to_msg_id(cur)
            if _cur_rep:
                target_id = _cur_rep
            else:
                row_cur = await c.db.get_message_by_id(c.chat_id, c.msg_id)
                if row_cur and row_cur.get("reply_to_msg_id"):
                    target_id = int(row_cur["reply_to_msg_id"])

        # Fallback: find latest message by target_user strictly inside the current forum topic first!
        other_topic_hit: Optional[tuple[int, int]] = None
        if not target_id and (target_user or "").strip():
            def _norm_topic(tid_v: Any) -> int:
                v = int(tid_v or 0)
                return 0 if v == 1 else v

            eff_topic = _norm_topic(c.delivery_topic)
            tu = target_user.strip()
            tu_low = tu.lower()
            is_admin_req = bool(
                re.search(
                    r"^(?:админ\w*|admin\w*|модер\w*|владелец\s+чат\w*|создател\w*\s+чат\w*|канал\w*|чат\s+админ\w*)$",
                    tu_low,
                )
            )
            all_recent = await c.db.get_recent_messages(
                c.chat_id, limit=240, thread_id=(eff_topic if eff_topic > 0 else None)
            )
            recent = [m for m in all_recent if _norm_topic(m.get("thread_id")) == eff_topic]
            other_recent = [m for m in all_recent if _norm_topic(m.get("thread_id")) != eff_topic]
            if is_admin_req:
                admin_ids: set[int] = set()
                try:
                    adms = await self._do_chat_members(admins_only=True, limit=30)
                    for a in adms:
                        uid_a = int(a.get("user_id") or 0)
                        if uid_a and uid_a != me_id and not a.get("is_bot"):
                            admin_ids.add(uid_a)
                except Exception:
                    pass

                def _matches_admin_row(row_m: dict[str, Any], *, exclude_requester: bool) -> bool:
                    if row_m.get("is_bot"):
                        return False
                    sid_m = int(row_m.get("sender_id") or 0)
                    sn_m = str(row_m.get("sender_name") or "").lower()
                    if sid_m <= 0 or "админ" in sn_m or "канал" in sn_m:
                        return True
                    if sid_m in admin_ids and (not exclude_requester or sid_m != c.sender_id):
                        return True
                    return False

                # Prefer non-requester admin / anonymous admin (sender_id <= 0) / channel post in current topic!
                for m_r in reversed(recent):
                    if _matches_admin_row(m_r, exclude_requester=True):
                        target_id = int(m_r["msg_id"])
                        break
                if not target_id and admin_ids:
                    for m_r in reversed(recent):
                        if _matches_admin_row(m_r, exclude_requester=False):
                            target_id = int(m_r["msg_id"])
                            break
                if not target_id and c.client:
                    try:
                        live_rows, _ = await self._fetch_tg_history(
                            period="recent",
                            limit=80,
                            parallel=False,
                            topic_ids=([eff_topic] if eff_topic > 0 else None),
                        )
                        for lr in reversed(live_rows):
                            lr_tid = _norm_topic(lr.get("topic_id") if "topic_id" in lr else lr.get("thread_id"))
                            if lr_tid != eff_topic:
                                if other_topic_hit is None and _matches_admin_row(lr, exclude_requester=True):
                                    other_topic_hit = (int(lr["msg_id"]), lr_tid)
                                continue
                            if _matches_admin_row(lr, exclude_requester=True):
                                target_id = int(lr["msg_id"])
                                break
                    except Exception:
                        pass
                if not target_id and other_topic_hit is None:
                    for m_o in reversed(other_recent):
                        if _matches_admin_row(m_o, exclude_requester=False):
                            other_topic_hit = (int(m_o["msg_id"]), _norm_topic(m_o.get("thread_id")))
                            break
            else:
                for m_r in reversed(recent):
                    if m_r.get("is_bot"):
                        continue
                    if name_match_score(tu, m_r.get("sender_name") or "", m_r.get("sender_username") or "") >= 0.72:
                        target_id = int(m_r["msg_id"])
                        break
                if not target_id:
                    hits = await self._do_chat_search(
                        sender=tu,
                        limit=12,
                        topic_ids=([eff_topic] if eff_topic > 0 else None),
                    )
                    for h_r in reversed(hits or []):
                        h_tid = _norm_topic(h_r.get("topic_id") if "topic_id" in h_r else h_r.get("thread_id"))
                        if h_tid == eff_topic:
                            target_id = int(h_r["msg_id"])
                            break
                        if other_topic_hit is None:
                            other_topic_hit = (int(h_r["msg_id"]), h_tid)
                if not target_id and other_topic_hit is None:
                    for m_o in reversed(other_recent):
                        if not m_o.get("is_bot") and name_match_score(
                            tu, m_o.get("sender_name") or "", m_o.get("sender_username") or ""
                        ) >= 0.72:
                            other_topic_hit = (int(m_o["msg_id"]), _norm_topic(m_o.get("thread_id")))
                            break

        # Hard guard: NEVER reply to Slavik's OWN message!
        if target_id and await _is_bot_msg(target_id):
            recent_cands = await c.db.get_recent_messages(c.chat_id, limit=40)
            cand_lines = []
            for mr in reversed(recent_cands):
                if mr.get("is_bot") or int(mr.get("msg_id") or 0) == int(c.msg_id):
                    continue
                sid_c = int(mr.get("sender_id") or 0)
                sn_c = "Админ чата [анонимный]" if sid_c == 0 else (mr.get("sender_name") or str(sid_c))
                cand_lines.append(f"#{mr['msg_id']} от {sn_c}: {(mr.get('text') or '[медиа]')[:60]}")
                if len(cand_lines) >= 5:
                    break
            hint = (" Недавние сообщения других участников/админов:\n" + "\n".join(cand_lines)) if cand_lines else ""
            return {
                "ok": False,
                "error": (
                    f"ОТКАЗ: сообщение #{target_id} принадлежит тебе самому (Славику) — нельзя реплаить на самого себя! "
                    "Выбери #msg_id нужного участника или вызови reply_to_message(target_user='админ', text=...). "
                    + hint
                ),
            }

        if c.reply_calls_in_turn >= 3:
            return {
                "ok": False,
                "error": "СТОП: лимит точечных реплаев за один ход (3) исчерпан — не засыпай чат серией реплаев, объедини оставшееся в один итоговый ответ!",
            }

        if target_id and not c.is_owner:
            row_ig = await c.db.get_message_by_id(c.chat_id, int(target_id))
            ig_uid = int((row_ig or {}).get("sender_id") or 0)
            ig_un = str((row_ig or {}).get("sender_username") or "")
            if not row_ig and c.client is not None:
                try:
                    live_ig = await c.client.get_messages(c.chat_id, ids=int(target_id))
                    if isinstance(live_ig, list):
                        live_ig = live_ig[0] if live_ig else None
                    if live_ig is not None:
                        ig_uid = int(getattr(live_ig, "sender_id", 0) or 0)
                        ig_un = str(getattr(getattr(live_ig, "sender", None), "username", "") or "")
                except Exception:
                    ig_uid = 0
            if (ig_uid or ig_un) and hasattr(c.db, "is_user_ignored") and await c.db.is_user_ignored(ig_uid, ig_un):
                return {
                    "ok": False,
                    "error": (
                        f"ОТКАЗ: #{target_id} написал участник из игнор-списка Embro — реплаить на его сообщения нельзя, сами они только контекст. "
                        "Обратиться к нему можно: если тебя об этом попросили, напиши ему по имени обычным текстом в своём ответе (не реплаем на него). "
                        "Не выдумывай другую причину и не говори в группе об игнор-списке и Embro. "
                        "Остальные части просьбы (найти, проанализировать) всё равно сделай."
                    ),
                }

        if not target_id:
            if other_topic_hit is not None:
                o_mid, o_tid = other_topic_hit
                return {
                    "ok": False,
                    "error": (
                        f"В текущем разделе чата нет недавних сообщений от «{target_user}» "
                        f"(последнее найдено в другой теме #{o_tid or 1}: #{o_mid}). "
                        f"Не прыгай молча в чужой топик: ответь в текущем разделе обычным текстом, "
                        f"либо явно передай message_id={o_mid} / переключи раздел через delivery_target, если просили написать именно туда."
                    ),
                }
            return {
                "ok": False,
                "error": "Не удалось определить целевой #msg_id для реплая в текущем разделе. Найди нужное сообщение через chat_read_history или chat_search (или передай target_user='админ').",
            }

        # Hard guard: NEVER use reply_to_message just to answer the current trigger message (final_answer already replies to it!)
        if int(target_id) == int(c.msg_id) and not str(quote_text or "").strip():
            return {
                "ok": False,
                "error": (
                    f"ОТКАЗ: сообщение #{target_id} — это и есть текущий триггер! Твой обычный финальный ответ и так автоматически уйдёт реплаем на #{target_id}. "
                    "НЕ вызывай reply_to_message для ответа текущему отправителю — просто напиши свой ответ обычным текстом!"
                ),
            }

        self._consume_media_send()
        # Strip any accidental [reply #id] tags inside text so raw tags NEVER leak into Telegram!
        txt = re.sub(r"\[\s*reply\s*#?\s*\d+\s*\]\s*", "", txt, flags=re.I).strip()
        qt = str(quote_text or "").strip()[:240]
        if qt:
            # Strip inline [quote: ...] from txt so we never double-wrap quote tags
            txt = strip_quote_tags(txt)
            payload = f"[quote #{target_id}: {qt}] {txt}"
        else:
            payload = txt
        if not strip_quote_tags(payload):
            return {"ok": False, "error": "После очистки служебных тегов текст ответа оказался пустым."}
        tgt_txt = ""
        tgt_row = await c.db.get_message_by_id(c.chat_id, target_id)
        if tgt_row and tgt_row.get("text"):
            tgt_txt = str(tgt_row["text"])
        else:
            try:
                tm = await c.client.get_messages(c.chat_id, ids=target_id)
                if tm:
                    tgt_txt = tm.raw_text or ""
            except Exception:
                pass
        from ..turn_context import resolve
        destination = await resolve(c.client, c.chat_id, reply=int(target_id))
        if not explicit_mid and (target_user or "").strip():
            def _nt_post(v: Any) -> int:
                iv = int(v or 0)
                return 0 if iv == 1 else iv

            cur_topic_n = _nt_post(c.delivery_topic)
            dest_topic_n = _nt_post(destination.topic)
            if cur_topic_n != dest_topic_n:
                return {
                    "ok": False,
                    "error": (
                        f"Сообщение #{target_id} (от «{target_user.strip()}») на сервере Telegram находится в другой теме "
                        f"(#{dest_topic_n or 1}), а текущий запрос в теме #{cur_topic_n or 1}. "
                        f"Отправка отменена для изоляции тем; если нужно ответить туда намеренно — передай явный message_id={target_id}."
                    ),
                }
        ql = {target_id: tgt_txt} if tgt_txt else {}
        chat_bcap = int(c.chat.get("max_burst_override") or 0)
        rep_max_burst = 1 if chat_bcap == 1 else (min(2, chat_bcap) if chat_bcap > 0 else 2)
        already_rep = bool(c.replied_in_turn)
        partial_err: Optional[Exception] = None
        try:
            receipts = await c.sender.send_burst(
                c.client,
                c.chat_id,
                payload,
                reply_to=target_id,
                burst_enabled=("||" in txt and rep_max_burst > 1),
                max_burst=rep_max_burst,
                quote_lookup=ql,
                chat_username=str(c.chat.get("username") or ""),
                auto_collapse=True,
                allow_tg_links=bool(c.chat.get("allow_tg_links", 1)),
                thread_id=destination.topic,
                return_receipts=True,
            )
        except PartialSendError as pse:
            receipts = list(pse.receipts or [])
            partial_err = pse.cause
        norm_rc = [
            rc if isinstance(rc, dict) else {"msg_id": int(rc), "text": txt, "reply_to": target_id}
            for rc in (receipts or [])
        ]
        sent_ids = [int(rc["msg_id"]) for rc in norm_rc if rc.get("msg_id")]
        delivered_texts: list[str] = []
        for rc in norm_rc:
            rc_txt = strip_quote_tags(str(rc.get("text") or ""))
            if rc_txt:
                delivered_texts.append(rc_txt)
            await self._record_bot_media(
                int(rc["msg_id"]), "", "", caption=rc_txt, reply_to=rc.get("reply_to"), topic=destination.topic
            )
        if sent_ids:
            c.reply_calls_in_turn += 1
            extra_cnt = len(sent_ids) if already_rep else max(0, len(sent_ids) - 1)
            if extra_cnt > 0 and c.quotas is not None and hasattr(c.quotas, "record_extra_outgoing"):
                try:
                    await c.quotas.record_extra_outgoing(c.chat_id, delta_msg=extra_cnt)
                except Exception:
                    pass
            c.sent_media_in_turn = True
            c.replied_in_turn = True
            if target_id == c.msg_id:
                c.replied_to_trigger_in_turn = True
            else:
                c.replied_to_other_in_turn = True
            c.sent_texts_in_turn.append(" ".join(delivered_texts) if delivered_texts else strip_quote_tags(txt))
        if partial_err is not None:
            return {
                "ok": False,
                "partial": True,
                "replied_to_msg_id": target_id,
                "sent_msg_ids": sent_ids,
                "error": (
                    f"Частичная доставка: {len(sent_ids)} ч. сообщения УЖЕ отправлено в чат (#{sent_ids}) — "
                    f"НЕ повторяй уже отправленную часть! Причина обрыва: {type(partial_err).__name__}: {str(partial_err)[:140]}"
                ),
            }
        return {
            "ok": bool(sent_ids),
            "replied_to_msg_id": target_id,
            "sent_msg_ids": sent_ids,
            "topic_id": int(destination.topic or 0),
            "delivered": bool(sent_ids),
        }

    async def _do_forward_messages(
        self,
        message_ids: list[int],
        *,
        source_chat_id: int = 0,
        target_topic_id: Optional[int] = None,
        drop_author: bool = False,
    ) -> dict[str, Any]:
        """Host-level native Telegram forward of 1..10 existing messages/files (zero Docker boot, preserves filenames)."""
        c = self.ctx
        if c.client is None:
            return {"ok": False, "error": "Telegram-клиент недоступен."}
        mids: list[int] = []
        for raw_id in (message_ids or []):
            try:
                mi = int(str(raw_id).strip().lstrip("#"))
            except (TypeError, ValueError):
                continue
            if mi > 0 and mi not in mids:
                mids.append(mi)
            if len(mids) >= 10:
                break
        if not mids:
            return {"ok": False, "error": "Укажи 1–10 корректных ID сообщений в message_ids."}

        src_cid = int(source_chat_id or 0) or int(c.chat_id)
        if src_cid != int(c.chat_id):
            if not getattr(c, "is_dm", False):
                return {"ok": False, "error": "В групповом чате пересылка разрешена только для сообщений из этого же чата."}
            from ..dm_bridge import authorize_dm_target_chats, format_dm_access_denied
            ok_cids, denied_cids, allowed_map = await authorize_dm_target_chats(c, source_chat_id=src_cid)
            if src_cid not in ok_cids:
                return {"ok": False, "error": format_dm_access_denied(denied_cids or [src_cid], allowed_map)}

        eff_topic = int(c.delivery_topic or 0) if target_topic_id is None else max(0, int(target_topic_id or 0))
        if eff_topic == 1:
            eff_topic = 0

        # Verify source messages exist and collect metadata before forwarding
        fetched = await c.client.get_messages(src_cid, ids=mids)
        if not isinstance(fetched, list):
            fetched = [fetched] if fetched is not None else []
        valid_msgs = [m for m in fetched if m is not None and getattr(m, "id", None)]
        if not valid_msgs:
            return {"ok": False, "error": f"Сообщения {mids} не найдены в чате {src_cid}."}
        valid_ids = [int(m.id) for m in valid_msgs]
        missing_ids = [mi for mi in mids if mi not in valid_ids]

        # Enforce ignore-list guard for non-owners when forwarding messages authored by ignored users
        if not c.is_owner and c.db is not None and hasattr(c.db, "is_user_ignored"):
            for vm in valid_msgs:
                v_uid = int(getattr(vm, "sender_id", 0) or 0)
                v_un = str(getattr(getattr(vm, "sender", None), "username", "") or "")
                if (v_uid or v_un) and await c.db.is_user_ignored(v_uid, v_un):
                    return {"ok": False, "error": f"Сообщение #{vm.id} принадлежит участнику из игнор-списка — пересылка запрещена."}

        self._consume_media_send()
        from telethon.tl.functions.messages import ForwardMessagesRequest
        import random

        sent_pairs: list[tuple[int, Any]] = []
        if eff_topic > 0:
            from_peer = await c.client.get_input_entity(src_cid)
            to_peer = await c.client.get_input_entity(c.chat_id)
            rnd_ids = [random.randint(1, (1 << 62) - 1) for _ in valid_ids]
            upd = await c.client(
                ForwardMessagesRequest(
                    from_peer=from_peer,
                    id=valid_ids,
                    to_peer=to_peer,
                    drop_author=bool(drop_author),
                    random_id=rnd_ids,
                    top_msg_id=eff_topic,
                )
            )
            # Extract & deduplicate resulting message IDs (Telegram emits BOTH UpdateMessageID and UpdateNewChannelMessage!)
            rnd_to_src = {rid: vm for rid, vm in zip(rnd_ids, valid_msgs)}
            id_by_rnd: dict[int, int] = {}
            msg_ids_seen: list[int] = []
            for u in getattr(upd, "updates", None) or ():
                if type(u).__name__ == "UpdateMessageID":
                    uid_m = int(getattr(u, "id", 0) or 0)
                    urnd = int(getattr(u, "random_id", 0) or 0)
                    if uid_m > 0:
                        if urnd in rnd_to_src:
                            id_by_rnd[urnd] = uid_m
                        if uid_m not in msg_ids_seen:
                            msg_ids_seen.append(uid_m)
                else:
                    m_u = getattr(u, "message", None)
                    mid_u = int(getattr(m_u, "id", 0) or 0) if m_u is not None else 0
                    if mid_u > 0 and mid_u not in msg_ids_seen:
                        msg_ids_seen.append(mid_u)
            used_sids: set[int] = set()
            for rid, vm in zip(rnd_ids, valid_msgs):
                sid_r = id_by_rnd.get(rid, 0)
                if sid_r > 0 and sid_r not in used_sids:
                    used_sids.add(sid_r)
                    sent_pairs.append((sid_r, vm))
            # Fallback if Telegram omitted UpdateMessageID (e.g. unit mocks returning only UpdateNewChannelMessage)
            rem_sids = [sid for sid in msg_ids_seen if sid not in used_sids]
            rem_srcs = [vm for rid, vm in zip(rnd_ids, valid_msgs) if id_by_rnd.get(rid, 0) not in used_sids]
            for idx_r, sid_r in enumerate(rem_sids):
                src_fallback = rem_srcs[idx_r] if idx_r < len(rem_srcs) else valid_msgs[-1]
                sent_pairs.append((sid_r, src_fallback))
        else:
            fw = await c.client.forward_messages(
                entity=c.chat_id,
                messages=valid_ids,
                from_peer=src_cid,
                drop_author=bool(drop_author),
            )
            raw_sent = [x for x in fw if x is not None] if isinstance(fw, list) else ([fw] if fw is not None else [])
            seen_fw: set[int] = set()
            for idx_f, sm in enumerate(raw_sent):
                sid_f = int(getattr(sm, "id", 0) or 0)
                if sid_f <= 0 or sid_f in seen_fw:
                    continue
                seen_fw.add(sid_f)
                src_m = valid_msgs[idx_f] if idx_f < len(valid_msgs) else valid_msgs[-1]
                sent_pairs.append((sid_f, src_m))

        sent_ids: list[int] = []
        files_meta: list[dict[str, Any]] = []
        for sid, src_m in sent_pairs:
            sent_ids.append(sid)
            doc_fn, doc_mime, doc_sz = self._extract_doc_meta(src_m)
            cap_src = str(getattr(src_m, "raw_text", "") or "")
            if doc_fn:
                sz_s = self._fmt_doc_size(doc_sz)
                mdesc = f"файл: {doc_fn}" + (f" ({sz_s})" if sz_s else "")
                mtype = f"файл:{doc_mime or 'unknown'}"
                files_meta.append({"source_msg_id": int(src_m.id), "sent_msg_id": sid, "filename": doc_fn, "size": doc_sz})
            else:
                mtype = type(src_m.media).__name__ if getattr(src_m, "media", None) else ""
                mdesc = f"переслано #{src_m.id}"
            await self._record_bot_media(sid, mtype, mdesc, caption=cap_src[:500], reply_to=None, topic=eff_topic)

        if sent_ids:
            c.sent_media_in_turn = True
            c.replied_in_turn = True
            c.replied_to_trigger_in_turn = True
            if c.quotas is not None and hasattr(c.quotas, "record_extra_outgoing") and len(sent_ids) > 1:
                try:
                    await c.quotas.record_extra_outgoing(c.chat_id, delta_msg=len(sent_ids) - 1)
                except Exception:
                    pass
        return {
            "ok": bool(sent_ids),
            "forwarded_source_ids": valid_ids,
            "missing_source_ids": missing_ids,
            "sent_msg_ids": sent_ids,
            "source_chat_id": src_cid,
            "target_topic_id": eff_topic,
            "drop_author": bool(drop_author),
            "files": files_meta,
        }

    async def _do_send_saved_media(self, media_id: int, caption: str = "") -> dict[str, Any]:
        item = await self._get_visible_media(int(media_id))
        if not item:
            return {"ok": False, "error": f"Медиа #{media_id} не найдено в сейфе этого чата"}
        fp = Path(item["file_path"])
        if not fp.is_file():
            return {"ok": False, "error": "Файл на диске отсутствует"}
        kind = item.get("media_kind") or "document"
        mime = (item.get("mime_type") or "").lower()
        if (kind in ("photo", "sticker", "gif", "video") or mime.startswith(("image/", "video/"))) and not self.ctx.chat.get("allow_nsfw", 0):
            await self._assert_media_safe(fp.read_bytes(), mime=mime, label=f"saved #{media_id}")
        self._consume_media_send()
        action = "record-audio" if kind == "voice" else ("video" if kind in ("video", "gif") else "photo")
        sent_id = await self.ctx.sender.send_file_safe(
            self.ctx.client,
            self.ctx.chat_id,
            str(fp),
            caption=(caption.strip() or None),
            reply_to=self.ctx.delivery_reply,
            voice_note=(kind == "voice"),
            action=action,
            allow_tg_links=bool(self.ctx.chat.get("allow_tg_links", 1)),
            thread_id=self.ctx.delivery_topic,
        )
        await self.ctx.db.bump_media_use(int(media_id))
        await self._record_bot_media(sent_id, kind, f"Из медиа-сейфа #{media_id}: {item.get('title', '')}", caption=caption)
        if sent_id:
            try:
                from ..memory_engine.visual_memory import record_sent_media
                await record_sent_media(
                    getattr(self.ctx, "memory_engine", None) or getattr(self.ctx, "db", None),
                    chat_id=int(self.ctx.chat_id),
                    msg_id=int(sent_id),
                    media_source="vault",
                    media_key=f"vault:{int(media_id)}",
                )
            except Exception:
                pass
        self.ctx.sent_media_in_turn = True
        return {"ok": True, "sent_msg_id": sent_id, "title": item["title"]}

    async def _do_video_to_meme(
        self,
        *,
        message_id: int = 0,
        output_format: str = "gif",
        subtitle_text: str = "auto",
        top_text: str = "",
        start_sec: float = 0.0,
        duration_sec: float = 0.0,
        add_to_pack: bool = True,
        emoji: str = "😂",
        circle_mask: Optional[bool] = None,
        caption: str = "",
    ) -> dict[str, Any]:
        """Turn a Telegram circle (video_note), video, or GIF into a subtitled animated GIF or WEBM video sticker."""
        c = self.ctx
        fmt = (output_format or "gif").strip().lower()
        if fmt not in ("gif", "video_sticker"):
            fmt = "video_sticker" if "stick" in fmt or "стик" in fmt or "webm" in fmt else "gif"

        mid = int(message_id or 0) or int(c.reply_to_id or 0)
        if not mid:
            recent_m = await c.db.get_recent_messages(c.chat_id, limit=30, thread_id=(c.thread_id or None))
            for rm in reversed(recent_m):
                mt = str(rm.get("media_type") or "").lower()
                if mt in ("кружок", "видео", "гифка", "video_note", "video", "gif"):
                    mid = int(rm["msg_id"])
                    break
        if not mid:
            return {"ok": False, "error": "Не нашёл кружок или видео в чате — ответь реплаем на нужный кружок/видео или укажи #message_id."}

        m = await c.client.get_messages(c.chat_id, ids=mid)
        if not m or not getattr(m, "media", None):
            return {"ok": False, "error": f"В сообщении #{mid} нет видео/кружка."}
        is_vnote = bool(getattr(m, "video_note", None))
        doc = getattr(getattr(m, "media", None), "document", None)
        mime_src = (getattr(doc, "mime_type", None) or "").lower() if doc else ""
        if not is_vnote and not getattr(m, "video", None) and not getattr(m, "gif", None) and not mime_src.startswith("video/") and mime_src != "image/gif":
            return {"ok": False, "error": f"Сообщение #{mid} — не видео и не кружок (mime={mime_src or 'unknown'})."}

        raw_vid = await self._download_msg_media(m, max_bytes=18_000_000, thumb=False)
        if not raw_vid:
            return {"ok": False, "error": f"Не удалось скачать видео из #{mid}."}

        # Resolve subtitles: explicit text vs 'none' vs 'auto' (DB cached transcript or fresh clip STT!)
        sub_raw = (subtitle_text if subtitle_text is not None else "auto").strip()
        resolved_sub = ""
        sub_source = "none"
        if sub_raw.lower() in ("none", "нет", "без текста", "-"):
            resolved_sub = ""
        elif sub_raw and sub_raw.lower() != "auto":
            resolved_sub = clean_subtitle_text(sub_raw)
            sub_source = "custom"
        else:
            # 1) Check cached auto-transcription in DB when starting from beginning
            db_msg = await c.db.get_message_by_id(c.chat_id, mid)
            cached_desc = str((db_msg or {}).get("media_desc") or "")
            if float(start_sec or 0.0) <= 0.1 and "расшифровка" in cached_desc.lower():
                resolved_sub = clean_subtitle_text(cached_desc)
                if resolved_sub:
                    sub_source = "db_transcript"
            # 2) Otherwise extract OGG audio from the clip window and transcribe via STT!
            if not resolved_sub:
                try:
                    clip_dur = float(duration_sec or 0.0)
                    if clip_dur <= 0:
                        clip_dur = 6.0 if fmt == "video_sticker" else 10.0
                    ogg = await extract_clip_audio_ogg(raw_vid, start_sec=float(start_sec or 0.0), duration_sec=clip_dur)
                    if ogg:
                        aud_mdl = c.chat.get("audio_model_override") or c.settings.default_audio_model
                        tr = (await c.llm.transcribe_audio(ogg, mime_type="audio/ogg", model=aud_mdl) or "").strip()
                        resolved_sub = clean_subtitle_text(tr)
                        if resolved_sub:
                            sub_source = "stt"
                except Exception as stt_e:
                    log.warning("video_to_meme STT skipped msg=#%s: %s", mid, stt_e)

        eff_circle = bool(is_vnote) if circle_mask is None else bool(circle_mask)
        if fmt == "video_sticker":
            built = await build_subtitled_video_sticker(
                raw_vid,
                subtitle_text=resolved_sub,
                top_text=top_text,
                start_sec=float(start_sec or 0.0),
                duration_sec=float(duration_sec or 0.0),
                circle_mask=eff_circle,
            )
            out_bytes = built["bytes"]
            # Always safety-check before public sticker pack or non-NSFW chat
            if add_to_pack or not c.chat.get("allow_nsfw", 0):
                await self._assert_media_safe(out_bytes, mime="video/webm", label=f"vsticker_{mid}")

            em = (emoji or "😂").strip()[:8] or "😂"
            desc = (resolved_sub or top_text or f"Видео-стикер из #{mid}")[:160]
            pack_info: Optional[dict[str, Any]] = None
            pack_err = ""
            if add_to_pack and c.sticker_pack is not None:
                try:
                    pack_info = await c.sticker_pack.add_video_sticker(
                        c.client, out_bytes, emoji=em, description=desc,
                    )
                except Exception as pe:
                    pack_err = public_error(pe)
                    log.warning("add_video_sticker failed msg=#%s: %s", mid, pe)

            self._consume_media_send()
            if pack_info and pack_info.get("input_doc") is not None:
                sent_id = await c.sender.send_file_safe(
                    c.client, c.chat_id, pack_info["input_doc"],
                    reply_to=c.delivery_reply, action="typing", thread_id=c.delivery_topic,
                )
                await self._record_bot_media(sent_id, "sticker", f"Видео-стикер из #{mid}: {desc}")
                c.sent_media_in_turn = True
                emit_event(
                    "video_to_meme", chat_id=c.chat_id, user_id=c.sender_id, msg_id=mid,
                    turn_id=c.turn_id, ok=True,
                    data={"format": "video_sticker", "in_pack": True, "pack": pack_info["pack_short"], "size": built["size_bytes"], "sub_src": sub_source},
                )
                return {
                    "ok": True,
                    "format": "video_sticker",
                    "sent_msg_id": sent_id,
                    "subtitle": resolved_sub,
                    "subtitle_source": sub_source,
                    "duration": built["duration"],
                    "size_kb": round(built["size_bytes"] / 1024.0, 1),
                    "in_pack": True,
                    "pack_title": pack_info["pack_title"],
                    "pack_url": pack_info["pack_url"],
                    "pack_count": pack_info["count"],
                }

            # Fallback: send standalone .webm video sticker directly (never claim it's in the pack!)
            bio = io.BytesIO(out_bytes)
            bio.name = "sticker.webm"
            attrs = [
                DocumentAttributeVideo(
                    duration=max(1, int(round(built["duration"]))),
                    w=int(built["width"]),
                    h=int(built["height"]),
                    supports_streaming=False,
                ),
                DocumentAttributeSticker(alt=em, stickerset=InputStickerSetEmpty()),
                DocumentAttributeFilename(file_name="sticker.webm"),
            ]
            sent_id = await c.sender.send_file_safe(
                c.client, c.chat_id, bio,
                reply_to=c.delivery_reply, action="typing", attributes=attrs, thread_id=c.delivery_topic,
            )
            await self._record_bot_media(sent_id, "sticker", f"Видео-стикер (без пака) из #{mid}: {desc}")
            c.sent_media_in_turn = True
            emit_event(
                "video_to_meme", chat_id=c.chat_id, user_id=c.sender_id, msg_id=mid,
                turn_id=c.turn_id, ok=True,
                data={"format": "video_sticker", "in_pack": False, "pack_err": pack_err[:120], "size": built["size_bytes"], "sub_src": sub_source},
            )
            return {
                "ok": True,
                "format": "video_sticker",
                "sent_msg_id": sent_id,
                "subtitle": resolved_sub,
                "subtitle_source": sub_source,
                "duration": built["duration"],
                "size_kb": round(built["size_bytes"] / 1024.0, 1),
                "in_pack": False,
                "pack_note": (f"Отправил отдельным видео-стикером (в пак залить не вышло: {pack_err})" if pack_err else "Отправил отдельным видео-стикером (без добавления в пак)."),
            }

        # GIF meme output
        built = await build_subtitled_gif(
            raw_vid,
            subtitle_text=resolved_sub,
            top_text=top_text,
            start_sec=float(start_sec or 0.0),
            duration_sec=float(duration_sec or 5.5),
            circle_safe=eff_circle,
        )
        out_bytes = built["bytes"]
        if not c.chat.get("allow_nsfw", 0):
            await self._assert_media_safe(out_bytes, mime="image/gif", label=f"vgif_{mid}")
        self._consume_media_send()
        bio = io.BytesIO(out_bytes)
        bio.name = "meme.gif"
        cap_txt = (caption or "").strip() or None
        sent_id = await c.sender.send_file_safe(
            c.client, c.chat_id, bio,
            caption=cap_txt, reply_to=c.delivery_reply, action="video",
            allow_tg_links=bool(c.chat.get("allow_tg_links", 1)), thread_id=c.delivery_topic,
        )
        await self._record_bot_media(sent_id, "gif", f"GIF с субтитрами из #{mid}: {resolved_sub or top_text}", caption=(cap_txt or ""))
        c.sent_media_in_turn = True
        emit_event(
            "video_to_meme", chat_id=c.chat_id, user_id=c.sender_id, msg_id=mid,
            turn_id=c.turn_id, ok=True,
            data={"format": "gif", "size": built["size_bytes"], "duration": built["duration"], "sub_src": sub_source},
        )
        return {
            "ok": True,
            "format": "gif",
            "sent_msg_id": sent_id,
            "subtitle": resolved_sub,
            "subtitle_source": sub_source,
            "duration": built["duration"],
            "size_kb": round(built["size_bytes"] / 1024.0, 1),
        }

    async def _load_advisor_attachments(
        self,
        *,
        message_id: int = 0,
        media_id: int = 0,
        file_path: str = "",
    ) -> tuple[list[dict[str, Any]], str]:
        """Load real image/audio/video attachments for multimodal `style_consult` (world/intent/creative).

        Returns `(attachments, error_or_empty)` where each item is
        `{"kind": "image" | "audio", "mime": str, "data": bytes, "label": str}`.
        Videos/circles/GIFs extract both a keyframe contact sheet (<=4 frames) AND the audio track (<=60s) when present.
        """
        from ..media_cache import download_media_cached
        from ..video_meme import extract_clip_audio_ogg

        _DIRECT_AUDIO_MIMES = {
            "audio/ogg", "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav",
            "audio/mp4", "audio/m4a", "audio/aac", "audio/flac", "audio/webm", "audio/opus",
        }
        _AUDIO_EXT_MIME = {
            ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
            ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
            ".aac": "audio/aac", ".flac": "audio/flac",
        }
        _IMAGE_EXT_MIME = {
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
        }

        def _compact_image_bytes(raw_b: bytes, mime_in: str) -> tuple[bytes, str]:
            m_clean = (sniff_image_mime(raw_b) or mime_in or "image/jpeg").split(";")[0].strip().lower()
            if m_clean in ("image/jpeg", "image/png", "image/webp") and len(raw_b) <= 2_500_000:
                return raw_b, m_clean
            try:
                from PIL import Image as _PilImg, ImageOps as _PilOps
                with _PilImg.open(io.BytesIO(raw_b)) as im:
                    im = _PilOps.exif_transpose(im)
                    if im.mode not in ("RGB", "L"):
                        im = im.convert("RGB")
                    if max(im.size) > 1280:
                        im.thumbnail((1280, 1280))
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=85)
                    return buf.getvalue(), "image/jpeg"
            except Exception:
                return raw_b, (m_clean if m_clean.startswith("image/") else "image/jpeg")

        async def _compact_audio_bytes(raw_b: bytes, mime_in: str) -> tuple[bytes, str]:
            m_clean = (mime_in or "").split(";")[0].strip().lower()
            if m_clean == "audio/mp3":
                m_clean = "audio/mpeg"
            elif m_clean == "audio/m4a":
                m_clean = "audio/mp4"
            elif m_clean == "audio/opus":
                m_clean = "audio/ogg"
            if m_clean in _DIRECT_AUDIO_MIMES and len(raw_b) <= 6_500_000:
                return raw_b, m_clean
            try:
                with tempfile.TemporaryDirectory(prefix="slavik_adva_") as td:
                    inp = Path(td) / "in.bin"
                    out_ogg = Path(td) / "out.ogg"
                    inp.write_bytes(raw_b)
                    p = await asyncio.create_subprocess_exec(
                        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(inp), "-t", "90", "-vn", "-ac", "1", "-ar", "24000",
                        "-c:a", "libopus", "-b:a", "32k", str(out_ogg),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        await asyncio.wait_for(p.wait(), timeout=20.0)
                    except asyncio.TimeoutError:
                        try:
                            p.kill()
                        except Exception:
                            pass
                        return b"", ""
                    if out_ogg.is_file() and 200 <= out_ogg.stat().st_size <= 6_500_000:
                        return out_ogg.read_bytes(), "audio/ogg"
            except Exception:
                return b"", ""
            return b"", ""

        async def _package_bytes(raw_b: bytes, mime_in: str, *, filename: str = "", label: str = "media") -> list[dict[str, Any]]:
            if not raw_b:
                return []
            m_low = (mime_in or "").split(";")[0].strip().lower()
            ext_l = Path(filename or "").suffix.lower()
            if not m_low or m_low == "application/octet-stream":
                m_low = sniff_image_mime(raw_b) or _AUDIO_EXT_MIME.get(ext_l) or _IMAGE_EXT_MIME.get(ext_l) or ""
            out_items: list[dict[str, Any]] = []
            # 1) Static image / static sticker
            if (m_low in ("image/jpeg", "image/png", "image/webp") or ext_l in _IMAGE_EXT_MIME) and not is_animated_bytes(raw_b, filename=filename):
                img_b, img_m = _compact_image_bytes(raw_b, m_low)
                out_items.append({"kind": "image", "mime": img_m, "data": img_b, "label": f"{label} ({img_m})"})
                return out_items
            # 2) Audio / voice / song
            if m_low.startswith("audio/") or ext_l in _AUDIO_EXT_MIME:
                aud_b, aud_m = await _compact_audio_bytes(raw_b, m_low or _AUDIO_EXT_MIME.get(ext_l, "audio/ogg"))
                if aud_b:
                    out_items.append({"kind": "audio", "mime": aud_m, "data": aud_b, "label": f"{label} ({aud_m})"})
                return out_items
            # 3) Video / circle / GIF / animated sticker -> keyframes + audio track
            if m_low.startswith("video/") or m_low in ("image/gif", "application/x-tgsticker") or is_animated_bytes(raw_b, filename=filename):
                try:
                    sheet_b, sheet_m, _ = await extract_video_keyframes_sheet(
                        raw_b, mime=m_low, filename=filename, max_frames=4
                    )
                    if sheet_b:
                        out_items.append({"kind": "image", "mime": sheet_m or "image/jpeg", "data": sheet_b, "label": f"{label} (кадры)"})
                except Exception:
                    pass
                if m_low != "image/gif" and m_low != "application/x-tgsticker":
                    try:
                        ogg_b = await extract_clip_audio_ogg(raw_b, duration_sec=60.0)
                        if ogg_b and len(ogg_b) >= 300:
                            out_items.append({"kind": "audio", "mime": "audio/ogg", "data": ogg_b, "label": f"{label} (аудиодорожка)"})
                    except Exception:
                        pass
                return out_items
            return out_items

        async def _load_vault_item(vid: int) -> tuple[list[dict[str, Any]], str]:
            if self.ctx.db is None or vid <= 0:
                return [], f"В медиа-сейфе не найден media_id={vid}."
            item = await self.ctx.db.get_media_item_for_chat(int(vid), self.ctx.chat_id)
            if not item:
                return [], f"В медиа-сейфе этого чата не найден media_id={vid}."
            fp_s = str(item.get("file_path") or "").strip()
            fp_v = Path(fp_s) if fp_s else None
            if not fp_v or not fp_v.is_file():
                return [], f"Файл медиа-сейфа media_id={vid} недоступен на диске."
            raw_v = fp_v.read_bytes()
            packed = await _package_bytes(
                raw_v,
                str(item.get("mime_type") or ""),
                filename=fp_v.name,
                label=f"media_id={vid}",
            )
            if not packed:
                return [], f"Не удалось прочитать медиа-файл media_id={vid} ({fp_v.name})."
            return packed, ""

        # Priority: explicit media_id -> message_id -> file_path
        if int(media_id or 0) > 0:
            return await _load_vault_item(int(media_id))

        if int(message_id or 0) > 0:
            mid = int(message_id)
            if self.ctx.client is None:
                return [], f"Клиент Telegram недоступен для чтения медиа сообщения #{mid}."
            msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=mid)
            if not msg or not msg.media:
                # Auto-disambiguate if model passed vault media_id into message_id
                v_atts, _ = await _load_vault_item(mid)
                if v_atts:
                    return v_atts, ""
                return [], f"В сообщении #{mid} нет медиа-вложения."
            if type(msg.media).__name__ == "MessageMediaStory":
                msg = await unwrap_story_media(self.ctx.client, msg)
            kind, ext, mime = await self._detect_media_meta(msg)
            f_sz = _msg_file_size(msg)
            if f_sz > 25_000_000:
                # Try best visual thumbnail when video is huge
                if kind in ("video", "gif"):
                    thumb, t_mime = await download_best_visual(self.ctx.client, msg, max_bytes=16_000_000)
                    if thumb:
                        return [{"kind": "image", "mime": t_mime or "image/jpeg", "data": thumb, "label": f"#{mid} (превью)"}], ""
                return [], f"Медиа в сообщении #{mid} слишком большое ({round(f_sz / 1048576, 1)} МБ > 25 МБ)."
            raw_m = await download_media_cached(
                self.ctx.client, msg, chat_id=int(self.ctx.chat_id), msg_id=mid, timeout=35.0
            )
            if not raw_m:
                if kind in ("photo", "sticker", "video", "gif"):
                    thumb, t_mime = await download_best_visual(self.ctx.client, msg, max_bytes=16_000_000)
                    if thumb:
                        return [{"kind": "image", "mime": t_mime or "image/jpeg", "data": thumb, "label": f"#{mid}"}], ""
                return [], f"Не удалось скачать медиа из сообщения #{mid}."
            packed = await _package_bytes(raw_m, mime, filename=f"msg_{mid}.{ext}", label=f"#{mid}")
            if not packed:
                return [], f"Формат медиа в сообщении #{mid} ({kind}/{mime}) не поддерживается для мультимодального анализа."
            return packed, ""

        fp_clean = str(file_path or "").strip()
        if fp_clean:
            try:
                fp_obj, raw_f = self._read_ws_file(fp_clean)
            except Exception as e:
                return [], f"Не удалось прочитать файл {fp_clean}: {e}"
            packed = await _package_bytes(raw_f, "", filename=fp_obj.name, label=fp_obj.name)
            if not packed:
                return [], f"Файл {fp_obj.name} не является поддерживаемым изображением, аудио или видео."
            return packed, ""

        return [], ""

    # ---------- Host-Side RPC Handler for Persistent IPython Sandbox ----------
