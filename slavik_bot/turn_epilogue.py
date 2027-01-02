"""Turn pipeline stage: turn_epilogue (extracted from SlavikUserbot._generate_and_send_reply)."""
from __future__ import annotations

from .turn_state import TurnState
from .tg_base import (
    Any,
    emit_event,
    estimate_usage_cost,
    evaluate_turn_anomalies,
    get_bot_version,
    log,
    re,
    time,
)
from . import flight


async def bind_work_proposals(ts):
    from .work_state import WorkScope
    from .work_store import WorkStore

    ctx = ts.tctx
    work = getattr(ctx, "work_state", None)
    if not work or not work.proposals or work.scope != WorkScope.of(ctx):
        return
    mid = 0
    if int(ts.delivery_thread or 0) == work.scope.topic_id:
        mid = next((int(r["msg_id"]) for r in reversed(ts.sent_receipts) if int(r.get("msg_id") or 0) > 0), 0)
    if not mid:
        for candidate in reversed(ctx.sent_msg_ids_in_turn):
            if candidate > 0:
                msg = await ctx.db.get_message_by_id(ctx.chat_id, candidate)
                if msg and msg.get("is_bot") and int(msg.get("thread_id") or 0) == work.scope.topic_id:
                    mid = candidate
                    break
    if mid:
        store = WorkStore(ctx.db, work.scope)
        for pid, revision in work.proposals.items():
            await store.bind_proposal(pid, revision, mid)


