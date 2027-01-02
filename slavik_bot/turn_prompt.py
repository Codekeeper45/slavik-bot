"""Turn pipeline stage: turn_prompt (extracted from SlavikUserbot._generate_and_send_reply)."""
from __future__ import annotations

from .turn_state import TurnState
from .tg_base import (
    Any,
    DEFAULT_STYLE_COACH_INTENSITY,
    ToolContext,
    ToolExecutor,
    assemble_chat_messages,
    asyncio,
    attach_inline_images_to_messages,
    build_dynamic_context_block,
    emit_event,
    format_style_coach_tail_block,
    log,
    peak8_recent_replies,
    time,
)
from . import flight
from .style_coach import advice_can_arrive


async def run_turn_prompt(self, ts: TurnState) -> None:

    # These inputs are used by Terra alone. Preserve the original order of
    # dynamic blocks, including recall deduplication against the base context.
    _memory_tail = ts.dyn_ctx
    try:
        async def _load_topics():
            # Fetch cached supergroup forum topics (if this chat is a forum) so Slavik knows all sections upfront
            forum_topics: list[dict[str, Any]] = []
            if not ts.is_dm and int(ts.chat_id) < -1000000000000 and self.client is not None:
                try:
                    _cached_ft = ToolExecutor._topics_cache.get(int(ts.chat_id))
                    if _cached_ft is not None and (time.monotonic() - _cached_ft[0]) < 300.0:
                        forum_topics = list(_cached_ft[1])
                    else:
                        from telethon.tl.functions.messages import GetForumTopicsRequest
                        ent_f = await self.client.get_entity(ts.chat_id)
                        if getattr(ent_f, "forum", False) or ts.thread_id > 0:
                            ft_res = await self.client(
                                GetForumTopicsRequest(peer=ts.chat_id, offset_date=None, offset_id=0, offset_topic=0, limit=40)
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
                            ToolExecutor._topics_cache[int(ts.chat_id)] = (time.monotonic(), list(forum_topics))
                        else:
                            ToolExecutor._topics_cache[int(ts.chat_id)] = (time.monotonic(), [])
                except Exception:
                    forum_topics = []
            return forum_topics

        from .search_notebook import format_search_notebook_block, list_recent_findings
        from .solution_kb import card_query, format_solution_cards_block

        async def solutions():
            if hasattr(self.db, "search_solution_cards"):
                return await self.db.search_solution_cards(card_query(ts.trigger_text, ts.recent), chat_id=ts.chat_id, limit=3)
            return []

        auxiliary = asyncio.gather(
            asyncio.wait_for(_load_topics(), 3.0),
            list_recent_findings(self.db, ts.chat_id, max_age_sec=10800.0, limit=5),
            solutions(), return_exceptions=True)
        active_game, raw_traces, recent_music_tracks = await ts._terra_inputs
        ts.enrichment_bundle = await ts._enrichment
        ts.gather_slow_branches = {k: v for k, v in ts.gather_branch_ms.items() if v >= 5000}
        ts.gather_unavailable = {k: v for k, v in ts.gather_branch_status.items() if v != "ok"}
        if ts.gather_slow_branches or ts.gather_unavailable:
            emit_event(
                "gather_profile",
                chat_id=ts.chat_id,
                user_id=ts.sender_id,
                msg_id=ts.msg_id,
                turn_id=ts.turn_id,
                ms=max(ts.gather_branch_ms.values(), default=0),
                ok=not bool(ts.gather_unavailable),
                echo_info=False,
                data={
                    "branch_ms": ts.gather_branch_ms,
                    "slow_branches": ts.gather_slow_branches,
                    "unavailable": ts.gather_unavailable,
                },
            )
        active_art_jobs = self.art.get_active_jobs(ts.chat_id)
        recent_actions = [
            tr for tr in raw_traces
            if any(s.get("tool") not in ("final_answer", "") for s in (tr.get("steps") or []))
        ][:5]
        forum_topics, finds, cards = await auxiliary
        for key, value in (("forum_topics", forum_topics), ("search_notebook", finds), ("solutions", cards)):
            if isinstance(value, BaseException):
                ts.gather_unavailable[key] = type(value).__name__
        forum_topics = forum_topics if isinstance(forum_topics, list) else []
        _search_nb_blk = format_search_notebook_block(finds, max_chars=900) if isinstance(finds, list) else ""
        ts.dyn_ctx = build_dynamic_context_block(
            chat=ts.chat,
            owner_id=self.settings.owner_id,
            owner_username=self.settings.owner_username,
            sender_id=ts.sender_id,
            sender_name=ts.sender_name,
            sender_username=ts.sender_username,
            summary_row=ts.summary_row,
            matched_lore=ts.lore_hits,
            self_lore=(ts.self_lore_hits if ts._is_slavik_persona else None),
            include_self_core=False,
            vault_items=ts.vault_items,
            daily_life_hint=ts.dl_hint,
            active_game=active_game,
            meme_hits=ts.meme_hits,
            active_art_jobs=active_art_jobs,
            recent_actions=recent_actions,
            forum_topics=forum_topics,
            current_thread_id=ts.thread_id,
            sender_quota_hint=await self.quotas.format_compact_quota_hint(ts.chat_id, ts.sender_id),
            recent_bot_turns=ts.recent_bot_turns,
            sandbox_status=ts.sbx_status,
            self_profile=ts.self_prof,
            recent_art_generations=ts.recent_art_gens,
            recent_music_tracks=recent_music_tracks,
            recent_reactions=ts.recent_react_rows,
            matched_stickers=ts.matched_stickers,
            matched_gifs=ts.matched_gifs,
            sticker_packs_summary=ts.sticker_packs_summary,
            recent_media_note=ts.recent_media_note,
            enrichment_bundle=ts.enrichment_bundle,
            reply_to_msg_id=ts.reply_to_id,
            active_game_dm_brief=(
                self.games.format_dm_context_summary(active_game, ts.sender_id)
                if (ts.is_dm and active_game and hasattr(self.games, "format_dm_context_summary"))
                else ""
            ),
            search_notebook_block=_search_nb_blk,
            visible_msg_ids={int(m.get("msg_id") or 0) for m in (ts.recent or ()) if m.get("msg_id")},
            active_model=str(ts.model or ""),
            self_capabilities_note=await self._build_self_capabilities_fact(
                chat=ts.chat,
                sender_id=ts.sender_id,
                is_dm=ts.is_dm,
                is_owner=ts.eff_is_owner,
                sandbox_allowed=ts.sandbox_allowed,
                shared_groups=ts.shared_groups,
                consult_only_advisors=(ts._sc_enabled and ts._sc_mode in ("consult_only", "adaptive")),
            ),
        )
        if getattr(self, "ops", None) is not None:
            _ops_blk = self.ops.format_volatile_fact_block(ts.chat_id, exclude_kinds=("art",))
            if _ops_blk:
                ts.dyn_ctx = (ts.dyn_ctx + "\n\n" + _ops_blk).strip()
        if ts._is_slavik_persona and not getattr(self, "_historical_shadow", False):
            from .emotion_engine import format_volatile_state_fact, get_active_scene_persona
            _cur_sp_fact = (
                get_active_scene_persona(
                    self.db, (int(ts.chat_id), int(ts.sender_id)), int(ts.thread_id or 0), adult=bool(ts.chat.get("allow_nsfw", 0))
                )
                if int(ts.sender_id or 0) > 0
                else None
            )
            _st_fact_line = format_volatile_state_fact(
                ts.affect,
                scene_persona=_cur_sp_fact,
                pins=getattr(ts.appraisal, "pins", ()) if ts.appraisal else (),
                affinities=getattr(ts.appraisal, "affinities", ()) if ts.appraisal else (),
                adult=bool(ts.chat.get("allow_nsfw", 0)),
            )
            if _st_fact_line:
                ts.dyn_ctx = (ts.dyn_ctx + "\n\n" + _st_fact_line).strip()
        ts._pre_marks.append(("context", time.monotonic()))
        ts.pre_steps_ms = {name: int((t - ts._pre_marks[i - 1][1]) * 1000) for i, (name, t) in enumerate(ts._pre_marks) if i}

        if ts.s1_res is not None:
            if ts.s1_res.rendered_dynamic_block:
                from .context_threads import dedup_dynamic_blocks
                _dedup_s1 = dedup_dynamic_blocks(ts.dyn_ctx, ts.s1_res.rendered_dynamic_block)
                if _dedup_s1:
                    ts.dyn_ctx = ts.dyn_ctx + "\n\n" + _dedup_s1
            # v37.18 (r27_5): Merge parallel-warmed remote semantic recall outside recall_system1 SLA
            if ts._vec_warm_task is not None and hasattr(self.memory_engine, "supplement_vec_semantic_for_s1"):
                _s1_tr_w = ts.s1_res.trace if isinstance(ts.s1_res.trace, dict) else {}
                _vec_st_w = _s1_tr_w.get("vec_sem_stats") if isinstance(_s1_tr_w.get("vec_sem_stats"), dict) else {}
                if _vec_st_w.get("skipped_reason") == "deferred_async" and int(_s1_tr_w.get("strong_s1_hits") or 0) < 2:
                    try:
                        await asyncio.wait_for(asyncio.shield(ts._vec_warm_task), timeout=0.35)
                        _sem_blk, _sem_ids = await self.memory_engine.supplement_vec_semantic_for_s1(
                            ts.s1_res, semantic_query=ts._sem_focus_q, timeout_sec=0.25
                        )
                        if _sem_blk:
                            ts.dyn_ctx = ts.dyn_ctx + "\n\n" + _sem_blk
                            for _sid_m in _sem_ids:
                                _ref_m = f"M-{_sid_m}"
                                if _ref_m not in ts.s1_res.shown_refs:
                                    ts.s1_res.shown_refs.append(_ref_m)
                    except Exception:
                        pass
        if ts._vec_warm_task is not None and not ts._vec_warm_task.done():
            ts._vec_warm_task.cancel()
        # v31: Practical Solution Cards (verified non-obvious workarounds + outdated warnings)
        _sol_block = ""
        try:
            if isinstance(cards, list):
                _sol_block = format_solution_cards_block(cards, max_chars=950)
                if _sol_block:
                    ts.dyn_ctx = (
                        ts.dyn_ctx
                        + "\n\n### ОБЩАЯ БАЗА ЗНАНИЙ И РАБОЧИХ РЕЦЕПТОВ (используй как свои знания; НИКОГДА не пересказывай чужие переписки и не упоминай другие чаты или участников)\n"
                        + _sol_block
                    )
        except Exception as _sol_e:
            log.debug("Solution cards lookup skipped: %s", _sol_e)
        # Marinara v35.4: Day -> Week arcs (4 AM rollover, open key_details) & privacy-scoped Owner-DM Awareness
        try:
            from .marinara_craft import build_safe_cross_chat_awareness, format_day_week_memory_block
            _dw_blk = await format_day_week_memory_block(self.db, ts.chat_id, max_chars=680)
            if _dw_blk:
                ts.dyn_ctx = ts.dyn_ctx + "\n\n" + _dw_blk
            if ts.is_dm and ts.eff_is_owner and not getattr(self, "_historical_shadow", False):
                _aw_blk = await build_safe_cross_chat_awareness(
                    self.db, ts.chat_id, ts.trigger_text, is_owner_dm=True, max_chars=900
                )
                if _aw_blk:
                    ts.dyn_ctx = ts.dyn_ctx + "\n\n" + _aw_blk
        except Exception as _mc_e:
            log.debug("Marinara context blocks skipped: %s", _mc_e)
        ts.dyn_ctx += _memory_tail
        try:
            from .commands import looks_like_commands_question, render_commands_for_agent
            if looks_like_commands_question(ts.trigger_text):
                ts.dyn_ctx = ts.dyn_ctx + "\n\n" + render_commands_for_agent(ts.chat, is_owner=ts.eff_is_owner, is_dm=ts.is_dm)
        except Exception:
            pass
        if ts._sc_bg_task is not None:
            ts._sc_overlap_ms = int((time.monotonic() - ts._sc_started_t0) * 1000)
            _sc_wait_t0 = time.monotonic()
            try:
                # Tool turns take the advice at the next step for free. Talk waits only for advice that can arrive:
                # 29.12-01.01 1.8 s were spent on each of 34 turns for 4 delivered hints.
                if ts._sc_mode == "adaptive":
                    _sc_sync_cap, _sc_total_cap = 1.8, 3.2
                    if getattr(ts.affect, "tool_likely", False) or not advice_can_arrive(
                        self.llm, ts._sc_mdl, elapsed_s=_sc_wait_t0 - ts._sc_started_t0, wait_s=_sc_sync_cap,
                    ):
                        _sc_sync_cap = 0.0
                else:
                    _sc_sync_cap, _sc_total_cap = 2.8, 4.6
                remaining = min(_sc_sync_cap, max(0.0, _sc_total_cap - (time.monotonic() - ts._sc_started_t0)))
                if remaining > 0.0 or ts._sc_bg_task.done():
                    ts.style_coach_res = await asyncio.wait_for(asyncio.shield(ts._sc_bg_task), timeout=max(0.01, remaining))
            except asyncio.TimeoutError:
                pass
            except Exception as exc:
                ts.style_coach_res = {"ok": False, "error_kind": "error", "error": type(exc).__name__}
            finally:
                ts._sc_blocked_ms = int((time.monotonic() - _sc_wait_t0) * 1000)
            if ts.style_coach_res.get("ok") and ts.style_coach_res.get("silent_recommend") and ts.trigger_kind == "context_ai" and not str(ts.trigger_reason or "").startswith("context_ai:addressed("):
                ts._sc_generated = True
                ts.style_coach_block = (
                    "### Совет по подаче\n"
                    "Момент проходной или чужой диалог 1-на-1, лезть с текстом сюда лишне — "
                    "лучше промолчи (`[SILENT]`) или ограничься одной подходящей реакцией (`react_to_message`) без текста."
                )
            elif ts.style_coach_res.get("ok") and ts.style_coach_res.get("hint"):
                ts._sc_generated = True
                _sc_hint_txt = str(ts.style_coach_res["hint"])
                _sc_eff_int = str(ts.style_coach_res.get("intensity") or DEFAULT_STYLE_COACH_INTENSITY)
                ts.style_coach_block = format_style_coach_tail_block(
                    _sc_hint_txt, intensity=_sc_eff_int, allow_nsfw=bool(ts.chat.get("allow_nsfw", 0)),
                    is_dm=ts.is_dm, allow_burst=(int(ts.chat.get("max_burst_override") or 0) != 1),
                )
                if getattr(self, "_historical_shadow", False) and getattr(self, "_shadow_compact", False):
                    ts.style_coach_block = "### Совет по подаче (не цитируй, решение твоё)\n" + _sc_hint_txt
                ts.style_coach_echo = ts.echo_for_turn(_sc_hint_txt, intensity=_sc_eff_int)
        if ts._helium_advisor_task is not None:
            _skip_sync_helium = bool(getattr(ts.affect, "tool_likely", False)) and not ts._helium_advisor_task.done()
            if not _skip_sync_helium:
                try:
                    _h_total_wait = 11.5 if ts._helium_advisor_mode == "theory" else 7.5
                    _h_sync_cap = 10.5 if ts._helium_advisor_mode == "theory" else 6.5
                    _h_rem = (
                        0.05
                        if ts._helium_advisor_task.done()
                        else min(_h_sync_cap, max(1.0, _h_total_wait - (time.monotonic() - ts._helium_advisor_started_t0)))
                    )
                    _h_res = await asyncio.wait_for(asyncio.shield(ts._helium_advisor_task), timeout=_h_rem)
                    if isinstance(_h_res, dict) and _h_res.get("ok") and str(_h_res.get("idea") or "").strip():
                        ts._helium_advisor_joined = True
                        _h_mdl_s1 = str(_h_res.get("model") or "советник").strip()
                        _h_lim_s1 = 3200 if ts._helium_advisor_mode == "theory" else 1800
                        _h_blk = (
                            f"### МНЕНИЕ СОВЕТНИКА ({_h_mdl_s1}, режим: {ts._helium_advisor_mode}; "
                            "сырьё и смелый угол зрения — проверка фактов, инструменты и финальное решение за тобой)\n"
                            + str(_h_res["idea"]).strip()[:_h_lim_s1]
                        )
                        ts.style_coach_block = "\n\n".join(filter(None, (ts.style_coach_block, _h_blk)))
                        emit_event(
                            "helium_auto_advisor",
                            chat_id=ts.chat_id,
                            user_id=ts.sender_id,
                            msg_id=ts.msg_id,
                            turn_id=ts.turn_id,
                            ms=int(_h_res.get("latency_ms") or 0),
                            ok=True,
                            echo_info=False,
                            data={"mode": ts._helium_advisor_mode, "model": str(_h_res.get("model") or ""), "stage": "step1"},
                        )
                except asyncio.TimeoutError:
                    pass
                except Exception as _he:
                    log.debug("Auto Helium advisor skipped: %s", _he)
    except BaseException:
        ts.cancel_pre_turn_tasks()
        raise

    # Decision 2A (v37.18 + v38.4 + v38.5): Compact voice anchor in volatile_tail when no pre-turn coach hint ran
    # (consult_only or adaptive routine turns; 0 LLM calls, 100% KV-cache safe), plus topic-filtered repeated-motif fact.
    ts._voice_anchor_injected = False
    ts._overused_motifs_turn: list[tuple[str, int]] = []
    if (
        ts._is_slavik_persona
        and ts._sc_enabled
        and ts._sc_mode in ("consult_only", "adaptive")
        and not ts._sc_generated
        and not ts.affect.stop
        and not getattr(self, "_historical_shadow", False)
    ):
        from .style_coach import CONSULT_ONLY_VOICE_ANCHOR, detect_overused_bot_motifs as _detect_overused_motifs
        ts.style_coach_block = "\n\n".join(filter(None, (CONSULT_ONLY_VOICE_ANCHOR, ts.style_coach_block)))
        ts._voice_anchor_injected = True
        try:
            _topic_recent_anchor = [row for row in (ts.recent or ()) if not row.get("_other_topic")]
            _overused_direct = _detect_overused_motifs(peak8_recent_replies(ts.recent_bot_turns, _topic_recent_anchor or ts.recent))
            if _overused_direct:
                ts._overused_motifs_turn = list(_overused_direct[:5])
                _motif_fact = (
                    "[Факт по твоим последним репликам в этом чате — уже повторялось: "
                    + ", ".join(f"«{w}» ({c}×)" for w, c in ts._overused_motifs_turn)
                    + "]"
                )
                ts.style_coach_block = "\n\n".join(filter(None, (ts.style_coach_block, _motif_fact)))
                emit_event(
                    "overused_motifs",
                    chat_id=ts.chat_id,
                    user_id=ts.sender_id,
                    msg_id=ts.msg_id,
                    turn_id=ts.turn_id,
                    ok=True,
                    echo_info=False,
                    data={"motifs": [[w, c] for w, c in ts._overused_motifs_turn]},
                )
        except Exception:
            pass

    # Manual pins remain effective even in coach-only mode with SKIP_COACH (never re-inject on stop/crisis).
    if ts._is_slavik_persona and ts.chat.get("persona_facets") and not ts.affect.stop:
        if not ts.appraisal:
            from .personality_facets import normalize_facet_list
            _allow_nsfw_pin = bool(ts.chat.get("allow_nsfw", 0))
            pinned = format_style_coach_tail_block(
                "",
                pinned_facets=normalize_facet_list(ts.chat["persona_facets"], allow_nsfw=_allow_nsfw_pin),
                allow_nsfw=_allow_nsfw_pin,
            )
            if pinned:
                ts.style_coach_block = "\n\n".join(filter(None, (ts.style_coach_block, pinned)))
        elif ts.mode == "coach" and not ts._sc_generated and ts.appraisal.pins and ts.affect.coach:
            ts.style_coach_block = "\n\n".join(filter(None, (ts.style_coach_block, ts.affect.coach[:240])))
    _trig_row_ts = 0.0
    for _rm_q in (ts.recent or ()):
        if int(_rm_q.get("msg_id") or 0) == int(ts.msg_id or 0) and float(_rm_q.get("ts") or 0.0) > 0:
            _trig_row_ts = float(_rm_q["ts"])
            break
    ts._trigger_eval_ms = (
        max(0, int((ts.trigger_completed_mono - ts.event_received_mono) * 1000))
        if (ts.event_received_mono > 0 and ts.trigger_completed_mono >= ts.event_received_mono)
        else 0
    )
    ts._lock_wait_ms = (
        max(0, int((ts.chat_lock_acquired_mono - ts.trigger_completed_mono) * 1000))
        if (ts.trigger_completed_mono > 0 and ts.chat_lock_acquired_mono >= ts.trigger_completed_mono)
        else 0
    )
    if ts.chat_lock_acquired_mono > 0 and ts.trigger_completed_mono > 0:
        ts._queue_wait_ms = ts._lock_wait_ms
    else:
        # Fallback when invoked outside handle_message: subtract pre-turn work so we never double-count it.
        _wall_since_trig = max(0, int((time.time() - _trig_row_ts) * 1000)) if _trig_row_ts > 0 and not getattr(self, "_historical_shadow", False) else 0
        ts._queue_wait_ms = max(0, _wall_since_trig - max(0, ts.pre_turn_db_only_ms))
    if ts._queue_wait_ms > 600_000:
        ts._queue_wait_ms = 0
    from .memory_engine.operational_skills import render as render_routes
    skill_routes = await self.memory_engine.skill_resolver.resolve(ts.chat_id, ts.sender_id, topic_id=ts.thread_id or 0)
    from .work_projection import load_work_state, render_work_facts
    work_state = await load_work_state(self.db, ts)
    dm_msgs_since_proposal: dict[int, int] = {}
    if ts.is_dm and int(ts.msg_id or 0) > 0 and getattr(self.db, "ro_conn", None) is not None:
        for _p in work_state.plans.values():
            _pmid = int(_p.get("proposal_msg_id") or 0)
            if _p.get("state") == "awaiting_confirmation" and _pmid > 0 and _pmid < int(ts.msg_id):
                try:
                    _row = await (await self.db.ro_conn.execute(
                        "SELECT COUNT(*) FROM messages WHERE chat_id=? AND msg_id>? AND msg_id<?",
                        (int(ts.chat_id), _pmid, int(ts.msg_id)),
                    )).fetchone()
                    dm_msgs_since_proposal[_pmid] = int(_row[0] if _row else 0)
                except Exception:
                    pass
    work_facts = render_work_facts(work_state, work_state.scope, reply_to_id=ts.reply_to_id)
    if work_facts:
        ts.dyn_ctx += "\n\n" + work_facts
    assembled = assemble_chat_messages(
        static_sys=ts.static_sys,
        dyn_ctx=ts.dyn_ctx,
        recent_msgs=ts.recent,
        sender_name=ts.sender_name,
        msg_id=ts.msg_id,
        trigger_text=ts.trigger_text,
        reply_block=ts.reply_block,
        skill_block=ts.skill_block,
        owner_id=int(self.settings.owner_id or 0),
        extra_reply_targets=ts.extra_reply_targets,
        char_budget=int((ts.win_meta or {}).get("char_budget") or self.settings.live_context_char_budget),
        tail_count=len(ts.recent) if ts.win_meta else 50,
        stable_world_block=ts.stable_world_block,
        window_meta=ts.win_meta,
        pure_dialogue_window=bool(ts.win_meta),
        trigger_kind=ts.trigger_kind,
        trigger_reason=ts.trigger_reason,
        style_coach_block=ts.style_coach_block, affect_anchor=ts.affect.anchor,
        continuity_block=ts.s1_res.render_continuity() if ts.s1_res else "",
        skill_routes=render_routes(skill_routes),
        forwarded=ts.forwarded,
        queue_wait_ms=ts._queue_wait_ms,
    )
    ts.messages = assembled.messages
    ts.inline_images: list[dict[str, Any]] = []
    if ts._native_vis_task is not None:
        try:
            ts.inline_images = list(await asyncio.wait_for(ts._native_vis_task, timeout=1.5) or [])
        except Exception:
            if not ts._native_vis_task.done():
                ts._native_vis_task.cancel()
            ts.inline_images = []
    if ts.inline_images:
        ts.messages = attach_inline_images_to_messages(ts.messages, ts.inline_images)
    flight.record("context", dict(tail=sorted(assembled.tail_ids),
            candidates=[m.get("msg_id") for m in ts.recent], prefix=assembled.prefix_hash,
            dynamic=assembled.dynamic_hash, memory=list(getattr(ts.s1_res,"shown_refs",()) or ()),
            inline_images=[int(x.get("msg_id") or 0) for x in ts.inline_images],
            coach=ts.style_coach_block, voice_profile="peak8" if not ts.automatic else ts.mode), sources=[m.get("msg_id") for m in ts.recent] + ts.voice_sources)
    ts.series_rows: list[dict[str, Any]] = []
    if ts.trigger_kind in ("direct", "context_ai") and not str(ts.trigger_reason or "").startswith("shadow_bench:"):
        try:
            ts.series_rows = await self._series_followups(ts.chat_id, ts.sender_id, ts.msg_id, ts.thread_id)
        except Exception as _ser_e:
            log.debug("series lookup skipped chat=%s msg=%s: %s", ts.chat_id, ts.msg_id, _ser_e)
            ts.series_rows = []
    ts.series_ids = [int(r["msg_id"]) for r in ts.series_rows]
    _text_series_ids = [int(r["msg_id"]) for r in ts.series_rows if str(r.get("text") or "").strip()]
    ts.reply_anchor = _text_series_ids[-1] if _text_series_ids else int(ts.msg_id)
    if ts.series_rows:
        _ser_note = self._series_note(ts.series_rows, ts.sender_name)
        if ts.messages and ts.messages[-1].get("role") == "user" and isinstance(ts.messages[-1].get("content"), str):
            ts.messages[-1] = {**ts.messages[-1], "content": ts.messages[-1]["content"] + "\n\n" + _ser_note}
        elif ts.messages and ts.messages[-1].get("role") == "user" and isinstance(ts.messages[-1].get("content"), list):
            ts.messages[-1] = {**ts.messages[-1], "content": list(ts.messages[-1]["content"]) + [{"type": "text", "text": _ser_note}]}
        else:
            ts.messages.append({"role": "user", "content": _ser_note})
        self._cover_series(ts.chat_id, ts.series_ids, ts.turn_id)
        emit_event("series_joined", chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=ts.msg_id, turn_id=ts.turn_id,
                   data={"msg_ids": ts.series_ids, "reply_to": ts.reply_anchor})
    ts.base_messages = list(ts.messages)

    from .tool_domains.work_plan import configured_effort
    ts.effort = await configured_effort(self.db, self.settings, ts.chat)
    ts.temp = float(ts.persona["temperature"]) if ts.persona.get("temperature") is not None else 0.85

    emit_event(
        "turn_start",
        chat_id=ts.chat_id,
        user_id=ts.sender_id,
        msg_id=ts.msg_id,
        turn_id=ts.turn_id,
        state={
            "model": ts.model,
            "persona": ts.persona.get("id") or "slavik",
            "trigger_kind": ts.trigger_kind,
            "trigger_reason": ts.trigger_reason,
            "decision_score": ts.decision_score,
            "is_owner": ts.eff_is_owner,
            "is_dm": ts.is_dm,
            "thread_id": ts.thread_id,
            "allow_tg_links": bool(ts.chat.get("allow_tg_links", 1)),
            "allow_nsfw": bool(ts.chat.get("allow_nsfw", 0)),
            "allow_art": bool(ts.chat.get("allow_art", 1)),
            "allow_voice": bool(ts.chat.get("allow_voice", 1)),
            "active_game": (active_game.get("game_type") if isinstance(active_game, dict) else ""),
            "recent_msgs": len(ts.recent),
        },
        data={"sender": ts.sender_name[:50], "trigger": ts.clean_trig[:220], "skill_hint": bool(ts.skill_hint)},
    )
    _win_snap = (
        {k: v for k, v in ts.win_meta.items() if k != "messages"}
        if isinstance(ts.win_meta, dict)
        else None
    )
    emit_event(
        "turn_context_snapshot",
        chat_id=ts.chat_id,
        user_id=ts.sender_id,
        msg_id=ts.msg_id,
        turn_id=ts.turn_id,
        ok=True,
        echo_info=False,
        max_str=2500,
        data={
            "trigger_kind": ts.trigger_kind,
            "trigger_reason": ts.trigger_reason,
            "decision_score": ts.decision_score,
            "decision_log_id": ts.decision_log_id,
            "prefix_hash": assembled.prefix_hash,
            "dynamic_hash": assembled.dynamic_hash,
            "messages_count": len(ts.messages),
            "static_sys_chars": len(ts.static_sys),
            "stable_world_chars": len(ts.stable_world_block),
            "dyn_ctx_chars": len(ts.dyn_ctx),
            "window_meta": _win_snap,
            "focused_uids": ts.focused_uids[:10],
            "recalled_fact_ids": [int(x["id"]) for x in (getattr(ts.s1_res, "facts_situations", None) or [])],
            "portrait_uids": [int(p["user_id"]) for p in (getattr(ts.s1_res, "portraits", None) or [])],
            "open_loop_ids": [int(o["id"]) for o in (getattr(ts.s1_res, "open_loops", None) or [])],
            "graph_pointer_ids": [int(g["id"]) for g in (getattr(ts.s1_res, "graph_pointers", None) or [])],
            "lore_count": len(ts.lore_hits),
            "self_lore": [str(r.get("slug") or "") for r in ts.self_lore_hits],
            "vault_count": len(ts.vault_items),
            "meme_hits_count": len(ts.meme_hits),
            "reply_to_id": ts.reply_to_id,
            "has_skill_block": bool(ts.skill_block),
            "allow_nsfw": bool(ts.chat.get("allow_nsfw", 0)),
        },
    )

    from .multimodal_turn import MultimodalTurn, ObservationStore
    from .llm import _model_supports_inline_images
    ts.turn = MultimodalTurn(ObservationStore())
    ts.tctx = ToolContext(
        observation_store=ts.turn.store,
        is_shadow=ts.shadow_turn,
        skill_routes=skill_routes,
        affect_card=ts.affect.coach,
        affect_pins=tuple(ts.appraisal.pins) if ts.appraisal else (),
        appraisal_stop=bool(ts.affect.stop),
        turn_advisor_mode=str(getattr(ts.affect, "advisor_mode", "none") or ts._helium_advisor_mode or "none"),
        work_state=work_state, turn_effort=ts.effort, dm_msgs_since_proposal=dm_msgs_since_proposal,
        pending_advisor_task=(None if ts._helium_advisor_joined else ts._helium_advisor_task),
        pending_advisor_mode=str(ts._helium_advisor_mode or "none"),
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
        chat=ts.chat,
        chat_id=ts.chat_id,
        msg_id=ts.msg_id,
        sender_id=ts.sender_id,
        sender_name=ts.sender_name,
        sender_username=ts.sender_username,
        is_dm=ts.is_dm,
        media_gate=self.media_gate,
        vec_mem=self.vec_mem,
        memory_engine=self.memory_engine,
        ref_engine=self.ref_engine,
        games=self.games,
        skills_forge=self.skills_forge,
        sticker_pack=self.sticker_pack,
        stream_moments=getattr(self, "stream_moments", None),
        music=getattr(self, "music", None),
        browser_agent=getattr(self, "browser_agent", None),
        owner_alert_fn=self._send_owner_alert,
        on_write_forbidden=lambda exc: self._handle_chat_access_error(ts.chat_id, str(ts.chat.get("title") or ts.chat_id), exc),
        thread_id=ts.thread_id,
        reply_to_id=ts.reply_to_id,
        trigger_text=ts.trigger_text,
        persona=ts.persona,
        turn_id=ts.turn_id,
        trigger_kind=ts.trigger_kind,
        is_owner_verified=ts.eff_is_owner,
        shared_groups=ts.shared_groups,
        ops=getattr(self, "ops", None),
        live_bg_tasks=self._bg_tasks,
    )
    from .turn_context import DELIVERY, TurnUpdates
    from .analysis_jobs import JOB
    from .background_tasks import TOOL_SCHEMA as BG_TASK_SCHEMA
    ts.bg_live = bool(
        ts.live_direct
        and not str(ts.trigger_reason or "").startswith("shadow_bench:")
        and not getattr(self, "_historical_shadow", False)
    )
    if ts.live_direct:
        ts.tctx.jobs_enabled = True
        ts.tctx.updates = TurnUpdates(ts.msg_id, set(ts.series_ids), original=(ts.initial_row or {}).get("text"))
        if ts.series_rows:
            ts.tctx.trigger_text += "\n" + _ser_note
        await ts.tctx.updates.poll(ts.tctx)
    if ts.bg_live and getattr(self, "bg_tasks", None) is not None:
        ts.tctx.bg_tasks_enabled = True
        ts.tctx.bg_tasks = self.bg_tasks
        ts.tctx.project_origins = tuple((ts.chat_id, mid, 0) for mid in dict.fromkeys(
            [ts.msg_id, ts.reply_to_id, *ts.voice_sources, *ts.series_ids]) if mid)
        ts.tctx.project_subjects = tuple({m.get("subject_user_id") for m in
            getattr(ts.s1_res, "facts_situations", ()) if m.get("subject_user_id")
            and not m.get("is_federated") and f"M-{m['id']}" in ts.s1_res.shown_refs})
        _snap_lines: list[str] = []
        if ts.reply_block:
            _snap_lines.append(f"Ответ на сообщение:\n{ts.reply_block[:800]}")
        for ts._rm in (ts.recent or [])[-16:]:
            _rm_id = int(ts._rm.get("msg_id") or 0)
            _rm_who = str(ts._rm.get("sender_name") or ("Славик" if ts._rm.get("is_bot") else "?"))
            _rm_med = f" [{ts._rm['media_type']}]" if ts._rm.get("media_type") else ""
            _rm_txt = str(ts._rm.get("text") or ts._rm.get("media_desc") or "").replace("\n", " ").strip()[:240]
            _snap_lines.append(f"#{_rm_id} {_rm_who}{_rm_med}: {_rm_txt}")
        ts.tctx.bg_recent_snapshot = "\n".join(_snap_lines)
        try:
            from .emotion_engine import format_anchor_snippet, resolve_reply_graph_anchors
            _bg_anchors = await resolve_reply_graph_anchors(self.db, ts.chat_id, ts.recent, ts.reply_to_id)
            ts.tctx.bg_reply_anchors = [format_anchor_snippet(a, max_chars=900) for a in _bg_anchors[:3]]
        except Exception:
            ts.tctx.bg_reply_anchors = []
    ts.tctx.ledger.turn_id = ts.turn_id
    ts.tctx.ledger.turn_started_mono = ts._pre_t0
    ts.tctx.ledger.prefix_hash = assembled.prefix_hash
    ts.tctx.ledger.dynamic_hash = assembled.dynamic_hash
    for _sref in (getattr(ts.s1_res, "shown_refs", None) or ()):
        ts.tctx.ledger.prompt_shown_refs.add(str(_sref))
    ts.executor = ToolExecutor(ts.tctx)
