"""SlavikUserbot layer: TgGate (extracted from tg_client.py in v40.5 W2b)."""
from __future__ import annotations

from .tg_base import (
    Any,
    DEFAULT_CONTEXT_AI_CONDITION,
    Optional,
    asyncio,
    emit_event,
    extract_text_with_entity_urls,
    json,
    log,
    real_reply_to_msg_id,
    time,
)
from .tg_core import TgCore


class TgGate(TgCore):
    async def _ctx_decision_reply_note(self, event, chat_id: int) -> str:
        """Who and what the new message replies to: Decision-1 must see that "Ты про что?" was asked of someone else."""
        rep_id = real_reply_to_msg_id(event) or 0
        if not rep_id:
            return ""
        row: Optional[dict[str, Any]] = None
        try:
            row = await self.db.get_message_by_id(chat_id, rep_id)
        except Exception:
            row = None
        who = ""
        body = ""
        if row:
            who = "Славику (мне)" if row.get("is_bot") else str(row.get("sender_name") or "участнику")
            body = str(row.get("text") or row.get("media_desc") or "").replace("\n", " ").strip()
        else:
            try:
                rep = await event.get_reply_message()
                if rep is not None:
                    snd = await rep.get_sender()
                    is_me = bool(self.me and getattr(snd, "id", None) == self.me.id)
                    who = "Славику (мне)" if is_me else (
                        " ".join(x for x in (getattr(snd, "first_name", ""), getattr(snd, "last_name", "")) if x).strip() or "участнику"
                    )
                    body = extract_text_with_entity_urls(rep).replace("\n", " ").strip()
            except Exception:
                pass
        if not who:
            return f" (ответ на сообщение #{rep_id})"
        return f" (ответ {who}: «{body[:160]}»)" if body else f" (ответ {who})"

    async def _ctx_decision_feedback_note(self, chat_id: int, hours: float = 24.0) -> str:
        """How the chat met Slavik's recent autonomous messages (follow-ups and replies), for Decision-1."""
        try:
            cur = await self.db.ro_conn.execute(
                """SELECT actor_name, preview FROM chat_feedback
                   WHERE chat_id = ? AND ts >= ? AND trigger_kind IN ('context_ai', 'spontaneous')
                     AND feedback_kind IN ('reply_to_bot', 'post_autonomous_followup')
                     AND length(trim(preview)) >= 3
                   ORDER BY id DESC LIMIT 4""",
                (int(chat_id), time.time() - hours * 3600.0),
            )
            rows = await cur.fetchall()
        except Exception:
            return ""
        if not rows:
            return ""
        items = [f"{str(r[0] or 'участник')[:30]}: «{str(r[1] or '')[:120]}»" for r in rows]
        return "Как чат отвечал на недавние самостоятельные реплики Славика: " + "; ".join(items)

    async def _ctx_decision_saturation_note(self, chat_id: int, thread_id: int = 0) -> tuple[str, int, int]:
        """Count recent uninvited replies in the last 10m and consecutive ignored autonomous turns in the last 20m."""
        conn = getattr(self.db, "ro_conn", None) or getattr(self.db, "conn", None)
        if conn is None:
            return "", 0, 0
        now = time.time()
        try:
            cur = await conn.execute(
                """SELECT id, ts, trigger_msg_id, sent_msg_ids_json
                   FROM turn_traces
                   WHERE chat_id = ? AND ts >= ?
                     AND trigger_kind IN ('context_ai', 'spontaneous')
                     AND COALESCE(suppressed_reason, '') = ''
                   ORDER BY id DESC LIMIT 4""",
                (int(chat_id), now - 1200.0),
            )
            rows = await cur.fetchall()
        except Exception:
            return "", 0, 0
        if not rows:
            return "", 0, 0
        recent_10m = sum(1 for r in rows if (now - float(r[1] or 0.0)) <= 600.0)
        consecutive_ignored = 0
        for r in rows:
            age_s = now - float(r[1] or 0.0)
            if age_s < 25.0:
                # Give humans at least 25s to read and respond before counting a turn as ignored.
                continue
            trig_mid = int(r[2] or 0)
            sent_ids: set[int] = set()
            try:
                raw_ids = json.loads(str(r[3] or "[]"))
                if isinstance(raw_ids, list):
                    sent_ids = {int(x) for x in raw_ids if str(x).isdigit()}
            except Exception:
                sent_ids = set()
            engaged = False
            try:
                cur_m = await conn.execute(
                    """SELECT msg_id, is_bot, reply_to_msg_id, text
                       FROM messages
                       WHERE chat_id = ? AND msg_id > ?
                       ORDER BY msg_id ASC LIMIT 6""",
                    (int(chat_id), trig_mid),
                )
                after_rows = await cur_m.fetchall()
                for ar in after_rows:
                    if ar[1]:
                        sent_ids.add(int(ar[0] or 0))
                        continue
                    rep_id = int(ar[2] or 0)
                    txt_l = str(ar[3] or "").lower()
                    if (rep_id and rep_id in sent_ids) or ("славик" in txt_l):
                        engaged = True
                        break
                if not engaged and sent_ids:
                    ph = ",".join("?" for _ in sent_ids)
                    cur_rx = await conn.execute(
                        f"SELECT 1 FROM message_reactions WHERE chat_id = ? AND is_bot_self = 0 AND msg_id IN ({ph}) LIMIT 1",
                        (int(chat_id), *sent_ids),
                    )
                    if await cur_rx.fetchone():
                        engaged = True
            except Exception:
                break
            if engaged:
                break
            consecutive_ignored += 1
        note = ""
        if recent_10m > 0:
            if consecutive_ignored >= 2:
                note = (
                    f"Активность Славика: за последние 10 мин он сам вклинивался {recent_10m} раз(а), "
                    f"и последние {consecutive_ignored} реплики чат проигнорировал — сейчас стоит говорить только если повод реально яркий."
                )
            elif consecutive_ignored == 1:
                note = (
                    f"Активность Славика: за последние 10 мин он сам вклинивался {recent_10m} раз(а) "
                    "(последнюю реплику чат проигнорировал — не части с комментариями)."
                )
            elif recent_10m >= 2:
                note = f"Активность Славика: за последние 10 мин он уже сам вклинивался {recent_10m} раз(а) — не перегружай чат."
        return note, recent_10m, consecutive_ignored

    async def _decide_context_reply(self, event, text: str, chat: dict[str, Any]) -> bool:
        """Context-aware trigger powered by Gemini Decision-1 (`decision_evaluate`).
        Evaluates recent chat context to decide whether Славик should naturally join the conversation.
        Fail-closed on errors/timeouts and guarded by per-chat cooldown + single-flight lock."""
        chat_id = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
        cur_mid = int(getattr(event, "id", 0) or 0)
        if not chat_id:
            return False
        raw_txt = (text or "").strip()
        has_media = bool(getattr(getattr(event, "message", None), "media", None))
        if len(raw_txt) < 4 and not has_media:
            self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:short_msg")
            emit_event(
                "context_decision_skip",
                chat_id=chat_id,
                msg_id=cur_mid,
                ok=True,
                echo_info=False,
                data={"reason": "short_msg", "len": len(raw_txt)},
            )
            return False
        # Avoid triggering on other bots in contextual mode
        sender_uid = int(getattr(event, "sender_id", 0) or 0)
        try:
            snd = await event.get_sender()
            if snd and getattr(snd, "bot", False):
                self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:other_bot")
                emit_event(
                    "context_decision_skip",
                    chat_id=chat_id,
                    user_id=sender_uid,
                    msg_id=cur_mid,
                    ok=True,
                    echo_info=False,
                    data={"reason": "other_bot"},
                )
                return False
            if snd and getattr(snd, "id", None):
                sender_uid = int(snd.id)
            sender_name = (
                " ".join(x for x in (getattr(snd, "first_name", ""), getattr(snd, "last_name", "")) if x).strip()
                or getattr(snd, "username", "")
                or "Участник"
            )
        except Exception:
            sender_name = "Участник"

        now = time.time()
        thread_id = self._extract_thread_id(getattr(event, "message", None))
        _msg_obj = getattr(event, "message", None)
        _rt_obj = getattr(_msg_obj, "reply_to", None)
        _raw_rep_id = int(
            getattr(_rt_obj, "reply_to_msg_id", 0)
            or getattr(_msg_obj, "reply_to_msg_id", 0)
            or 0
        )
        if _rt_obj and getattr(_rt_obj, "forum_topic", False) and getattr(_rt_obj, "reply_to_top_id", None) is None:
            cur_reply_to_id = 0
        elif thread_id > 0 and _raw_rep_id == thread_id:
            cur_reply_to_id = 0
        else:
            cur_reply_to_id = _raw_rep_id

        try:
            cooldown_sec = max(5, min(3600, int(chat.get("context_reply_cooldown_sec") or 25)))
        except (TypeError, ValueError):
            cooldown_sec = 25
        cd_key = (chat_id, thread_id)
        last_ts_map = getattr(self, "_last_ctx_decision_ts", None)
        if last_ts_map is None:
            last_ts_map = {}
            self._last_ctx_decision_ts = last_ts_map
        elapsed_cd = now - float(last_ts_map.get(cd_key, last_ts_map.get(chat_id, 0.0)) or 0.0)

        inflight_set = getattr(self, "_ctx_decision_inflight", None)
        if inflight_set is None:
            inflight_set = set()
            self._ctx_decision_inflight = inflight_set
        if cd_key in inflight_set:
            self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:inflight")
            emit_event(
                "context_decision_skip",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=True,
                echo_info=False,
                data={"reason": "inflight", "thread_id": thread_id},
            )
            return False

        recent = await self.db.get_recent_messages(
            chat_id, limit=12, thread_id=thread_id if thread_id > 0 else None
        )
        prior_recent = [r for r in recent if int(r.get("msg_id") or 0) != cur_mid]
        _rep_row_d1 = (
            next((r for r in prior_recent if int(r.get("msg_id") or 0) == cur_reply_to_id), None)
            if cur_reply_to_id > 0
            else None
        )
        _rep_is_media_target = bool(
            _rep_row_d1
            and (_rep_row_d1.get("media_type") or _rep_row_d1.get("media_desc"))
            and len(str(_rep_row_d1.get("text") or "").strip()) < 24
        )
        active_slavik_dialogue = False
        if (cur_reply_to_id == 0 or _rep_is_media_target) and prior_recent:
            for _rr in prior_recent[-3:]:
                if _rr.get("is_bot") and (now - float(_rr.get("ts") or 0.0)) <= 180.0:
                    active_slavik_dialogue = True
                    break

        sat_note, recent_auto_10m, consecutive_ignored = await self._ctx_decision_saturation_note(chat_id, thread_id)
        if consecutive_ignored >= 2:
            eff_interject_cd = min(240, max(cooldown_sec * 4, 150))
        elif consecutive_ignored == 1:
            eff_interject_cd = min(180, max(int(cooldown_sec * 2.5), 75))
        elif recent_auto_10m >= 3:
            eff_interject_cd = min(180, max(int(cooldown_sec * 2.0), 90))
        else:
            eff_interject_cd = cooldown_sec

        interject_in_cooldown = elapsed_cd < eff_interject_cd
        eff_min_cd = 3.0 if active_slavik_dialogue else float(eff_interject_cd)
        if elapsed_cd < eff_min_cd:
            rem_cd = round(eff_min_cd - elapsed_cd, 1)
            self._record_trigger_meta(chat_id, cur_mid, reason=f"ctx_skip:cooldown({rem_cd}s)")
            emit_event(
                "context_decision_skip",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=True,
                echo_info=False,
                data={
                    "reason": "cooldown",
                    "remaining_sec": rem_cd,
                    "cooldown_sec": cooldown_sec,
                    "eff_interject_cd": eff_interject_cd,
                    "consecutive_ignored": consecutive_ignored,
                    "recent_auto_10m": recent_auto_10m,
                    "thread_id": thread_id,
                },
            )
            return False

        try:
            threshold = max(0.40, min(0.95, float(chat.get("context_reply_threshold") or 0.68)))
        except (TypeError, ValueError):
            threshold = 0.68

        inflight_set.add(cd_key)
        t0_dec = time.monotonic()
        state_str = ""
        recent_mids: list[int] = []
        try:
            reply_note = await self._ctx_decision_reply_note(event, chat_id)
            feedback_note = await self._ctx_decision_feedback_note(chat_id)
            if sat_note:
                feedback_note = f"{sat_note}\n{feedback_note}" if feedback_note else sat_note
            cur_media_desc = ""
            if not raw_txt and has_media:
                for r in recent:
                    if int(r.get("msg_id") or 0) == cur_mid and r.get("media_desc"):
                        cur_media_desc = f"[{r.get('media_type') or 'медиа'}: {str(r.get('media_desc'))[:260]}]"
                        break
                if not cur_media_desc and cur_mid > 0 and hasattr(self.db, "get_message_by_id"):
                    try:
                        cur_row_db = await self.db.get_message_by_id(chat_id, cur_mid)
                        if cur_row_db and cur_row_db.get("media_desc"):
                            cur_media_desc = f"[{cur_row_db.get('media_type') or 'медиа'}: {str(cur_row_db.get('media_desc'))[:260]}]"
                    except Exception:
                        pass
                if not cur_media_desc:
                    self._record_trigger_meta(chat_id, cur_mid, reason="ctx_skip:bare_media_no_desc")
                    emit_event(
                        "context_decision_skip",
                        chat_id=chat_id,
                        user_id=sender_uid,
                        msg_id=cur_mid,
                        ok=True,
                        echo_info=False,
                        data={"reason": "bare_media_no_desc"},
                    )
                    return False
            latest_body = raw_txt[:400] or cur_media_desc
            from .context_threads import build_decision1_thread_state
            state_str, recent_mids = await build_decision1_thread_state(
                self.db,
                chat_id=chat_id,
                chat_title=str(chat.get("title") or chat_id),
                thread_id=thread_id,
                cur_mid=cur_mid,
                sender_name=sender_name,
                latest_body=latest_body,
                reply_to_id=cur_reply_to_id,
                reply_note=reply_note,
                feedback_note=feedback_note,
                recent_msgs=recent,
            )
            custom_cond = str(chat.get("context_ai_condition") or "").strip()[:1200]
            use_custom_cond = bool(custom_cond and custom_cond != DEFAULT_CONTEXT_AI_CONDITION.strip())
            if use_custom_cond:
                q_map = {
                    "should_reply": {
                        "type": "noul",
                        "instructions": (
                            "Оцени по условию владельца чата ниже, должен ли живой участник Славик "
                            "вмешаться в беседу прямо сейчас на [НОВОЕ СООБЩЕНИЕ]:\n"
                            f"{custom_cond}"
                        ),
                        "criteria": {
                            "true": f"Ситуация в чате и [НОВОЕ СООБЩЕНИЕ] соответствует условию вмешательства: {custom_cond[:600]}",
                            "false": (
                                "Условие вмешательства владельца не выполнено, реплика не требует участия Славика "
                                "или беседа идёт строго мимо заданного правила."
                            ),
                        },
                    }
                }
            else:
                q_map = {
                    "addressed_to_slavik": {
                        "type": "noul",
                        "instructions": (
                            "Обращается ли автор [НОВОЕ СООБЩЕНИЕ] прямо к Славику (отвечает на недавний вопрос/реплику Славика, "
                            "продолжает активный диалог именно с ним или даёт ему задачу/уточнение без слова «Славик» и без кнопки Reply)?"
                        ),
                        "criteria": {
                            "true": (
                                "По контексту последних сообщений в этой ветке автор явно пишет именно Славику: "
                                "отвечает на его недавнюю реплику по существу, продолжает рассказ ему или уточняет задачу/поиск/арт "
                                "(например «другой стиль», «убери ватермарку», «следующая задача») — даже если Славик только что говорил."
                            ),
                            "false": (
                                "Реплика адресована другому человеку или другому боту (по имени/реплаю), это общий вброс в чат "
                                "или короткая закрывающая реакция без новой мысли/просьбы («ок», «спасибо», «хехе», «круто», «ахах», «понятно»)."
                            ),
                        },
                    },
                    "other_dialogue_or_target": {
                        "type": "noul",
                        "instructions": (
                            "Адресовано ли [НОВОЕ СООБЩЕНИЕ] конкретному другому участнику (личный вопрос ему, разборка/спор двоих, "
                            "ответ внутри чужого диалога 1-на-1, где третьему влезать неловко или лишне)?"
                        ),
                        "criteria": {
                            "true": (
                                "Сообщение — прямой вопрос, наезд, ответ или реплика внутри чужого разговора 1-на-1 между другими участниками "
                                "(например «И чо как?», «Это рофл?», личный спор двоих, перепалка без участия Славика)."
                            ),
                            "false": (
                                "Это открытый вброс в общий чат, общая тема для всех, прямое продолжение разговора со Славиком "
                                "или ситуация, где знакомому человеку реально плохо и уместно поддержать."
                            ),
                        },
                    },
                    "should_reply": {
                        "type": "noul",
                        "instructions": (
                            "Если живой друг Славик молча читает чат: стоит ли ему вклиниться именно сейчас на [НОВОЕ СООБЩЕНИЕ], "
                            "потому что момент реально яркий/открытый и есть свежий ход, или лучше промолчать и не комментировать всё подряд?"
                        ),
                        "criteria": {
                            "true": (
                                "Открытая яркая история, абсурдный поворот, общий вопрос в зал, свежая новость/мем без чужого спора 1-на-1 "
                                "или живому знакомому реально плохо/на него наехали — реплика Славика здесь попадёт в кассу, а не прозвучит как дежурный комментарий."
                            ),
                            "false": (
                                "Обычный поток чужого разговора, обрывок мысли из серии коротких сообщений, спор/разборка других людей, "
                                "реплика на которую можно только поддакнуть, пересказать слова автора, прочитать непрошеную лекцию/фактчек "
                                "или вставить дежурный комментарий; либо Славик уже недавно влезал в чат и его проигнорировали."
                            ),
                        },
                    },
                }
            _dec_allow_nsfw = bool(chat.get("allow_nsfw", 0))
            _dec_to = 10.0 if _dec_allow_nsfw else 8.0
            res = await asyncio.wait_for(
                self.llm.decision_evaluate(
                    state=state_str,
                    questions=q_map,
                    model="gemini-decision-2",
                    session_key=f"ctx_reply_{chat_id}",
                    timeout=_dec_to,
                    allow_nsfw=_dec_allow_nsfw,
                ),
                timeout=_dec_to + 1.5,
            )
            lat_ms = int((time.monotonic() - t0_dec) * 1000)
            answers_all = res.get("answers") or {}
            ans = answers_all.get("should_reply") or {}
            ans_addr = answers_all.get("addressed_to_slavik") or {}
            ans_other = answers_all.get("other_dialogue_or_target") or {}
            interject_score = float(ans.get("noul") or 0.0)
            addr_score = float(ans_addr.get("noul") or 0.0) if ans_addr else 0.0
            other_score = float(ans_other.get("noul") or 0.0) if ans_other else 0.0
            used_mdl = str(res.get("model") or "gemini-decision-2")
            low_used_mdl = used_mdl.lower()
            is_scaledown_mdl = ("scaledown" in low_used_mdl) or ("classify-1" in low_used_mdl)
            is_d2_mdl = "decision-2" in low_used_mdl
            is_luna_mdl = "luna-decision" in low_used_mdl
            if use_custom_cond:
                eff_threshold = max(0.54, round(threshold - 0.06, 3)) if is_scaledown_mdl else threshold
            elif is_d2_mdl:
                # Calibrated on 27 real Kubik slices: bad butt-ins 0.06-0.43, vivid open moments 0.66-0.86.
                eff_threshold = max(0.46, round(threshold - 0.14, 3))
            elif is_luna_mdl:
                # On the strict 3-question rubric, luna scores bad butt-ins 0.08-0.20 and open moments 0.48-0.73.
                eff_threshold = max(0.42, round(threshold - 0.20, 3))
            elif is_scaledown_mdl:
                eff_threshold = max(0.54, round(threshold - 0.06, 3))
            else:
                eff_threshold = threshold
            # "It was meant for Slavik" without his name or a reply is only a guess, so it needs to be a sure one.
            addr_threshold = 0.62 if is_scaledown_mdl else 0.72
            _reply_to_other_text = bool(cur_reply_to_id != 0 and not _rep_is_media_target)
            eff_addr_threshold = (0.74 if is_scaledown_mdl else 0.82) if _reply_to_other_text else addr_threshold
            addr_reply_other_veto = bool(ans_addr) and _reply_to_other_text and (addr_threshold <= addr_score < eff_addr_threshold)
            addr_ok = bool(ans_addr) and (addr_score >= eff_addr_threshold)
            other_veto = bool(ans_other) and (other_score >= 0.60)
            eff_interject_threshold = (
                min(0.92, round(eff_threshold + 0.10, 3))
                if (_reply_to_other_text and other_score >= 0.40)
                else eff_threshold
            )
            interject_score_ok = (not other_veto) and (interject_score >= eff_interject_threshold)
            interject_ok = (not interject_in_cooldown) and interject_score_ok
            ok = addr_ok or interject_ok
            score = max(addr_score, interject_score) if addr_ok else interject_score
            in_tok = int((res.get("usage") or {}).get("input_tokens") or 0)
            # Full cooldown after an actual reply; short <=8s anti-burst window after skip so real follow-ups aren't muted.
            if ok:
                last_ts_map[cd_key] = time.time()
            else:
                skip_cd = min(8.0, cooldown_sec * 0.25)
                last_ts_map[cd_key] = time.time() - max(0.0, eff_interject_cd - skip_cd)
            if addr_ok:
                reason_s = f"addressed={addr_score:.3f} >= {eff_addr_threshold:.2f} (interject={interject_score:.3f}/{eff_interject_threshold:.2f}, other={other_score:.3f})"
                trig_reason = f"context_ai:addressed({addr_score:.3f}>={eff_addr_threshold:.2f})"
            else:
                veto_note = f" [veto:reply_to_other<{eff_addr_threshold:.2f}]" if addr_reply_other_veto else ""
                other_note = f" [veto:other_1on1={other_score:.2f}]" if other_veto else ""
                cd_note = f" [cooldown:{eff_interject_cd}s]" if (interject_in_cooldown and interject_score_ok) else ""
                reason_s = (
                    f"score={interject_score:.3f} {'>=' if interject_score_ok else '<'} threshold={eff_interject_threshold:.2f}{other_note}{cd_note}"
                    + (f" (addressed={addr_score:.3f}/{eff_addr_threshold:.2f}{veto_note})" if ans_addr else "")
                )
                trig_reason = f"context_ai({interject_score:.3f}{'>=' if interject_score_ok else '<'}{eff_interject_threshold:.2f}{other_note}{cd_note})"
            dec_id = 0
            if hasattr(self.db, "log_decision"):
                try:
                    dec_id = await self.db.log_decision(
                        subsystem="context_ai",
                        decision=("reply" if ok else "skip"),
                        chat_id=chat_id,
                        thread_id=thread_id,
                        msg_id=cur_mid,
                        user_id=sender_uid,
                        score=round(score, 4),
                        threshold=round(eff_addr_threshold if addr_ok else eff_interject_threshold, 4),
                        model=used_mdl,
                        latency_ms=lat_ms,
                        reason=reason_s,
                        input_state=state_str,
                        meta={
                            "recent_msg_ids": recent_mids[-10:],
                            "cooldown_sec": cooldown_sec,
                            "eff_interject_cd": eff_interject_cd,
                            "recent_auto_10m": recent_auto_10m,
                            "consecutive_ignored": consecutive_ignored,
                            "sender_name": sender_name[:60],
                            "raw_ans": ans,
                            "addressed_score": round(addr_score, 4) if ans_addr else None,
                            "other_score": round(other_score, 4) if ans_other else None,
                            "other_veto": other_veto,
                            "interject_score": round(interject_score, 4),
                            "addressed_triggered": addr_ok,
                            "addressed_reply_other_veto": addr_reply_other_veto,
                            "active_slavik_dialogue": active_slavik_dialogue,
                            "interject_in_cooldown": interject_in_cooldown,
                            "input_tokens": in_tok,
                            "custom_condition_used": use_custom_cond,
                        },
                    )
                except Exception as e_dl:
                    log.debug("log_decision skipped: %s", e_dl)
            self._on_helper_state("initiative", True)
            self._record_trigger_meta(
                chat_id,
                cur_mid,
                reason=trig_reason,
                decision_score=round(score, 4),
                decision_threshold=round(addr_threshold if addr_ok else threshold, 4),
                decision_log_id=dec_id,
            )
            emit_event(
                "context_decision",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=True,
                ms=lat_ms,
                max_str=3500,
                state={
                    "triggered": ok,
                    "mode": "context_ai",
                    "thread_id": thread_id,
                    "addressed": addr_ok,
                },
                data={
                    "score": round(score, 4),
                    "addressed_score": round(addr_score, 4) if ans_addr else None,
                    "interject_score": round(interject_score, 4),
                    "threshold": round(addr_threshold if addr_ok else threshold, 2),
                    "model": used_mdl,
                    "sender": sender_name[:50],
                    "reason": reason_s,
                    "decision_log_id": dec_id,
                    "recent_msg_ids": recent_mids[-10:],
                    "input_tokens": in_tok,
                    "input_state": state_str[:3000],
                },
                echo_info=ok,
            )
            return ok
        except Exception as e:
            from .llm import DecisionProviderCooldownError
            lat_ms = int((time.monotonic() - t0_dec) * 1000)
            is_cd_err = isinstance(e, DecisionProviderCooldownError) or ("429" in str(e) and "cooldown" in str(e).lower())
            dec_kind = "provider_cooldown" if is_cd_err else "provider_error"
            log.debug("Context reply decision failed chat=%s (%s, fail-closed): %s", chat_id, dec_kind, e)
            err_s = f"{type(e).__name__}: {str(e)[:200]}"
            self._on_helper_state("initiative", False, "" if is_cd_err else str(e)[:400])
            dec_id = 0
            if hasattr(self.db, "log_decision"):
                try:
                    dec_id = await self.db.log_decision(
                        subsystem="context_ai",
                        decision=dec_kind,
                        chat_id=chat_id,
                        thread_id=thread_id,
                        msg_id=cur_mid,
                        user_id=sender_uid,
                        score=None,
                        threshold=round(threshold, 4),
                        model="gemini-decision-2",
                        latency_ms=lat_ms,
                        reason=err_s,
                        input_state=state_str,
                        meta={
                            "recent_msg_ids": recent_mids[-10:],
                            "sender_name": sender_name[:60],
                            "provider_unavailable": True,
                            "skip_category": dec_kind,
                        },
                    )
                except Exception:
                    pass
            self._record_trigger_meta(
                chat_id,
                cur_mid,
                reason=("ctx_provider_cooldown" if is_cd_err else f"ctx_error:{type(e).__name__}"),
                decision_log_id=dec_id,
            )
            emit_event(
                "context_decision",
                chat_id=chat_id,
                user_id=sender_uid,
                msg_id=cur_mid,
                ok=False,
                ms=lat_ms,
                max_str=3500,
                error=err_s,
                state={
                    "triggered": False,
                    "mode": "context_ai",
                    "thread_id": thread_id,
                    "provider_unavailable": True,
                    "skip_category": dec_kind,
                },
                data={
                    "threshold": round(threshold, 2),
                    "sender": sender_name[:50],
                    "decision_log_id": dec_id,
                    "skip_category": dec_kind,
                    "input_state": state_str[:3000],
                },
                echo_info=False,
            )
            return False
        finally:
            inflight_set.discard(cd_key)

