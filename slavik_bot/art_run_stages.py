"""Background art stages in execution order, sharing one ArtRun per job."""
from __future__ import annotations

from .art_base import (
    Any,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    ImageModelSafetyRefusal,
    InputStickerSetEmpty,
    Optional,
    Path,
    _apply_exact_crop_box,
    _build_muse_repair_prompt,
    _build_qa_repair_prompt,
    _changed_pct,
    _check_noop_edit_diff,
    _has_caption,
    _infer_aspect_ratio_from_bytes,
    _remap_prompt_ref_slots,
    _resolve_generation_complexity,
    asyncio,
    convert_image_to_sticker_webp,
    emit_event,
    get_bot_version,
    io,
    log,
    re,
    resolve_art_qa_model,
    time,
)
from .art_journal import attempt, delivery_spec, origin, qa_attempt, render_attempt, save_attempts, sync_job_state
from .art_run_state import ArtRun
from .art_context import prepare_art_brief
from .art_spec import record_cast_continuity, resolve_parent_art_state
from .art_diff import measure_edit
from .art_qa_regions import composite_local_edit, take_zones
from .reference_plan import compile_reference_text


async def stage_references_and_brief(self, run: ArtRun) -> None:
    from . import art_evidence

    run.ref_notes_clean = str(run.ref_notes or "").strip()[:6000]
    # Launch optional creative advisor IN PARALLEL with reference downloads using ONLY a clean artistic brief
    # (NEVER leaking DM chat history `order_ctx` to an external creative advisor!).
    _comp_choice = (run.job.ask or {}).get("composition")
    if run.use_prompt_master and not run.edit_mode and str(_comp_choice or "").strip().lower() != "solo":
        _creative_brief = run.job.raw_request.strip()
        if run.ref_notes_clean:
            _creative_brief = f"{_creative_brief}\nРоли рефов: {run.ref_notes_clean[:600]}"
        run.concepts_task = asyncio.create_task(
            art_evidence.concepts(
                self.db, self.llm, run.chat, _creative_brief,
                composition=_comp_choice, meta_out=run.creative_meta,
            )
        )
    lore_rows = [
        r for r in await self.db.list_lore_for_chat(int(run.job.chat_id))
        if not str(r.get("slug") or "").startswith("self_")
    ]
    roster = await self._get_chat_roster(run.client, run.job.chat_id, limit=25)
    roster_lines = [
        f"{r['name']}{(' (@' + r['username'] + ')') if r.get('username') else ''}"
        for r in roster
    ]
    run.img_model = await self._image_model_for(run.job, run.chat)
    run.job.model = run.img_model
    refs = await self._assemble_references(
        run.client, run.job.chat_id, run.job.user_id, run.job.user_name, ref_msg_ids=run.ref_msg_ids,
        ref_media_ids=run.ref_media_ids, ref_urls=run.ref_urls, extra_ref_paths=run.extra_ref_paths,
        participant_names=run.participant_names, include_sender_avatar=run.include_sender_avatar,
        edit_mode=run.edit_mode, ref_notes_clean=run.ref_notes_clean, allow_nsfw=run.allow_nsfw,
        ref_msg_pairs=run.ref_msg_pairs, inputs=run.inputs if not run.no_refs else (), ref_msg_chat_map=run._ref_cmap, allowed_chat_ids=run._allowed_rcids, participant_chat_id=run.participant_chat_id,
    )
    run.ref_images, run.ref_labels, run.gen_ref_labels = refs.images, refs.labels, refs.gen_labels
    run.ref_entries, run.slots, run.ref_sources = refs.entries, refs.slots, refs.sources
    pre_ref_context, run.gaps = refs.context, refs.gaps
    run.all_pnames, resolved_uids, run.unresolved_people = refs.names, refs.uids, refs.unresolved
    run.job_avatar_people = list(dict.fromkeys(refs.loaded))
    run.job.avatars = {"loaded": run.job_avatar_people, "unresolved": run.unresolved_people, "reasons": refs.reasons}
    run.expected_people_all = list(dict.fromkeys(run.job_avatar_people + run.unresolved_people))

    # Load requester dossier preferences FIRST (ALWAYS, even when include_sender_avatar=False!)
    # Reuse the single shared MemoryEngine (ZERO per-job aiosqlite connection leak!).
    _mem_eng = getattr(self, "memory_engine", None) or getattr(self.db, "memory_engine", None)
    req_art_prefs_bundle: dict[str, Any] = {
        "preferences": {},
        "boundaries": {},
        "display_name": "",
        "summary_line": "",
        "slavik_look": "",
        "slavik_look_stance": "",
        "slavik_look_authority": 0,
        "source_chat_ids": [],
    }
    if _mem_eng is not None and int(run.job.user_id or 0) > 0:
        try:
            from .memory_engine.dossiers import get_requester_art_preferences
            req_art_prefs_bundle = await get_requester_art_preferences(
                _mem_eng,
                run.job.chat_id,
                int(run.job.user_id),
                extra_chat_ids=run._allowed_rcids,
            )
        except Exception:
            pass
    # P1-02: Escalate IHKDEV NSFW scope if federated preferences came from an allow_nsfw=1 group!
    if not run.allow_nsfw and req_art_prefs_bundle.get("source_chat_ids") and self.db is not None:
        from .llm import escalate_ihkdev_nsfw
        for _pscid in req_art_prefs_bundle["source_chat_ids"]:
            if int(_pscid) != int(run.job.chat_id):
                try:
                    _pc = await self.db.get_chat(int(_pscid))
                    if _pc and _pc.get("allow_nsfw"):
                        run.allow_nsfw = True
                        escalate_ihkdev_nsfw()
                        break
                except Exception:
                    pass
    req_prefs = dict(req_art_prefs_bundle.get("preferences") or {})
    if int(req_art_prefs_bundle.get("slavik_look_authority") or 0) < 3:
        req_prefs.pop("slavik_look", None)
    # Prompt Master runs AFTER the refs are loaded: it looks at the actual pixels of every reference, so it can
    # spell out exactly what to take from each ref, every text element to render, and a checklist for self-check.

    lore_q = f"{(run.job.ask or {}).get('text') or ''}\n{run.job.raw_request}".strip()
    pre_lore = await self.db.search_lore(lore_q, limit=5, chat_id=run.job.chat_id, kind="community")
    pre_lore_ctx = [
        f"{lr.get('title', '')}: {str(lr.get('content') or '')[:320]}"
        for lr in pre_lore if str(lr.get("content") or "").strip()
    ]
    # Keep structured dossier hints separate from lore.
    # and pass resolved UIDs so same-name members never collapse!
    dossier_ctx_list: list[str] = []
    try:
        if _mem_eng is not None:
            from .memory_engine.dossiers import get_art_dossier_hints
            _d_names = list(dict.fromkeys(list(run.participant_names or ()) + run.expected_people_all))
            _d_hints, _ = await get_art_dossier_hints(_mem_eng, run.job.chat_id, names=_d_names, user_ids=resolved_uids)
            for _dh in _d_hints:
                if _dh not in dossier_ctx_list:
                    dossier_ctx_list.append(_dh[:360])
    except Exception:
        pass
    order_ids = set()
    run.order_ctx = await self.order_context(run.job.chat_id, run.job.ask, thread_id=int(run.thread_id or 0),
                                             seen_out=order_ids)
    if req_art_prefs_bundle.get("summary_line"):
        req_who = req_art_prefs_bundle.get("display_name") or run.job.user_name or f"id={run.job.user_id}"
        pref_note = f"Постоянные предпочтения заказчика ({req_who}): {req_art_prefs_bundle['summary_line']}."
        run.order_ctx = pref_note + "\n" + run.order_ctx
    if run.expected_people_all:
        run.order_ctx = f"Аватары загружены: {run.job_avatar_people}. Без аватара: {run.unresolved_people}.\n" + run.order_ctx
    if run.job.ask.get("exact_caption"):
        run.order_ctx += "\nОтдельную дословную подпись снизу добавит программа. В сцену её не рисуй."
    if run.edit_mode:
        run.order_ctx += "\nПроверь кому принадлежит деталь, её положение в кадре и что должно остаться без изменений."
    if run.edit_mode:
        run.parent_state = await resolve_parent_art_state(self.db, run.job.chat_id, run.ref_entries)
    run.job.chain_spec = list(run.parent_state.chain_spec) if run.parent_state else []
    request = str(run.job.ask.get("text") or run.job.raw_request or "").strip()
    if request:
        run.job.chain_spec.append(request)
    if run.use_prompt_master:
        event_evidence, run.art_brief = await prepare_art_brief(
            self.db, run.job.chat_id, run.ref_entries, user_id=run.job.user_id, request=request,
            interpretation=run.job.raw_request, allowed_chat_ids=run._allowed_rcids,
            order_msg_ids=order_ids, msg_id=origin(run)["source_msg_id"])
        context = self.art_director_context(
            run.job.chat_id,
            allow_nsfw=run.allow_nsfw,
            order_text=f"{(run.job.ask or {}).get('text') or ''}\n{run.job.raw_request}",
            no_refs=bool(run.no_refs),
            requester_id=run.job.user_id, topic_id=run.thread_id or 0,
            requester_preferences=req_prefs, allowed_chat_ids=run._allowed_rcids,
            requester_name=str(req_art_prefs_bundle.get("display_name") or run.job.user_name or ""),
        )
        if run.concepts_task is not None:
            (art_canon, recent_styles, art_defaults), creative_ideas = await asyncio.gather(
                context, run.concepts_task
            )
            run.concepts_task = None
        else:
            art_canon, recent_styles, art_defaults = await context
            creative_ideas = ""
        with attempt(run, "director", manifest={"slots": list(run.slots)}) as row:
            await sync_job_state(self.db, run.job, "director")
            run.plan = await self.run_prompt_master(
                run.job.full_order, run.chat, run.job.user_name, [r["title"] for r in lore_rows],
                roster_lines=roster_lines, as_sticker=run.as_sticker, lore_context=pre_lore_ctx,
                dossier_context=dossier_ctx_list, parent_state=run.parent_state,
                event_evidence=event_evidence, art_brief=run.art_brief, ref_entries=run.ref_entries,
                ref_context=pre_ref_context, ref_notes=run.ref_notes_clean, edit_mode=run.edit_mode,
                ref_images=run.ref_images, ref_image_labels=run.ref_labels,
                order_context=run.order_ctx, art_canon=art_canon, recent_styles=recent_styles, lessons=art_defaults,
                creative_ideas=creative_ideas, creative_source=str(run.creative_meta.get("label") or ""),
            )
            if run.edit_mode and run.parent_state:
                record_cast_continuity(run.plan, run.parent_state)
            if "director_model" in run.plan and not run.plan["director_model"]:
                row.update(status="failed", error_code="no_director_response")
            if run.plan.get("director_model"):
                run.job.director_model = str(run.plan["director_model"])
            row.update(requested_model=run.plan.get("director_requested_model"),
                       actual_model=run.plan.get("director_model"), result=run.plan)
        if event_evidence:
            run.order_ctx += "\n" + event_evidence
        if run.edit_mode and run.plan.get("base_mismatch"):
            # In #1bdbd72c the director wrote "Image 1 is a cake meme, not the requested card", and the wrong picture was edited anyway.
            raise RuntimeError(f"исходник не тот: {run.plan['base_mismatch']}")
    else:
        style_prefix = await self.db.get_setting("art_style_prefix", "")
        defaults = await self._art_defaults(run.job.chat_id, run.job.user_id, False, topic_id=run.thread_id or 0)
        p_txt = "\n".join(filter(None, (defaults, run.direct_prompt or run.job.raw_request)))
        run.plan = {"prompt": f"{style_prefix}\n{p_txt}".strip() if style_prefix else p_txt}

    run.cropped_slots = await refs.apply_direction(run.plan, run.edit_mode)
    run.gaps_en = refs.gaps_en
    run.job_avatar_people = list(dict.fromkeys(refs.loaded))
    run.job.avatars["loaded"] = run.job_avatar_people
    run.expected_people_all = list(dict.fromkeys(run.job_avatar_people + run.unresolved_people))
    run.prompt = str(run.plan.get("prompt") or run.direct_prompt or run.job.raw_request).strip()
    run.scene_prompt = run.prompt  # Clean Prompt Master / scene description for provenance memory


