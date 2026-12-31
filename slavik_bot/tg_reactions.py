"""SlavikUserbot layer: TgReactions (extracted from tg_client.py in v40.5 W2b)."""
from __future__ import annotations

from .tg_base import (
    Any,
    ChannelPrivateError,
    ChatWriteForbiddenError,
    OrderedDict,
    UserBannedInChannelError,
    asyncio,
    emit_event,
    log,
    re,
    telemetry_scope,
    time,
    tl_utils,
)
from .tg_core import TgCore


class TgReactions(TgCore):
    async def _decide_deletion_reaction(self, chat: dict[str, Any], row: dict[str, Any], age_sec: float) -> bool:
        """Decision-1: would a short jab at someone who has just deleted their message be funny here and now?

        The deleted text itself is not shown to the judge: it may be private. Errors mean "no"."""
        chat_id = int(chat.get("chat_id") or 0)
        now = time.time()
        asked = getattr(self, "_last_deletion_ask_ts", None)
        if asked is None:
            asked = self._last_deletion_ask_ts = {}
        # A clean-up of twenty messages is one question, not twenty
        if now - float(asked.get(chat_id, 0.0)) < 60.0:
            return False
        asked[chat_id] = now
        sname = str(row.get("sender_name") or "Участник")
        tid = int(row.get("thread_id") or 0)
        recent = await self.db.get_recent_messages(chat_id, limit=10, thread_id=tid or None)
        lines = [
            f"{'Славик' if m.get('is_bot') else (m.get('sender_name') or 'Участник')}: "
            f"{str(m.get('text') or m.get('media_desc') or '').strip()[:200]}"
            for m in recent
        ]
        state = (
            f"Групповой чат «{chat.get('title') or chat_id}». Последние реплики (удалённой среди них нет):\n"
            + "\n".join(ln for ln in lines if not ln.endswith(": "))
            + f"\n\n[СОБЫТИЕ]: {sname} удаляет своё сообщение ({len(str(row.get('text') or ''))} знаков) "
            f"через {int(age_sec)} с после отправки."
        )
        try:
            thr = max(0.40, min(0.95, float(chat.get("context_reply_threshold") or 0.68)))
        except (TypeError, ValueError):
            thr = 0.68
        t0 = time.monotonic()
        try:
            nsfw = bool(chat.get("allow_nsfw", 0))
            res = await asyncio.wait_for(
                self.llm.decision_evaluate(
                    state=state,
                    questions={
                        "tease": {
                            "type": "noul",
                            "instructions": (
                                "Уместно ли участнику Славику прямо сейчас беззлобно, в пару слов подколоть автора за удалённое сообщение?"
                            ),
                            "criteria": {
                                "true": "Идёт живой разговор, исчезновение реплики заметно и забавно, подкол рассмешит и самого автора.",
                                "false": (
                                    "Похоже на правку опечатки или дубль (автор тут же написал заново), автор мог удалить личное или "
                                    "пожалеть о сказанном, разговор серьёзный или ссора, в чате тихо либо Славика просили не лезть."
                                ),
                            },
                        }
                    },
                    model="gemini-decision-2",
                    session_key=f"del_react_{chat_id}",
                    timeout=8.0,
                    allow_nsfw=nsfw,
                ),
                timeout=9.5,
            )
        except Exception as e:
            log.debug("Deletion decision failed chat=%s: %s", chat_id, e)
            return False
        score = float((((res.get("answers") or {}).get("tease")) or {}).get("noul") or 0.0)
        used = str(res.get("model") or "gemini-decision-2")
        if "scaledown" in used.lower() or "classify-1" in used.lower():
            thr = max(0.54, round(thr - 0.06, 3))
        ok = score >= thr
        try:
            await self.db.log_decision(
                subsystem="deletion_react", decision="reply" if ok else "skip", chat_id=chat_id, thread_id=tid,
                msg_id=int(row.get("msg_id") or 0), user_id=int(row.get("sender_id") or 0), score=round(score, 4),
                threshold=thr, model=used, latency_ms=int((time.monotonic() - t0) * 1000), input_state=state,
            )
        except Exception as e_dl:
            log.debug("log_decision skipped: %s", e_dl)
        return ok

    async def _handle_deleted(self, event) -> None:
        chat_id = event.chat_id  # None for private chats / basic groups (Telegram doesn't say where)
        if not chat_id or not self.me or not self.client:
            return
        del_ids = [int(mid) for mid in (event.deleted_ids or []) if int(mid) > 0]
        if not del_ids:
            return
        # Read candidate rows BEFORE purging from DB so deletion-react can inspect them if enabled
        cand_rows: list[dict[str, Any]] = []
        for mid in del_ids[:5]:
            row = await self.db.get_message_by_id(chat_id, mid)
            if row:
                cand_rows.append(row)
        # ALWAYS purge deleted messages from DB + vector/FTS index regardless of allow_deletion_react!
        try:
            await self.db.delete_messages_by_ids(chat_id, del_ids)
        except Exception as e:
            log.debug("delete_messages_by_ids in _handle_deleted failed: %s", e)
        if getattr(self, "art", None) is not None and hasattr(self.art, "purge_art_originals"):
            try:
                self.art.purge_art_originals(chat_id, del_ids)
            except Exception:
                pass
        emit_event(
            "message_delete",
            chat_id=int(chat_id),
            data={"source": "telegram_event", "msg_ids": del_ids[:20], "count": len(del_ids)},
        )

        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled") or not chat.get("allow_deletion_react", 0):
            return
        if self._is_write_blocked(chat_id):
            return
        from . import tg_client as _tg_facade
        if not _tg_facade._in_active_hours(chat.get("active_hours", "")):
            return
        _, hour, _ = self.living._today_local()
        if 1 <= hour < 9:
            return
        for row in cand_rows[:3]:
            if not row or row.get("is_bot"):
                continue
            r_sid = int(row.get("sender_id") or 0)
            r_sun = str(row.get("sender_username") or "")
            if r_sid and r_sid != int(self.settings.owner_id or 0) and await self.db.is_user_ignored(r_sid, r_sun):
                continue
            age = time.time() - float(row.get("ts") or 0)
            txt = (row.get("text") or "").strip()
            if age > 180 or len(txt) < 6:
                continue
            if not await self._decide_deletion_reaction(chat, row, age):
                return
            # The cooldown is spent only on a real reaction, not on a "no".
            if not self.living.can_react_to_deletion(chat_id, cooldown_sec=600.0):
                return
            sname = row.get("sender_name") or "кто-то"
            aux = chat.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
            with telemetry_scope(chat_id=chat_id):
                res = await self.llm.chat_complete(
                    [{"role": "user", "content": (
                        f"Ты Славик. Участник {sname} только что написал в чат и сразу удалил своё сообщение. "
                        "Скинь ОДНУ короткую сухую ироничную реплику (2–7 слов, с Заглавной, без кавычек, без точки в конце, без `!`, без длинного тире « — » и без клише вроде «поздно, я всё видел ахаха» — каждый раз по-новому, живым языком). "
                        "СТРОГО не цитируй и не пересказывай удалённый текст — человек мог удалить что-то личное. "
                        "Не идёт шутка — ответь `[SILENT]`."
                    )}],
                    model=aux, temperature=0.92, reasoning_effort="none", max_tokens=200, session_key=f"del_{chat_id}",
                )
            line = (res.get("content") or "").strip().strip('"«»')
            if re.fullmatch(r"\s*`?\[?\s*SILENT\s*\]?`?\s*\.?\s*", line, flags=re.I):
                return
            line = re.sub(r"\s+[—–]\s+", ", ", line).strip()
            if len(line) <= 120 and line.endswith(".") and not line.endswith(".."):
                line = line[:-1].rstrip()
            if line and len(line) < 120 and txt.lower()[:20] not in line.lower():
                try:
                    receipts = await self.sender.send_burst(
                        self.client, chat_id, line, burst_enabled=False,
                        human_typos=bool(chat.get("human_typos", 0)),
                        allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                        return_receipts=True,
                    )
                    for rc in receipts:
                        await self._save_bot_message(chat_id, rc["msg_id"], rc["text"], rc.get("reply_to"))
                except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                    await self._handle_chat_access_error(chat_id, str(chat.get("title") or ""), ae)
            return

    async def _handle_reaction_update(self, upd) -> None:
        if not self.me or not getattr(upd, "reactions", None):
            return
        try:
            chat_id = tl_utils.get_peer_id(upd.peer)
        except Exception:
            return
        msg_id = int(getattr(upd, "msg_id", 0) or 0)
        if msg_id <= 0:
            return
        chat = await self.db.get_chat(chat_id)
        if not chat or not chat.get("enabled"):
            return
        own = self.sender.is_own_message(chat_id, msg_id)
        if not own:
            row = await self.db.get_message_by_id(chat_id, msg_id)
            own = bool(row and row.get("is_bot"))

        # 1. Extract full aggregate counts + peer reaction attributions for BOTH user messages and Slavik's messages!
        counts_map: dict[str, int] = {}
        for r_cnt in (getattr(upd.reactions, "results", None) or [])[:12]:
            em_c = getattr(getattr(r_cnt, "reaction", None), "emoticon", None) or "custom"
            c_val = int(getattr(r_cnt, "count", 0) or 0)
            if em_c and c_val > 0:
                counts_map[str(em_c)] = counts_map.get(str(em_c), 0) + c_val

        recent_r = getattr(upd.reactions, "recent_reactions", None) or []
        peer_list: list[dict[str, Any]] = []
        for rr in recent_r[:15]:
            uid_p = int(getattr(getattr(rr, "peer_id", None), "user_id", 0) or 0)
            em_p = getattr(getattr(rr, "reaction", None), "emoticon", "") or ""
            if not uid_p or not em_p:
                continue
            is_self_p = bool(self.me and uid_p == int(self.me.id))
            actor_nm = await self._resolve_reactor_name(chat_id, uid_p)
            peer_list.append({
                "uid": uid_p,
                "name": actor_nm,
                "emoji": em_p,
                "is_bot_self": is_self_p,
            })

        if hasattr(self.db, "upsert_message_reactions"):
            try:
                await self.db.upsert_message_reactions(
                    chat_id=chat_id,
                    msg_id=msg_id,
                    counts=counts_map,
                    peers=peer_list,
                    replace_peers=bool(recent_r) or (not counts_map),
                )
            except Exception as rx_e:
                log.debug("upsert_message_reactions skipped chat=%s msg=%s: %s", chat_id, msg_id, rx_e)

        # 2. Behavioral telemetry feedback strictly for reactions on SLAVIK's own messages
        if not own:
            return
        turns_map = getattr(self, "_recent_bot_turns", None) or {}
        turn_hit = turns_map.get((int(chat_id), int(msg_id)))
        db_turn_loaded = False
        for p_item in peer_list[:6]:
            uid = int(p_item["uid"])
            if p_item.get("is_bot_self") or uid == self.me.id:
                continue
            em = str(p_item["emoji"])
            actor_name = str(p_item.get("name") or "")
            key = (chat_id, msg_id, int(uid), em)
            seen_r = getattr(self, "_seen_reactions", None)
            if seen_r is None:
                seen_r = OrderedDict()
                self._seen_reactions = seen_r
            if key in seen_r:
                continue  # the same reaction is re-sent in every subsequent update
            now_r = time.time()
            seen_r[key] = now_r
            if hasattr(self, "proactive_pacing"):
                self.proactive_pacing.record_user_reaction(chat_id, now_r)
            while len(seen_r) > 5000:
                seen_r.popitem(last=False)
            if turn_hit is None and not db_turn_loaded and hasattr(self.db, "find_turn_by_sent_msg_id"):
                db_turn_loaded = True
                try:
                    turn_hit = await self.db.find_turn_by_sent_msg_id(chat_id, msg_id)
                except Exception:
                    turn_hit = None
            raw_cat = "neutral"
            try:
                if hasattr(self, "living") and hasattr(self.living, "classify_reaction"):
                    raw_cat = self.living.classify_reaction(em)[0]
            except Exception:
                raw_cat = "neutral"
            sent_lbl = "negative" if raw_cat == "toxic" else raw_cat
            if sent_lbl in ("positive", "negative"):
                try:
                    from .sticker_gif_engine import lookup_sent_msg_doc
                    hit_md = lookup_sent_msg_doc(chat_id, msg_id)
                    if hit_md is None and getattr(self, "memory_engine", None) is not None:
                        from .memory_engine.visual_memory import lookup_sent_media
                        sm_db = await lookup_sent_media(self.memory_engine, chat_id, msg_id)
                        if sm_db and str(sm_db.get("media_source") or "") in ("sticker", "gif"):
                            mk_s = str(sm_db.get("media_key") or "")
                            if mk_s.startswith("doc:") and mk_s[4:].isdigit():
                                hit_md = (str(sm_db["media_source"]), int(mk_s[4:]))
                    if hit_md is not None:
                        _hk, _hdid = hit_md
                        _delta = 1 if sent_lbl == "positive" else -1
                        if _hk == "gif" and hasattr(self.db, "bump_saved_gif_like"):
                            await self.db.bump_saved_gif_like(_hdid, delta=_delta)
                        elif _hk == "sticker" and hasattr(self.db, "bump_sticker_like"):
                            await self.db.bump_sticker_like(_hdid, delta=_delta)
                except Exception:
                    pass
            if not turn_hit and hasattr(self.db, "find_turn_by_sent_msg_id"):
                turn_hit = await self.db.find_turn_by_sent_msg_id(chat_id, msg_id)
            t_id = str((turn_hit or {}).get("turn_id") or "")
            tkind = str((turn_hit or {}).get("trigger_kind") or "")
            bot_ts = float((turn_hit or {}).get("ts") or 0.0)
            delay = round(max(0.0, now_r - bot_ts), 2) if bot_ts > 0 else None
            if hasattr(self.db, "log_chat_feedback"):
                try:
                    await self.db.log_chat_feedback(
                        chat_id=chat_id,
                        turn_id=t_id,
                        trigger_kind=tkind,
                        bot_msg_id=msg_id,
                        actor_user_id=int(uid),
                        actor_name=actor_name,
                        feedback_kind="reaction",
                        emoji=em,
                        sentiment=sent_lbl,
                        delay_sec=delay,
                    )
                except Exception:
                    pass
            emit_event(
                "chat_feedback_reaction",
                chat_id=chat_id,
                user_id=int(uid),
                msg_id=msg_id,
                turn_id=t_id or None,
                ok=True,
                echo_info=False,
                data={
                    "actor": actor_name,
                    "emoji": em,
                    "sentiment": sent_lbl,
                    "trigger_kind": tkind,
                    "delay_sec": delay,
                },
            )
            # v13: Record reaction observation with grounded turn_id & Slavik's message text as `author='code', status='candidate'`
            # so «Послевкусие» can interpret the full outcome without blindly stamping emoji labels into personal history!
            _me_rx = getattr(self, "memory_engine", None)
            if int(uid) > 0 and sent_lbl in ("positive", "funny", "negative") and hasattr(_me_rx, "add_relationship_event"):
                try:
                    ev_kind = "praise" if sent_lbl == "positive" else ("inside_joke" if sent_lbl == "funny" else "conflict")
                    bot_snip = ""
                    try:
                        b_row_rx = await self.db.get_message_by_id(chat_id, msg_id)
                        if b_row_rx:
                            bot_snip = re.sub(r"\s+", " ", str(b_row_rx.get("text") or b_row_rx.get("media_desc") or "")).strip()[:120]
                    except Exception:
                        bot_snip = ""
                    ev_txt = (
                        f"Поставил {em} на реплику Славика" + (f" («{bot_snip[:70]}»)" if bot_snip else "")
                        if sent_lbl in ("positive", "funny")
                        else f"Негативная реакция {em} на реплику Славика" + (f" («{bot_snip[:70]}»)" if bot_snip else "")
                    )
                    self._spawn_bg(
                        _me_rx.add_relationship_event(
                            chat_id=chat_id,
                            user_id=int(uid),
                            kind=ev_kind,
                            summary=ev_txt[:220],
                            msg_id=msg_id,
                            salience=4 if sent_lbl != "negative" else 5,
                            slavik_action=bot_snip[:160],
                            human_reaction=f"реакция {em}",
                            turn_id=t_id,
                            bot_msg_ids=[int(msg_id)] if int(msg_id or 0) > 0 else [],
                            author="code",
                            status="candidate",
                        )
                    )
                except Exception:
                    pass

