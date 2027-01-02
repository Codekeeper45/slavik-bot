"""Turn pipeline stage: turn_delivery (extracted from SlavikUserbot._generate_and_send_reply)."""
from __future__ import annotations

from .turn_state import TurnState
from .tg_base import (
    Any,
    ChannelPrivateError,
    ChatWriteForbiddenError,
    FloodCooldownActive,
    Optional,
    PartialSendError,
    ReactionEmoji,
    SendReactionRequest,
    UserBannedInChannelError,
    _is_silent_token,
    asyncio,
    emit_event,
    extract_candidate_msg_ids,
    log,
    re,
    strip_quote_tags,
    time,
)


async def run_turn_delivery(self, ts: TurnState) -> None:

    ts.delivery_thread = ts.tctx.delivery_topic
    if ts.tctx.destination_error:
        # The model can explain a failed address selection in the source conversation.
        ts.delivery_thread = ts.thread_id
        ts.tctx.target = None
    if ts.tctx.target:
        ts.reply_anchor = ts.tctx.delivery_reply
        # Explicit destination wins over stale quote tags generated from source history.
        ts.final_text = strip_quote_tags(ts.final_text)
    ts.final_text = self._clean_final_text(ts.final_text, trigger_text=ts.trigger_text)
    from .tool_domains.batch_helpers import extract_inline_reactions, extract_inline_stickers
    ts.final_text, inline_reacts = extract_inline_reactions(ts.final_text, int(ts.reply_anchor or ts.msg_id or 0))
    ts.final_text, ts.inline_media_tags = extract_inline_stickers(ts.final_text)
    has_inline_media = bool(not ts.tctx.destination_error and ts.inline_media_tags and bool((ts.tctx.chat or ts.chat).get("allow_stickers", 1)) and self.client is not None)
    _ir_known_ids = {int(ts.msg_id or 0)} | set(ts.series_ids) | {int(m.get("msg_id") or 0) for m in (ts.recent or []) if m.get("msg_id")} | set(ts.tctx.verified_msg_ids)
    if ts.reply_to_id and int(ts.reply_to_id) > 0:
        _ir_known_ids.add(int(ts.reply_to_id))
    _ir_max_id = max(_ir_known_ids, default=int(ts.msg_id or 0))
    ts.sent_inline_reaction = False
    if inline_reacts and bool((ts.tctx.chat or ts.chat).get("allow_reactions", 1)) and self.client is not None:
        for _ir_mid, _ir_em in inline_reacts[:2]:
            if _ir_mid <= 0 or (_ir_max_id > 0 and _ir_mid > _ir_max_id):
                continue
            _this_ir_ok = False
            _ir_is_remove = (_ir_em == "")
            try:
                _rx_payload = [] if _ir_is_remove else [ReactionEmoji(emoticon=_ir_em)]
                await self.sender.run_action_safe(
                    ts.chat_id,
                    lambda m_i=_ir_mid, p_i=_rx_payload: self.client(
                        SendReactionRequest(peer=ts.chat_id, msg_id=m_i, reaction=p_i)
                    ),
                    remember_own=False,
                )
                _this_ir_ok = True
            except Exception as ir_err:
                if (not _ir_is_remove) and "REACTION_INVALID" in str(ir_err).upper() and _ir_em != "👍":
                    try:
                        _ir_em = "👍"
                        await self.sender.run_action_safe(
                            ts.chat_id,
                            lambda m_i=_ir_mid: self.client(
                                SendReactionRequest(peer=ts.chat_id, msg_id=m_i, reaction=[ReactionEmoji(emoticon="👍")])
                            ),
                            remember_own=False,
                        )
                        _this_ir_ok = True
                    except Exception:
                        pass
            if _this_ir_ok:
                ts.sent_inline_reaction = True
                ts.trace_steps.append({
                    "step": len(ts.trace_steps) + 1,
                    "tool": "inline_react",
                    "args": f"#{_ir_mid} {'remove' if _ir_is_remove else _ir_em}",
                    "out": "OK",
                    "ms": 0,
                    "ok": True,
                })
                if _ir_is_remove:
                    emit_event("reaction_removed", chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=_ir_mid, turn_id=ts.turn_id, data={"inline": True})
                    if hasattr(self.db, "remove_bot_reaction"):
                        try:
                            await self.db.remove_bot_reaction(chat_id=ts.chat_id, msg_id=_ir_mid)
                        except Exception:
                            pass
                else:
                    emit_event("reaction_sent", chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=_ir_mid, turn_id=ts.turn_id, data={"emoji": _ir_em, "inline": True})
                    if hasattr(self.db, "upsert_message_reactions"):
                        try:
                            me_uid_ir = int(getattr(self.me, "id", 0) or 0)
                            await self.db.upsert_message_reactions(
                                chat_id=ts.chat_id,
                                msg_id=_ir_mid,
                                peers=[{"uid": me_uid_ir, "name": self.settings.bot_name, "emoji": _ir_em, "is_bot_self": True}],
                            )
                        except Exception:
                            pass
    # The same text already sent by a tool in this turn must not go out twice. Only an exact repeat counts:
    # whether a similar line is worth saying is Slavik's own decision.
    if ts.final_text and ts.tctx.sent_texts_in_turn:
        if self._is_duplicate_of_sent(ts.final_text, ts.tctx.sent_texts_in_turn):
            ts.suppressed_reason = "duplicate_of_tool_sent"
            log.info("Suppressed an exact repeat of an already sent text chat=%s: %r", ts.chat_id, ts.final_text[:90])
            emit_event("outbound_suppressed", chat_id=ts.chat_id, msg_id=ts.msg_id, turn_id=ts.turn_id, data={"reason": ts.suppressed_reason, "preview": ts.final_text[:140]})
            ts.final_text = ""
    if ts.final_text and ts.tctx.progress_texts_in_turn and self._is_duplicate_of_sent(ts.final_text, ts.tctx.progress_texts_in_turn):
        ts.suppressed_reason = "duplicate_of_progress"
        emit_event("outbound_suppressed", chat_id=ts.chat_id, msg_id=ts.msg_id, turn_id=ts.turn_id, data={"reason": ts.suppressed_reason, "preview": ts.final_text[:140]})
        ts.final_text = ""
    if ts.final_text and (ts.tctx.sent_media_in_turn or ts.tctx.sent_voice_in_turn) and self._is_leaked_media_history_echo(ts.final_text):
        ts.suppressed_reason = "leaked_media_echo"
        log.info("Suppressed leaked media history echo after tool delivery chat=%s: %r", ts.chat_id, ts.final_text[:120])
        emit_event("outbound_suppressed", chat_id=ts.chat_id, msg_id=ts.msg_id, turn_id=ts.turn_id, data={"reason": ts.suppressed_reason, "preview": ts.final_text[:160]})
        ts.final_text = ""
    # Silence, a reaction, a sticker or a message sent by a tool IS his answer. The code asks once more only when
    # nothing at all came out: an empty or broken reply to a person who was waiting for one.
    _unasked = ts.trigger_kind in ("context_ai", "spontaneous", "bot_callback_prompt")

    def _already_answered() -> bool:
        return bool(
            ts.sent_inline_reaction
            or inline_reacts
            or has_inline_media
            or ts.tctx.clicked_bot_button_in_turn
            or ts.tctx.ledger.has_reaction()
            or ts.tctx.sent_media_in_turn
            or ts.tctx.sent_voice_in_turn
            or ts.tctx.sent_texts_in_turn
            or ts.tctx.replied_in_turn
            or bool(getattr(ts.tctx, "dm_sent_targets_in_turn", None))
            or (ts.tctx.progress_sent_in_turn and ("generate_art" in ts.ok_tool_names or "generate_sticker_set" in ts.ok_tool_names))
        )

    retry_err_detail = ""

    async def _answer_again(note: str) -> str:
        """One more call in the same context after a technical failure; [SILENT], a reaction or a sticker are fine too."""
        nonlocal inline_reacts, has_inline_media, retry_err_detail
        # After an exception the loop may have stopped on unanswered tool calls: go back to the clean start of the turn.
        msgs = list(ts.base_messages if ts.err_txt else ts.messages)
        if msgs and msgs[-1].get("role") == "user" and isinstance(msgs[-1].get("content"), str):
            msgs[-1] = {"role": "user", "content": msgs[-1]["content"] + "\n\n" + note}
        else:
            msgs.append({"role": "user", "content": note})
        try:
            res_fix = await self.llm.chat_complete(
                msgs, model=ts.model, tools=None, temperature=ts.temp, reasoning_effort="low", max_tokens=3072,
                session_key=f"chat_{ts.chat_id}", allow_empty=True,
            )
        except Exception as e_fix:
            retry_err_detail = f"empty_reply_retry:{type(e_fix).__name__}:{str(e_fix)[:140]}"
            log.warning("Second try after an empty reply failed chat=%s: %s", ts.chat_id, e_fix)
            return ""
        ts.total_pt += int(res_fix.get("prompt_tokens") or 0)
        ts.total_cat += int(res_fix.get("cached_tokens") or 0)
        ts.total_ct += int(res_fix.get("completion_tokens") or 0)
        ts.total_ms += int(res_fix.get("latency_ms") or 0)
        raw_fix = str(res_fix.get("content") or "")
        txt = self._clean_final_text(raw_fix, trigger_text=ts.trigger_text)
        txt, fix_reacts = extract_inline_reactions(txt, int(ts.msg_id or 0))
        txt, fix_media = extract_inline_stickers(txt)
        if fix_media and not ts.inline_media_tags:
            ts.inline_media_tags = fix_media
            has_inline_media = bool(bool((ts.tctx.chat or ts.chat).get("allow_stickers", 1)) and self.client is not None)
        if fix_reacts and bool(ts.chat.get("allow_reactions", 1)) and self.client is not None:
            inline_reacts = fix_reacts
            for fr_mid, fr_em in fix_reacts[:2]:
                try:
                    _is_rm = (fr_em == "") or (fr_em == "__remove__")
                    await ts.executor.execute(
                        "react_to_message",
                        {"message_id": fr_mid, "emoji": ("" if _is_rm else fr_em), "remove": _is_rm},
                    )
                    ts.sent_inline_reaction = True
                except Exception:
                    pass
        return txt

    if not ts.final_text and not _already_answered() and not _unasked:
        emit_event(
            "empty_reply_retry", chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=ts.msg_id, turn_id=ts.turn_id, ok=False,
            data={"error": ts.err_txt[:160], "ok_tools": sorted(ts.ok_tool_names)},
        )
        ts.final_text = await _answer_again(
            (
                f"[СБОЙ]: твой ход оборвался из-за технической ошибки ({ts.err_txt[:120]}), в чат ничего не ушло. "
                if ts.err_txt
                else "[СБОЙ]: твой ответ пришёл пустым, в чат ничего не ушло. "
            )
            + (f"Инструменты уже отработали: {', '.join(sorted(ts.ok_tool_names)[:8])}. " if ts.ok_tool_names else "")
            + f"Ответь на сообщение #{ts.msg_id} («{ts.clean_trig[:140]}») сейчас, своими словами и без инструментов: "
            "текстом, реакцией, стикером или `[SILENT]`. Чего не сделал, того не обещай."
        )
        if not ts.final_text and not _already_answered():
            ts.suppressed_reason = "empty_reply"
            if not ts.err_txt:
                ts.err_txt = retry_err_detail or f"empty_reply_after_retry({ts.used_model or ts.model})"
            emit_event(
                "outbound_suppressed", chat_id=ts.chat_id, msg_id=ts.msg_id, turn_id=ts.turn_id, ok=False,
                data={"reason": ts.suppressed_reason, "trigger_kind": ts.trigger_kind, "error": ts.err_txt[:160]},
            )
    elif not ts.final_text and not _already_answered() and _unasked and not ts.suppressed_reason:
        ts.suppressed_reason = "empty_unasked"
        emit_event(
            "outbound_suppressed", chat_id=ts.chat_id, msg_id=ts.msg_id, turn_id=ts.turn_id, ok=True,
            data={"reason": ts.suppressed_reason, "trigger_kind": ts.trigger_kind},
        )
    ts._is_silent_opt_out = False
    if _is_silent_token(ts.final_text):
        # Never leak the literal tag into the chat
        ts.final_text = ""
        if not _already_answered():
            ts._is_silent_opt_out = True
            ts.suppressed_reason = "silent_opt_out"
            log.info("Slavik chose silence (%s) chat=%s trig=#%s", ts.trigger_kind, ts.chat_id, ts.msg_id)
            emit_event(
                "outbound_suppressed",
                chat_id=ts.chat_id,
                msg_id=ts.msg_id,
                turn_id=ts.turn_id,
                data={"reason": ts.suppressed_reason, "trigger_kind": ts.trigger_kind, "decision_score": ts.decision_score},
            )
            if hasattr(self.db, "log_chat_feedback"):
                self._spawn_bg(
                    self.db.log_chat_feedback(
                        chat_id=ts.chat_id,
                        turn_id=ts.turn_id,
                        trigger_kind=ts.trigger_kind,
                        bot_msg_id=0,
                        actor_user_id=int(ts.sender_id or 0),
                        actor_name=ts.sender_name,
                        feedback_kind="silent_opt_out",
                        sentiment="neutral",
                        preview=ts.clean_trig[:200],
                        meta={"decision_score": ts.decision_score},
                    )
                )
    if ts.final_text:
        # Re-read fresh chat config in case manage_self_settings changed allow_tg_links/typos mid-turn!
        cur_chat = ts.tctx.chat or ts.chat
        quote_lookup = {int(m["msg_id"]): (m.get("text") or "") for m in ts.recent if m.get("msg_id")}
        quote_lookup[int(ts.msg_id)] = ts.trigger_text or quote_lookup.get(int(ts.msg_id), "")
        for _ser_r in ts.series_rows:
            quote_lookup[int(_ser_r["msg_id"])] = str(_ser_r.get("text") or "")
        if ts.tgt_for_recall and ts.tgt_for_recall.get("msg_id"):
            quote_lookup[int(ts.tgt_for_recall["msg_id"])] = ts.tgt_for_recall.get("text") or ""
        chat_un = str(cur_chat.get("username") or "")
        allow_links = bool(cur_chat.get("allow_tg_links", 1))

        # Layer 3 + Layer 4 message-link verification: never render broken/future/deleted #msg_id links!
        turn_verified_ids: set[int] = set(ts.tctx.verified_msg_ids)
        if int(ts.msg_id or 0) > 0:
            turn_verified_ids.add(int(ts.msg_id))
        if ts.reply_to_id and int(ts.reply_to_id) > 0:
            turn_verified_ids.add(int(ts.reply_to_id))
        db_known_ids: set[int] = {int(m["msg_id"]) for m in ts.recent if m.get("msg_id")}
        db_known_ids.update(int(k) for k in (ts.extra_reply_targets or {}).keys() if int(k or 0) > 0)
        max_known_id = max(turn_verified_ids | db_known_ids, default=int(ts.msg_id or 0))

        # Minimal safety guard on inline [reply #id] & [quote #id: ...]: block self-reply, impossible IDs, and ignored targets!
        async def _is_ignored_msg_target(tid: int, row_hint: Optional[dict[str, Any]]) -> bool:
            if ts.eff_is_owner or tid <= 0 or not hasattr(self.db, "is_user_ignored"):
                return False
            r_ig = row_hint
            if r_ig is None:
                r_ig = await self.db.get_message_by_id(ts.chat_id, tid)
            ig_uid = int((r_ig or {}).get("sender_id") or 0)
            ig_un = str((r_ig or {}).get("sender_username") or "")
            if r_ig is None and self.client is not None:
                try:
                    lm = await self.client.get_messages(ts.chat_id, ids=tid)
                    if isinstance(lm, list):
                        lm = lm[0] if lm else None
                    if lm is not None:
                        ig_uid = int(getattr(lm, "sender_id", 0) or 0)
                        ig_un = str(getattr(getattr(lm, "sender", None), "username", "") or "")
                except Exception:
                    pass
            return bool((ig_uid or ig_un) and await self.db.is_user_ignored(ig_uid, ig_un))

        _m_ro = re.match(r"^\s*\[\s*reply\s*#?\s*(\d+)\s*\]\s*", ts.final_text, flags=re.I)
        if _m_ro:
            _ro_id = int(_m_ro.group(1))
            _ro_row = next((m for m in ts.recent if int(m.get("msg_id") or 0) == _ro_id), None)
            if _ro_row is None and _ro_id != int(ts.msg_id) and _ro_id > 0:
                _ro_row = await self.db.get_message_by_id(ts.chat_id, _ro_id)
            _is_self_or_impossible = bool(
                _ro_id <= 0
                or (max_known_id > 0 and _ro_id > max_known_id)
                or (_ro_row and _ro_row.get("is_bot"))
                or await _is_ignored_msg_target(_ro_id, _ro_row)
            )
            if _is_self_or_impossible:
                log.info("Stripped invalid/ignored inline [reply #%s] chat=%s trig=#%s", _ro_id, ts.chat_id, ts.msg_id)
                ts.final_text = ts.final_text[_m_ro.end() :].lstrip()
        for _qm in list(re.finditer(r"\[\s*quote\s+#?(\d+)\s*:[^\]]*\]", ts.final_text, flags=re.I)):
            _q_tid = int(_qm.group(1))
            _q_row = next((m for m in ts.recent if int(m.get("msg_id") or 0) == _q_tid), None)
            if await _is_ignored_msg_target(_q_tid, _q_row):
                log.info("Stripped ignored inline [quote #%s] chat=%s trig=#%s", _q_tid, ts.chat_id, ts.msg_id)
                ts.final_text = ts.final_text.replace(_qm.group(0), "", 1).strip()

        cand_link_ids = extract_candidate_msg_ids(ts.final_text, chat_id=ts.chat_id, chat_username=chat_un)
        valid_link_ids: set[int] = set(turn_verified_ids)
        # v11.1 P2-7: Track each cited message's true forum topic ID so cross-topic links never get current reply's thread_id
        msg_thread_map: dict[int, int] = {}
        if cand_link_ids:
            for ts._rm in ts.recent:
                _rmid = int(ts._rm.get("msg_id") or 0)
                if _rmid > 0:
                    msg_thread_map[_rmid] = int(ts._rm.get("thread_id") or 0)
            if ts.msg_id > 0:
                msg_thread_map[int(ts.msg_id)] = int(ts.thread_id or 0)
            _missing_tids = [int(m_i) for m_i in cand_link_ids if int(m_i) not in msg_thread_map and int(m_i) > 0]
            if _missing_tids:
                try:
                    _tid_rows = await self.db.get_messages_by_ids(ts.chat_id, _missing_tids[:40])
                    for _mid_k, _row_v in _tid_rows.items():
                        msg_thread_map[int(_mid_k)] = int(_row_v.get("thread_id") or 0)
                except Exception:
                    pass
            future_bad = [cid_m for cid_m in sorted(cand_link_ids) if cid_m <= 0 or (max_known_id > 0 and cid_m > max_known_id)]
            suspect_ids = [
                cid_m for cid_m in sorted(cand_link_ids)
                if cid_m not in valid_link_ids and 1 <= cid_m and (max_known_id <= 0 or cid_m <= max_known_id)
            ][:25]
            deleted_or_missing: list[int] = []
            if suspect_ids:
                if self.client is not None and hasattr(self.client, "get_messages"):
                    try:
                        fetched_m = await asyncio.wait_for(
                            self.client.get_messages(ts.chat_id, ids=suspect_ids), timeout=4.0
                        )
                        if not isinstance(fetched_m, list):
                            fetched_m = [fetched_m]
                        found_here: set[int] = set()
                        for sid_chk, m_obj in zip(suspect_ids, fetched_m):
                            if m_obj is not None and getattr(m_obj, "id", None):
                                found_here.add(int(m_obj.id))
                                valid_link_ids.add(int(m_obj.id))
                                msg_thread_map[int(m_obj.id)] = self._extract_thread_id(m_obj)
                            else:
                                deleted_or_missing.append(int(sid_chk))
                        # If telethon returned fewer items than requested, mark unreturned ones missing
                        for sid_chk in suspect_ids[len(fetched_m):]:
                            if int(sid_chk) not in found_here:
                                deleted_or_missing.append(int(sid_chk))
                        if deleted_or_missing:
                            # Layer 4: purge confirmed deleted messages from DB + vec_index + vec_fts!
                            self._spawn_bg(self.db.delete_messages_by_ids(ts.chat_id, deleted_or_missing))
                    except Exception as _lve:
                        log.debug("Batch msg_id link verification fallback chat=%s: %s", ts.chat_id, _lve)
                        for sid_chk in suspect_ids:
                            if sid_chk in db_known_ids:
                                valid_link_ids.add(sid_chk)
                else:
                    db_found = await self.db.get_messages_by_ids(ts.chat_id, suspect_ids)
                    for sid_chk in suspect_ids:
                        if sid_chk in db_known_ids or sid_chk in db_found:
                            valid_link_ids.add(sid_chk)
                        else:
                            deleted_or_missing.append(int(sid_chk))
            unlinked_ids = sorted(cid_m for cid_m in cand_link_ids if cid_m not in valid_link_ids)
            ts.unlinked_broken_cnt += len(unlinked_ids)
            if unlinked_ids:
                log.info("Unlinked unverified/nonexistent #msg_ids chat=%s: %s", ts.chat_id, unlinked_ids[:12])
            emit_event(
                "link_verify",
                chat_id=ts.chat_id,
                msg_id=ts.msg_id,
                turn_id=ts.turn_id,
                ok=(not unlinked_ids),
                echo_info=bool(unlinked_ids),
                data={
                    "candidates": sorted(cand_link_ids)[:20],
                    "verified_count": len(cand_link_ids) - len(unlinked_ids),
                    "batch_checked": len(suspect_ids),
                    "unlinked_ids": unlinked_ids[:15],
                    "future_ids": future_bad[:10],
                    "purged_deleted_ids": deleted_or_missing[:10],
                },
            )
        chat_burst_cap = int(cur_chat.get("max_burst_override") or 0)
        base_max_burst = int(ts.persona.get("max_burst") or self.settings.max_burst_messages)
        if chat_burst_cap > 0:
            base_max_burst = min(base_max_burst, chat_burst_cap)
        eff_max_burst = base_max_burst
        try:
            from .typos import sanitize_stray_foreign_tokens
            ts.final_text = sanitize_stray_foreign_tokens(ts.final_text, context_text=ts.trigger_text or "")
        except Exception:
            pass
        _send_t0 = time.monotonic()
        _already_typed_ms = int(ts.total_ms + ts.total_tools_ms)
        try:
            ts.sent_receipts = await self.sender.send_burst(
                self.client,
                ts.chat_id,
                ts.final_text,
                reply_to=ts.reply_anchor,
                burst_enabled=(bool(ts.persona.get("burst_enabled", 1)) and eff_max_burst > 1),
                max_burst=eff_max_burst,
                hard_max_burst=(chat_burst_cap if chat_burst_cap > 0 else 0),
                human_typos=bool(cur_chat.get("human_typos", 0)),
                quote_lookup=quote_lookup,
                chat_username=chat_un,
                auto_collapse=False,  # Slavik decides himself what goes into [expand] (Embro, 20.12)
                allow_tg_links=allow_links,
                thread_id=ts.delivery_thread,
                msg_thread_map=(msg_thread_map if cand_link_ids else None),
                return_receipts=True,
                valid_msg_ids=(valid_link_ids if cand_link_ids else None),
                already_typed_ms=_already_typed_ms,
                is_dm=ts.is_dm,
            )
            if ts.sent_receipts:
                ts.tctx.ledger.mark_first_useful()
        except PartialSendError as pe:
            ts.sent_receipts = list(pe.receipts)
            ts.err_txt = f"PartialSendError: {pe.cause}"[:300]
            if isinstance(pe.cause, (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError)):
                await self._handle_chat_access_error(ts.chat_id, str(cur_chat.get("title") or ""), pe.cause)
            else:
                log.warning("Partial burst send chat=%s (%d sent): %s", ts.chat_id, len(ts.sent_receipts), pe.cause)
        except FloodCooldownActive as fc:
            ts.err_txt = str(fc)[:300]
            log.warning("Outbound skipped due to FloodCooldownActive chat=%s: %s", ts.chat_id, fc)
        except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
            ts.err_txt = f"{type(ae).__name__}: {ae}"[:300]
            await self._handle_chat_access_error(ts.chat_id, str(cur_chat.get("title") or ""), ae)
        ts.sender_pacing_ms = int((time.monotonic() - _send_t0) * 1000)
        extra_out_n = len(ts.sent_receipts) if ts.tctx.sent_media_in_turn else max(0, len(ts.sent_receipts) - 1)
        if extra_out_n > 0 and bool(cur_chat.get("strict_hard_limits")):
            try:
                await self.quotas.record_extra_outgoing(ts.chat_id, delta_msg=extra_out_n)
            except Exception:
                pass
        for rc in ts.sent_receipts:
            _rc_rep = int(rc.get("reply_to") or 0)
            if _rc_rep > int(ts.msg_id or 0) and _rc_rep not in ts.series_ids:
                try:
                    _rep_row_cov = await self.db.get_message_by_id(ts.chat_id, _rc_rep)
                    if (
                        _rep_row_cov
                        and not _rep_row_cov.get("is_bot")
                        and int(_rep_row_cov.get("sender_id") or 0) == int(ts.sender_id or 0)
                        and int(_rep_row_cov.get("thread_id") or 0) == int(ts.delivery_thread or 0)
                        and _rc_rep in getattr(ts.tctx, "verified_msg_ids", set())
                    ):
                        ts.series_ids.append(_rc_rep)
                        self._cover_series(ts.chat_id, [_rc_rep], ts.turn_id)
                except Exception:
                    pass
            await self._save_bot_message(
                ts.chat_id,
                int(rc["msg_id"]),
                str(rc.get("clean_text") or rc.get("text") or ""),
                rc.get("reply_to"),
                thread_id=ts.delivery_thread,
            )

    if ts.tctx.started_bg_job_ids and getattr(self, "bg_tasks", None) is not None:
        _origin_ids = list(
            dict.fromkeys(
                [int(rc["msg_id"]) for rc in (ts.sent_receipts or ()) if int(rc.get("msg_id") or 0) > 0]
                + [int(m) for m in (ts.tctx.sent_msg_ids_in_turn or ()) if int(m or 0) > 0]
            )
        )[:8]
        _origin_parts = [
            str(rc.get("clean_text") or rc.get("text") or "").strip()
            for rc in (ts.sent_receipts or ())
            if str(rc.get("clean_text") or rc.get("text") or "").strip()
        ]
        if not _origin_parts and ts.tctx.sent_texts_in_turn:
            _origin_parts = [str(t).strip() for t in ts.tctx.sent_texts_in_turn if str(t).strip()]
        _origin_txt = "\n".join(_origin_parts)
        if _origin_ids or _origin_txt:
            for _started_jid in list(ts.tctx.started_bg_job_ids):
                try:
                    await self.bg_tasks.record_origin_reply(_started_jid, _origin_ids, _origin_txt)
                except Exception:
                    pass

    # Zero-roundtrip inline `[sticker: ...]` / `[gif: ...]` delivery (autonomous expressive stickers/GIFs!)
    if has_inline_media and ts.inline_media_tags and not ts.tctx.sent_media_in_turn:
        im_kind, im_val = ts.inline_media_tags[0]
        if ts.sent_receipts:
            await asyncio.sleep(0.35)
        _im_t0 = time.monotonic()
        _im_doc_id = int(im_val) if (im_val.isdigit() and len(im_val) >= 5) else 0
        _im_is_em = bool(not _im_doc_id and len(im_val) <= 8 and not re.search(r"[A-Za-zА-Яа-яЁё0-9]", im_val))
        _im_query = "" if (_im_doc_id or _im_is_em) else im_val
        _im_emoji = im_val if _im_is_em else ""
        try:
            # _send_sticker_by_id already falls back to live search on miss / weak local match — no double live call!
            _im_out = await ts.executor._send_sticker_by_id(
                doc_id=_im_doc_id,
                query=_im_query,
                emoji=_im_emoji,
                kind=im_kind,
            )
            ts.trace_steps.append({
                "step": len(ts.trace_steps) + 1,
                "tool": f"inline_{im_kind}",
                "args": im_val[:80],
                "out": str(_im_out or "")[:160],
                "ms": int((time.monotonic() - _im_t0) * 1000),
                "ok": bool(ts.tctx.sent_media_in_turn),
            })
        except Exception as _im_err:
            log.warning("Inline %s delivery failed chat=%s val=%r: %s", im_kind, ts.chat_id, im_val[:40], _im_err)
            ts.trace_steps.append({
                "step": len(ts.trace_steps) + 1,
                "tool": f"inline_{im_kind}",
                "args": im_val[:80],
                "out": f"error: {_im_err}"[:160],
                "ms": int((time.monotonic() - _im_t0) * 1000),
                "ok": False,
            })
        # The sticker/GIF was his whole answer and did not go out: tell him the fact, he decides what to say instead.
        if (
            not ts.tctx.sent_media_in_turn
            and not ts.sent_receipts
            and not ts.sent_inline_reaction
            and not ts.tctx.replied_in_turn
            and not _unasked
        ):
            inline_reacts = []
            ts.final_text = await _answer_again(
                f"[СБОЙ]: {'GIF' if im_kind == 'gif' else 'стикер'} по запросу «{im_val[:60]}» не нашёлся и не отправлен, "
                f"это был весь твой ответ на #{ts.msg_id}. Ответь иначе: текстом, реакцией или `[SILENT]`, без тегов стикеров."
            )
            if _is_silent_token(ts.final_text):
                ts.final_text = ""
            if ts.final_text:
                try:
                    _fb_chat = ts.tctx.chat or ts.chat
                    _fb_cap = int(_fb_chat.get("max_burst_override") or 0)
                    _fb_max = int(ts.persona.get("max_burst") or self.settings.max_burst_messages)
                    if _fb_cap > 0:
                        _fb_max = min(_fb_max, _fb_cap)
                    for rc in await self.sender.send_burst(
                        self.client, ts.chat_id, ts.final_text, reply_to=ts.reply_anchor,
                        burst_enabled=(bool(ts.persona.get("burst_enabled", 1)) and _fb_max > 1),
                        max_burst=_fb_max,
                        thread_id=ts.delivery_thread, allow_tg_links=bool(_fb_chat.get("allow_tg_links", 1)),
                        return_receipts=True, is_dm=ts.is_dm,
                    ):
                        ts.sent_receipts.append(rc)
                        await self._save_bot_message(
                            ts.chat_id, int(rc["msg_id"]), str(rc.get("clean_text") or rc.get("text") or ""),
                            rc.get("reply_to"), thread_id=ts.delivery_thread,
                        )
                except Exception as _fb_e:
                    log.warning("Reply after a missing sticker was not sent chat=%s: %s", ts.chat_id, _fb_e)