async def stage_generation_prompt(self, run: ArtRun) -> None:
    run.plan_checklist = [str(x) for x in (run.plan.get("checklist") or []) if str(x).strip()]
    if run.edit_mode:
        standing = [str(x).strip() for x in (run.plan.get("standing") or []) if str(x).strip()]
        if standing or run.plan.get("_standing_explicit"):
            for _st_req in standing:
                _tag_req = f"Действующее требование серии правок: {_st_req}"
                if _tag_req not in run.plan_checklist and _st_req not in run.plan_checklist:
                    run.plan_checklist.append(_tag_req)
        elif len(run.job.chain_spec) > 1:
            for _prev_req in run.job.chain_spec[:-1]:
                _tag_req = f"Сохранено требование серии правок: {_prev_req}"
                if _tag_req not in run.plan_checklist:
                    run.plan_checklist.append(_tag_req)
    if run.job_avatar_people:
        run.plan_checklist = [
            "На картинке есть и узнаётся КАЖДЫЙ человек с аватарок, по своей аватарке, а не заменён другим персонажем "
            "(в комиксе — в панелях, где он реально действует по сюжету, не клонируя статистом в каждый кадр): "
            + ", ".join(run.job_avatar_people)
        ] + run.plan_checklist

    # Build clean English-first generator prompt with unambiguous ACTUAL attachment indices (Image #1..K)
    # even when a middle requested slot failed to download!
    run.gen_ref_indexed = []
    slot_to_phys: dict[int, int] = {}
    for phys_i, (orig_slot, raw_lbl) in enumerate(zip(run.slots, run.gen_ref_labels), 1):
        slot_to_phys[orig_slot] = phys_i
        if orig_slot != phys_i:
            lbl_fixed = re.sub(r"^(?:Reference image|Image)\s*#\d+", f"Image #{phys_i} (requested slot #{orig_slot})", raw_lbl)
        else:
            lbl_fixed = raw_lbl
        run.gen_ref_indexed.append(lbl_fixed)
    run.in_place_ref_labels = list(run.gen_ref_indexed)
    if run.gaps or any(orig != phys for orig, phys in slot_to_phys.items()):
        run.prompt = _remap_prompt_ref_slots(run.prompt, slot_to_phys)
    if run.gaps_en:
        run.gen_ref_indexed.append(run.gaps_en)
    if run.gen_ref_indexed:
        _map_hdr = (
            "REFERENCE INDEX (EDIT MODE — Image #1 is the base image to edit cleanly):"
            if run.edit_mode
            else "REFERENCE INDEX (NEW SCENE — attached images are numbered sequentially Image #1..N as listed below):"
        )
        _extra_dir = (
            f"\nAdditional ref directives: {run.ref_notes_clean}"
            if (run.ref_notes_clean and not run.use_prompt_master)
            else ""
        )
        _crop_phys = [slot_to_phys.get(s, s) for s in run.cropped_slots]
        _crop_note = (
            f"\nNote: Image(s) {', '.join(f'#{p}' for p in _crop_phys)} were isolated cleanly from group photos."
            if _crop_phys else ""
        )
        run.prompt = f"{run.prompt}\n\n{_map_hdr}\n" + "\n".join(run.gen_ref_indexed) + _extra_dir + _crop_note

    # v4.9: Pure agency — NEVER silently inject unrequested chat gallery or web images behind the agent's back!
    # The agent itself searches, inspects, and selects explicit ref_msg_ids / ref_media_ids / ref_urls / participant_names.


_REF_FACTS = ("logical_refs_submitted", "physical_inputs", "mapping", "boards")


def _accept_render(run: ArtRun, meta, *, draft_base=False) -> None:
    """Take the facts of a finished render. `draft_base`: it was drawn over the previous one, whose references stay in the picture,
    so the repair's own inputs (the draft and, at most, a reference or two) do not replace them."""
    if not meta:
        return
    if draft_base:
        inherited = {k: run.gen_meta[k] for k in _REF_FACTS if k in run.gen_meta}
        meta = {**meta, **inherited}
        # A draft-based edit never resubmits the original mask. Its receipt
        # stays in the journal. Keep the original request's mask facts too.
        if run.gen_meta.get("mask_requested") and not meta.get("mask_requested"):
            for key in ("mask_requested", "mask_applied", "mask_rejected_by_provider"):
                meta[key] = run.gen_meta.get(key, False)
            for key in ("rejected_parameters", "fallback_history"):
                meta[key] = [*run.gen_meta.get(key, []), *meta.get(key, [])]
    else:
        for entry, placement in zip(run.ref_entries, meta.get("mapping", [])):
            entry.update(placement)
        run.job.refs_count = meta.get("physical_inputs", run.job.refs_count)
    run.gen_meta = meta
    run.img_model = run.job.model = meta.get("actual_model") or run.img_model


