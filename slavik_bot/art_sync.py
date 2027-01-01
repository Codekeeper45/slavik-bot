"""ArtPipeline layer: ArtSync."""
from __future__ import annotations

from .art_context import prepare_art_brief, visual_forms_context
from .art_spec import record_cast_continuity, resolve_parent_art_state
from .art_base import (
    Any,
    Optional,
    Path,
    Sequence,
    TelegramClient,
    _call_generate_image,
    _remap_prompt_ref_slots,
    _resolve_generation_complexity,
    re,
    resolve_art_qa_model,
)
from .art_references import ArtReferences
from .art_director import ArtDirector
from .art_qa import ArtQa


class ArtSync(ArtReferences, ArtDirector, ArtQa):
    async def generate_sync(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        user_id: int,
        user_name: str,
        raw_request: str,
        topic_id: Optional[int] = None,
        extra_ref_paths: Optional[list[Path]] = None,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        use_prompt_master: bool = True,
        aspect_ratio: str = "",
        participant_names: Optional[list[str]] = None,
        include_sender_avatar: bool = False,
        inputs: Optional[list[dict]] = None,
        pack: str = "auto",
        size: str = "",
        review: str = "auto",
        edit_box: Optional[Sequence[float]] = None,
        mask_bytes: Optional[bytes] = None,
        report: Optional[dict[str, Any]] = None,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        ref_msg_pairs: Optional[list[tuple[int, int]]] = None,
    ) -> tuple[bytes, str]:
        """Synchronous art pipeline for Python Sandbox generate_image() / generate_art_to_file() RPC.

        A remark of the visual self-check goes into `report["self_check"]`: redrawing is the caller's decision."""
        from .llm import ihkdev_safety_scope
        chat_id = int(chat.get("chat_id") or 0)
        from .llm import current_ihkdev_safety_scope
        allow_nsfw = bool(chat.get("allow_nsfw", 0)) or bool(current_ihkdev_safety_scope().get("allow_nsfw", False))
        with ihkdev_safety_scope(allow_nsfw=allow_nsfw, chat_id=chat_id):
            return await self._generate_sync_scoped(
                client=client,
                chat=chat,
                user_id=user_id,
                user_name=user_name,
                raw_request=raw_request, topic_id=topic_id,
                extra_ref_paths=extra_ref_paths,
                ref_msg_ids=ref_msg_ids,
                ref_media_ids=ref_media_ids,
                ref_urls=ref_urls,
                ref_notes=ref_notes,
                edit_mode=edit_mode,
                use_prompt_master=use_prompt_master,
                aspect_ratio=aspect_ratio,
                participant_names=participant_names, include_sender_avatar=include_sender_avatar, inputs=inputs,
                pack=pack, size=size, review=review, edit_box=edit_box, mask_bytes=mask_bytes,
                report=report, allowed_ref_chat_ids=allowed_ref_chat_ids, ref_msg_pairs=ref_msg_pairs,
            )

    async def _generate_sync_scoped(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        user_id: int,
        user_name: str,
        raw_request: str,
        topic_id: Optional[int] = None,
        extra_ref_paths: Optional[list[Path]] = None,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        use_prompt_master: bool = True,
        aspect_ratio: str = "",
        participant_names: Optional[list[str]] = None,
        include_sender_avatar: bool = False,
        inputs: Optional[list[dict]] = None,
        pack: str = "auto",
        size: str = "",
        review: str = "auto",
        edit_box: Optional[Sequence[float]] = None,
        mask_bytes: Optional[bytes] = None,
        report: Optional[dict[str, Any]] = None,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        ref_msg_pairs: Optional[list[tuple[int, int]]] = None,
    ) -> tuple[bytes, str]:
        chat_id = int(chat.get("chat_id") or 0)
        from .llm import current_ihkdev_safety_scope
        allow_nsfw = bool(chat.get("allow_nsfw", 0)) or bool(current_ihkdev_safety_scope().get("allow_nsfw", False))
        lore_rows = [
            r for r in await self.db.list_lore_for_chat(chat_id)
            if not str(r.get("slug") or "").startswith("self_")
        ]
        if review not in ("auto", "always", "off"):
            raise ValueError("invalid review")
        img_model = await self._image_model_for(None, chat)
        ref_notes_clean = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:6000]
        allowed = [int(cid) for cid in allowed_ref_chat_ids or () if chat_id > 0 and int(cid) < 0]
        refs = await self._assemble_references(
            client, chat_id, user_id, user_name, ref_msg_ids=ref_msg_ids, ref_media_ids=ref_media_ids,
            ref_urls=ref_urls, extra_ref_paths=extra_ref_paths, participant_names=participant_names,
            include_sender_avatar=include_sender_avatar, edit_mode=edit_mode, ref_notes_clean=ref_notes_clean,
            allow_nsfw=allow_nsfw, inputs=inputs, allowed_chat_ids=allowed, ref_msg_pairs=ref_msg_pairs,
        )
        ref_images, ref_labels, gen_ref_labels = refs.images, refs.labels, refs.gen_labels
        ref_ctx, slots, gaps = refs.context, refs.slots, refs.gaps
        parent_state = await resolve_parent_art_state(self.db, chat_id, refs.entries) if edit_mode else None
        if report is not None:
            report["chain_spec"] = [*(parent_state.chain_spec if parent_state else ()), raw_request]
            if gaps:
                report["missing_refs"] = gaps
            report["avatars"] = {"loaded": refs.loaded, "unresolved": refs.unresolved, "reasons": refs.reasons}
        event_evidence = ""
        if use_prompt_master:
            _sync_prefs_note = ""
            _sync_dossier_ctx: list[str] = []
            _sync_mem = getattr(self, "memory_engine", None) or getattr(self.db, "memory_engine", None)
            if _sync_mem is not None and int(user_id or 0) > 0:
                try:
                    from .memory_engine.dossiers import get_requester_art_preferences
                    _spb = await get_requester_art_preferences(_sync_mem, chat_id, int(user_id))
                    if _spb.get("summary_line"):
                        _sync_prefs_note = f"Постоянные предпочтения заказчика ({_spb.get('display_name') or user_name}): {_spb['summary_line']}."
                        _sync_dossier_ctx.append(_sync_prefs_note)
                except Exception:
                    pass
            event_evidence, brief = await prepare_art_brief(
                self.db, chat_id, refs.entries, user_id=user_id, request=raw_request,
                interpretation=raw_request, allowed_chat_ids=allowed)
            plan = await self.run_prompt_master(
                raw_request, chat, user_name, [r["title"] for r in lore_rows],
                ref_context=ref_ctx, ref_notes=ref_notes_clean, edit_mode=edit_mode,
                ref_images=ref_images, ref_image_labels=ref_labels,
                order_context=_sync_prefs_note,
                lessons=[await self._art_defaults(chat_id, user_id, True, topic_id=topic_id)],
                dossier_context=_sync_dossier_ctx, parent_state=parent_state,
                event_evidence=event_evidence, art_brief=brief, ref_entries=refs.entries,
                art_canon=await visual_forms_context(self.db, chat_id, allowed_chat_ids=allowed),
            )
            if edit_mode and parent_state:
                record_cast_continuity(plan, parent_state)
                if report is not None:
                    report["cast_continuity"] = plan["cast_continuity"]
            if edit_mode and plan.get("base_mismatch"):
                raise RuntimeError(f"исходник не тот: {plan['base_mismatch']}")
        else:
            style_prefix = await self.db.get_setting("art_style_prefix", "")
            defaults = await self._art_defaults(chat_id, user_id, False, topic_id=topic_id)
            plan = {"prompt": "\n".join(filter(None, (style_prefix, defaults, raw_request))), "include_sender_avatar": False, "participant_names": [], "fandom_queries": [], "web_ref_query": "", "checklist": []}
        cropped_slots_sync = await refs.apply_direction(plan, edit_mode)
        if report is not None:
            report["avatars"]["loaded"] = refs.loaded
        prompt = str(plan.get("prompt") or raw_request).strip()
        scene_prompt = prompt
        gen_ref_indexed: list[str] = []
        slot_to_phys_sync: dict[int, int] = {}
        for phys_i, (orig_slot, raw_lbl) in enumerate(zip(slots, gen_ref_labels), 1):
            slot_to_phys_sync[orig_slot] = phys_i
            if orig_slot != phys_i:
                lbl_fixed = re.sub(r"^(?:Reference image|Image)\s*#\d+", f"Image #{phys_i} (requested slot #{orig_slot})", raw_lbl)
            else:
                lbl_fixed = raw_lbl
            gen_ref_indexed.append(lbl_fixed)
        if gaps or any(orig != phys for orig, phys in slot_to_phys_sync.items()):
            prompt = _remap_prompt_ref_slots(prompt, slot_to_phys_sync)
        if refs.gaps_en:
            gen_ref_indexed.append(refs.gaps_en)
        if gen_ref_indexed:
            _hdr_s = (
                "REFERENCE INDEX (EDIT MODE — Image #1 is the base image to edit cleanly):"
                if edit_mode
                else "REFERENCE INDEX (NEW SCENE — attached images are numbered sequentially Image #1..N as listed below):"
            )
            _dir_s = f"\nAdditional ref directives: {ref_notes_clean}" if (ref_notes_clean and not use_prompt_master) else ""
            _crop_phys_s = [slot_to_phys_sync.get(s, s) for s in cropped_slots_sync]
            _crop_s = (
                f"\nNote: Image(s) {', '.join(f'#{p}' for p in _crop_phys_s)} were isolated cleanly from group photos."
                if _crop_phys_s else ""
            )
            prompt = f"{prompt}\n\n{_hdr_s}\n" + "\n".join(gen_ref_indexed) + _dir_s + _crop_s
        eff_ar = str(aspect_ratio or plan.get("aspect_ratio") or ("auto" if edit_mode else "1:1")).strip()
        gen_meta_sync: dict[str, Any] = {}
        eff_complexity_sync = _resolve_generation_complexity(
            edit_mode=bool(edit_mode), as_sticker=False,
            ref_images=ref_images, raw_request=raw_request, prompt=prompt, cast=plan.get("cast"),
        )
        img_bytes, mime = await _call_generate_image(
            self.llm, prompt, ref_images=ref_images, model=img_model,
            allow_nsfw=allow_nsfw, aspect_ratio=eff_ar, edit_mode=bool(edit_mode),
            complexity=eff_complexity_sync, meta_out=gen_meta_sync, ref_entries=refs.entries,
            size=size, pack=pack, mask_bytes=mask_bytes, edit_box=edit_box,
        )
        if report is not None and gen_meta_sync:
            report["generation_meta"] = dict(gen_meta_sync)
            report["refs"] = [dict(e, **m) for e, m in zip(refs.entries, gen_meta_sync.get("mapping", []))]
        if review == "always" or (review == "auto" and await self.db.get_setting("visual_qa_enabled", "1") == "1"):
            vis_model = await resolve_art_qa_model(self.db, chat, self.settings)
            ok, hint = await self.visual_qa_check(
                img_bytes, mime, scene_prompt, vis_model, allow_nsfw,
                raw_request=raw_request, checklist=list(plan.get("checklist") or []), order_context=event_evidence,
                expected_people=refs.loaded + refs.unresolved, unverified_people=refs.unresolved,
                ref_images=ref_images, ref_labels=ref_labels, ref_slots=slots, ref_notes=ref_notes_clean, edit_mode=edit_mode,
            )
            if report is not None and hint:
                if hint == "qa_skipped":
                    report["self_check"] = "qa_skipped"
                elif not ok:
                    report["self_check"] = hint[:700]
        return img_bytes, mime