async def run_turn_epilogue(self, ts: TurnState) -> None:

    # v6.0 Verified-Use Feedback & Phase 4 Association Cooldown (strictly AFTER delivery!)
    verified_ids: dict[int, str] = {}
    if ts.sent_receipts or ts.tctx.sent_media_in_turn or ts.tctx.replied_in_turn:
        if hasattr(self, "associations") and not str(ts.trigger_reason or "").startswith("shadow_bench:"):
            try:
                _delivered_agg = "\n".join(
                    str(rc.get("clean_text") or rc.get("text") or "") for rc in (ts.sent_receipts or ())
                ).strip() or (ts.final_text or "")
                self.associations.mark_used(
                    ts.chat_id,
                    ts.assoc_res,
                    self_lore_hits=(ts.self_lore_hits if ts._is_slavik_persona else None),
                    delivered_text=_delivered_agg,
                    opened_refs=list(getattr(ts.tctx.ledger, "read_refs", ()) or ()),
                )
            except Exception:
                pass
        for rref in getattr(ts.tctx.ledger, "read_refs", ()) or ():
            rref_s = str(rref or "").strip()
            # Strictly isolate ID spaces: NEVER map E-<id> (self_evolution) or F-<id> (search_findings) into memory_items IDs!
            m_mem_ref = re.fullmatch(r"(?:[MSLOP]-|#)?(\d+)", rref_s)
            if m_mem_ref and int(m_mem_ref.group(1)) > 0:
                verified_ids[int(m_mem_ref.group(1))] = "opened_and_delivered"
        # Credit recalled memory items ONLY when explicitly cited ([M-id]/[S-id]/[L-id]/[O-id]/[P-id])
        # — NOT on accidental 2-word overlap (prevents self-reinforcing half-life inflation in equations.py!)
        if ts.s1_res is not None and ts.final_text:
            recalled_pool: list[dict[str, Any]] = (
                list(getattr(ts.s1_res, "facts_situations", ()) or ())
                + list(getattr(ts.s1_res, "open_loops", ()) or ())
            )
            cited_m_ids = {int(x) for x in re.findall(r"\b[MSLOP]-(\d+)\b", ts.final_text)}
            for r_it in recalled_pool:
                rid = int(r_it.get("id") or 0)
                if rid <= 0 or rid in verified_ids:
                    continue
                if rid in cited_m_ids:
                    verified_ids[rid] = "cited_and_delivered"
        if verified_ids:
            _v_items = list(sorted(verified_ids.items()))[:12]

            async def _record_verified_batch() -> None:
                for _vid, _ukind in _v_items:
                    try:
                        if not await self.memory_engine.citation_eligible(_vid):
                            continue
                        await self.memory_engine.record_verified_use(
                            turn_id=ts.turn_id, item_version_id=_vid, use_kind=_ukind
                        )
                    except Exception:
                        pass

            # Offload post-delivery citation writes when _write_lock is contested so epilogue doesn't inflate turn latency
            _wlock = getattr(self.db, "_write_lock", None)
            if _wlock is not None and _wlock.locked() and not getattr(self, "_historical_shadow", False) and hasattr(self, "_spawn_bg"):
                self._spawn_bg(_record_verified_batch(), name=f"ver_use_{ts.turn_id[:8]}")
            else:
                await _record_verified_batch()

    _failed_steps = [
        st for st in (ts.trace_steps or [])
        if isinstance(st, dict) and st.get("ok") is False and st.get("tool") not in ("final_answer",)
    ]

    ts.tool_errors_count = len(_failed_steps)
    from .turn_context import Target, audit_receipts
    for st in list(ts.trace_steps):
        dest = st.get("default_destination")
        if not dest or not st.get("sent_ids"):
            continue
        receipt = await audit_receipts(self.client, ts.chat_id, st["sent_ids"], Target(dest["topic"], dest["reply"]))
        st["receipt"] = receipt
        if receipt["ok"] is False and st.get("ok") is not False:
            st["ok"] = False
            _failed_steps.append(st)
            ts.tool_errors_count += 1
    if ts.sent_receipts and (ts.tctx.target or int(ts.delivery_thread or 0) > 1):
        # A deleted parent may legitimately fall back to its topic root.
        target = ts.tctx.target or Target(int(ts.delivery_thread), None)
        evidence = await audit_receipts(self.client, ts.chat_id, [r["msg_id"] for r in ts.sent_receipts], target)
        evidence["requested_reply"] = ts.sent_receipts[0].get("reply_to")
        ts.trace_steps.append({"tool": "delivery_receipt", "step": len(ts.trace_steps)+1, **evidence})
        if evidence["ok"] is False:
            _failed_steps.append(ts.trace_steps[-1])
            ts.tool_errors_count += 1
    if (getattr(ts.message_charge, "msg_window_id", 0) and getattr(ts.tctx, "managed_own_work", False)
            and not getattr(ts.tctx, "non_control_work_in_turn", False)
            and not ts.chat.get("strict_hard_limits") and bool(ts.tool_names)
            and set(ts.tool_names) <= {"background_task", "project_control", "delete_my_message"} and not ts.tctx.art_jobs_spawned_in_turn):
        try:
            await self.db.refund_control_message(ts.message_charge.charged_day, ts.chat_id, ts.sender_id, ts.message_charge.msg_window_id)
        except Exception:
            log.exception("Control message refund failed")
    elif (
        getattr(ts.message_charge, "msg_window_id", 0)
        and hasattr(self.db, "refund_silent_turn_message")
        and not ts.sent_receipts
        and not ts.tctx.sent_media_in_turn
        and not ts.tctx.sent_voice_in_turn
        and not ts.tctx.clicked_bot_button_in_turn
        and not ts.tctx.art_jobs_spawned_in_turn
        and not getattr(ts.tctx, "non_control_work_in_turn", False)
        and (ts.sent_inline_reaction or ts.suppressed_reason == "silent_opt_out")
        and (not ts.tool_names or set(ts.tool_names) <= {"react_to_message"})
    ):
        try:
            await self.db.refund_silent_turn_message(
                ts.message_charge.charged_day, ts.chat_id, ts.sender_id, ts.message_charge.msg_window_id
            )
        except Exception:
            log.exception("Silent/reaction-only message refund failed")
    flight.record("ledger",dict(read=ts.tctx.ledger.read_refs,shown=ts.tctx.ledger.prompt_shown_refs,
           written=ts.tctx.ledger.written_refs,reactions=ts.tctx.ledger.reactions_sent,
           effects=[dict(tool=o.tool,call_id=o.call_id,ok=o.ok,status=o.status,effects=o.side_effects) for o in ts.tctx.ledger.outcomes]))
    all_sent_ids = list(
        dict.fromkeys(
            [int(x) for x in (getattr(ts.tctx, "sent_msg_ids_in_turn", None) or ()) if int(x) > 0]
            + [int(r["msg_id"]) for r in ts.sent_receipts if int(r.get("msg_id") or 0) > 0]
        )
    )
    if all_sent_ids:
        try:
            await bind_work_proposals(ts)
        except Exception:
            log.exception("Failed to bind work proposal to sent message")
        self._register_bot_turn(
            chat_id=ts.chat_id,
            bot_msg_ids=all_sent_ids,
            turn_id=ts.turn_id,
            trigger_kind=ts.trigger_kind,
            trigger_msg_id=ts.msg_id,
            thread_id=ts.thread_id,
        )

    recall_summary: dict[str, Any] = {}
    if ts.s1_res is not None:
        _s1_facts = list(getattr(ts.s1_res, "facts_situations", None) or ())
        _s1_ports = list(getattr(ts.s1_res, "portraits", None) or ())
        _s1_loops = list(getattr(ts.s1_res, "open_loops", None) or ())
        _s1_graph = list(getattr(ts.s1_res, "graph_pointers", None) or ())
        _s1_tr = getattr(ts.s1_res, "trace", None) or {}
        recall_summary = {
            "mode": str(getattr(ts.s1_res, "mode", "") or ""),
            "elapsed_ms": round(float(getattr(ts.s1_res, "elapsed_ms", 0.0) or 0.0), 2),
            "timed_out": bool(getattr(ts.s1_res, "timed_out", False)),
            "graph_skipped_deadline": bool(_s1_tr.get("graph_skipped_deadline")),
            "shown_refs": sorted(ts.tctx.ledger.prompt_shown_refs),
            "admitted_ids": [int(x["id"]) for x in _s1_facts],
            "admitted_previews": [
                {
                    "id": int(x["id"]),
                    "family": x["family"],
                    "tier": x.get("tier"),
                    "score": round(
                        float(
                            x["_score"]
                            if x.get("_score") is not None
                            else (
                                x["score"]
                                if x.get("score") is not None
                                else max(
                                    float(x.get("score_dense") or 0.0),
                                    float(x.get("score_lex") or 0.0),
                                )
                            )
                        ),
                        4,
                    ),
                    "score_lex": x.get("score_lex"),
                    "score_dense": x.get("score_dense"),
                    "p_lex": x.get("p_lex"),
                    "p_dense": x.get("p_dense"),
                    "exact": bool(x.get("exact_hit")),
                    "stmt": str(x["statement"])[:140],
                }
                for x in _s1_facts[:10]
            ],
            "portrait_uids": [int(p["user_id"]) for p in _s1_ports],
            "open_loop_ids": [int(o["id"]) for o in _s1_loops],
            "graph_pointer_ids": [int(g["id"]) for g in _s1_graph],
            "lex_candidates": _s1_tr.get("lex_candidates", 0),
            "dense_candidates": _s1_tr.get("dense_candidates", 0),
            "admitted_count": int(_s1_tr.get("admitted_count", len(_s1_facts))),
            "author_lessons_lifted": int(_s1_tr.get("author_lessons_lifted", 0)),
            "author_lesson_ids": list(_s1_tr.get("author_lesson_ids") or ()),
            "dossiers_hit": int(_s1_tr.get("dossiers_hit", 0)),
            "vec_semantic_added": len(_s1_tr.get("vec_semantic_ids") or ()),
            "rejected_count": len(_s1_tr.get("rejected_sample") or ()),
            "rejected_sample": list(_s1_tr.get("rejected_sample") or ())[:5],
            "federated_peers": [int(p["chat_id"]) for p in (_s1_tr.get("federated_peers") or ())],
        }
    reasoning_joined = "\n---\n".join(ts.reasoning_parts)[:2000]
    effective_final_preview = ts.final_text or (" | ".join(ts.tctx.sent_texts_in_turn)[:4000] if ts.tctx.sent_texts_in_turn else "")

    if (
        all_sent_ids
        or ts.tctx.sent_media_in_turn
        or ts.tctx.sent_voice_in_turn
        or ts.tctx.replied_in_turn
        or ts.sent_inline_reaction
        or ts.tctx.ledger.has_reaction()
        or ts.tctx.clicked_bot_button_in_turn
        or bool(getattr(ts.tctx, "dm_sent_targets_in_turn", None))
    ):
        delivery_status = "delivered"
    elif ts.tctx.progress_sent_in_turn and ("generate_art" in ts.ok_tool_names or "generate_sticker_set" in ts.ok_tool_names):
        delivery_status = "queued_bg"
    elif ts.suppressed_reason == "silent_opt_out":
        delivery_status = "silent_opt_out"
    elif ts.suppressed_reason == "empty_reply":
        delivery_status = "failed_empty_reply"
    elif ts.suppressed_reason:
        delivery_status = f"suppressed:{ts.suppressed_reason}"
    elif ts.err_txt:
        delivery_status = "failed"
    else:
        delivery_status = "not_delivered"
    turn_ok = (not ts.err_txt) and (ts.suppressed_reason != "empty_reply")

    total_wall_ms = int((time.monotonic() - ts._pre_t0) * 1000)
    recall_ms_int = int(round(float(recall_summary.get("elapsed_ms") or 0.0)))
    turn_phases = {
        "delivery_status": delivery_status,
        **ts.tctx.ledger.delivery_facts(
            ts.trace_steps, text=bool(ts.sent_receipts), reaction=ts.sent_inline_reaction,
            media=ts.tctx.sent_media_in_turn, voice=ts.tctx.sent_voice_in_turn,
            clicked=ts.tctx.clicked_bot_button_in_turn,
        ),
        "pre_turn_db_ms": max(0, ts.pre_turn_db_only_ms),
        "pre_steps_ms": ts.pre_steps_ms,
        "gather_branch_ms": ts.gather_branch_ms,
        "gather_branch_status": ts.gather_branch_status,
        "gather_slow_branches": ts.gather_slow_branches,
        "gather_unavailable": ts.gather_unavailable,
        "recall_ms": recall_ms_int,
        **({"emotion_v35": ts.appraisal.metrics} if ts.appraisal else {}),
        "style_coach_ms": int(ts.style_coach_res.get("latency_ms") or 0),
        "style_coach_ok": bool(ts._sc_delivery_stage),
        "style_coach_generated": ts._sc_generated,
        "style_coach_delivery_stage": ts._sc_delivery_stage,
        "style_coach_overlap_ms": min(ts._sc_overlap_ms, int(ts.style_coach_res.get("latency_ms") or ts._sc_overlap_ms)),
        "style_coach_blocked_ms": int(ts._sc_blocked_ms),
        "style_coach_step1_injected": (ts._sc_delivery_stage == "step1"),
        "voice_anchor_injected": bool(ts._voice_anchor_injected),
        **({"overused_motifs": [[w, c] for w, c in ts._overused_motifs_turn]} if ts._overused_motifs_turn else {}),
        "queue_wait_ms": int(ts._queue_wait_ms),
        "trigger_eval_ms": int(ts._trigger_eval_ms),
        "lock_wait_ms": int(ts._lock_wait_ms),
        "total_perceived_ms": int(ts._trigger_eval_ms) + int(ts._queue_wait_ms) + int(total_wall_ms),
        "pre_turn_completed_ms": max(0, ts.pre_turn_db_only_ms),
        "first_llm_started_ms": int(ts.first_llm_started_ms),
        "first_useful_delivery_ms": int(getattr(ts.tctx.ledger, "first_useful_ms", 0) or total_wall_ms),
        "ttfr_ms": int(getattr(ts.tctx.ledger, "first_useful_ms", 0) or total_wall_ms),
        "epilogue_ms": max(0, int(total_wall_ms) - int(getattr(ts.tctx.ledger, "first_useful_ms", 0) or total_wall_ms)),
        "media_funnel": {
            "stickers_shown": len(ts.matched_stickers),
            "gifs_shown": len(ts.matched_gifs),
            "inline_images_count": len(ts.inline_images),
            "inline_media_parsed": len(ts.inline_media_tags),
            "inline_react_sent": sum(
                1 for st_m in ts.trace_steps
                if str(st_m.get("tool") or "") == "inline_react" and st_m.get("ok")
            ),
            "inline_sticker_sent": sum(
                1 for st_m in ts.trace_steps
                if str(st_m.get("tool") or "") == "inline_sticker" and st_m.get("ok")
            ),
            "inline_gif_sent": sum(
                1 for st_m in ts.trace_steps
                if str(st_m.get("tool") or "") == "inline_gif" and st_m.get("ok")
            ),
            "inline_media_sent": sum(
                1 for st_m in ts.trace_steps
                if str(st_m.get("tool") or "").startswith("inline_") and st_m.get("ok")
            ),
            "tool_media_sent": sum(
                1 for st_m in ts.trace_steps
                if str(st_m.get("tool") or "") in ("send_sticker", "send_sticker_file", "media_vault") and st_m.get("ok")
            ),
            "burst_separator_present": "||" in str(ts.final_text or ""),
            "burst_msgs_sent": len(ts.sent_receipts),
        },
        "style_coach_error_kind": str(ts.style_coach_res.get("error_kind") or ""),
        "llm_ms": int(ts.total_ms),
        "tools_ms": int(ts.total_tools_ms),
        "tool_call_sum_ms": sum(int(st.get("ms") or 0) for st in ts.trace_steps if st.get("tool") != "final_answer"),
        "joined_ids": list(ts.series_ids),
        "source_topic": ts.thread_id,
        "delivery_topic": ts.delivery_thread,
        "sandbox_boot_ms": int(ts.sandbox_boot_ms_total),
        "sender_pacing_ms": int(ts.sender_pacing_ms),
        "effort": ts.last_effort_chosen,
    }
    bot_ver = get_bot_version()
    try:
        pcfg_turn = await self.db.get_pricing_config()
    except Exception:
        pcfg_turn = None
    turn_cost_usd, turn_cost_rub = estimate_usage_cost(
        model=ts.used_model,
        input_tokens=ts.total_pt,
        cached_tokens=ts.total_cat,
        output_tokens=ts.total_ct,
        pricing_cfg=pcfg_turn,
    )
    turn_flags, turn_anomaly_score, turn_efficiency = evaluate_turn_anomalies(
        tool_steps=ts.trace_steps,
        prompt_tokens=ts.total_pt,
        cached_tokens=ts.total_cat,
        completion_tokens=ts.total_ct,
        reasoning_tokens=ts.total_rt,
        total_ms=total_wall_ms,
        llm_ms=ts.total_ms,
        tools_ms=ts.total_tools_ms,
        recall_ms=recall_ms_int,
        llm_rounds=ts.llm_rounds,
        tool_calls_count=len(ts.tool_names),
        tool_errors_count=ts.tool_errors_count,
        duplicate_tool_calls=ts.duplicate_tool_calls,
        tool_names=ts.tool_names,
        unlinked_broken=ts.unlinked_broken_cnt,
        trigger_kind=ts.trigger_kind,
        suppressed_reason=ts.suppressed_reason,
        final_text_len=len(effective_final_preview),
        final_text=effective_final_preview,
        sent_media_or_voice=bool(
            ts.tctx.sent_media_in_turn
            or ts.tctx.sent_voice_in_turn
            or getattr(ts.tctx, "dm_sent_targets_in_turn", None)
        ),
        error=ts.err_txt,
        ttfr_ms=int(turn_phases.get("ttfr_ms") or 0),
        queue_wait_ms=int(ts._queue_wait_ms or 0),
        trigger_text_len=len(str(ts.clean_trig or "").strip()),
    )
    flight.record("answer.result", dict(
        final=effective_final_preview, sent_ids=all_sent_ids, suppressed=ts.suppressed_reason,
        delivery_status=delivery_status,
        target=dict(topic=ts.tctx.delivery_topic, reply=ts.tctx.delivery_reply),
        duplicates=ts.duplicate_tool_calls, anomalies=turn_efficiency.get("anomalies"),
        receipts=[st.get("receipt") or st for st in ts.trace_steps
                  if st.get("receipt") or st.get("tool") == "delivery_receipt"],
        used=verified_ids,
    ), ms=total_wall_ms, ok=turn_ok)
    emit_event(
        "turn_end",
        chat_id=ts.chat_id,
        user_id=ts.sender_id,
        msg_id=ts.msg_id,
        turn_id=ts.turn_id,
        ok=turn_ok,
        ms=total_wall_ms,
        max_str=2000,
        state={
            "trigger_kind": ts.trigger_kind,
            "delivery_status": delivery_status,
            "sent_final_ids": all_sent_ids,
            "sent_media": ts.tctx.sent_media_in_turn,
            "sent_voice": ts.tctx.sent_voice_in_turn,
            "replied_in_turn": ts.tctx.replied_in_turn,
            "suppressed_reason": ts.suppressed_reason,
            "flags": turn_flags,
            "anomaly_score": turn_anomaly_score,
        },
        data={
            "model": ts.used_model,
            "bot_version": bot_ver,
            "llm_rounds": ts.llm_rounds,
            "tool_calls_count": len(ts.tool_names),
            "tool_errors_count": ts.tool_errors_count,
            "duplicate_tool_calls": ts.duplicate_tool_calls,
            "tools": ts.tool_names[:16],
            "prompt_tokens": ts.total_pt,
            "cached_tokens": ts.total_cat,
            "completion_tokens": ts.total_ct,
            "reasoning_tokens": ts.total_rt,
            "recall_ms": recall_ms_int,
            "llm_ms": ts.total_ms,
            "tools_ms": ts.total_tools_ms,
            "phases": turn_phases,
            "cost_usd": turn_cost_usd,
            "cost_rub": turn_cost_rub,
            "final_len": len(effective_final_preview),
            "final_preview": effective_final_preview[:600],
            "decision_score": ts.decision_score,
        },
        error=ts.err_txt,
    )

    await self.db.log_audit(
        "chat_reply",
        chat_id=ts.chat_id,
        user_id=ts.sender_id,
        model=ts.used_model,
        prompt_tokens=ts.total_pt,
        cached_tokens=ts.total_cat,
        completion_tokens=ts.total_ct,
        latency_ms=ts.total_ms,
        summary=((effective_final_preview or "[media only]")[:150] + (f" | tools: {','.join(ts.tool_names[:8])}" if ts.tool_names else ""))[:300],
        error=ts.err_txt,
    )
    try:
        await self.diag.record_turn_trace(
            chat_id=ts.chat_id,
            user_id=ts.sender_id,
            trigger_msg_id=ts.msg_id,
            model=ts.used_model,
            steps=ts.trace_steps,
            prompt_tokens=ts.total_pt,
            cached_tokens=ts.total_cat,
            completion_tokens=ts.total_ct,
            total_ms=total_wall_ms,
            error=ts.err_txt,
            turn_id=ts.turn_id,
            trigger_kind=ts.trigger_kind,
            trigger_text=ts.clean_trig,
            final_text=effective_final_preview[:4000],
            sent_msg_ids=all_sent_ids,
            recall_summary=recall_summary,
            decision_score=ts.decision_score,
            reasoning_preview=reasoning_joined,
            suppressed_reason=ts.suppressed_reason,
            llm_rounds=ts.llm_rounds,
            tool_calls_count=len(ts.tool_names),
            tool_errors_count=ts.tool_errors_count,
            duplicate_tool_calls=ts.duplicate_tool_calls,
            reasoning_tokens=ts.total_rt,
            recall_ms=recall_ms_int,
            llm_ms=ts.total_ms,
            tools_ms=ts.total_tools_ms,
            cost_usd=turn_cost_usd,
            cost_rub=turn_cost_rub,
            bot_version=bot_ver,
            flags=turn_flags,
            anomaly_score=turn_anomaly_score,
            efficiency=turn_efficiency,
            phases=turn_phases,
        )
        self._spawn_bg(self._maybe_notify_ai_reviewer())
    except Exception as e:
        log.debug("record_turn_trace skipped: %s", e)

    # v37.18 (#8668/#8669): If Terra explicitly inspected a follow-up media message from the same sender
    # during this turn, mark it covered in _series_map so its queued follow-up turn does not double-reply.
    if ts.msg_id and ts.sender_id and ts.trace_steps:
        _insp_follow_mids: list[int] = []
        for _st_s in ts.trace_steps:
            if not isinstance(_st_s, dict) or _st_s.get("ok") is False:
                continue
            if str(_st_s.get("tool") or "") not in ("chat_inspect_image", "inspect_video"):
                continue
            _ao = _st_s.get("args_obj") or {}
            _cands_m: list[int] = []
            if isinstance(_ao, dict):
                if _ao.get("message_id"):
                    _cands_m.append(int(_ao["message_id"]))
                for _xid in (_ao.get("message_ids") or ()):
                    if int(_xid or 0) > 0:
                        _cands_m.append(int(_xid))
            for _cm in _cands_m:
                if _cm > int(ts.msg_id) and _cm not in ts.series_ids and _cm not in _insp_follow_mids:
                    try:
                        _frow = await self.db.get_message_by_id(ts.chat_id, _cm)
                        if (
                            _frow
                            and not _frow.get("is_bot")
                            and int(_frow.get("sender_id") or 0) == int(ts.sender_id)
                            and int(_frow.get("thread_id") or 0) == int(ts.thread_id or 0)
                        ):
                            _insp_follow_mids.append(_cm)
                    except Exception:
                        pass
        if _insp_follow_mids:
            ts.series_ids.extend(_insp_follow_mids)
            self._cover_series(ts.chat_id, _insp_follow_mids, ts.turn_id)

    if ts.series_ids:
        _series_done = bool(
            ts.sent_receipts or ts.tctx.sent_media_in_turn or ts.tctx.sent_voice_in_turn or ts.sent_inline_reaction
            or ts.tctx.replied_in_turn or ts._is_silent_opt_out
        ) and ts.suppressed_reason != "empty_reply"
        self._close_series(ts.chat_id, ts.series_ids, _series_done)
        emit_event("series_closed", chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=ts.msg_id, turn_id=ts.turn_id,
                   ok=_series_done, data={"msg_ids": ts.series_ids, "answered": _series_done})

    # Unified AI-Driven Post-Episode Reflector (background; zero keyword-regex crutches!)
    if not ts._is_silent_opt_out and ts.suppressed_reason != "empty_reply":
        _reflect_actions: list[str] = []
        _ACTION_TOOLS = frozenset({
            "send_voice", "send_photo", "send_album", "send_file", "send_video",
            "send_sticker", "send_sticker_file", "send_web_image", "generate_art",
            "generate_music", "generate_sticker_set", "react_to_message",
            "reply_to_message", "forward_messages", "media_vault", "send_message", "python_repl",
            "video_director",
        })
        for _st in ts.trace_steps:
            if not isinstance(_st, dict):
                continue
            _tn = str(_st.get("tool") or "").strip()
            if _tn not in _ACTION_TOOLS:
                continue
            _sids = _st.get("sent_ids") or []
            _sid_tag = f" msg_ids={_sids[:4]}" if _sids else ""
            _ok_flag = bool(_st.get("ok"))
            _st_tag = str(_st.get("status") or ("ok" if _ok_flag else "failed"))
            _deliv_mark = "DELIVERED" if _ok_flag else "FAILED/NOT_DELIVERED"
            _out_prev = re.sub(r"\s+", " ", str(_st.get("out") or "")).strip()[:200]
            _reflect_actions.append(f"{_tn} [{_deliv_mark}] ({_st_tag}{_sid_tag}): {_out_prev}")
        if ts.sent_inline_reaction and not any(a.startswith("react_to_message") for a in _reflect_actions):
            _reflect_actions.append("react_to_message (ok): поставлена реакция")
        self._spawn_bg(
            self.memory.maybe_reflect_episode(
                chat_id=ts.chat_id,
                sender_id=ts.sender_id,
                sender_name=ts.sender_name,
                trigger_text=ts.trigger_text,
                bot_reply=ts.final_text,
                recent_msgs=ts.recent,
                is_owner=ts.eff_is_owner,
                owner_id=self.settings.owner_id,
                had_error=bool(ts.err_txt),
                failed_steps=_failed_steps[:5],
                executed_actions=_reflect_actions[:6],
                msg_id=ts.msg_id,
                aux_model=ts.chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model),
                source_turn_id=ts.turn_id,
            )
        )
    if not ts.err_txt and self.skills_forge.should_reflect_turn(ts.trace_steps, ts.python_runs, ts.tool_names):
        self._spawn_bg(
            self.skills_forge.maybe_reflect_turn(
                chat_id=ts.chat_id,
                user_id=ts.sender_id,
                msg_id=ts.msg_id,
                turn_id=ts.turn_id,
                user_request=ts.trigger_text,
                trace_steps=ts.trace_steps,
                python_runs=ts.python_runs,
                tool_names=ts.tool_names,
                final_answer=ts.final_text,
            )
        )