async def _drain_late_clarifications(self, run: ArtRun) -> None:
    """Apply edits received during rendering or QA to the current revision."""
    from . import art_evidence

    if len(run.job.pending_clarifications) <= run.job.applied_clarifications_count:
        return
    _late_clars = list(run.job.pending_clarifications[run.job.applied_clarifications_count:])
    run.job.applied_clarifications_count = len(run.job.pending_clarifications)
    run.job.status = "clarification_edit"
    _late_text = " | ".join(_late_clars)
    run.job.raw_request = f"{run.job.raw_request}\nПозднее уточнение: {_late_text}"
    run.prompt = f"{run.prompt}\n\nLATE USER CLARIFICATIONS (must be present): {_late_text}"
    run.scene_prompt = f"{run.scene_prompt}\nLate clarification applied: {_late_text}"
    run.job.chain_spec.extend(_late_clars)
    run.plan_checklist = list(run.plan_checklist) + [f"Учтено позднее уточнение: {c_i}" for c_i in _late_clars]
    _late_edit_prompt = (
        "EDIT MODE — Reference image #1 is the freshly rendered base image. Preserve its characters, composition, "
        "and details, and apply ONLY these late user clarifications cleanly:\n"
        f"{_late_text}\n\nReference image #1 already shows the rest of the order (context to read the clarifications, not a task): {run.job.full_order}"
    )
    try:
        _late_refs = [(run.img_bytes, run.mime)] + list(run.ref_images)
        late_meta = {}
        run.img_bytes, run.mime = await render_attempt(run, "clarification",
            self.llm, _late_edit_prompt, ref_images=_late_refs, model=run.img_model,
            ref_entries=run.draft_entries, pack=run.pack, size=run.size, meta_out=late_meta,
            allow_nsfw=run.allow_nsfw, aspect_ratio="auto", edit_mode=True,
            transparent_bg=bool(run.as_sticker), complexity="medium",
        )
        _accept_render(run, late_meta, draft_base=True)
        run.delivered = "clarification"
        run.job.late_edit_applied = True
        run.job.rendered_revision = max(run.job.rendered_revision + 1, run.job.requested_revision)
        run.job.touch("clarification_edit")
        if getattr(self, "ops", None) is not None:
            self.ops.update(run.job.job_id, status="clarification_edit", rendered_revision=run.job.rendered_revision)
        run.job.qa_status = "unverified"
        run.job.qa_verdict = "Изменено после проверки, новая версия не проверена"
        await art_evidence.variant(run.job, run.img_bytes, "clarified")
    except Exception as le_err:
        raise RuntimeError(f"Не применено уточнение: {type(le_err).__name__}") from le_err


async def stage_render(self, run: ArtRun) -> None:
    from . import art_evidence, flight

    run.job.refs_count = len(run.ref_images)
    run.job.refs_planned = list(run.ref_sources)
    run.eff_aspect_ratio = "1:1" if run.as_sticker else str(run.aspect_ratio or run.plan.get("aspect_ratio") or ("auto" if run.edit_mode else "1:1")).strip()

    if run.job.pause_gate:
        await run.job.pause_gate.wait()
    if run.job.pending_clarifications:
        _pre_clars = list(run.job.pending_clarifications)
        run.job.chain_spec.extend(_pre_clars)
        run.prompt = f"{run.prompt}\n\nUSER MID-FLIGHT CLARIFICATIONS (incorporate cleanly): " + " | ".join(_pre_clars)
        run.scene_prompt = f"{run.scene_prompt}\nMid-flight clarifications: " + " | ".join(_pre_clars)
        run.job.applied_clarifications_count = len(_pre_clars)
    run.job.stage_generation_started = True
    await sync_job_state(self.db, run.job, "rendering")
    flight.record("art.plan", dict(plan=run.plan, refs=run.ref_entries, labels=run.ref_labels, gen_labels=run.gen_ref_indexed, prompt=run.prompt,
                  aspect_ratio=run.eff_aspect_ratio, creative_source=run.creative_meta, hashes=[flight.digest(r[0]) for r in run.ref_images]), job=run.job.job_id)
    run.gen_meta = {}
    eff_complexity = _resolve_generation_complexity(
        edit_mode=bool(run.edit_mode), as_sticker=bool(run.as_sticker),
        ref_images=run.ref_images, raw_request=run.job.full_order, prompt=run.prompt, cast=run.plan.get("cast"),
    )
    run.mask_data = await asyncio.to_thread(Path(run.mask_path).read_bytes) if run.mask_path else None
    try:
        run.img_bytes, run.mime = await render_attempt(run, "render",
            self.llm, run.prompt, ref_images=run.ref_images, model=run.img_model,
            allow_nsfw=run.allow_nsfw, aspect_ratio=run.eff_aspect_ratio,
            edit_mode=bool(run.edit_mode), transparent_bg=bool(run.as_sticker),
            complexity=eff_complexity, meta_out=run.gen_meta, ref_entries=run.ref_entries, pack=run.pack, size=run.size,
            edit_box=run.edit_box, mask_bytes=run.mask_data,
        )
    except ImageModelSafetyRefusal as ref_err:
        if not run.use_prompt_master:
            raise
        from .art_review import ask_slavik_about_moderation
        mod_call = await ask_slavik_about_moderation(
            db=self.db, llm=self.llm, settings=self.settings, chat=run.chat,
            author=run.job.user_name,
            order=(run.job.ask or {}).get("text") or run.job.raw_request,
            refusal_reason=str(ref_err),
            prompt_used=run.scene_prompt,
            elapsed_sec=round(time.monotonic() - run.t0, 1),
            soft_budget_sec=300,
        )
        if not mod_call.available or not mod_call.replan:
            if mod_call.say:
                run.moderation_say = mod_call.say
            raise
        mod_note = (
            f"Факт предыдущего отказа провайдера генерации: {str(ref_err).strip()}."
            + (f" Указание Славика для пересборки плана: {mod_call.direction}" if mod_call.direction else "")
        )
        replan_order_ctx = (run.order_ctx + "\n" + mod_note).strip()
        with attempt(run, "director_replan", manifest={"reason": str(ref_err)[:240], "direction": mod_call.direction[:240]}) as row:
            new_plan = await self.run_prompt_master(
                run.job.full_order, run.chat, run.job.user_name, [],
                as_sticker=run.as_sticker, parent_state=run.parent_state,
                art_brief=run.art_brief, ref_entries=run.ref_entries,
                ref_notes=run.ref_notes_clean, edit_mode=run.edit_mode,
                ref_images=run.ref_images, ref_image_labels=run.ref_labels,
                order_context=replan_order_ctx,
            )
            if run.edit_mode and run.parent_state:
                record_cast_continuity(new_plan, run.parent_state)
            row.update(requested_model=new_plan.get("director_requested_model"),
                       actual_model=new_plan.get("director_model"), result=new_plan)
        run.plan = new_plan
        run.prompt = str(run.plan.get("prompt") or run.direct_prompt or run.job.raw_request).strip()
        run.scene_prompt = run.prompt
        await stage_generation_prompt(self, run)
        run.gen_meta = {}
        eff_complexity = _resolve_generation_complexity(
            edit_mode=bool(run.edit_mode), as_sticker=bool(run.as_sticker),
            ref_images=run.ref_images, raw_request=run.job.full_order, prompt=run.prompt, cast=run.plan.get("cast"),
        )
        run.img_bytes, run.mime = await render_attempt(run, "render_after_moderation",
            self.llm, run.prompt, ref_images=run.ref_images, model=run.img_model,
            allow_nsfw=run.allow_nsfw, aspect_ratio=run.eff_aspect_ratio,
            edit_mode=bool(run.edit_mode), transparent_bg=bool(run.as_sticker),
            complexity=eff_complexity, meta_out=run.gen_meta, ref_entries=run.ref_entries, pack=run.pack, size=run.size,
            edit_box=run.edit_box, mask_bytes=run.mask_data,
        )
    if run.gen_meta.get("actual_model"):
        run.img_model = str(run.gen_meta["actual_model"])
        run.job.model = run.img_model
    if run.gen_meta.get("degraded_no_refs"):
        log.warning("Art job %s degraded to text-only generation (refs not passed to model %s)", run.job.job_id, run.img_model)
        run.ref_entries = []
        run.ref_sources = ["⚠️ модели с рефами не ответили — отрисовано без исходных картинок"]
        run.job.refs_count = 0
        run.gen_meta.update(physical_inputs=0, logical_refs_submitted=0, mapping=[])

    _accept_render(run, run.gen_meta)
    run.draft_entries = [{"kind": "edit_base"}, *run.ref_entries]
    await art_evidence.variant(run.job, run.img_bytes, "first")

    run.job.rendered_revision = max(1, run.job.rendered_revision + 1)
    run.job.touch("running")
    if getattr(self, "ops", None) is not None:
        self.ops.update(run.job.job_id, status="running", rendered_revision=run.job.rendered_revision)
    await _drain_late_clarifications(self, run)

    if run.edit_mode and run.ref_images:
        run.diff_metrics = await asyncio.to_thread(
            measure_edit, run.img_bytes, run.ref_images[0][0], target_box=run.edit_box, mask_bytes=run.mask_data)


