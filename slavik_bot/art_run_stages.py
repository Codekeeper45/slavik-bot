"""Background art stages in execution order, sharing one ArtRun per job."""
from __future__ import annotations

from .art_base import (
    Any,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    InputStickerSetEmpty,
    Optional,
    Path,
    _apply_exact_crop_box,
    _build_muse_repair_prompt,
    _build_qa_repair_prompt,
    _call_generate_image,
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
    resolve_art_director_model,
    time,
)
from .art_run_state import ArtRun


async def stage_references_and_brief(self, run: ArtRun) -> None:
    from . import art_evidence

    run.ref_notes_clean = re.sub(r"\s+", " ", str(run.ref_notes or "")).strip()[:1400]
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
        inputs=run.inputs if not run.no_refs else (), ref_msg_chat_map=run._ref_cmap, allowed_chat_ids=run._allowed_rcids, participant_chat_id=run.participant_chat_id,
    )
    run.ref_images, run.ref_labels, run.gen_ref_labels = refs.images, refs.labels, refs.gen_labels
    run.ref_entries, run.slots, run.ref_sources = refs.entries, refs.slots, refs.sources
    pre_ref_context, run.gaps, run.gaps_en = refs.context, refs.gaps, refs.gaps_en
    run.all_pnames, resolved_uids, run.unresolved_people = refs.names, refs.uids, refs.unresolved
    run.job_avatar_people = list(dict.fromkeys(refs.loaded))
    run.job.avatars = {"loaded": run.job_avatar_people, "unresolved": run.unresolved_people}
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
    # P2-09: Keep structured dossier hints in their OWN dedicated list (never truncated by lore_context[:4])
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
    run.order_ctx = await self.order_context(run.job.chat_id, run.job.ask, thread_id=int(run.thread_id or 0))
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
    if run.use_prompt_master:
        context = self.art_director_context(
            run.job.chat_id,
            allow_nsfw=run.allow_nsfw,
            order_text=f"{(run.job.ask or {}).get('text') or ''}\n{run.job.raw_request}",
            no_refs=bool(run.no_refs),
            requester_id=run.job.user_id, topic_id=run.thread_id or 0,
            requester_preferences=req_prefs,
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
        run.plan = await self.run_prompt_master(
            run.job.full_order, run.chat, run.job.user_name, [r["title"] for r in lore_rows],
            roster_lines=roster_lines, as_sticker=run.as_sticker, lore_context=pre_lore_ctx,
            dossier_context=dossier_ctx_list,
            ref_context=pre_ref_context, ref_notes=run.ref_notes_clean, edit_mode=run.edit_mode,
            ref_images=run.ref_images, ref_image_labels=run.ref_labels,
            order_context=run.order_ctx, art_canon=art_canon, recent_styles=recent_styles, lessons=art_defaults,
            creative_ideas=creative_ideas, creative_source=str(run.creative_meta.get("label") or ""),
        )
    else:
        style_prefix = await self.db.get_setting("art_style_prefix", "")
        defaults = await self._art_defaults(run.job.chat_id, run.job.user_id, False, topic_id=run.thread_id or 0)
        p_txt = "\n".join(filter(None, (defaults, run.direct_prompt or run.job.raw_request)))
        run.plan = {"prompt": f"{style_prefix}\n{p_txt}".strip() if style_prefix else p_txt}

    run.cropped_slots = await refs.apply_direction(run.plan, run.edit_mode)
    run.job_avatar_people = list(dict.fromkeys(refs.loaded))
    run.job.avatars["loaded"] = run.job_avatar_people
    run.expected_people_all = list(dict.fromkeys(run.job_avatar_people + run.unresolved_people))
    run.prompt = str(run.plan.get("prompt") or run.direct_prompt or run.job.raw_request).strip()
    run.scene_prompt = run.prompt  # Clean Prompt Master / scene description for provenance memory
    # v38.5: Accumulate edit chain_spec so round-1 requirements survive round-4..5 follow-up edits!
    _chain_spec: list[str] = []
    if run.edit_mode:
        try:
            _parent_mids: list[int] = []
            for _re_e in (run.ref_entries or []):
                if isinstance(_re_e, dict) and _re_e.get("kind") == "chat_msg":
                    _pm = int(_re_e.get("msg_id") or 0)
                    if _pm > 0 and _pm not in _parent_mids:
                        _parent_mids.append(_pm)
            if run.reply_to_msg_id and int(run.reply_to_msg_id) not in _parent_mids:
                _parent_mids.append(int(run.reply_to_msg_id))
            for _pm in _parent_mids[:3]:
                _pgen = await self.db.get_art_generation(run.job.chat_id, _pm)
                if _pgen:
                    for _cs_item in (_pgen.get("chain_spec") or []):
                        _cs_clean = str(_cs_item or "").strip()[:220]
                        if _cs_clean and _cs_clean not in _chain_spec:
                            _chain_spec.append(_cs_clean)
                    if not _chain_spec and str(_pgen.get("raw_request") or "").strip():
                        _chain_spec.append(str(_pgen.get("raw_request")).strip()[:220])
                    break
        except Exception:
            pass
    _cur_req_spec = re.sub(r"\s+", " ", str((run.job.ask or {}).get("text") or run.job.raw_request or "")).strip()[:220]
    if _cur_req_spec and _cur_req_spec not in _chain_spec:
        _chain_spec.append(_cur_req_spec)
    run.job.chain_spec = _chain_spec[-8:]


async def stage_generation_prompt(self, run: ArtRun) -> None:
    run.plan_checklist = [str(x) for x in (run.plan.get("checklist") or []) if str(x).strip()][:20]
    if run.edit_mode and len(run.job.chain_spec) > 1:
        for _prev_req in run.job.chain_spec[:-1][-3:]:
            _tag_req = f"Сохранено требование серии правок: {_prev_req[:160]}"
            if _tag_req not in run.plan_checklist:
                run.plan_checklist.append(_tag_req)
    if run.job_avatar_people:
        run.plan_checklist = [
            "На картинке есть и узнаётся КАЖДЫЙ человек с аватарок, по своей аватарке, а не заменён другим персонажем "
            "(в комиксе — в панелях, где он реально действует по сюжету, не клонируя статистом в каждый кадр): "
            + ", ".join(run.job_avatar_people)
        ] + run.plan_checklist[:19]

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
        run.in_place_scene_prompt = _remap_prompt_ref_slots(run.scene_prompt, slot_to_phys)
    else:
        run.in_place_scene_prompt = run.scene_prompt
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


def _accept_render(run: ArtRun, meta, *, draft_base=False) -> None:
    if not meta:
        return
    run.gen_meta = meta
    run.img_model = run.job.model = meta.get("actual_model") or run.img_model
    mapping = meta.get("mapping", [])
    for entry, placement in zip(run.ref_entries, mapping[int(draft_base):]):
        entry.update(placement)
    run.job.refs_count = meta.get("physical_inputs", run.job.refs_count)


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
    run.in_place_scene_prompt = f"{run.in_place_scene_prompt}\nLate clarification applied: {_late_text}"
    run.plan_checklist = list(run.plan_checklist) + [f"Учтено позднее уточнение: {c_i[:160]}" for c_i in _late_clars[:3]]
    _late_edit_prompt = (
        "EDIT MODE — Reference image #1 is the freshly rendered base image. Preserve its characters, composition, "
        "and details, and apply ONLY these late user clarifications cleanly:\n"
        f"{_late_text}\n\nCurrent order: {run.job.full_order}"
    )
    try:
        _late_refs = [(run.img_bytes, run.mime)] + list(run.ref_images)
        late_meta = {}
        run.img_bytes, run.mime = await _call_generate_image(
            self.llm, _late_edit_prompt, ref_images=_late_refs, model=run.img_model,
            ref_entries=run.draft_entries, pack=run.pack, size=run.size, meta_out=late_meta,
            allow_nsfw=run.allow_nsfw, aspect_ratio="auto", edit_mode=True,
            transparent_bg=bool(run.as_sticker), complexity="medium",
        )
        _accept_render(run, late_meta, draft_base=True)
        run.job.late_edit_applied = True
        run.job.rendered_revision = max(run.job.rendered_revision + 1, run.job.requested_revision)
        run.job.touch("clarification_edit")
        if getattr(self, "ops", None) is not None:
            self.ops.update(run.job.job_id, status="clarification_edit", rendered_revision=run.job.rendered_revision)
        run.job.qa_status = "skipped"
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
        run.prompt = f"{run.prompt}\n\nUSER MID-FLIGHT CLARIFICATIONS (incorporate cleanly): " + " | ".join(_pre_clars)
        run.scene_prompt = f"{run.scene_prompt}\nMid-flight clarifications: " + " | ".join(_pre_clars)
        run.in_place_scene_prompt = f"{run.in_place_scene_prompt}\nMid-flight clarifications: " + " | ".join(_pre_clars)
        run.job.applied_clarifications_count = len(_pre_clars)
    run.job.stage_generation_started = True
    flight.record("art.plan", dict(plan=run.plan, refs=run.ref_entries, labels=run.ref_labels, gen_labels=run.gen_ref_indexed, prompt=run.prompt,
                  aspect_ratio=run.eff_aspect_ratio, creative_source=run.creative_meta, hashes=[flight.digest(r[0]) for r in run.ref_images]), job=run.job.job_id)
    run.gen_meta = {}
    eff_complexity = _resolve_generation_complexity(
        edit_mode=bool(run.edit_mode), as_sticker=bool(run.as_sticker),
        ref_images=run.ref_images, raw_request=run.job.full_order, prompt=run.prompt, cast=run.plan.get("cast"),
    )
    run.mask_data = await asyncio.to_thread(Path(run.mask_path).read_bytes) if run.mask_path else None
    run.img_bytes, run.mime = await _call_generate_image(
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

    # Compute objective pixel_diff_pct for edit_mode (pure factual telemetry for Slavik's review!)
    run._edit_pixel_diff_pct = None
    if run.edit_mode and run.ref_images:
        try:
            _, _, _chg_r0 = await asyncio.to_thread(_check_noop_edit_diff, run.img_bytes, run.ref_images[0][0])
            run._edit_pixel_diff_pct = round(float(_chg_r0) * 100.0, 2)
        except Exception:
            run._edit_pixel_diff_pct = None


async def stage_review_and_repair(self, run: ArtRun) -> None:
    from . import art_evidence, flight
    from . import art_pipeline as _facade

    # Optional visual self-check: it only reports, what to do about a remark is Slavik's call
    run.slavik_words = ""
    run.qa_on = (await self.db.get_setting("visual_qa_enabled", "1")) == "1"
    if run.qa_on:
        run.vis_model = await resolve_art_director_model(self.db, run.chat, self.settings, include_chat_override=False)
        run._qa_kw = {
            "readback": [],
            "raw_request": run.job.full_order, "checklist": run.plan_checklist,
            "ref_images": run.ref_images, "ref_labels": run.ref_labels, "ref_slots": run.slots, "ref_notes": run.ref_notes_clean,
            "edit_mode": bool(run.edit_mode),
            "expected_people": run.expected_people_all, "unverified_people": run.unresolved_people,
            "order_context": run.order_ctx, "intent": str(run.plan.get("intent") or ""),
            "is_sticker": bool(run.as_sticker),
        }
        ok, hint = await self.visual_qa_check(run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **run._qa_kw)
        run.job.qa_revision = run.job.rendered_revision
        run.job.touch()
        if getattr(self, "ops", None) is not None:
            self.ops.update(run.job.job_id, qa_revision=run.job.qa_revision)
        flight.record("art.qa", dict(hint=hint), job=run.job.job_id, ok=None if hint == "qa_skipped" else ok)
        if ok and hint == "qa_skipped":
            run.job.qa_status = "skipped"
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
            run.job.qa_verdict = f"OK (замечания: {hint[:220]})"
        elif ok:
            run.job.qa_status = "passed"
            run.job.qa_verdict = "OK"
        else:
            run.job.qa_status = "failed"
            run.job.qa_verdict = f"НАЙДЕНО: {hint[:300]}"
        if not ok and hint and hint != "qa_skipped":
            from .art_review import ArtCall, ask_slavik_about_art

            ref_thumbs: list[tuple[str, dict[str, Any]]] = []
            for idx_rt, (rb_t, rm_t) in enumerate(run.ref_images):
                lbl_t = run.ref_labels[idx_rt][:180] if idx_rt < len(run.ref_labels) else f"Ref #{idx_rt + 1}"
                ref_thumbs.append((lbl_t, await asyncio.to_thread(_facade._vision_part, rb_t, rm_t, 512, 82)))

            async def _slavik_decides(remark: str, *, redone: bool, original=None, pix_diff: Optional[float] = None):
                decision = await ask_slavik_about_art(
                    db=self.db, llm=self.llm, settings=self.settings, chat=run.chat, author=run.job.user_name,
                    order=(run.job.ask or {}).get("text") or run.job.raw_request, full_order=run.job.full_order, remark=remark,
                    image_part=await asyncio.to_thread(_facade._vision_part, run.img_bytes, run.mime, 1280, 88),
                    original_part=original, ref_parts=ref_thumbs,
                    can_redo=not redone, can_say=not run.as_sticker, redone=redone, edit_mode=bool(run.edit_mode), thread_id=int(run.thread_id or 0),
                    pixel_diff_pct=pix_diff, chain_spec=run.job.chain_spec,
                )

                if not decision.available:
                    run.job.qa_verdict += f" Решение недоступно: {decision.error}"
                    # Constitutional rule: when reviewer AI is unavailable, NEVER override Slavik's voice with hardcoded
                    # Russian boilerplate or regex-triggered redraws — deliver the already-ready picture cleanly as-is!
                    log.warning(
                        "Art review unavailable (%s) for ready image in job %s — delivering generated image instead of failing.",
                        decision.error,
                        run.job.job_id,
                    )
                    run.job.qa_verdict += " (ревьюер недоступен — отправлен готовый результат)"
                    return ArtCall(available=True, redo=False, say="")
                return decision

            call = await _slavik_decides(hint, redone=False, pix_diff=run._edit_pixel_diff_pct)
            if call.redo:
                original = (run.img_bytes, run.mime)
                repair_meta = {}
                original_readback = list(run._qa_kw["readback"])
                run.job.touch("qa_repair")
                if getattr(self, "ops", None) is not None:
                    self.ops.update(run.job.job_id, status="qa_repair")
                _rmode_chosen = str(getattr(call, "repair_mode", "in_place") or "in_place")
                use_crop = (_rmode_chosen == "crop" and getattr(call, "crop_box", None) is not None)
                use_in_place = (_rmode_chosen == "in_place" and not run.as_sticker)
                used_repair_model = "crop_box" if use_crop else run.img_model
                try:
                    if use_crop:
                        run.img_bytes, run.mime = await asyncio.to_thread(_apply_exact_crop_box, original[0], call.crop_box)
                        repair_refs = run.ref_images
                        repair_prm = run.prompt
                    elif use_in_place:
                        repair_model = await self._repair_model_for(
                            use_in_place=True, as_sticker=bool(run.as_sticker), fallback_model=run.img_model, allow_nsfw=run.allow_nsfw
                        )
                        used_repair_model = repair_model
                        if repair_model.startswith("muse/"):
                            muse_refs = [(original[0], original[1])] + list(run.ref_images)
                            muse_prm = _build_muse_repair_prompt(
                                run.in_place_scene_prompt, call.fix, max_extra=len(run.ref_images), ref_labels=run.in_place_ref_labels
                            )
                            muse_ar = await asyncio.to_thread(_infer_aspect_ratio_from_bytes, original[0])
                            try:
                                cand_bytes, cand_mime = await _call_generate_image(
                                    self.llm, muse_prm, ref_images=muse_refs, model=repair_model,
                                    ref_entries=run.draft_entries, pack=run.pack, size=run.size, meta_out=repair_meta,
                                    allow_nsfw=run.allow_nsfw, aspect_ratio=muse_ar, edit_mode=True,
                                    transparent_bg=False, complexity="medium",
                                )
                                is_noop_m, md_m, chg_m = await asyncio.to_thread(
                                    _check_noop_edit_diff, cand_bytes, original[0]
                                )
                                if is_noop_m:
                                    raise RuntimeError(f"Muse Image 2 NOOP_EDIT (mean_diff={md_m:.2f}, chg={chg_m:.4f})")
                                run.img_bytes, run.mime = cand_bytes, cand_mime
                                repair_refs = muse_refs
                                repair_prm = muse_prm
                            except Exception as muse_err:
                                log.warning(
                                    "Muse Image 2 repair failed (%s), falling back to %s",
                                    muse_err,
                                    run.img_model,
                                )
                                used_repair_model = run.img_model
                                repair_refs = [(original[0], original[1])] + list(run.ref_images)
                                repair_prm = _build_qa_repair_prompt(
                                    run.in_place_scene_prompt, call.fix, edit_mode=True, in_place=True, max_extra=len(run.ref_images), ref_labels=run.in_place_ref_labels
                                )
                                run.img_bytes, run.mime = await _call_generate_image(
                                    self.llm, repair_prm, ref_images=repair_refs, model=run.img_model,
                                    ref_entries=run.draft_entries, pack=run.pack, size=run.size, meta_out=repair_meta,
                                    allow_nsfw=run.allow_nsfw, aspect_ratio="auto", edit_mode=True,
                                    transparent_bg=False, complexity="medium",
                                )
                        else:
                            repair_refs = [(original[0], original[1])] + list(run.ref_images)
                            repair_prm = _build_qa_repair_prompt(
                                run.in_place_scene_prompt, call.fix, edit_mode=True, in_place=True, max_extra=len(run.ref_images), ref_labels=run.in_place_ref_labels
                            )
                            run.img_bytes, run.mime = await _call_generate_image(
                                self.llm, repair_prm, ref_images=repair_refs, model=repair_model,
                                ref_entries=run.draft_entries, pack=run.pack, size=run.size, meta_out=repair_meta,
                                allow_nsfw=run.allow_nsfw, aspect_ratio="auto", edit_mode=True,
                                transparent_bg=False, complexity="medium",
                            )
                    else:
                        repair_prm = _build_qa_repair_prompt(run.prompt, call.fix, edit_mode=bool(run.edit_mode))
                        run.img_bytes, run.mime = await _call_generate_image(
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
                    run.job.qa_verdict = f"НАЙДЕНО, переделать не получилось: {hint[:300]}"
                    call = await _slavik_decides(f"{hint} (переделать не получилось, картинка прежняя)", redone=True)
                else:
                    if use_in_place:
                        remapped_labels = [
                            "Reference image #1 (current draft render to repair in-place — keep unaffected characters, composition, framing, lighting, and style intact)"
                        ]
                        for idx_r, lbl in enumerate(run.ref_labels[: max(0, len(repair_refs) - 1)], 2):
                            short_l = re.sub(r"^Reference image #\d+\s*", "", str(lbl)).strip()
                            remapped_labels.append(
                                f"Reference image #{idx_r} {short_l}".strip() if short_l else f"Reference image #{idx_r}"
                            )
                        qa2_kw = dict(run._qa_kw)
                        qa2_kw["edit_mode"] = True
                        qa2_kw["ref_images"] = repair_refs
                        qa2_kw["ref_labels"] = remapped_labels
                        qa2_kw["ref_slots"] = list(range(1, len(repair_refs) + 1))
                        ok2, hint2 = await self.visual_qa_check(
                            run.img_bytes, run.mime, repair_prm, run.vis_model, run.allow_nsfw, **qa2_kw
                        )
                        # If cheap Muse Image 2 returned an image that still failed Visual QA #2,
                        # escalate ONCE to the main image model (e.g. gpt-image-2.6) against the clean original!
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
                                fb_refs = [(original[0], original[1])] + list(run.ref_images)
                                fb_prm = _build_qa_repair_prompt(
                                    run.in_place_scene_prompt, call.fix, edit_mode=True, in_place=True,
                                    max_extra=len(run.ref_images), ref_labels=run.in_place_ref_labels,
                                )
                                fb_meta = {}
                                fb_bytes, fb_mime = await _call_generate_image(
                                    self.llm, fb_prm, ref_images=fb_refs, model=run.img_model,
                                    ref_entries=run.draft_entries, pack=run.pack, size=run.size, meta_out=fb_meta,
                                    allow_nsfw=run.allow_nsfw, aspect_ratio="auto", edit_mode=True,
                                    transparent_bg=False, complexity="medium",
                                )
                                fb_labels = [remapped_labels[0]]
                                for idx_r, lbl in enumerate(run.ref_labels[: max(0, len(fb_refs) - 1)], 2):
                                    short_l = re.sub(r"^Reference image #\d+\s*", "", str(lbl)).strip()
                                    fb_labels.append(
                                        f"Reference image #{idx_r} {short_l}".strip() if short_l else f"Reference image #{idx_r}"
                                    )
                                qa_fb_kw = dict(run._qa_kw)
                                qa_fb_kw["edit_mode"] = True
                                qa_fb_kw["ref_images"] = fb_refs
                                qa_fb_kw["ref_labels"] = fb_labels
                                qa_fb_kw["ref_slots"] = list(range(1, len(fb_refs) + 1))
                                ok_fb, hint_fb = await self.visual_qa_check(
                                    fb_bytes, fb_mime, fb_prm, run.vis_model, run.allow_nsfw, **qa_fb_kw
                                )
                                run.img_bytes, run.mime = fb_bytes, fb_mime
                                repair_meta = fb_meta
                                ok2, hint2 = ok_fb, hint_fb
                                used_repair_model = run.img_model
                            except Exception as fb_err:
                                log.warning("Fallback repair on %s after Muse QA#2 fail also failed: %s", run.img_model, fb_err)
                    else:
                        ok2, hint2 = await self.visual_qa_check(
                            run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **run._qa_kw
                        )
                    await art_evidence.variant(run.job, run.img_bytes, "repair", hint=hint2,
                        repair_mode=("in_place" if use_in_place else "redraw"),
                        repair_model=used_repair_model,
                        verified=None if hint2 == "qa_skipped" else ok2)
                    rep_tag = f" [{used_repair_model}]" if used_repair_model != run.img_model else ""
                    if ok2 and hint2 != "qa_skipped":
                        run.job.qa_status = "passed_with_notes" if hint2 else "passed"
                        run.job.qa_verdict = (
                            f"ПЕРЕДЕЛАНО{rep_tag}, замечания: {hint2[:240]}"
                            if hint2
                            else f"ПЕРЕДЕЛАНО{rep_tag}, теперь OK. Было: {hint[:240]}"
                        )
                        if hint2:
                            call = await _slavik_decides(hint2, redone=True)
                    else:
                        run.job.qa_status = "skipped" if hint2 == "qa_skipped" else "failed"
                        remaining = hint2 if hint2 and hint2 != "qa_skipped" else "повторная проверка недоступна"
                        run.job.qa_verdict = f"ПЕРЕДЕЛАНО{rep_tag}, осталось: {remaining[:300]}"
                        comparison = (f"Переделанный вариант: {remaining.partition('|| FIX:')[0][:325]}\n"
                                      f"Первый вариант: {hint.partition('|| FIX:')[0][:325]}")
                        call = await _slavik_decides(comparison, redone=True,
                            original=await asyncio.to_thread(_facade._vision_part, *original))
                        if getattr(call, "original", False):
                            run.img_bytes, run.mime = original
                            repair_meta = {}
                            run._qa_kw["readback"] = original_readback
                            run.job.qa_status = "passed_with_notes" if ok else "failed"
                            run.job.qa_verdict = f"Выбран первый вариант. Замечания: {hint[:300]}"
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
        if run.job.qa_status == "skipped":
            run.slavik_words = ""
            if run.qa_on:
                run._qa_kw["readback"].clear()
    if run.qa_on and run.job.rendered_revision > run.job.qa_revision:
        run._qa_kw["raw_request"] = run.job.full_order
        run._qa_kw["checklist"] = run.plan_checklist
        run._qa_kw["readback"] = []
        ok_l, hint_l = await self.visual_qa_check(run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **run._qa_kw)
        run.job.qa_revision = run.job.rendered_revision
        run.job.touch()
        if getattr(self, "ops", None) is not None:
            self.ops.update(run.job.job_id, qa_revision=run.job.qa_revision)
        flight.record("art.qa", dict(hint=hint_l, late_clarification=True), job=run.job.job_id,
                      artifact=flight.digest(run.img_bytes), ok=None if hint_l == "qa_skipped" else ok_l)
        if hint_l == "qa_skipped":
            run.job.qa_status = "skipped"
            run.job.qa_verdict = "пропущена после позднего уточнения (ошибка проверки)"
        elif ok_l and hint_l:
            run.job.qa_status = "passed_with_notes"
            run.job.qa_verdict = f"OK (после уточнения, замечания: {hint_l[:200]})"
        elif ok_l:
            run.job.qa_status = "passed"
            run.job.qa_verdict = "OK"
        else:
            run.job.qa_status = "failed"
            run.job.qa_verdict = f"После уточнения найдено: {hint_l[:260]}"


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
                ok, hint = await self.visual_qa_check(run.img_bytes, run.mime, run.scene_prompt, run.vis_model, run.allow_nsfw, **run._qa_kw)
                if hint != "qa_skipped" and not _has_caption(caption, run._qa_kw["readback"]):
                    ok, hint = False, "Подпись не подтверждена. " + (hint or "")
                run.job.qa_status = "skipped" if hint == "qa_skipped" else "failed" if not ok else "passed_with_notes" if hint else "passed"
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
        from .tool_domains.batch_helpers import format_art_refs_caption
        art_allow_links = bool(run.chat.get("allow_tg_links", 1))
        caption_ref_entries = self._filter_used_ref_entries(
            run.ref_entries, scene_prompt=run.scene_prompt, ref_notes=run.ref_notes_clean
        )
        art_caption = format_art_refs_caption(
            caption_ref_entries,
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
            # Compute parent_art_msg_id strictly from the FINAL actually-used refs (after fair-slot trim,
            # drop_ref_slots, and degraded_no_refs), restricted to same-chat art_generations!
            eff_parent_art_mid = 0
            if run.ref_entries:
                slot1_entry = next(
                    (e for e in run.ref_entries if isinstance(e, dict) and int(e.get("slot") or 0) == 1),
                    run.ref_entries[0] if isinstance(run.ref_entries[0], dict) else None,
                )
                if isinstance(slot1_entry, dict):
                    s1_kind = str(slot1_entry.get("kind") or "")
                    s1_cid = int(slot1_entry.get("chat_id") or run.job.chat_id)
                    cand_pmid = 0
                    if s1_cid == int(run.job.chat_id):
                        if s1_kind == "chat_msg":
                            cand_pmid = int(slot1_entry.get("msg_id") or 0)
                        elif s1_kind == "vault":
                            cand_pmid = int(slot1_entry.get("source_msg_id") or 0)
                    if cand_pmid > 0 and (run.edit_mode or s1_kind in ("chat_msg", "vault")):
                        try:
                            if await self.db.get_art_generation(run.job.chat_id, cand_pmid):
                                eff_parent_art_mid = cand_pmid
                        except Exception:
                            pass
            await self.db.save_art_generation(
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
                plan={
                    **{k: run.gen_meta[k] for k in ("actual_model", "logical_refs_submitted", "physical_inputs",
                                               "size", "mask_applied") if k in run.gen_meta},
                    "pack": run.pack, "requested_size": run.size, "edit_box": run.edit_box,
                    "board_ids": [b["board_id"] for b in run.gen_meta.get("boards", [])],
                    "intent": run.plan.get("intent") or "", "idea": run.plan.get("idea") or "",
                    "style": run.plan.get("style") or "",
                    "ask": (run.job.ask or {}).get("text") or "", "ask_author": (run.job.ask or {}).get("author") or "",
                    "ask_msg_id": str(int((run.job.ask or {}).get("msg_id") or 0) or ""),
                },
            )
            from .memory_engine.visual_memory import record_sent_media
            await record_sent_media(
                self.db,
                chat_id=int(run.job.chat_id),
                msg_id=int(run.sent_id),
                media_source="art_gen",
                media_key=f"art:{int(run.job.chat_id)}:{int(run.sent_id)}",
            )
        except Exception as ag_err:
            log.debug("save_art_generation skipped: %s", ag_err)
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
                    "out": f"самопроверка: {run.job.qa_verdict or 'off'} | запрос: {run.job.raw_request[:480]} | сцена: {run.scene_prompt[:1600]}",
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
            "qa_status": run.job.qa_status or ("off" if not run.qa_on else "passed"),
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
