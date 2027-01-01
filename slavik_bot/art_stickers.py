"""ArtPipeline layer: ArtStickers."""
from __future__ import annotations

from .art_base import (
    Any,
    ArtJob,
    ArtRenderService,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    InputStickerSetEmpty,
    Optional,
    Path,
    TelegramClient,
    _build_qa_repair_prompt,
    _call_generate_image,
    _html,
    _reference_gaps,
    _reference_gaps_en,
    _refund_job_quota,
    _sniff_image_mime,
    _user_facing_error,
    asyncio,
    get_bot_version,
    io,
    log,
    re,
    resolve_art_qa_model,
    time,
)
from .art_references import ArtReferences
from .art_qa import ArtQa


class ArtStickers(ArtReferences, ArtQa):
    async def _run_sticker_sheet_job(
        self,
        *,
        job: ArtJob,
        client: TelegramClient,
        chat: dict[str, Any],
        reply_to_msg_id: int,
        raw_request: str,
        count: int,
        emotions: list[str],
        participant_names: list[str],
        include_sender_avatar: bool,
        ref_msg_ids: list[int],
        ref_media_ids: list[int],
        ref_urls: Optional[list[str]] = None,
        custom_pack_title: str,
        thread_id: int = 0,
        ref_msg_pairs: Optional[list[tuple[int, int]]] = None,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        participant_chat_id: int = 0,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        effective_allow_nsfw: Optional[bool] = None,
        render_service: Optional[ArtRenderService] = None,
    ) -> None:
        from . import art_pipeline as _facade

        job.status = "running"
        t0 = time.monotonic()
        from .llm import current_ihkdev_safety_scope
        if effective_allow_nsfw is None:
            effective_allow_nsfw = await self._effective_allow_nsfw(chat, ref_msg_chat_map, ref_media_ids, ref_msg_pairs=ref_msg_pairs)
        allow_nsfw = bool(effective_allow_nsfw or chat.get("allow_nsfw") or current_ihkdev_safety_scope()["allow_nsfw"])
        chat = {**chat, "allow_nsfw": int(allow_nsfw)}
        _ref_cmap_s = {int(k): int(v) for k, v in (ref_msg_chat_map or {}).items()}
        _allowed_rcids_s = [int(x) for x in (allowed_ref_chat_ids or ()) if int(x) < 0]
        cols, rows = (3, 2) if count >= 6 else (2, 2)
        total = cols * rows
        default_emos = [
            ("😂", "laughing hysterically"),
            ("😱", "shocked wide eyes"),
            ("🤨", "suspicious squinting side-eye"),
            ("😎", "cool confident smirk in sunglasses"),
            ("😤", "angry puffed cheeks"),
            ("☕", "tired sipping coffee"),
        ]
        slot_spec: list[tuple[str, str]] = []
        for idx_s in range(total):
            if idx_s < len(emotions) and str(emotions[idx_s]).strip():
                raw_e = str(emotions[idx_s]).strip()
                em_ch = next((ch for ch in raw_e if ord(ch) > 127), default_emos[idx_s][0])
                slot_spec.append((em_ch, raw_e))
            else:
                slot_spec.append(default_emos[idx_s])

        try:
            ref_images: list[tuple[bytes, str]] = []
            ref_labels: list[str] = []
            sheet_ref_entries: list[dict[str, Any]] = []
            seen_uids: set[int] = set()

            slots: list[int] = []
            number = 0
            explicit_visual_req = bool(ref_msg_pairs or (ref_msg_ids or []) or (ref_media_ids or []) or (ref_urls or []))
            catalog = self._avatar_catalog(client, job.chat_id)
            if include_sender_avatar:
                entry = {"kind": "avatar", "name": job.user_name, "username": ""}
                av = await self._fetch_avatar(client, job.user_id, catalog=catalog, entry=entry)
                if av:
                    number += 1
                    ref_images.append(av)
                    slots.append(number)
                    ref_labels.append(f"Reference image #{number} is the avatar/character of {job.user_name}")
                    sheet_ref_entries.append(entry)
                    seen_uids.add(job.user_id)

            for pname in participant_names:
                resolved = await self._resolve_participant_across_chats(client, participant_chat_id or job.chat_id, str(pname), () if participant_chat_id else _allowed_rcids_s)
                if resolved and int(resolved[0]) not in seen_uids:
                    uid_r, name_r, uname_r = resolved
                    entry = {"kind": "avatar", "name": name_r, "username": str(uname_r or "")}
                    av = await self._fetch_avatar(client, uid_r, catalog=catalog, entry=entry)
                    if av:
                        number += 1
                        ref_images.append(av)
                        slots.append(number)
                        ref_labels.append(f"Reference image #{number} is the avatar/character of {name_r} — preserve their recognizable look!")
                        sheet_ref_entries.append(entry)
                        seen_uids.add(uid_r)

            visual_start = number
            for _src_cid_s, mid in ref_msg_pairs or [(_ref_cmap_s.get(m, job.chat_id), m) for m in ref_msg_ids]:
                number += 1
                try:
                    raw_m = None
                    sn = None
                    cached_orig = await asyncio.to_thread(self.load_art_original_sync, _src_cid_s, int(mid))
                    if cached_orig:
                        raw_m, sn = cached_orig
                    else:
                        m = await client.get_messages(_src_cid_s, ids=int(mid))
                        if m and m.media:
                            raw_m, _m_mime = await _facade.download_best_visual(client, m, max_bytes=16_000_000)
                            sn = _sniff_image_mime(raw_m or b"") or _m_mime
                    if raw_m and sn and sn.startswith("image/"):
                        ref_images.append((raw_m, sn))
                        slots.append(number)
                        ref_labels.append(f"Reference image #{number} is a style/character reference from this chat — match its art style!")
                        sheet_ref_entries.append({"kind": "chat_msg", "msg_id": int(mid), "chat_id": _src_cid_s})
                except Exception:
                    pass

            for mv_id in ref_media_ids:
                number += 1
                it = await self._get_visible_media_for_job(int(mv_id), job.chat_id, _allowed_rcids_s)
                if it and it.get("file_path") and Path(it["file_path"]).is_file():
                    rb = await asyncio.to_thread(Path(it["file_path"]).read_bytes)
                    sn = _sniff_image_mime(rb)
                    if sn:
                        ref_images.append((rb, sn))
                        slots.append(number)
                        ref_labels.append(f"Reference image #{number} is from this chat's visual gallery ({it.get('title','')}).")
                        sheet_ref_entries.append({
                            "kind": "vault",
                            "chat_id": int(it.get("chat_id") or job.chat_id),
                            "media_id": int(mv_id),
                            "source_msg_id": int(it.get("source_msg_id") or 0),
                            "title": str(it.get("title") or "")[:35],
                        })

            for rurl in (ref_urls or []):
                number += 1
                got_r = await self._download_safe_ref_url(str(rurl), allow_nsfw=allow_nsfw, label="sticker_set_ref_url")
                if got_r:
                    ref_images.append(got_r)
                    slots.append(number)
                    ref_labels.append(f"Reference image #{number} is a Pinterest/web visual style reference — match its art style!")
                    sheet_ref_entries.append({"kind": "web_url", "url": str(rurl).strip()})

            _vis_slots = [s for s in slots if s > visual_start]
            if explicit_visual_req and not _vis_slots and not ref_images:
                _reference_gaps(number, slots, False, require_any=True)
            gaps_en = _reference_gaps_en(number, slots)
            if gaps_en:
                ref_labels.append(gaps_en)
            for entry, slot in zip(sheet_ref_entries, slots):
                entry["slot"] = slot

            # v4.9: Pure agency — no silent background chat ref mixing; only explicit agent-selected refs are used.

            panel_lines = "\n".join(f"- Panel {i+1}: {desc}" for i, (_, desc) in enumerate(slot_spec))
            sheet_prompt = (
                ("\n".join(ref_labels) + "\n\n" if ref_labels else "")
                + f"Create a clean die-cut Telegram sticker sheet arranged in a STRICT {cols} columns x {rows} rows grid ({total} distinct stickers total).\n"
                + f"Subject & style: {raw_request}\n"
                + "STRICT LAYOUT RULES:\n"
                + f"- Exactly {cols} evenly spaced columns and {rows} evenly spaced rows ({total} separate characters).\n"
                + "- Completely solid pure #FFFFFF white background everywhere.\n"
                + "- WIDE pure white empty margins between every sticker so none touch or overlap.\n"
                + "- NO dividing grid lines, NO boxes, NO borders, NO panel numbers, NO background scenery, NO floor shadows.\n"
                + "- Solid filled shapes only; avoid hollow enclosed background outlines, shock bubbles, or spiky frames around characters.\n"
                + "- 100% IDENTICAL character design, colors, line-weight, and art style across all stickers, changing ONLY expression/pose:\n"
                + panel_lines
            )

            job.refs_count = len(ref_images)
            img_model = await self._image_model_for(job, chat)
            job.model = img_model
            sheet_ar = "3:2" if cols == 3 else "1:1"

            sheet_bytes, mime = await _call_generate_image(
                self.llm, sheet_prompt, ref_images=ref_images, model=img_model, ref_entries=sheet_ref_entries,
                allow_nsfw=allow_nsfw, aspect_ratio=sheet_ar,
            )
            qa_verdict_sh = "off"
            if (await self.db.get_setting("visual_qa_enabled", "1")) == "1":
                ok_sh, hint_sh = True, ""
                vis_m_sh = ""
                _sh_req = f"Сет стикеров {cols}x{rows} ({total} шт.): {raw_request}"
                _sh_checks = [
                    f"Ровно {total} отдельных стикеров в аккуратной сетке {cols}x{rows} без пересечений и линий",
                    "Чистый белый фон вокруг каждого стикера",
                    "Единый узнаваемый персонаж и стиль во всех стикерах без сломанных рук/лиц",
                ]
                try:
                    vis_m_sh = await resolve_art_qa_model(self.db, chat, self.settings)
                    ok_sh, hint_sh = await self.visual_qa_check(
                        sheet_bytes, mime, sheet_prompt, vis_m_sh, allow_nsfw,
                        raw_request=_sh_req, checklist=_sh_checks,
                        ref_images=ref_images, ref_labels=ref_labels, ref_slots=slots,
                    )
                    if ok_sh and hint_sh == "qa_skipped":
                        qa_verdict_sh = "пропущена (ошибка проверки)"
                    elif ok_sh and hint_sh:
                        qa_verdict_sh = f"OK (замечания: {hint_sh[:220]})"
                    elif ok_sh:
                        qa_verdict_sh = "OK"
                    else:
                        qa_verdict_sh = f"НАЙДЕНО: {hint_sh[:300]}"
                except Exception as sh_qa_e:
                    log.warning("Sticker sheet QA failed: %s", sh_qa_e)
                    qa_verdict_sh = "пропущена (ошибка проверки)"
                if not ok_sh and hint_sh and hint_sh != "qa_skipped":
                    try:
                        sheet_bytes, mime = await _call_generate_image(
                            self.llm,
                            _build_qa_repair_prompt(
                                sheet_prompt,
                                f"{hint_sh}; pure solid #FFFFFF white background everywhere, NEVER gray backdrop",
                                edit_mode=False,
                            ),
                            ref_images=ref_images, model=img_model, ref_entries=sheet_ref_entries,
                            allow_nsfw=allow_nsfw, aspect_ratio=sheet_ar,
                        )
                    except Exception as sh_rep_e:
                        log.warning("Sticker sheet repair regeneration failed: %s", sh_rep_e)
                        qa_verdict_sh = f"НАЙДЕНО, переделать не получилось: {hint_sh[:220]}"
                    else:
                        try:
                            ok_sh2, hint_sh2 = await self.visual_qa_check(
                                sheet_bytes, mime, sheet_prompt, vis_m_sh, allow_nsfw,
                                raw_request=_sh_req, checklist=_sh_checks,
                                ref_images=ref_images, ref_labels=ref_labels, ref_slots=slots,
                            )
                            if ok_sh2 and hint_sh2 != "qa_skipped":
                                qa_verdict_sh = (
                                    f"ПЕРЕДЕЛАНО, замечания: {hint_sh2[:240]}"
                                    if hint_sh2
                                    else f"ПЕРЕДЕЛАНО, теперь OK. Было: {hint_sh[:240]}"
                                )
                            elif hint_sh2 == "qa_skipped":
                                qa_verdict_sh = f"ПЕРЕДЕЛАНО, повторная проверка пропущена. Было: {hint_sh[:200]}"
                            else:
                                qa_verdict_sh = f"ПЕРЕДЕЛАНО, осталось: {hint_sh2[:300]}"
                        except Exception as sh_qa2_e:
                            log.warning("Sticker sheet 2nd QA failed: %s", sh_qa2_e)
                            qa_verdict_sh = f"ПЕРЕДЕЛАНО, повторная проверка пропущена. Было: {hint_sh[:200]}"
            job.qa_verdict = qa_verdict_sh

            sliced_webps = await asyncio.to_thread(_facade.slice_sticker_sheet, sheet_bytes, cols=cols, rows=rows)
            # Wave 3: Post-slice WebP sticker inspection (detect neighbor-bleed / edge clipping / broken alpha like #20202).
            from .art_qa_regions import inspect_sliced_stickers
            st_receipts, st_sheet_png = await asyncio.to_thread(inspect_sliced_stickers, sliced_webps)
            if (
                (await self.db.get_setting("visual_qa_enabled", "1")) == "1"
                and st_sheet_png is not None
                and len(sliced_webps) >= 2
            ):
                try:
                    vis_m_post = await resolve_art_qa_model(self.db, chat, self.settings)
                    edge_notes = [
                        f"#{r['index']} touches {','.join(r['edge_contacts'])}"
                        for r in st_receipts if r.get("edge_contacts")
                    ]
                    post_checks = [
                        f"На контакт-листе ровно {len(sliced_webps)} чистых нарезанных стикеров без обрывков соседних стикеров у краёв",
                        "Ни один стикер не обрезан по голове/руке/контуру и не содержит кусков чужого кадра",
                    ]
                    if edge_notes:
                        post_checks.append("Технические касания границ (проверь глазами, не обрезано ли лишнее): " + "; ".join(edge_notes))
                    ok_post, hint_post = await self.visual_qa_check(
                        st_sheet_png, "image/png", sheet_prompt, vis_m_post, allow_nsfw,
                        raw_request=f"Проверка нарезанных WebP-стикеров ({len(sliced_webps)} шт.): {raw_request}",
                        checklist=post_checks,
                        is_sticker=False,
                        enable_phase2=False,
                    )
                    if not ok_post and hint_post and hint_post != "qa_skipped":
                        # One clean retry of the sheet with explicit extra cell spacing so neighbor bleed disappears.
                        try:
                            retry_sheet, _ = await _call_generate_image(
                                self.llm,
                                _build_qa_repair_prompt(
                                    sheet_prompt,
                                    f"{hint_post}; give every sticker generous empty white gutter margins between grid cells so zero pieces cross into neighbor tiles",
                                    edit_mode=False,
                                ),
                                ref_images=ref_images, model=img_model, ref_entries=sheet_ref_entries,
                                allow_nsfw=allow_nsfw, aspect_ratio=sheet_ar,
                            )
                            retry_webps = await asyncio.to_thread(_facade.slice_sticker_sheet, retry_sheet, cols=cols, rows=rows)
                            if len(retry_webps) == len(sliced_webps):
                                retry_rec, _ = await asyncio.to_thread(inspect_sliced_stickers, retry_webps)
                                if sum(len(r.get("edge_contacts") or ()) for r in retry_rec) <= sum(len(r.get("edge_contacts") or ()) for r in st_receipts):
                                    sliced_webps = retry_webps
                                    st_receipts = retry_rec
                                    job.qa_verdict = f"{job.qa_verdict} | post-slice перерезано ({hint_post[:140]})"
                        except Exception as post_re_err:
                            log.warning("Post-slice sticker retry failed (keeping original slice): %s", post_re_err)
                except Exception as post_qa_err:
                    log.warning("Post-slice sticker QA skipped: %s", post_qa_err)
            if render_service:
                results = [await render_service.save(wb, "image/webp", job_id=job.job_id)
                           for wb in sliced_webps]
                job.artifact = dict(ok=True, staged_in_project=True, artifacts=results)
                job.touch("done")
                job.finished_at = time.time()
                if self.ops:
                    self.ops.update(job.job_id, status="done", stage="staged_in_project")
                return
            pack_items = [
                (wb, slot_spec[i][0], f"{raw_request[:110]} ({slot_spec[i][1][:40]})")
                for i, wb in enumerate(sliced_webps)
            ]

            pack_url = ""
            pack_title = custom_pack_title or "Стикеры Славика"
            pack_added = 0
            pack_err = ""
            input_docs = []
            if self.sticker_pack is not None and not allow_nsfw:
                try:
                    bres = await self.sticker_pack.add_stickers_batch(
                        client, pack_items, custom_pack_title=custom_pack_title, convert_die_cut=False
                    )
                    if bres.get("ok") and int(bres.get("added_count") or 0) > 0 and bres.get("input_docs"):
                        pack_url = bres.get("pack_url") or ""
                        pack_title = bres.get("pack_title") or pack_title
                        pack_added = int(bres.get("added_count") or 0)
                        input_docs = bres.get("input_docs") or []
                except Exception as pe:
                    pack_err = str(pe)
                    log.warning("Batch upload to @Stickers (custom_title=%r) failed: %s", custom_pack_title, pe)
                    if custom_pack_title:
                        # Automatic fallback: append the set to Slavik's verified main official pack instead of failing!
                        try:
                            bres2 = await self.sticker_pack.add_stickers_batch(
                                client, pack_items, custom_pack_title="", convert_die_cut=False
                            )
                            if bres2.get("ok") and int(bres2.get("added_count") or 0) > 0 and bres2.get("input_docs"):
                                pack_url = bres2.get("pack_url") or ""
                                pack_title = bres2.get("pack_title") or "Стикеры Славика"
                                pack_added = int(bres2.get("added_count") or 0)
                                input_docs = bres2.get("input_docs") or []
                                pack_err = ""
                        except Exception as pe2:
                            pack_err = str(pe2)
                            log.warning("Fallback upload to main Slavik pack also failed (sending standalone webps): %s", pe2)

            # Send up to 3 preview stickers from the pack so the chat isn't flooded + truthful status!
            job.status = "delivering"
            await self._sync_pending_art_jobs(timeout=2.0)
            sent_ids: list[int] = []
            preview_n = min(3, len(input_docs) if input_docs else len(sliced_webps))
            for i in range(preview_n):
                if input_docs:
                    sid = await self.sender.send_file_safe(
                        client, job.chat_id, input_docs[i], reply_to=(reply_to_msg_id if i == 0 else None), thread_id=thread_id, action="typing"
                    )
                else:
                    bio = io.BytesIO(sliced_webps[i])
                    bio.name = f"set_{job.job_id}_{i}.webp"
                    attrs = [
                        DocumentAttributeSticker(alt=slot_spec[i][0], stickerset=InputStickerSetEmpty()),
                        DocumentAttributeFilename(file_name="sticker.webp"),
                    ]
                    sid = await self.sender.send_file_safe(
                        client, job.chat_id, bio, reply_to=(reply_to_msg_id if i == 0 else None), thread_id=thread_id, action="typing", attributes=attrs
                    )
                if sid:
                    job.delivered = True
                    sent_ids.append(int(sid))
                    job.receipt_ids = list(sent_ids)

            allow_links = bool(chat.get("allow_tg_links", 1))
            if pack_url and pack_added > 0 and input_docs:
                link_part = (
                    f":\n👉 <a href=\"{_html.escape(pack_url)}\">{_html.escape(pack_url)}</a>"
                    if allow_links else
                    f" (нажми прямо на любой стикер выше, чтобы открыть пак <b>{_html.escape(pack_title)}</b>!)"
                )
                summary_msg = (
                    f"🎨 Готово! Нарисовал и нарезал сет из <b>{len(sliced_webps)} стикеров</b> в едином стиле "
                    f"и реально залил <b>{pack_added} шт.</b> в <b>{_html.escape(pack_title)}</b>{link_part}"
                )
            elif allow_nsfw:
                summary_msg = (
                    f"🎨 Нарисовал и нарезал <b>{len(sliced_webps)} стикеров</b> и кинул файлами выше "
                    f"(в общий публичный пак из 18+ чата не заливаю)."
                )
            else:
                reason_tail = f" ({_html.escape(pack_err[:120])})" if pack_err else ""
                summary_msg = (
                    f"🎨 Нарисовал и нарезал <b>{len(sliced_webps)} стикеров</b> (кинул файлами выше), "
                    f"но залить их в официальный пак Telegram сейчас не вышло{reason_tail}"
                )
            from .tool_domains.batch_helpers import format_art_refs_caption, art_source_usernames
            _sheet_refs_html = format_art_refs_caption(
                sheet_ref_entries,
                chat_usernames=await art_source_usernames(self.db, sheet_ref_entries, job.chat_id),
                chat_id=job.chat_id,
                chat_username=str(chat.get("username") or ""),
                allow_tg_links=allow_links,
                as_html=True,
            )
            if _sheet_refs_html:
                summary_msg = f"{summary_msg}\n\n{_sheet_refs_html}"
            sum_ids = await self.sender.send_burst(
                client, job.chat_id, summary_msg, reply_to=reply_to_msg_id, thread_id=thread_id,
                burst_enabled=False, parse_mode="html", allow_tg_links=allow_links,
            )
            try:
                me = await client.get_me()
                me_id = me.id if me else 0
                me_un = (getattr(me, "username", "") or "") if me else ""
                for idx_s, sid_s in enumerate(sent_ids):
                    await self.db.save_message(
                        chat_id=job.chat_id, msg_id=int(sid_s), sender_id=me_id,
                        sender_name=self.settings.bot_name, sender_username=me_un,
                        reply_to_msg_id=(reply_to_msg_id if idx_s == 0 else None),
                        text="", media_type="sticker",
                        media_desc=f"Стикер #{idx_s+1}/{len(sliced_webps)} из сета: {raw_request[:420]}",
                        is_bot=True, max_keep=self.settings.max_stored_msgs_per_chat,
                        thread_id=int(thread_id or 0),
                    )
                if sent_ids:
                    try:
                        await self.db.save_art_generation(
                            chat_id=job.chat_id,
                            msg_id=int(sent_ids[0]),
                            job_id=job.job_id,
                            kind="sticker_set",
                            model=img_model,
                            edit_mode=False,
                            raw_request=raw_request,
                            scene_prompt=f"Пак «{pack_title}» ({len(sliced_webps)} шт.): {raw_request}",
                            refs=sheet_ref_entries,
                            participants=participant_names,
                            qa_verdict=qa_verdict_sh,
                        )
                        from .memory_engine.visual_memory import record_sent_media
                        await record_sent_media(
                            self.db,
                            chat_id=int(job.chat_id),
                            msg_id=int(sent_ids[0]),
                            media_source="art_gen",
                            media_key=f"art:{int(job.chat_id)}:{int(sent_ids[0])}",
                        )
                    except Exception:
                        pass
                if sum_ids:
                    plain_sum = re.sub(r"<[^>]+>", "", summary_msg)
                    await self.db.save_message(
                        chat_id=job.chat_id, msg_id=int(sum_ids[-1]), sender_id=me_id,
                        sender_name=self.settings.bot_name, sender_username=me_un,
                        reply_to_msg_id=reply_to_msg_id, text=plain_sum,
                        is_bot=True, max_keep=self.settings.max_stored_msgs_per_chat,
                        thread_id=int(thread_id or 0),
                    )
                    if self.vec_mem is not None:
                        await self.vec_mem.index_single_message(
                            chat_id=job.chat_id, msg_id=int(sum_ids[-1]),
                            author=self.settings.bot_name, text=plain_sum,
                            thread_id=int(thread_id or 0),
                        )
            except Exception:
                pass
            try:
                await self.db.save_turn_trace(
                    chat_id=job.chat_id,
                    user_id=job.user_id,
                    trigger_msg_id=int(reply_to_msg_id or 0),
                    model=img_model,
                    steps=[{
                        "step": 1,
                        "tool": "sticker_set_delivered",
                        "args": f"count={len(sliced_webps)} refs={job.refs_count} pack={pack_url or 'standalone'}",
                        "out": f"запрос: {raw_request[:150]} | пак: {pack_title[:60]}",
                        "ms": int((time.monotonic() - t0) * 1000),
                        "ok": True,
                        "out_len": len(raw_request),
                    }],
                    prompt_tokens=0,
                    cached_tokens=0,
                    completion_tokens=0,
                    total_ms=int((time.monotonic() - t0) * 1000),
                    trigger_kind="art_bg", turn_id="art-"+job.job_id, sent_msg_ids=sent_ids,
                    operation_id=job.job_id, delivery_kind="sticker_set", delivery_group_id=job.job_id,
                    source_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                    delivery_revision=job.delivered_revision or 1,
                    bot_version=get_bot_version(),
                )
            except Exception as tr_err:
                log.warning("save_turn_trace(sticker_set_delivered) failed: %s", tr_err)

            # Archive first sticker of set to THIS chat's visual gallery
            if not allow_nsfw and sliced_webps:
                await self._archive_generated_to_chat_gallery(
                    job.chat_id, job.user_id, (sent_ids[0] if sent_ids else 0),
                    sliced_webps[0], "image/webp",
                    title=f"Сет стикеров: {raw_request[:100]}",
                    tags=", ".join(filter(None, ["стикер", "сет", *participant_names])),
                    desc=f"Сет из {len(sliced_webps)} стикеров ({pack_title}): {raw_request[:220]}",
                    kind="sticker",
                )
            job.status = "done"
            job.finished_at = time.time()
            await self.db.log_audit(
                "sticker_set_job", chat_id=job.chat_id, user_id=job.user_id, model=img_model,
                latency_ms=int((time.monotonic() - t0) * 1000),
                summary=f"[{job.job_id}] x{len(sliced_webps)} refs={job.refs_count} pack={pack_url or 'standalone'} | {raw_request[:90]}",
            )
        except asyncio.CancelledError:
            job.status = "interrupted"
            job.finished_at = time.time()
            raise
        except Exception as e:
            job.status = "failed"
            job.error = str(e)
            job.finished_at = time.time()
            await _refund_job_quota(job)
            log.warning("Sticker sheet job %s failed: %s", job.job_id, e)
            await self.db.log_audit("sticker_set_error", chat_id=job.chat_id, user_id=job.user_id, model=job.model, summary=raw_request[:120], error=str(e))
            if render_service:
                return
            try:
                await self.sender.send_burst(
                    client, job.chat_id, f"Не вышло собрать сет стикеров, сорян ({_user_facing_error(e)})",
                    reply_to=reply_to_msg_id, thread_id=thread_id, burst_enabled=False,
                )
            except Exception:
                pass