async def stage_review_and_repair(self, run: ArtRun) -> None:
    from . import art_evidence, flight
    from . import art_pipeline as _facade

    # Optional visual self-check: it only reports, what to do about a remark is Slavik's call
    run.slavik_words = ""
    run.qa_on = (await self.db.get_setting("visual_qa_enabled", "1")) == "1"
    if not run.qa_on:
        run.job.qa_status = "off"
    if run.qa_on:
        await sync_job_state(self.db, run.job, "reviewing")
        run.vis_model = await resolve_art_qa_model(self.db, run.chat, self.settings)
        _qa_diff = dict(run.diff_metrics) if isinstance(getattr(run, "diff_metrics", None), dict) else None
        if _qa_diff is not None and (run.gen_meta or {}).get("mask_rejected_by_provider"):
            _qa_diff["mask_rejected_by_provider"] = True
        run._qa_kw = {
            "readback": [],
            "raw_request": run.job.full_order, "checklist": run.plan_checklist,
            "ref_images": run.ref_images, "ref_labels": run.ref_labels, "ref_slots": run.slots, "ref_notes": run.ref_notes_clean,
            "edit_mode": bool(run.edit_mode),
            "expected_people": run.expected_people_all, "unverified_people": run.unresolved_people,
            "order_context": run.order_ctx, "intent": str(run.plan.get("intent") or ""),
            "is_sticker": bool(run.as_sticker),
            "art_spec": run.plan,
            "diff_metrics": _qa_diff,
            "edit_box": getattr(run, "edit_box", None),
            "mask_bytes": getattr(run, "mask_data", None),
        }
        ok, hint = await qa_attempt(run, self.visual_qa_check, run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **run._qa_kw)
        run.job.qa_revision = run.job.rendered_revision
        run.job.touch()
        if getattr(self, "ops", None) is not None:
            self.ops.update(run.job.job_id, qa_revision=run.job.qa_revision)
        flight.record("art.qa", dict(hint=hint), job=run.job.job_id, ok=None if hint == "qa_skipped" else ok)
        if ok and hint == "qa_skipped":
            run.job.qa_status = "unverified"
            run.job.qa_verdict = "пропущена (ошибка проверки)"
            emit_event(
                "art_qa_skipped",
                chat_id=run.job.chat_id,
                user_id=run.job.user_id,
                msg_id=int(run.reply_to_msg_id or 0),
                turn_id=run.job.origin_turn_id or f"art-{run.job.job_id}",
                ok=False,
                echo_info=False,
                data={"job_id": run.job.job_id, "model": run.img_model, "edit_mode": bool(run.edit_mode)},
            )
        elif ok and hint:
            run.job.qa_status = "passed_with_notes"
            run.job.qa_verdict = f"OK (замечания: {hint})"
        elif ok:
            run.job.qa_status = "passed"
            run.job.qa_verdict = "OK"
        else:
            run.job.qa_status = "failed"
            run.job.qa_verdict = f"НАЙДЕНО: {hint}"
        # Embro Decision #6: Slavik ALWAYS inspects his finished picture before sending to chat (even when QA passed!),
        # catching defects QA missed (e.g. v10b_bun) and choosing fix_ids/dismiss/intent_change/take_zones himself.
        if hint != "qa_skipped":
            from .art_review import ArtCall, ask_slavik_about_art

            qa1_reports = [row["qa_report"] for row in getattr(run, "attempts", ()) if row.get("qa_report")]
            qa1_findings = list((qa1_reports[-1].get("findings") if qa1_reports else None) or [])
            ref_thumbs: list[tuple[str, dict[str, Any]]] = []
            if run.ref_images:
                thumb_parts = await asyncio.gather(*(
                    asyncio.to_thread(_facade._vision_part, rb_t, rm_t, 768, 85)
                    for rb_t, rm_t in run.ref_images
                ))
                for idx_rt, tp in enumerate(thumb_parts):
                    lbl_t = run.ref_labels[idx_rt] if idx_rt < len(run.ref_labels) else f"Ref #{idx_rt + 1}"
                    ref_thumbs.append((lbl_t, tp))

            async def _slavik_decides(
                remark: str,
                *,
                redone: bool,
                original=None,
                repair=None,
                diff_metrics=None,
                variant_comparison=None,
                findings=None,
                repair_eval=None,
                regressions=None,
                qa_passed: bool = False,
            ):
                _t0 = getattr(run, "t0", None)
                _elapsed = round(time.monotonic() - float(_t0), 1) if _t0 is not None else None
                _rev_t0 = time.monotonic()
                decision = await ask_slavik_about_art(
                    db=self.db, llm=self.llm, settings=self.settings, chat=run.chat, author=run.job.user_name,
                    order=(run.job.ask or {}).get("text") or run.job.raw_request, full_order=run.job.full_order, remark=remark,
                    image_part=await asyncio.to_thread(_facade._vision_part, run.img_bytes, run.mime, 1280, 88),
                    original_part=original, ref_parts=ref_thumbs,
                    can_redo=not redone, can_say=not run.as_sticker, redone=redone, edit_mode=bool(run.edit_mode), thread_id=int(getattr(run, "thread_id", 0) or 0),
                    chain_spec=run.job.chain_spec, repair=repair,
                    no_avatar=(run.job.avatars or {}).get("reasons"),
                    diff_metrics=diff_metrics,
                    variant_comparison=variant_comparison,
                    elapsed_sec=_elapsed,
                    soft_budget_sec=300,
                    director_intent=str((run.plan or {}).get("intent") or ""),
                    director_staging=list((run.plan or {}).get("staging") or []),
                    findings=findings,
                    repair_eval=repair_eval,
                    regressions=regressions,
                    qa_passed=qa_passed,
                )
                if not hasattr(run, "review_calls"):
                    run.review_calls = []
                run.review_calls.append({
                    "redone": bool(redone),
                    "qa_passed": bool(qa_passed),
                    "elapsed_ms": int((time.monotonic() - _rev_t0) * 1000),
                    "model": str(getattr(decision, "model", "") or run.chat.get("chat_model_override") or self.settings.default_chat_model),
                    "available": bool(decision.available),
                    "error": "" if decision.available else str(decision.error or "")[:120],
                    "redo": bool(decision.redo),
                    "repair_mode": str(getattr(decision, "repair_mode", "") or ""),
                    "fix_ids": list(getattr(decision, "fix_ids", ()) or ()),
                    "dismiss": list(getattr(decision, "dismiss", ()) or ()),
                    "local_composite": bool(getattr(decision, "local_composite", False)),
                    "take_zones": list(getattr(decision, "take_zones", ()) or ()),
                    "original": bool(getattr(decision, "original", False)),
                    "say": str(getattr(decision, "say", "") or "")[:400],
                })

                if not decision.available:
                    if not qa_passed:
                        run.job.qa_verdict += f" Решение недоступно: {decision.error}"
                        log.warning(
                            "Art review unavailable (%s) for ready image in job %s — delivering generated image instead of failing.",
                            decision.error,
                            run.job.job_id,
                        )
                        run.job.qa_verdict += " (ревьюер недоступен — отправлен готовый результат)"
                    else:
                        log.debug("Final Slavik preview skipped (%s) on QA-passed job %s", decision.error, run.job.job_id)
                    return ArtCall(available=True, redo=False, say="")
                return decision

            call = await _slavik_decides(
                hint, redone=False, diff_metrics=_qa_diff, findings=qa1_findings, qa_passed=bool(ok),
            )
            if call.redo:
                original = (run.img_bytes, run.mime)
                first_qa_status = run.job.qa_status
                repair_meta = {}
                original_readback = list(run._qa_kw["readback"])
                run.job.touch("qa_repair")
                if getattr(self, "ops", None) is not None:
                    self.ops.update(run.job.job_id, status="qa_repair")
                _rmode_chosen = str(getattr(call, "repair_mode", "in_place") or "in_place")
                use_crop = (_rmode_chosen == "crop" and getattr(call, "crop_box", None) is not None)
                use_in_place = (_rmode_chosen == "in_place" and not run.as_sticker)
                used_repair_model = "crop_box" if use_crop else run.img_model
                chosen_targets = (
                    [f for f in qa1_findings if str(f.get("id") or "").strip().lower() in set(call.fix_ids)]
                    if call.fix_ids else (
                        [f for f in qa1_findings if str(f.get("id") or "").strip().lower() not in set(call.dismiss)]
                        if qa1_findings else []
                    )
                )
                # A local repair sees the finished picture and only the references Slavik named for this fix.
                picked = [i for i, slot in enumerate(run.slots[: len(run.ref_images)]) if slot in call.refs]
                picked_labels = [run.in_place_ref_labels[i] for i in picked]
                repair_refs = [original, *(run.ref_images[i] for i in picked)]
                repair_entries = [run.draft_entries[0], *(run.draft_entries[i + 1] for i in picked if i + 1 < len(run.draft_entries))]
                repair_map = {run.slots[i]: f"Image #{pos}" for pos, i in enumerate(picked, 2)}
                repair_fix = compile_reference_text(call.fix, repair_map)
                repair_prm = _build_qa_repair_prompt(
                    "", repair_fix, in_place=True, ref_labels=picked_labels,
                    repose_targets=call.repose_targets, preserve_ids=call.preserve_ids,
                )

                async def _draw_in_place(model: str, prompt: str, ar: str = "auto") -> tuple[bytes, str, dict[str, Any]]:
                    meta: dict[str, Any] = {}
                    raw, mime = await render_attempt(run, "repair",
                        self.llm, prompt, ref_images=repair_refs, model=model,
                        ref_entries=repair_entries, pack=run.pack, size=run.size, meta_out=meta,
                        allow_nsfw=run.allow_nsfw, aspect_ratio=ar, edit_mode=True,
                        transparent_bg=False, complexity="medium",
                    )
                    return raw, mime, meta

                try:
                    if use_crop:
                        with attempt(run, "crop", manifest={"crop_box": call.crop_box}) as row:
                            run.img_bytes, run.mime = await asyncio.to_thread(_apply_exact_crop_box, original[0], call.crop_box)
                            row["artifact_id"] = flight.digest(run.img_bytes)
                    elif use_in_place:
                        used_repair_model = await self._repair_model_for(
                            use_in_place=True, as_sticker=bool(run.as_sticker), fallback_model=run.img_model, allow_nsfw=run.allow_nsfw
                        )
                        if used_repair_model.startswith("muse/"):
                            try:
                                muse_ar = await asyncio.to_thread(_infer_aspect_ratio_from_bytes, original[0])
                                cand_bytes, cand_mime, repair_meta = await _draw_in_place(
                                    used_repair_model, _build_muse_repair_prompt("", repair_fix, ref_labels=picked_labels), muse_ar)
                                is_noop_m, md_m, chg_m = await asyncio.to_thread(
                                    _check_noop_edit_diff, cand_bytes, original[0]
                                )
                                if is_noop_m:
                                    raise RuntimeError(f"Muse Image 2 NOOP_EDIT (mean_diff={md_m:.2f}, chg={chg_m:.4f})")
                                run.img_bytes, run.mime = cand_bytes, cand_mime
                            except Exception as muse_err:
                                log.warning(
                                    "Muse Image 2 repair failed (%s), falling back to %s",
                                    muse_err,
                                    run.img_model,
                                )
                                used_repair_model = run.img_model
                                run.img_bytes, run.mime, repair_meta = await _draw_in_place(run.img_model, repair_prm)
                        else:
                            run.img_bytes, run.mime, repair_meta = await _draw_in_place(used_repair_model, repair_prm)
                    else:
                        redraw_map = {slot: f"Image #{i}" for i, slot in enumerate(run.slots, 1)}
                        repair_prm = _build_qa_repair_prompt(
                            run.prompt, compile_reference_text(call.fix, redraw_map), edit_mode=bool(run.edit_mode),
                            repose_targets=call.repose_targets, preserve_ids=call.preserve_ids,
                        )
                        run.img_bytes, run.mime = await render_attempt(run, "repair",
                            self.llm, repair_prm, ref_images=run.ref_images, model=run.img_model,
                            ref_entries=run.ref_entries, pack=run.pack, size=run.size, meta_out=repair_meta,
                            edit_box=run.edit_box, mask_bytes=run.mask_data,
                            allow_nsfw=run.allow_nsfw, aspect_ratio=run.eff_aspect_ratio,
                            edit_mode=bool(run.edit_mode), transparent_bg=bool(run.as_sticker),
                            complexity=_resolve_generation_complexity(
                                edit_mode=bool(run.edit_mode), as_sticker=bool(run.as_sticker),
                                ref_images=run.ref_images, raw_request=run.job.full_order,
                                prompt=repair_prm, cast=run.plan.get("cast"),
                            ),
                        )
                except Exception as re_err:
                    log.warning("Redraw asked by Slavik failed, the first picture stays: %s", re_err)
                    run.job.qa_verdict = f"НАЙДЕНО, переделать не получилось: {hint}"
                    call = await _slavik_decides(f"{hint} (переделать не получилось, картинка прежняя)", redone=True)
                else:
                    local_composite_applied = False
                    if (
                        use_in_place
                        and getattr(call, "local_composite", False)
                        and (call.crop_box is not None or getattr(run, "edit_box", None) is not None or getattr(run, "mask_data", None) is not None)
                    ):
                        try:
                            with attempt(
                                run, "composite", model=run.img_model,
                                manifest={"kind": "local_composite", "edit_box": call.crop_box or getattr(run, "edit_box", None)},
                            ) as comp_row:
                                comp_bytes, comp_mime, comp_meta = await asyncio.to_thread(
                                    composite_local_edit,
                                    original[0],
                                    run.img_bytes,
                                    edit_box=(call.crop_box or getattr(run, "edit_box", None)),
                                    mask_bytes=getattr(run, "mask_data", None),
                                )
                                comp_row.update(
                                    actual_model=run.img_model,
                                    artifact_id=flight.digest(comp_bytes),
                                    result=dict(comp_meta or {}),
                                )
                            run.img_bytes, run.mime = comp_bytes, comp_mime
                            repair_meta["local_composite"] = comp_meta
                            local_composite_applied = True
                        except Exception as lc_err:
                            log.warning("Local composite skipped for repair in job %s: %s", run.job.job_id, lc_err)
                    if use_in_place:
                        remapped_labels = [
                            "Reference image #1 (current draft render to repair in-place — keep unaffected characters, composition, framing, lighting, and style intact)"
                        ]
                        for idx_r, lbl in enumerate(run.ref_labels[: len(run.ref_images)], 2):
                            short_l = re.sub(r"^Reference image #\d+\s*", "", str(lbl)).strip()
                            remapped_labels.append(
                                f"Reference image #{idx_r} {short_l}".strip() if short_l else f"Reference image #{idx_r}"
                            )
                        qa2_map = {slot: f"Image #{i}" for i, slot in enumerate(run.slots, 2)}
                        qa2_repair_prompt = (
                            f"{compile_reference_text(run.scene_prompt, qa2_map)}\n\n"
                            + _build_qa_repair_prompt(
                                "", compile_reference_text(call.fix, qa2_map), in_place=True,
                                ref_labels=run.in_place_ref_labels)
                        ).strip()
                        qa2_kw = dict(run._qa_kw)
                        qa2_kw["ref_notes"] = compile_reference_text(run.ref_notes_clean, qa2_map)
                        qa2_kw["checklist"] = [compile_reference_text(c, qa2_map) for c in run.plan_checklist]
                        qa2_kw["edit_mode"] = True
                        qa2_kw["ref_images"] = [original, *run.ref_images]
                        qa2_kw["ref_labels"] = remapped_labels
                        qa2_kw["ref_slots"] = list(range(1, len(run.ref_images) + 2))
                        qa2_kw["diff_metrics"] = None
                        qa2_kw["edit_box"] = call.crop_box or getattr(run, "edit_box", None)
                        if call.intent_change:
                            qa2_kw["intent_change"] = call.intent_change
                        if chosen_targets:
                            qa2_kw["repair_targets"] = chosen_targets
                        ok2, hint2 = await qa_attempt(run, self.visual_qa_check,
                            run.img_bytes, run.mime, qa2_repair_prompt, run.vis_model, run.allow_nsfw, **qa2_kw
                        )
                        if (
                            (not ok2)
                            and hint2 != "qa_skipped"
                            and used_repair_model.startswith("muse/")
                            and used_repair_model != run.img_model
                        ):
                            log.warning(
                                "Muse Image 2 repair failed 2nd Visual QA (%s), escalating to %s",
                                (hint2 or "")[:160],
                                run.img_model,
                            )
                            await art_evidence.variant(
                                run.job, run.img_bytes, "repair_muse_failed", hint=hint2,
                                repair_mode="in_place", repair_model=used_repair_model, verified=False,
                            )
                            try:
                                fb_bytes, fb_mime, fb_meta = await _draw_in_place(run.img_model, repair_prm)
                                ok_fb, hint_fb = await qa_attempt(run, self.visual_qa_check,
                                    fb_bytes, fb_mime, qa2_repair_prompt, run.vis_model, run.allow_nsfw, **qa2_kw
                                )
                                run.img_bytes, run.mime = fb_bytes, fb_mime
                                repair_meta = fb_meta
                                ok2, hint2 = ok_fb, hint_fb
                                used_repair_model = run.img_model
                            except Exception as fb_err:
                                log.warning("Fallback repair on %s after Muse QA#2 fail also failed: %s", run.img_model, fb_err)
                    else:
                        qa2_redraw_kw = dict(run._qa_kw)
                        if call.intent_change:
                            qa2_redraw_kw["intent_change"] = call.intent_change
                        if chosen_targets:
                            qa2_redraw_kw["repair_targets"] = chosen_targets
                        ok2, hint2 = await qa_attempt(run, self.visual_qa_check,
                            run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **qa2_redraw_kw
                        )
                    qa2_reports = [row["qa_report"] for row in getattr(run, "attempts", ()) if row.get("qa_report")]
                    qa2_rep = qa2_reports[-1] if qa2_reports else {}
                    qa2_findings = list(qa2_rep.get("findings") or [])
                    qa2_eval = list(qa2_rep.get("repair_eval") or [])
                    qa2_regs = list(qa2_rep.get("regressions") or [])
                    done_mode = "crop" if use_crop else "in_place" if use_in_place else "redraw"
                    repair_diff_dict = None if use_crop else await asyncio.to_thread(
                        measure_edit, run.img_bytes, original[0],
                        target_box=(call.crop_box or getattr(run, "edit_box", None)),
                        mask_bytes=getattr(run, "mask_data", None),
                    )
                    changed_pct = None if use_crop else await asyncio.to_thread(_changed_pct, run.img_bytes, original[0])
                    await art_evidence.variant(run.job, run.img_bytes, "repair", hint=hint2,
                        repair_mode=done_mode, repair_model=used_repair_model, changed_pct=changed_pct,
                        verified=None if hint2 == "qa_skipped" else ok2)
                    rep_tag = f" [{used_repair_model}]" if used_repair_model != run.img_model else ""
                    if hint2 == "qa_skipped":
                        run.job.qa_status, found = "unverified", "повторная проверка недоступна"
                    else:
                        run.job.qa_status = "failed" if not ok2 else "passed_with_notes" if hint2 else "passed"
                        found = hint2
                    run.job.qa_verdict = (
                        f"ПЕРЕДЕЛАНО{rep_tag}, осталось: {(found or 'замечания без описания')}" if not ok2 or hint2 == "qa_skipped"
                        else f"ПЕРЕДЕЛАНО{rep_tag}, замечания: {found}" if found
                        else f"ПЕРЕДЕЛАНО{rep_tag}, теперь OK. Было: {hint}"
                    )
                    vcomp = {
                        "first_status": first_qa_status,
                        "repaired_status": run.job.qa_status,
                        "local_composite_applied": local_composite_applied,
                    }
                    call = await _slavik_decides(
                        f"Переделанный вариант: {(found or 'замечаний нет').partition('|| FIX:')[0]}\n"
                        f"Первый вариант: {(hint or 'замечаний нет').partition('|| FIX:')[0]}",
                        redone=True, original=await asyncio.to_thread(_facade._vision_part, *original),
                        repair={"mode": done_mode, "fix": call.fix},
                        diff_metrics=repair_diff_dict,
                        variant_comparison=vcomp,
                        findings=qa2_findings,
                        repair_eval=qa2_eval,
                        regressions=qa2_regs,
                    )
                    run.delivered = "composite" if local_composite_applied else "repair"
                    zones_list = ((repair_diff_dict or {}).get("zones") or {}).get("zones") or []
                    if call.take_zones and zones_list:
                        try:
                            with attempt(
                                run, "composite", model=run.img_model,
                                manifest={"kind": "take_zones", "zones": list(call.take_zones)},
                            ) as tz_row:
                                spliced_bytes, spliced_mime, used_zones = await asyncio.to_thread(
                                    take_zones, original[0], run.img_bytes, zones_list, call.take_zones
                                )
                                tz_row.update(
                                    actual_model=run.img_model,
                                    artifact_id=flight.digest(spliced_bytes) if used_zones else "",
                                    result={"used_zones": list(used_zones or ())},
                                )
                            if used_zones:
                                run.img_bytes, run.mime = spliced_bytes, spliced_mime
                                run.delivered = "composite"
                                repair_meta["take_zones"] = used_zones
                                await art_evidence.variant(run.job, run.img_bytes, "composite", zones=used_zones)
                                run.job.qa_verdict = f"СКЛЕЙКА ЗОН ({', '.join(used_zones)}). {run.job.qa_verdict}"
                        except Exception as tz_err:
                            log.warning("take_zones failed in job %s: %s", run.job.job_id, tz_err)
                    elif call.original:
                        run.delivered = "first"
                        run.img_bytes, run.mime = original
                        repair_meta = {}
                        run._qa_kw["readback"] = original_readback
                        run.job.qa_status = first_qa_status
                        run.job.qa_verdict = f"Выбран первый вариант. Замечания: {hint}"
                    _accept_render(run, repair_meta, draft_base=use_in_place)
                run.job.status = "running"
            run.slavik_words = call.say

    if run.job.pause_gate:
        await run.job.pause_gate.wait()
    # Catch any clarification that arrived during Visual QA / repair right before final delivery
    # v38.5 (#9497 fix): ALWAYS re-run Visual QA on the newly clarified revision when qa_on=True
    # so a late revision never ships unchecked!
    while len(run.job.pending_clarifications) > run.job.applied_clarifications_count:
        await _drain_late_clarifications(self, run)
        if run.job.qa_status == "unverified":
            run.slavik_words = ""
            if run.qa_on:
                run._qa_kw["readback"].clear()
    if run.qa_on and run.job.rendered_revision > run.job.qa_revision:
        run._qa_kw["raw_request"] = run.job.full_order
        run._qa_kw["checklist"] = run.plan_checklist
        run._qa_kw["readback"] = []
        ok_l, hint_l = await qa_attempt(run, self.visual_qa_check, run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **run._qa_kw)
        run.job.qa_revision = run.job.rendered_revision
        run.job.touch()
        if getattr(self, "ops", None) is not None:
            self.ops.update(run.job.job_id, qa_revision=run.job.qa_revision)
        flight.record("art.qa", dict(hint=hint_l, late_clarification=True), job=run.job.job_id,
                      artifact=flight.digest(run.img_bytes), ok=None if hint_l == "qa_skipped" else ok_l)
        if hint_l == "qa_skipped":
            run.job.qa_status = "unverified"
            run.job.qa_verdict = "пропущена после позднего уточнения (ошибка проверки)"
        elif ok_l and hint_l:
            run.job.qa_status = "passed_with_notes"
            run.job.qa_verdict = f"OK (после уточнения, замечания: {hint_l})"
        elif ok_l:
            run.job.qa_status = "passed"
            run.job.qa_verdict = "OK"
        else:
            run.job.qa_status = "failed"
            run.job.qa_verdict = f"После уточнения найдено: {hint_l}"


