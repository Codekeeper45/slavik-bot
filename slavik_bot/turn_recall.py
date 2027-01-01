"""Turn pipeline stage: turn_recall (extracted from SlavikUserbot._generate_and_send_reply)."""
from __future__ import annotations

from .turn_state import TurnState
from .tg_base import (
    Any,
    DEFAULT_STYLE_COACH_INTENSITY,
    DEFAULT_STYLE_COACH_MODE,
    DEFAULT_STYLE_COACH_MODEL,
    Optional,
    asyncio,
    build_style_coach_context,
    generate_style_coach_hint,
    log,
    peak8_recent_replies,
    re,
    should_skip_style_coach_trivial,
    time,
)
from .emotion_engine import TurnAffect


async def run_turn_recall(self, ts: TurnState) -> None:
    # Launch System 1 recall BEFORE awaiting reply_block/on-demand media so recall overlaps reply/art I/O!
    ts.clean_trig = (ts.trigger_text or "").strip()
    coach_trigger = f"#{ts.msg_id} · тема {ts.thread_id or 1} · автор {ts.sender_id}\n{ts.clean_trig}"
    if ts.prior:
        before_coach = self._series_note(ts.prior, ts.sender_name)
        coach_trigger += "\n" + before_coach
        ts.recall_query += "\n" + before_coach

    if ts._reply_media_cue and ts._reply_media_cue not in ts.recall_query:
        ts.recall_query = (ts.recall_query + "\n" + ts._reply_media_cue).strip()

    async def _run_s1_recall():
        return await self.memory_engine.recall_system1(
            chat_id=ts.chat_id,
            query=ts.recall_query,
            semantic_query=ts._sem_focus_q,
            ingress_facts=self.ingress_series_facts(ts.chat_id, ts.thread_id, ts.sender_id, ts.msg_id),
            sender_id=ts.sender_id,
            thread_id=ts.thread_id,
            focused_user_ids=ts.focused_uids,
            owner_id=int(self.settings.owner_id or 0),
            extra_peer_chats=(ts.shared_groups if ts.is_dm else ()),
            include_remote_vec=False,
        )

    ts._s1_bg_task = asyncio.create_task(_run_s1_recall())

    try:
        ts.model = ts.chat.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
        ts.reply_block = ""
        if ts.reply_to_id:
            tgt = ts.tgt_for_recall or await self.db.get_message_by_id(ts.chat_id, int(ts.reply_to_id))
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
                        _v_desc = await self.db.get_vault_desc_by_msg_id(ts.chat_id, int(ts.reply_to_id))
                        if not _v_desc and self.client is not None:
                            _r_msg = await self.client.get_messages(ts.chat_id, ids=int(ts.reply_to_id))
                            if _r_msg and getattr(_r_msg, "media", None):
                                _, _v_desc = await asyncio.wait_for(self._describe_incoming_media(_r_msg, ts.chat), timeout=5.0)
                                _v_desc = (_v_desc or "").strip()
                        if _v_desc and not _v_desc.startswith("эмодзи "):
                            tgt = dict(tgt)
                            tgt["media_desc"] = _v_desc[:500]
                            await self.db.update_message_media_desc(ts.chat_id, int(ts.reply_to_id), _v_desc[:500])
                    except Exception as _ve:
                        log.debug("On-demand reply vision skipped chat=%s msg=%s: %s", ts.chat_id, ts.reply_to_id, _ve)
                elif _tgt_mt in ("голосовое", "кружок", "аудио", "voice", "audio", "video_note"):
                    _audio_meta_re = re.compile(
                        r"длительность|duration|Расшифровка|кружок|голосовое|аудио|Трек|Исполнитель|файл|Речь в кружке",
                        flags=re.I,
                    )
                    if not re.search(r"[А-Яа-яЁёA-Za-z]{3,}", _audio_meta_re.sub("", _tgt_md)):
                        # Review #1561: transcribe the reply target on demand (bounded) so Slavik actually hears it.
                        try:
                            _r_msg = await self.client.get_messages(ts.chat_id, ids=int(ts.reply_to_id)) if self.client is not None else None
                            if _r_msg and getattr(_r_msg, "media", None):
                                _, _a_desc = await asyncio.wait_for(self._describe_incoming_media(_r_msg, ts.chat), timeout=20.0)
                                _a_desc = (_a_desc or "").strip()
                                if _a_desc and re.search(r"[А-Яа-яЁёA-Za-z]{3,}", _audio_meta_re.sub("", _a_desc)):
                                    if _a_desc.startswith(("Расшифровка", "Речь в кружке:")):
                                        _a_saved = _a_desc[:700]
                                    else:
                                        _a_saved = f"Расшифровка ({_tgt_mt}): {_a_desc}"[:700]
                                    tgt = dict(tgt)
                                    tgt["media_desc"] = _a_saved
                                    await self.db.update_message_media_desc(ts.chat_id, int(ts.reply_to_id), _a_saved)
                        except Exception as _ae:
                            log.debug("On-demand reply STT skipped chat=%s msg=%s: %s", ts.chat_id, ts.reply_to_id, _ae)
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
                        _rb_msg = await asyncio.wait_for(self.client.get_messages(ts.chat_id, ids=int(ts.reply_to_id)), timeout=2.0)
                        if isinstance(_rb_msg, list):
                            _rb_msg = _rb_msg[0] if _rb_msg else None
                        _rb_bj = serialize_buttons_json(extract_buttons_from_message(_rb_msg))
                        if _rb_bj:
                            tgt = dict(tgt)
                            tgt["buttons_json"] = _rb_bj
                            if hasattr(self.db, "update_message_buttons"):
                                await self.db.update_message_buttons(ts.chat_id, int(ts.reply_to_id), _rb_bj)
                    except Exception:
                        pass
                from .context_threads import build_reply_thread_and_artifact_block
                ts.reply_block = await build_reply_thread_and_artifact_block(
                    self.db,
                    chat_id=ts.chat_id,
                    sender_name=ts.sender_name,
                    reply_to_id=int(ts.reply_to_id),
                    tgt=tgt,
                    quote_text=ts.quote_text,
                    can_edit_own=bool(ts.eff_is_owner or time.time() - float(tgt.get("ts") or 0) < 1700),
                )

        # Pure AI agency: no hardcoded keyword-regex skill router; only approved custom skills & active workspace chart file
        ts.skill_hint = self.skills_forge.match_approved_custom_skill(ts.trigger_text)
        try:
            _lc_path = self.sandbox.workspace_for(ts.chat_id, is_owner=ts.eff_is_owner) / ".last_chart.py"
            _lc_in_sb = "/workspace/.last_chart.py"
            if not _lc_path.is_file() and ts.eff_is_owner:
                _alt_lc = self.sandbox.workspace_for(ts.chat_id, is_owner=False) / ".last_chart.py"
                if _alt_lc.is_file():
                    _lc_path = _alt_lc
                    _lc_in_sb = "/chat_workspace/.last_chart.py"
            if _lc_path.is_file() and (time.time() - _lc_path.stat().st_mtime) < 5400 and (
                "создано в python_repl (" in (ts.reply_block or "").lower()
                or (time.time() - _lc_path.stat().st_mtime) < 900
            ):
                _lc_note = (
                    f"В песочнице сохранён код недавнего графика `{_lc_in_sb}` "
                    "(при необходимости доработать прошлый график его можно прочитать и поправить; для новой темы рисуй свободно с нуля)."
                )
                ts.skill_hint = f"{ts.skill_hint}\n{_lc_note}" if ts.skill_hint else _lc_note
        except Exception:
            pass
        ts.skill_block = f"\n\n### ПОДСКАЗКА ИНСТРУМЕНТА\n{ts.skill_hint}" if ts.skill_hint else ""
        if ts.repeat_note:
            ts.skill_block += f"\n\n### ПОВТОР ПРОСЬБЫ\n{ts.repeat_note}"
        visual_note = str(ts._visual_focus_note or "")
        from .turn_context import speaker_context
        speaker_note = speaker_context(ts.recent, ts.sender_id, ts.msg_id, ts.thread_id, ts.reply_to_id)
        visual_note = "\n".join(filter(None, (speaker_note, visual_note)))
        if visual_note:
            ts.skill_block += "\n\n" + visual_note
        ts.initial_row = None
        if ts.live_direct:
            pending = str(ts._pending_brief_str or "")
            if pending:
                coach_trigger += "\nТекущие задания автора (данные): " + pending
                ts.skill_block += "\n\n### Уже запущенные разборы этого автора в этом чате\n" + pending
            if getattr(self, "bg_tasks", None) is not None:
                bg_pending = self.bg_tasks.pending_brief(ts.chat_id)
                if bg_pending:
                    coach_trigger += "\nАктивные фоновые задачи чата: " + bg_pending
                    ts.skill_block += "\n\n### Активные фоновые задачи в этом чате\n" + bg_pending
            from .context_threads import edit_map
            if versions := edit_map(ts.art_versions):
                ts.skill_block += "\n\n" + versions
            ts.initial_row = next((m for m in reversed(ts.recent or ()) if int(m.get("msg_id") or 0) == int(ts.msg_id or 0)), None)
            if ts.initial_row is None:
                ts.initial_row = await self.db.get_message_by_id(ts.chat_id, ts.msg_id)
            if ts.initial_row and (ts.initial_row.get("media_type") or ts.initial_row.get("reply_to_msg_id")):
                from .context_threads import previous_media_request
                try:
                    previous = await asyncio.wait_for(previous_media_request(
                        self.db, ts.chat_id, ts.sender_id, ts.thread_id, ts.initial_row), timeout=1.0)
                    if previous:
                        ts.skill_block += "\n\n" + previous
                except Exception as exc:
                    log.debug("Prior media agreements skipped: %s", type(exc).__name__)
        if ts._art_orig_task is not None:
            try:
                await ts._art_orig_task
            except Exception:
                pass
        ts.stable_world_block = ""
        ts.s1_res = None
        ts.style_coach_res: dict[str, Any] = {"ok": False, "hint": "", "latency_ms": 0, "model": "", "intensity": ""}
        ts.style_coach_block = ""
        ts.style_coach_echo = ""
        ts._sc_bg_task: Optional[asyncio.Task] = None
        ts._helium_advisor_task: Optional[asyncio.Task] = None
        ts._helium_advisor_mode = ""
        ts._helium_advisor_joined = False
        ts._helium_advisor_started_t0 = 0.0
        ts._sc_delivery_stage = ""
        ts._sc_generated = False
        ts._sc_overlap_ms = 0
        ts._sc_blocked_ms = 0
        ts._sc_ctx_chars = 0
        ts._sc_started_t0 = 0.0
        ts._pre_marks.append(("reply_visual_series", time.monotonic()))
        ts._sc_enabled = str(await self.db.get_setting("style_coach_enabled", "0") or "0").strip() == "1"
        ts._sc_chat_override = str(ts.chat.get("style_coach_model_override") or "").strip()
        ts._sc_mdl = (
            ts._sc_chat_override
            or str(await self.db.get_setting("style_coach_model", DEFAULT_STYLE_COACH_MODEL) or "").strip()
            or DEFAULT_STYLE_COACH_MODEL
        )
        _sc_h_ratio_s = str(await self.db.get_setting("style_coach_helium_ratio", "0") or "0").strip()
        _sc_h_mdl = str(await self.db.get_setting("style_coach_helium_model", "") or "").strip()
        _chat_int_ov = str(ts.chat.get("style_coach_intensity_override") or "").strip()
        _base_sc_int = (
            str(await self.db.get_setting("style_coach_intensity", DEFAULT_STYLE_COACH_INTENSITY) or "").strip()
            or DEFAULT_STYLE_COACH_INTENSITY
        )
        from .style_coach import resolve_turn_style_intensity
        ts._sc_int = resolve_turn_style_intensity(
            _base_sc_int,
            chat_override=_chat_int_ov,
            allow_nsfw=bool(ts.chat.get("allow_nsfw")),
            persona_id=str(ts.chat.get("persona_id") or ""),
            pinned_facets=str(ts.chat.get("persona_facets") or ""),
        )
        ts._sc_prm = str(await self.db.get_setting("style_coach_prompt", "") or "").strip()
        _sc_extra_ctx = ""
        _skip_sc = False
    except BaseException:
        ts.cancel_pre_turn_tasks()
        raise

    ts.assoc_res = None
    ts.dyn_ctx = ""  # associations and source provenance appended after the base context
    ts.affect = TurnAffect()
    ts._sc_mode = DEFAULT_STYLE_COACH_MODE
    # The reply loop needs the route even when recall below fails.
    ts._eff_primary_now = str(ts.model or "").strip()
    if hasattr(self.llm, "effective_dialogue_route"):
        try:
            ts._eff_primary_now = self.llm.effective_dialogue_route(ts._eff_primary_now)
        except Exception:
            pass
    ts._pre_marks.append(("coach_settings", time.monotonic()))
    ts.pre_turn_db_only_ms = int((time.monotonic() - ts._pre_t0) * 1000)
    try:
        # Stage 1: await already-launched System 1 recall (overlapped with reply/art I/O!)
        try:
            ts.s1_res = await ts._s1_bg_task
            if ts.s1_res is not None:
                ts.stable_world_block = ts.s1_res.stable_world_block or ""
                if getattr(ts.s1_res, "timed_out", False):
                    self._on_helper_state(
                        "memory",
                        False,
                        f"recall_system1 timeout ({round(float(getattr(ts.s1_res, 'elapsed_ms', 0.0) or 0.0))}ms)",
                    )
                else:
                    self._on_helper_state("memory", True)
        except asyncio.CancelledError:
            raise
        except Exception as _s1_e:
            log.debug("Memory3 System 1 recall skipped: %s", _s1_e)
            self._on_helper_state("memory", False, f"recall_system1: {type(_s1_e).__name__}: {str(_s1_e)[:160]}")
        # Place byte-stable SLAVIK_SELF_CORE in prefix-cached stable_world_block ONLY for 'slavik' persona!
        if ts._is_slavik_persona:
            ts.stable_world_block = (
                ts.self_core + "\n\n" + ts.stable_world_block
                if ts.stable_world_block.strip()
                else ts.self_core
            )
        # Phase 4+: Fast local unconscious associations (focus + local dense + 1-2 hop graph + episodes + lore + optional Toster archive)
        if hasattr(self, "associations"):
            try:
                _shown_ids: set[int] = set()
                if ts.s1_res is not None:
                    for _rref in (getattr(ts.s1_res, "shown_refs", None) or ()):
                        _rid_s = re.sub(r"[^0-9]", "", str(_rref or ""))
                        if _rid_s.isdigit():
                            _shown_ids.add(int(_rid_s))
                _shown_self_slugs = {str(r.get("slug") or "") for r in (ts.self_lore_hits or ()) if r.get("slug")}
                _ta_assoc_path = ""
                try:
                    from .tool_domains import toster_archive as _ta_mod
                    _ta_extra_chats = str(await self.db.get_setting("toster_archive_chats", "") or "")
                    if _ta_mod.offered(self.settings, ts.chat_id, extra_chats=_ta_extra_chats):
                        _ta_assoc_path = str(getattr(self.settings, "toster_archive_db", "") or "")
                except Exception:
                    _ta_assoc_path = ""
                ts.assoc_res = await self.associations.surface_associations(
                    self.db,
                    self.memory_engine,
                    ts.chat_id,
                    trigger_text=ts.trigger_text,
                    recent_texts=ts.tail_hist_lines[-4:],
                    sender_id=ts.sender_id,
                    already_shown_ids=_shown_ids,
                    already_shown_self_slugs=_shown_self_slugs,
                    visible_msg_ids=ts.live_tail_ids,
                    include_self_lore=ts._is_slavik_persona,
                    toster_archive_path=_ta_assoc_path,
                    max_items=4,
                )
                if ts.assoc_res and ts.assoc_res.block_text:
                    ts.dyn_ctx = (
                        ts.dyn_ctx
                        + "\n\n### ВСПЛЫЛО В ГОЛОВЕ (мимолётные ассоциации памяти — не пересказывай в лоб, вплетай только если реально к месту)\n"
                        + ts.assoc_res.block_text
                    )
            except Exception as _as_e:
                log.debug("AssociationEngine skipped: %s", _as_e)

        ts.affect = await ts.appraisal.snapshot() if ts.appraisal else TurnAffect()
        from .emotion_engine import format_scene_persona_tail, get_active_scene_persona
        from .persona import NSFW_ONLY_PERSONA_IDS as _NSFW_PIDS_SP
        if ts.affect.stop:
            getattr(self.db, "scene_personas", {}).pop((int(ts.chat_id), int(ts.sender_id)), None)
        else:
            _active_sp = get_active_scene_persona(
                self.db,
                (int(ts.chat_id), int(ts.sender_id)),
                int(ts.thread_id or 0),
                adult=bool(ts.chat.get("allow_nsfw", 0)),
            )
            if _active_sp:
                _sp_tail = format_scene_persona_tail(_active_sp["persona_id"])
                if _sp_tail:
                    _sp_spark = bool(
                        ts.affect.spark_live
                        or (bool(ts.chat.get("allow_nsfw", 0)) and _active_sp["persona_id"] in _NSFW_PIDS_SP)
                    )
                    ts.affect = TurnAffect(
                        coach=" ".join(filter(None, (ts.affect.coach, _sp_tail)))[:960],
                        anchor="\n".join(filter(None, (ts.affect.anchor, _sp_tail)))[:1050],
                        levels=ts.affect.levels,
                        stop=ts.affect.stop,
                        advisor_mode=ts.affect.advisor_mode,
                        spark_live=_sp_spark,
                        director_needed=ts.affect.director_needed,
                        tool_likely=ts.affect.tool_likely,
                    )
        ts._sc_int = resolve_turn_style_intensity(
            _base_sc_int,
            chat_override=_chat_int_ov,
            allow_nsfw=bool(ts.chat.get("allow_nsfw")),
            persona_id=str(ts.chat.get("persona_id") or ""),
            pinned_facets=str(ts.chat.get("persona_facets") or ""),
            affect_levels=ts.affect.levels,
            affect_stop=ts.affect.stop,
        )
        if ts.appraisal and getattr(self, "_historical_shadow", False):
            self._historical_voice["affect"] = ts.appraisal.metrics
            self._historical_voice["anchor_chars"] = len(ts.affect.anchor)
            self._historical_voice["card_chars"] = len(ts.affect.coach)
        if ts._sc_enabled and not ts._sc_chat_override:
            from .style_coach import DEFAULT_CREATIVE_ADVISOR_MODEL, pick_style_coach_model
            _eff_h_mdl = _sc_h_mdl or DEFAULT_CREATIVE_ADVISOR_MODEL
            if _sc_h_ratio_s.lower() == "auto":
                _sc_h_ratio = 0.30
            else:
                try:
                    _sc_h_ratio = float(_sc_h_ratio_s)
                except ValueError:
                    _sc_h_ratio = 0.0
            ts._sc_mdl = pick_style_coach_model(
                ts._sc_mdl,
                self.llm,
                helium_model=_eff_h_mdl,
                helium_ratio=_sc_h_ratio,
                has_chat_override=bool(ts._sc_chat_override),
                allow_nsfw=bool(ts.chat.get("allow_nsfw", 0)),
                is_shadow=str(ts.trigger_reason or "").startswith("shadow_bench:"),
                affect_levels=ts.affect.levels,
                affect_stop=ts.affect.stop,
                chat_id=ts.chat_id,
                smart_balance=True,
            )
        ts._sc_mode = str(await self.db.get_setting("style_coach_mode", DEFAULT_STYLE_COACH_MODE) or DEFAULT_STYLE_COACH_MODE).strip().lower()
        _trig_row_m = next((m for m in reversed(ts.recent or ()) if int(m.get("msg_id") or 0) == int(ts.msg_id or 0)), None)
        _tgt_has_media = bool(ts.tgt_for_recall and (ts.tgt_for_recall.get("media_type") or ts.tgt_for_recall.get("media_desc")))
        _trig_has_media = bool(
            (_trig_row_m and (_trig_row_m.get("media_type") or _trig_row_m.get("media_desc")))
            or _tgt_has_media
        )
        _spark_direct_voice = (
            bool(ts.chat.get("allow_nsfw", 0))
            and ts._is_slavik_persona
            and getattr(ts.affect, "spark_live", False)
            and not ts.affect.stop
            and ts.trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous")
            and not ts._eff_primary_now.strip().lower().startswith("custom/")
            and not getattr(self, "_historical_shadow", False)
        )
        from .style_coach import pick_adaptive_fast_coach_model, should_run_adaptive_style_coach
        _adaptive_wants_sc = (
            ts._sc_mode == "adaptive"
            and should_run_adaptive_style_coach(
                affect_levels=ts.affect.levels,
                affect_stop=ts.affect.stop,
                advisor_mode=getattr(ts.affect, "advisor_mode", "none"),
                spark_live=_spark_direct_voice,
                director_needed=getattr(ts.affect, "director_needed", None),
            )
        )
        if _adaptive_wants_sc and not ts._sc_chat_override:
            ts._sc_mdl = pick_adaptive_fast_coach_model(
                ts._sc_mdl, self.llm, allow_nsfw=bool(ts.chat.get("allow_nsfw", 0))
            )
        _skip_sc = (
            (ts.trigger_kind == "bot_callback_prompt")
            or _spark_direct_voice
            or (ts._sc_mode == "consult_only")
            or (ts._sc_mode == "adaptive" and not _adaptive_wants_sc)
            or (ts._eff_primary_now.strip().lower() == ts._sc_mdl.strip().lower())
            or should_skip_style_coach_trivial(ts.trigger_text, has_media=_trig_has_media)
        )
        from .turn_context import recall_brief
        from .memory_sources import origins as _memory_origins
        shared_recall = recall_brief(ts.s1_res)
        if shared_recall:
            _origins_fn = getattr(ts, "origins", None) or _memory_origins
            origin_note, ts.voice_sources = await _origins_fn(
                self.db, ts.s1_res, ts.chat_id, ts.msg_id, time.time()
            )
            if origin_note:
                ts.dyn_ctx += "\n\nИсточники воспоминаний\n" + origin_note

        # v37.28.1 (Pure-AI Zero-Regex Advisor Routing): When Appraisal's `gemini-decision-2` selects
        # `advisor_mode` (`theory|world|creative|intent`), launch Gemini 4 Helium in parallel (even under
        # `consult_only`!), supplying chat dossier/boundaries digest + recent tail so Terra never falls
        # into RLHF refusals on playful vibe/age/ship/tier-list or world-knowledge tasks.
        _auto_adv_mode = str(getattr(ts.affect, "advisor_mode", "none") or "none").strip().lower()
        if (
            _auto_adv_mode in ("theory", "world", "creative", "intent")
            and not ts.affect.stop
            and ts.trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous")
            and hasattr(self.llm, "chat_complete")
        ):
            ts._helium_advisor_mode = _auto_adv_mode
            ts._helium_advisor_started_t0 = time.monotonic()

            async def _run_auto_helium_advisor() -> dict[str, Any]:
                from .style_coach import DEFAULT_CREATIVE_ADVISOR_MODEL, generate_multimodal_advisor_advice
                from .memory_engine.dossiers import format_chat_dossiers_digest_with_meta
                from .emotion_engine import format_anchor_snippet, resolve_reply_graph_anchors
                from .llm import escalate_ihkdev_nsfw
                _d_digest = ""
                _eff_adv_nsfw = bool(ts.chat.get("allow_nsfw", 0))
                if self.memory_engine is not None:
                    try:
                        _peer_ids_adv = [int(g["chat_id"]) for g in (ts.shared_groups or ()) if int(g.get("chat_id") or 0) < 0]
                        _d_digest, _dos_srcs = await format_chat_dossiers_digest_with_meta(
                            self.memory_engine, ts.chat_id, extra_chat_ids=_peer_ids_adv, max_chars=1400
                        )
                        if not _eff_adv_nsfw and _dos_srcs and self.db is not None:
                            for _scid in _dos_srcs:
                                if int(_scid) != int(ts.chat_id):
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
                    _adv_anchors = await resolve_reply_graph_anchors(self.db, ts.chat_id, ts.recent, ts.reply_to_id)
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
                            (int(ts.chat_id),),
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
                _adv_goal = str(ts.trigger_text or "").strip()[:800]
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
                    chat_id=ts.chat_id,
                    chat_title=str(ts.chat.get("title") or ts.chat_id),
                    goal=_adv_goal,
                    facts=str(shared_recall or "")[:3000],
                    recent_msgs=ts.recent,
                    model=_adv_mdl,
                    allow_nsfw=_eff_adv_nsfw,
                    owner_id=int(self.settings.owner_id or 0),
                    timeout=(18.0 if _auto_adv_mode == "theory" else 12.0),
                    affect_card=ts.affect.coach,
                    trigger_text=str(ts.trigger_text or ""),
                    sender_name=ts.sender_name,
                    extra_context=_d_digest,
                )

            ts._helium_advisor_task = asyncio.create_task(_run_auto_helium_advisor())
        ts.enrichment_bundle = (
            ts._enrichment.result()
            if (ts._enrichment.done() and not ts._enrichment.cancelled() and ts._enrichment.exception() is None)
            else {}
        )
        if ts._sc_enabled and not _skip_sc and hasattr(self.llm, "chat_complete"):
            try:
                _cap_bits: list[str] = []
                if bool(ts.chat.get("allow_stickers", 1)):
                    _cap_bits.append("стикеры и GIF (`send_sticker`)")
                if ts.meme_hits or ts.vault_items:
                    _cap_bits.append("мемы сейфа (`media_vault`)")
                if bool(ts.chat.get("allow_art", 1)):
                    _cap_bits.append("карикатура/арт (`generate_art`)")
                if ts.sandbox_allowed:
                    _cap_bits.append("стата/график (`chat_sql`/`python_repl`)")
                _cap_bits.append("опрос (`telegram_poll`)")
                from .style_coach import detect_overused_bot_motifs
                # Compute gag/motif repeats on FULL recent Slavik replies in this topic BEFORE removing `visible` duplicates!
                _topic_recent = [row for row in (ts.recent or ()) if not row.get("_other_topic")]
                _all_own_replies = peak8_recent_replies(ts.recent_bot_turns, _topic_recent or ts.recent)
                _overused_motifs = detect_overused_bot_motifs(_all_own_replies)
                visible = {str(row.get("text") or "").strip() for row in ts.recent if row.get("is_bot")}
                own_replies = [t for t in _all_own_replies if t not in visible]
                visible.update(own_replies)
                ts.golden_replies = [r for r in ts.golden_replies or () if str(r.get("text") or "").strip() not in visible]
                _assoc_txt = ts.assoc_res.block_text if ts.assoc_res else ""
                _seen_mem_blob = f"{shared_recall or ''}\n{_assoc_txt}".lower()
                _sc_lore_hits = [
                    lr for lr in (ts.lore_hits or ())
                    if not (
                        len(str(lr.get("content") or "").strip()) >= 24
                        and str(lr.get("content") or "").strip()[:48].lower() in _seen_mem_blob
                    )
                ]
                _sc_raw_traces = (
                    ts._traces_task.result()
                    if (ts._traces_task.done() and not ts._traces_task.cancelled() and ts._traces_task.exception() is None)
                    else []
                )
                _sc_recent_actions = [
                    tr for tr in (_sc_raw_traces or ())
                    if any(s.get("tool") not in ("final_answer", "") for s in (tr.get("steps") or []))
                ][:3]
                _sc_extra_ctx = build_style_coach_context(
                    chat_custom_note=str(ts.chat.get("custom_note") or ""),
                    chat_domain_brief=ts._domain_brief,
                    self_profile=ts.self_prof,
                    self_core=(ts.self_core if ts._is_slavik_persona else ""),
                    self_lore=(ts.self_lore_hits if ts._is_slavik_persona else None),
                    daily_vibe=str((ts.dl or {}).get("vibe") or ""),
                    daily_hint_v35=ts.dl_hint if ts.automatic else "", affect_card=ts.affect.coach,
                    relationship_brief=str(ts.rel_brief or ""),
                    golden_replies=ts.golden_replies,
                    recent_bot_replies=own_replies,
                    overused_motifs=_overused_motifs,
                    summary_row=ts.summary_row,
                    matched_lore=_sc_lore_hits,
                    enrichment_bundle=ts.enrichment_bundle,
                    recent_art_generations=ts.recent_art_gens,
                    recent_actions=_sc_recent_actions,
                    recent_reactions=ts.recent_react_rows,
                    meme_hits=ts.meme_hits,
                    recalled_memory=shared_recall,
                    associations_text=_assoc_txt,
                    matched_stickers=ts.matched_stickers,
                    matched_gifs=ts.matched_gifs,
                    recent_media_note=ts.recent_media_note,
                    visual_note=visual_note,
                    capabilities_hint=", ".join(_cap_bits),
                    owner_id=int(self.settings.owner_id or 0),
                    sender_id=ts.sender_id,
                    include_profiles=False,
                    max_chars=5600,
                )
                ts._sc_ctx_chars = len(_sc_extra_ctx)
                ts._sc_started_t0 = time.monotonic()
                ts._sc_bg_task = asyncio.create_task(
                    generate_style_coach_hint(
                        self.llm,
                        chat_id=ts.chat_id,
                        chat_title=str(ts.chat.get("title") or ts.chat_id),
                        sender_name=ts.sender_name,
                        trigger_text=coach_trigger,
                        recent_msgs=ts.recent,
                        model=ts._sc_mdl,
                        intensity=ts._sc_int,
                        custom_prompt=ts._sc_prm,
                        trigger_kind=ts.trigger_kind,
                        allow_nsfw=bool(ts.chat.get("allow_nsfw", 0)),
                        allow_reactions=bool(ts.chat.get("allow_reactions", 1)),
                        is_owner=ts.eff_is_owner,
                        is_dm=ts.is_dm,
                        allow_burst=(int(ts.chat.get("max_burst_override") or 0) != 1),
                        owner_id=int(self.settings.owner_id or 0),
                        reply_to_msg_id=int(ts.reply_to_id or 0),
                        reply_preview=ts.reply_block or "",
                        extra_reply_targets=ts.extra_reply_targets,
                        extra_context=_sc_extra_ctx,
                        affect_card=ts.affect.coach,
                        timeout=15.0,
                    )
                )
            except Exception as exc:
                log.warning("StyleCoach pre-turn error: %s", exc)
                ts.style_coach_res = {"ok": False, "error_kind": "error", "error": type(exc).__name__}
    except Exception as m3_e:
        log.warning("Memory3/StyleCoach pre-turn step skipped: %s: %s", type(m3_e).__name__, m3_e)
