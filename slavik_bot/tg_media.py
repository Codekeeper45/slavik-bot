"""SlavikUserbot layer: TgMedia (extracted from tg_client.py in v40.5 W2b)."""
from __future__ import annotations

from .tg_base import (
    Any,
    DocumentAttributeSticker,
    Image,
    ImageOps,
    MAX_AUDIO_BYTES,
    MAX_IMAGE_BYTES,
    MessageMediaDocument,
    MessageMediaPhoto,
    Optional,
    Path,
    asyncio,
    auto_photo_title_from_desc,
    base64,
    compute_dhash,
    download_best_visual,
    io,
    log,
    tempfile,
    time,
    unwrap_story_media,
    uuid,
    visual_identity,
)
from .tg_core import TgCore


class TgMedia(TgCore):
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
            if dh and hasattr(self.db, "record_chat_visual"):
                try:
                    import hashlib as _hl_vis
                    await self.db.record_chat_visual(
                        chat_id,
                        msg_id=int(msg.id),
                        thread_id=int(getattr(getattr(msg, "reply_to", None), "reply_to_top_id", 0) or 0),
                        sender_id=int(sender_id or 0),
                        is_bot=False,
                        sha256=_hl_vis.sha256(raw).hexdigest(),
                        dhash=dh,
                        author=sender_name,
                    )
                except Exception:
                    pass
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