async def stage_caption_and_send(self, run: ArtRun) -> bool:
    """Return True when staging in a project completes the job without Telegram delivery."""
    from . import art_evidence, flight

    caption = run.job.ask.get("exact_caption")
    if caption and not (run.qa_on and _has_caption(caption, run._qa_kw["readback"])):
        try:
            run.img_bytes = await asyncio.to_thread(art_evidence.caption_strip, run.img_bytes, caption)
            run.mime = "image/png"
            await art_evidence.variant(run.job, run.img_bytes, "captioned", exact_caption=caption)
            if run.qa_on:
                run._qa_kw["raw_request"] = run.job.full_order + f"\nВнизу подпись ровно один раз: {caption}"
                run._qa_kw["order_context"] = run.order_ctx.replace("Отдельную дословную подпись снизу добавит программа. В сцену её не рисуй.", "")
                ok, hint = await qa_attempt(run, self.visual_qa_check, run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **run._qa_kw)
                if hint != "qa_skipped" and not _has_caption(caption, run._qa_kw["readback"]):
                    ok, hint = False, "Подпись не подтверждена. " + (hint or "")
                run.job.qa_status = "unverified" if hint == "qa_skipped" else "failed" if not ok else "passed_with_notes" if hint else "passed"
                run.job.qa_verdict = hint or run.job.qa_status
                flight.record("art.qa", dict(hint=hint, final=True), job=run.job.job_id,
                              artifact=flight.digest(run.img_bytes), ok=None if hint == "qa_skipped" else ok)
        except (ValueError, OSError) as cap_err:
            # The picture is ready and paid for: the requested words go as the message text instead.
            log.warning("Art job %s caption strip failed: %s", run.job.job_id, cap_err)
            run.slavik_words = "\n\n".join(filter(None, [caption, run.slavik_words]))
            run.job.qa_verdict = f"{run.job.qa_verdict} Подпись ушла текстом под артом: {cap_err}".strip()
    if run.job.pause_gate:
        await run.job.pause_gate.wait()
    if run.job.status == "cancelled":
        raise asyncio.CancelledError
    if run.render_service:
        if run.as_sticker and run.chat.get("allow_stickers", 1):
            run.img_bytes = await asyncio.to_thread(convert_image_to_sticker_webp, run.img_bytes, outline=True)
            run.mime = "image/webp"
        run.job.artifact = await run.render_service.save(run.img_bytes, run.mime, job_id=run.job.job_id,
                                                 source_refs=run.ref_sources if run.job.refs_count else [])
        run.job.touch("done")
        run.job.finished_at = time.time()
        if getattr(self, "ops", None) is not None:
            self.ops.update(run.job.job_id, status="done", stage="staged_in_project")
        flight.record("art.staged", job=run.job.job_id, artifact=run.job.artifact["sha256"], ok=True)
        return True
    run.job.touch("delivering")
    await sync_job_state(self.db, run.job, "delivering")
    if getattr(self, "ops", None) is not None:
        self.ops.update(run.job.job_id, status="delivering")
    await self._sync_pending_art_jobs(timeout=2.0)
    flight.record("art.selected",dict(qa=run.job.qa_verdict, caption=caption, ref_notes=run.ref_notes_clean),job=run.job.job_id,artifact=flight.digest(run.img_bytes))


    if run.as_sticker and run.chat.get("allow_stickers", 1):
        run.st_webp = await asyncio.to_thread(convert_image_to_sticker_webp, run.img_bytes, outline=True)
        pack_doc = None
        if self.sticker_pack is not None and not run.allow_nsfw:
            try:
                pres = await self.sticker_pack.add_sticker(
                    run.client, run.st_webp, emoji=(run.sticker_emoji or "😎"), description=run.job.raw_request[:180], convert_die_cut=False
                )
                pack_doc = pres.get("input_doc")
            except Exception as pe:
                log.warning("Auto-add generated sticker to Slavik pack failed (sending standalone webp): %s", pe)
        if pack_doc is not None:
            run.sent_id = await self.sender.send_file_safe(
                run.client, run.job.chat_id, pack_doc, reply_to=run.reply_to_msg_id, thread_id=run.thread_id, action="typing",
            )
        else:
            bio = io.BytesIO(run.st_webp)
            bio.name = f"slavik_sticker_{run.job.job_id}.webp"
            attrs = [
                DocumentAttributeSticker(alt=(run.sticker_emoji or "😎")[:4], stickerset=InputStickerSetEmpty()),
                DocumentAttributeFilename(file_name="sticker.webp"),
            ]
            run.sent_id = await self.sender.send_file_safe(
                run.client, run.job.chat_id, bio, reply_to=run.reply_to_msg_id, thread_id=run.thread_id, action="typing", attributes=attrs,
            )
        run.refs_str = ", ".join(run.ref_sources) if run.ref_sources else "без рефов"
        run.mtype_saved = "sticker"
        _notes_part = f" | директивы=«{run.ref_notes_clean[:200]}»" if run.ref_notes_clean else ""
        _qa_part = f" [самопроверка: {run.job.qa_verdict[:180]}]" if run.job.qa_verdict else ""
        run.mdesc_saved = (
            f"Сгенерированный стикер [рефы: {run.refs_str}]{_qa_part}{_notes_part}: "
            f"запрос=«{run.job.raw_request[:650]}» | итоговый промпт=«{run.scene_prompt[:750]}»"
        )
    else:
        ext = "png" if "png" in run.mime else "jpg"
        bio = io.BytesIO(run.img_bytes)
        bio.name = f"slavik_art_{run.job.job_id}.{ext}"
        from .tool_domains.batch_helpers import format_art_refs_caption, art_source_usernames
        art_allow_links = bool(run.chat.get("allow_tg_links", 1))
        caption_ref_entries = self._filter_used_ref_entries(
            run.ref_entries,
            scene_prompt=run.scene_prompt,
            ref_notes=run.ref_notes_clean,
            dropped_slots=run.plan.get("drop_ref_slots") or run.plan.get("unused_ref_slots"),
        )
        art_caption = format_art_refs_caption(
            caption_ref_entries,
            chat_usernames=await art_source_usernames(self.db, caption_ref_entries, run.job.chat_id),
            chat_id=run.job.chat_id,
            chat_username=str(run.chat.get("username") or ""),
            allow_tg_links=art_allow_links,
            as_html=False,
        )
        if run.slavik_words:
            # His own line about the picture goes above the references
            base_cap = (art_caption or "").rstrip()
            room = max(0, 1000 - len(run.slavik_words) - (2 if base_cap else 0))
            if len(base_cap) > room:
                base_cap = base_cap[: max(0, room - 1)].rstrip() + "…" if room > 1 else ""
            art_caption = (f"{run.slavik_words}\n\n{base_cap}" if base_cap else run.slavik_words).strip()[:1000]
        if run.album is not None and run.album_slot >= 0:
            # Part of this turn's album: wait until every picture of the turn is ready, go out together.
            run.sent_id, run.album_note = await run.album.fulfil(run.album_slot, run.img_bytes, name=bio.name, caption=art_caption or "")
        else:
            run.sent_id = await self.sender.send_file_safe(
                run.client,
                run.job.chat_id,
                bio,
                caption=art_caption,
                reply_to=run.reply_to_msg_id, thread_id=run.thread_id,
                action="photo",
                allow_tg_links=art_allow_links,
            )
        run.refs_str = ", ".join(run.ref_sources) if run.ref_sources else "без рефов"
        run.mtype_saved = "photo"
        _notes_part = f" | директивы=«{run.ref_notes_clean[:200]}»" if run.ref_notes_clean else ""
        _album_part = f" [{run.album_note}]" if run.album_note else ""
        _qa_part = f" [самопроверка: {run.job.qa_verdict[:180]}]" if run.job.qa_verdict else ""
        run.mdesc_saved = (
            f"Сгенерированный арт{_album_part} [рефы: {run.refs_str}]{_qa_part}{_notes_part}: "
            f"запрос=«{run.job.raw_request[:650]}» | итоговый промпт=«{run.scene_prompt[:1200]}»"
        )
    if not run.sent_id:
        raise RuntimeError("Telegram не вернул ID отправленного арта")
    run.job.delivered = True
    run.job.receipt_ids = [int(run.sent_id)]
    # v32.0: Save native-format raw bytes in bounded local cache so follow-up edits avoid Telegram JPEG compression drift!
    if not run.as_sticker:
        try:
            await asyncio.to_thread(self._save_art_original_sync, run.job.chat_id, int(run.sent_id), run.img_bytes, run.mime)
        except Exception as _oc_e:
            log.debug("save_art_original skipped for %s: %s", run.job.job_id, _oc_e)
    from .turn_context import Target, audit_receipts
    run.receipt = await audit_receipts(
        run.client, run.job.chat_id, [int(run.sent_id)],
        Target(int(run.thread_id or 0), run.reply_to_msg_id or None),
    )
    return False


async def stage_save(self, run: ArtRun) -> None:
    from . import flight

    receipt = run.receipt
    _receipt_ok = receipt.get("ok") is not False
    if run.sent_id:
        run.job.delivered_revision = run.job.rendered_revision
        if getattr(self, "ops", None) is not None:
            self.ops.update(
                run.job.job_id,
                status="done",
                delivered_revision=run.job.delivered_revision,
                delivered_msg_ids=[int(run.sent_id)],
                meta_patch={"reply_verified": _receipt_ok},
            )
        try:
            parent = run.parent_state if run.edit_mode else await resolve_parent_art_state(
                self.db, run.job.chat_id, run.ref_entries)
            if not run.ref_entries:
                parent = None
            eff_parent_art_mid = parent.msg_id if parent and parent.chat_id == run.job.chat_id else 0
            if run.edit_mode and run.ref_images and (run.job.ask.get("exact_caption") or any(
                row["stage"] == "repair" for row in run.attempts
            )):
                run.diff_metrics = await asyncio.to_thread(
                    measure_edit, run.img_bytes, run.ref_images[0][0], target_box=run.edit_box, mask_bytes=run.mask_data)
            spec = delivery_spec(run, parent)
            saved = await self.db.save_art_generation(
                chat_id=run.job.chat_id,
                msg_id=int(run.sent_id),
                job_id=run.job.job_id,
                kind=run.mtype_saved,
                model=run.img_model,
                edit_mode=bool(run.edit_mode),
                raw_request=run.job.raw_request,
                scene_prompt=run.scene_prompt,
                ref_notes=run.ref_notes_clean,
                refs=run.ref_entries,
                participants=run.all_pnames,
                qa_verdict=run.job.qa_verdict or "off",
                source_msg_id=int((run.job.ask or {}).get("msg_id") or run.reply_to_msg_id or 0),
                parent_art_msg_id=eff_parent_art_mid,
                chain_spec=run.job.chain_spec,
                created_at_origin=float(run.job.created_at or 0.0),
                plan=spec.plan,
            )
            if saved is False:
                # The source disappeared during rendering. Drop the cached
                # delivery too, without moving it to the recovery archive.
                from .art_originals import unlink_original
                await asyncio.to_thread(unlink_original, self._art_orig_cache_dir(), run.job.chat_id, run.sent_id)
                return
            if hasattr(self.db, "save_art_spec"):
                qa_obs_rows = [row["qa_report"] for row in getattr(run, "attempts", ()) if row.get("qa_report")]
                _gaps_raw = getattr(run, "gaps", "") or ""
                _gaps_str = _gaps_raw.strip()[:600] if isinstance(_gaps_raw, str) else " | ".join(str(x) for x in _gaps_raw if x)[:600]
                observed_bundle = {
                    "delivery": receipt,
                    "delivered": run.delivered,
                    "artifact_id": flight.digest(run.img_bytes),
                    "qa_status": run.job.qa_status,
                    "qa_verdict": run.job.qa_verdict,
                    "slavik_words": str(run.slavik_words or "")[:500],
                    "reviews": list(getattr(run, "review_calls", ()) or ()),
                    "ref_gaps": _gaps_str,
                    "diff_metrics": getattr(run, "diff_metrics", None),
                    "qa_reports": qa_obs_rows,
                }
                saved_spec_id = await self.db.save_art_spec(spec=spec, observed=observed_bundle, **origin(run))
                await sync_job_state(
                    self.db, run.job, "delivered",
                    spec_id=saved_spec_id,
                    artifact_id=flight.digest(run.img_bytes),
                    delivery_key=f"{int(run.job.chat_id)}:{run.job.job_id}:{int(run.sent_id)}",
                    delivered_msg_id=int(run.sent_id),
                    quota_state="consumed",
                )
                # Populate art_visual_forms from confirmed participant/avatar refs on QA-passed renders
                if (
                    run.job.qa_status in ("passed", "passed_with_notes")
                    and hasattr(self.db, "save_art_visual_form")
                    and getattr(run, "ref_entries", None)
                ):
                    for entry, (raw_ref, _) in zip(run.ref_entries, run.ref_images):
                        if str(entry.get("kind") or "") not in ("avatar", "vault"):
                            continue
                        subj_id = str(entry.get("user_id") or entry.get("author") or entry.get("title") or "").strip()
                        lbl_vf = str(entry.get("label") or entry.get("title") or entry.get("author") or "").strip()[:80]
                        if not subj_id or not lbl_vf:
                            continue
                        chash = flight.digest(raw_ref)[:12]
                        fid_auto = f"auto:{int(run.job.chat_id)}:{subj_id[:40]}:{chash}"
                        try:
                            await self.db.save_art_visual_form(
                                int(run.job.chat_id),
                                subj_id[:64],
                                lbl_vf,
                                str(entry.get("kind") or "avatar"),
                                source={
                                    "kind": entry.get("kind"),
                                    "chat_id": entry.get("chat_id") or int(run.job.chat_id),
                                    "msg_id": entry.get("msg_id") or entry.get("source_msg_id"),
                                    "media_id": entry.get("media_id"),
                                    "user_id": entry.get("user_id"),
                                    "content_hash": flight.digest(raw_ref),
                                },
                                traits=[str(entry.get("desc") or "")[:200]] if entry.get("desc") else [],
                                form_id=fid_auto,
                            )
                        except Exception:
                            pass
            from .memory_engine.visual_memory import record_sent_media
            await record_sent_media(
                self.db,
                chat_id=int(run.job.chat_id),
                msg_id=int(run.sent_id),
                media_source="art_gen",
                media_key=f"art:{int(run.job.chat_id)}:{int(run.sent_id)}",
            )
            if hasattr(self.db, "record_chat_visual"):
                try:
                    from .media_gate import compute_dhash
                    dh_art = await asyncio.to_thread(compute_dhash, run.img_bytes)
                    await self.db.record_chat_visual(
                        int(run.job.chat_id),
                        msg_id=int(run.sent_id),
                        thread_id=int(run.thread_id or 0),
                        sender_id=0,
                        is_bot=True,
                        sha256=flight.digest(run.img_bytes),
                        dhash=dh_art,
                    )
                except Exception:
                    pass
        except Exception as ag_err:
            log.exception("Art journal persistence failed: %s", ag_err)
        await save_attempts(self.db, run)
        if self.quotas is not None:
            try:
                await self.quotas.record_extra_outgoing(run.job.chat_id, delta_msg=1)
            except Exception:
                pass
        try:
            me = await run.client.get_me()
            await self.db.save_message(
                chat_id=run.job.chat_id,
                msg_id=int(run.sent_id),
                sender_id=me.id if me else 0,
                sender_name=self.settings.bot_name,
                sender_username=(getattr(me, "username", "") or "") if me else "",
                reply_to_msg_id=run.reply_to_msg_id,
                text=run.slavik_words,
                media_type=run.mtype_saved,
                media_desc=run.mdesc_saved,
                is_bot=True,
                max_keep=self.settings.max_stored_msgs_per_chat,
                thread_id=int(run.thread_id or 0),
            )
            if self.vec_mem is not None:
                await self.vec_mem.index_single_message(
                    chat_id=run.job.chat_id,
                    msg_id=int(run.sent_id),
                    author=self.settings.bot_name,
                    text=run.slavik_words,
                    media_desc=run.mdesc_saved,
                    thread_id=int(run.thread_id or 0),
                )
        except Exception:
            pass
        try:
            await self.db.save_turn_trace(
                chat_id=run.job.chat_id,
                user_id=run.job.user_id,
                trigger_msg_id=int(run.reply_to_msg_id or 0),
                model=run.img_model,
                steps=[{
                    "step": 1,
                    "tool": "art_delivered",
                    "receipt": receipt,
                    "delivered": True,
                    "reply_verified": _receipt_ok,
                    "args": f"msg=#{run.sent_id} refs=[{run.refs_str[:220]}]",
                    "out": f"самопроверка: {run.job.qa_verdict or 'off'} | подпись: {str(run.slavik_words or '')[:160]} | запрос: {run.job.raw_request[:420]} | сцена: {run.scene_prompt[:1500]}",
                    "ms": int((time.monotonic() - run.t0) * 1000),
                    "ok": _receipt_ok,
                    "out_len": len(run.scene_prompt),
                }],
                prompt_tokens=0,
                cached_tokens=0,
                completion_tokens=0,
                total_ms=int((time.monotonic() - run.t0) * 1000),
                turn_id="art-"+run.job.job_id,sent_msg_ids=[int(run.sent_id)],
                operation_id=run.job.job_id, delivery_kind="art", delivery_group_id=run.job.job_id,
                source_msg_id=int((run.job.ask or {}).get("msg_id") or run.reply_to_msg_id or 0),
                delivery_revision=run.job.delivered_revision or 1,
                trigger_kind="art_bg",
                bot_version=get_bot_version(),
            )
        except Exception as tr_err:
            log.warning("save_turn_trace(art_delivered) failed: %s", tr_err)
        flight.record("art.delivered", dict(sent_id=run.sent_id, thread=run.thread_id, delivered=True, reply_verified=_receipt_ok), job=run.job.job_id,
                      artifact=flight.digest(run.img_bytes), ok=_receipt_ok, ms=int((time.monotonic()-run.t0)*1000))
        # Auto-archive generated art/sticker into THIS chat's isolated visual gallery (SFW only)
        if not run.allow_nsfw:
            g_bytes = run.st_webp if (run.as_sticker and run.chat.get("allow_stickers", 1)) else run.img_bytes
            g_mime = "image/webp" if (run.as_sticker and run.chat.get("allow_stickers", 1)) else run.mime
            g_tags = ", ".join(filter(None, [run.mtype_saved, *run.all_pnames[:4]]))
            await self._archive_generated_to_chat_gallery(
                run.job.chat_id, run.job.user_id, int(run.sent_id), g_bytes, g_mime,
                title=run.job.raw_request[:120], tags=g_tags, desc=run.mdesc_saved, kind=run.mtype_saved,
            )


async def stage_settle(self, run: ArtRun) -> None:
    run.job.status = "done"
    run.job.finished_at = time.time()
    art_ms = int((time.monotonic() - run.t0) * 1000)
    emit_event(
        "art_job_result",
        chat_id=run.job.chat_id,
        user_id=run.job.user_id,
        msg_id=int(run.reply_to_msg_id or 0),
        turn_id=run.job.origin_turn_id or f"art-{run.job.job_id}",
        ok=run.receipt["ok"] is not False,
        ms=art_ms,
        echo_info=False,
        data={
            "job_id": run.job.job_id,
            "origin_turn_id": run.job.origin_turn_id or "",
            "sent_msg_id": int(run.sent_id or 0),
            "receipt": run.receipt,
            "model": run.img_model,
            "refs_count": run.job.refs_count,
            "qa_status": run.job.qa_status or ("off" if not run.qa_on else "unverified"),
            "qa_verdict": run.job.qa_verdict or "off",
            "as_sticker": bool(run.as_sticker),
            "prompt_preview": run.job.raw_request[:140],
        },
    )
    await self.db.log_audit(
        "art_job",
        chat_id=run.job.chat_id,
        user_id=run.job.user_id,
        model=run.img_model,
        latency_ms=art_ms,
        summary=f"[{run.job.job_id}] refs={run.job.refs_count} qa={run.job.qa_verdict or 'off'} | {run.job.raw_request[:110]}",
    )
