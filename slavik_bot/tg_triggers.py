"""SlavikUserbot layer: TgTriggers (extracted from tg_client.py in v40.5 W2b)."""
from __future__ import annotations

from .tg_base import (
    Any,
    Optional,
    OrderedDict,
    _classify_feedback_sentiment,
    emit_event,
    has_real_reply,
    re,
    time,
)
from .tg_gate import TgGate


class TgTriggers(TgGate):
    def _register_bot_turn(
        self,
        *,
        chat_id: int,
        bot_msg_ids: list[int],
        turn_id: str,
        trigger_kind: str,
        trigger_msg_id: int,
        thread_id: int = 0,
    ) -> None:
        if not chat_id or not bot_msg_ids:
            return
        now = time.time()
        turns_map = getattr(self, "_recent_bot_turns", None)
        if turns_map is None:
            turns_map = OrderedDict()
            self._recent_bot_turns = turns_map
        info = {
            "turn_id": str(turn_id),
            "trigger_kind": str(trigger_kind or "direct"),
            "ts": now,
            "trigger_msg_id": int(trigger_msg_id or 0),
            "thread_id": int(thread_id or 0),
            "bot_msg_id": int(bot_msg_ids[-1]),
            "followups_logged": 0,
        }
        for mid in bot_msg_ids:
            if int(mid) > 0:
                turns_map[(int(chat_id), int(mid))] = dict(info, bot_msg_id=int(mid))
        while len(turns_map) > 1000:
            turns_map.popitem(last=False)
        if trigger_kind in ("context_ai", "spontaneous"):
            auto_map = getattr(self, "_latest_autonomous_by_chat", None)
            if auto_map is None:
                auto_map = {}
                self._latest_autonomous_by_chat = auto_map
            auto_map[(int(chat_id), int(thread_id or 0))] = info

    async def _correlate_incoming_followup(
        self,
        *,
        chat_id: int,
        thread_id: int,
        msg_id: int,
        reply_to_id: Optional[int],
        sender_id: int,
        sender_name: str,
        text: str,
    ) -> None:
        """Correlate human replies to Slavik and post-autonomous follow-up messages back to turn_id."""
        if not hasattr(self.db, "log_chat_feedback"):
            return
        now = time.time()
        turns_map = getattr(self, "_recent_bot_turns", None) or {}
        if reply_to_id:
            hit = turns_map.get((int(chat_id), int(reply_to_id)))
            bot_ts = float(hit["ts"]) if hit else 0.0
            turn_id = str(hit["turn_id"]) if hit else ""
            tkind = str(hit["trigger_kind"]) if hit else ""
            is_bot_target = hit is not None
            if not is_bot_target:
                row = await self.db.get_message_by_id(chat_id, int(reply_to_id))
                if row and row.get("is_bot"):
                    is_bot_target = True
                    bot_ts = float(row.get("ts") or 0.0)
                    if hasattr(self.db, "find_turn_by_sent_msg_id"):
                        tr = await self.db.find_turn_by_sent_msg_id(chat_id, int(reply_to_id))
                        if tr:
                            turn_id = str(tr.get("turn_id") or "")
                            tkind = str(tr.get("trigger_kind") or "")
            if is_bot_target:
                delay = round(max(0.0, now - bot_ts), 2) if bot_ts > 0 else None
                fb_sent = _classify_feedback_sentiment(text, default="engaged")
                await self.db.log_chat_feedback(
                    chat_id=chat_id,
                    turn_id=turn_id,
                    trigger_kind=tkind,
                    bot_msg_id=int(reply_to_id),
                    actor_user_id=int(sender_id or 0),
                    actor_name=sender_name,
                    thread_id=thread_id, followup_msg_id=msg_id,
                    feedback_kind="reply_to_bot",
                    sentiment=fb_sent,
                    delay_sec=delay,
                    preview=text[:240],
                    meta={"reply_msg_id": int(msg_id), "thread_id": int(thread_id or 0)},
                )
                emit_event(
                    "chat_feedback_followup",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=turn_id or None,
                    ok=True,
                    echo_info=False,
                    data={
                        "feedback_kind": "reply_to_bot",
                        "sentiment": fb_sent,
                        "bot_msg_id": int(reply_to_id),
                        "trigger_kind": tkind,
                        "delay_sec": delay,
                        "preview": text[:160],
                    },
                )
                return

        auto_map = getattr(self, "_latest_autonomous_by_chat", None) or {}
        auto_hit = auto_map.get((int(chat_id), int(thread_id or 0)))
        if auto_hit is not None:
            age = now - float(auto_hit.get("ts") or 0.0)
            if 0.0 <= age <= 180.0 and int(auto_hit.get("followups_logged") or 0) < 2:
                auto_hit["followups_logged"] = int(auto_hit.get("followups_logged") or 0) + 1
                fb_auto_sent = _classify_feedback_sentiment(text, default="neutral")
                await self.db.log_chat_feedback(
                    chat_id=chat_id,
                    turn_id=str(auto_hit.get("turn_id") or ""),
                    trigger_kind=str(auto_hit.get("trigger_kind") or ""),
                    bot_msg_id=int(auto_hit.get("bot_msg_id") or 0),
                    actor_user_id=int(sender_id or 0),
                    actor_name=sender_name,
                    thread_id=thread_id, followup_msg_id=msg_id,
                    feedback_kind="post_autonomous_followup",
                    sentiment=fb_auto_sent,
                    delay_sec=round(age, 2),
                    preview=text[:240],
                    meta={"followup_msg_id": int(msg_id), "thread_id": int(thread_id or 0)},
                )
                emit_event(
                    "chat_feedback_followup",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=msg_id,
                    turn_id=str(auto_hit.get("turn_id") or "") or None,
                    ok=True,
                    echo_info=False,
                    data={
                        "feedback_kind": "post_autonomous_followup",
                        "sentiment": fb_auto_sent,
                        "bot_msg_id": int(auto_hit.get("bot_msg_id") or 0),
                        "trigger_kind": str(auto_hit.get("trigger_kind") or ""),
                        "delay_sec": round(age, 2),
                        "preview": text[:160],
                    },
                )

    async def _classify_trigger(self, event, text: str, chat: dict[str, Any], is_dm: bool) -> Optional[str]:
        """Classify why Slavik should reply: 'direct' | 'context_ai' | None."""
        cid = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
        mid = int(getattr(event, "id", 0) or 0)
        snd_id = int(getattr(event, "sender_id", 0) or 0)
        if snd_id and snd_id != int(self.settings.owner_id or 0):
            snd_un = str(getattr(getattr(event, "sender", None), "username", "") or "")
            if await self.db.is_user_ignored(snd_id, snd_un):
                self._record_trigger_meta(cid, mid, reason="ignored_sender")
                return None

        if is_dm:
            from .dm_bridge import check_dm_incoming_access
            dm_ok, dm_reason = await check_dm_incoming_access(
                self.client,
                self.db,
                self.games,
                snd_id,
                chat,
                is_owner=(snd_id == int(self.settings.owner_id or 0)),
                is_bot_sender=bool(getattr(getattr(event, "sender", None), "bot", False)),
            )
            self._record_trigger_meta(cid, mid, reason=dm_reason)
            return "direct" if dm_ok else None

        if await self._blocked_for_turn(cid):
            # Muted/restricted: Telegram rejects any send, so a turn would only burn tokens and time.
            self._record_trigger_meta(cid, mid, reason="write_blocked")
            return None

        if not chat.get("enabled"):
            self._record_trigger_meta(cid, mid, reason="chat_disabled")
            return None
        from . import tg_client as _tg_facade
        if not _tg_facade._in_active_hours(chat.get("active_hours", "")):
            self._record_trigger_meta(cid, mid, reason="outside_active_hours")
            return None

        low = (text or "").lower()
        stripped = low.lstrip()
        # Ignore ephemeral loading/typing placeholders from companion bots/userbots (e.g. Nyavka «думаю…»)
        if (
            not getattr(getattr(event, "message", None), "media", None)
            and re.fullmatch(
                r"(?:думаю|печатаю|генерирую|ищу|минутку|секунду|подожди|loading|thinking)[\s.…⏳⌛]*",
                stripped.strip(),
            )
        ):
            self._record_trigger_meta(cid, mid, reason="ephemeral_placeholder")
            return None
        # Do NOT butt in when someone explicitly starts a message with @mention of an ignored bot/user in DB
        if stripped.startswith("@"):
            first_tok = stripped.split(None, 1)[0].rstrip(",:!?.;")
            if len(first_tok) >= 2 and await self.db.is_user_ignored(0, first_tok[1:]):
                self._record_trigger_meta(cid, mid, reason=f"ignored_at_mention:{first_tok}")
                return None

        # Independent combinable reply triggers (all enabled modes work together)
        allow_mentions = bool(chat.get("allow_mentions", 1))
        raw_mode = str(chat.get("reply_mode") or "").strip().lower()
        # Whether to join in unasked is decided by Decision-1 from the conversation, never by a random roll.
        allow_ctx_ai = (
            bool(chat.get("allow_context_ai")) or bool(chat.get("allow_spontaneous")) or raw_mode in ("context_ai", "random")
        )
        is_forwarded_msg = bool(getattr(getattr(event, "message", None), "fwd_from", None))

        if allow_mentions:
            if has_real_reply(event):
                try:
                    rep = await event.get_reply_message()
                    if rep and self.me and rep.sender_id == self.me.id:
                        if self._is_bot_loop_throttled(cid, snd_id, kind="direct"):
                            self._record_trigger_meta(cid, mid, reason="bot_loop_cooldown")
                            return None
                        self._record_trigger_meta(cid, mid, reason="reply_to_bot")
                        return "direct"
                except Exception:
                    pass

            if self.me and self.me.username and f"@{self.me.username.lower()}" in low:
                self._record_trigger_meta(cid, mid, reason="at_mention")
                return "direct"

            # Pure forwarded posts mentioning a namesake (e.g. streamer Buster «Слава/Славик») must NOT force direct;
            # Decision-1 (`context_ai`) can still evaluate whether to comment naturally.
            if not is_forwarded_msg:
                alias_str = await self.db.get_setting("trigger_aliases", ", ".join(self.settings.default_aliases))
                aliases = [a.strip().lower() for a in alias_str.split(",") if a.strip()]
                # Don't falsely trigger on common idioms with 'слава' ("слава богу", "дурная слава", etc.)
                low_for_alias = re.sub(
                    r"(?<![а-яё])(?:слава\s+(?:богу|богам|тебе\s+господи|аллаху|небесам|кпсс|россии|украине|императору|труду|героям)|(?:дурная|добрая|вечная|мировая|былая|сомнительная)\s+слава)(?![а-яё])",
                    " ",
                    low,
                )
                for al in aliases:
                    if re.search(rf"(?<![а-яёa-z0-9]){re.escape(al)}(?![а-яёa-z0-9])", low_for_alias):
                        if self._is_bot_loop_throttled(cid, snd_id, kind="direct"):
                            self._record_trigger_meta(cid, mid, reason="bot_loop_cooldown")
                            return None
                        self._record_trigger_meta(cid, mid, reason=f"alias:{al}")
                        return "direct"

        # Even when Decision-1 thinks the line was meant for Slavik, it is a guess: the turn runs on Embro's account and
        # may end in silence (the prompt says "похоже, обращаются к тебе").
        if allow_ctx_ai and not self._is_bot_loop_throttled(cid, snd_id, kind="context_ai"):
            if await self._decide_context_reply(event, text, chat):
                return "context_ai"

        from .clocktower.tg_bridge import classify_group_game_trigger
        _g_tid = self._extract_thread_id(event.message)
        _is_rep_other_human = has_real_reply(event)
        g_trig, g_rsn = await classify_group_game_trigger(
            self.games, chat, cid, snd_id, low, thread_id=_g_tid, is_reply_to_other_human=_is_rep_other_human,
        )
        if g_trig:
            self._record_trigger_meta(cid, mid, reason=g_rsn)
            return g_trig

        if cid and mid and (cid, mid) not in (getattr(self, "_trigger_meta", None) or {}):
            self._record_trigger_meta(cid, mid, reason="no_trigger")
        return None

    def _is_bot_loop_throttled(self, chat_id: int, sender_id: int, *, kind: str = "direct") -> bool:
        """Guard against rapid-fire bot-to-bot ping-pong with LLM userbots (no [бот] tag, e.g. Басурманен).
        Never throttles owner, DMs, or normal human pacing."""
        if not chat_id or chat_id > 0 or not sender_id or int(sender_id) == int(self.settings.owner_id or 0):
            return False
        hist_map = self.__dict__.setdefault("_sender_turn_pace", {})
        key = (int(chat_id), int(sender_id))
        now = time.time()
        stamps = [ts for ts in (hist_map.get(key) or ()) if (now - ts) <= 600.0]
        hist_map[key] = stamps
        if len(stamps) < 6:
            return False
        gaps = [stamps[i] - stamps[i - 1] for i in range(1, len(stamps))]
        fast_gaps = sum(1 for g in gaps if g <= 25.0)
        since_last = now - stamps[-1]
        # Rapid-fire bot signature: >=6 turns in 10 min with >=4 rapid (<25s) back-and-forth replies
        if fast_gaps >= 4:
            if kind == "context_ai":
                return True
            if len(stamps) >= 8 and since_last < 120.0:
                return True
        return False

    def _record_sender_turn_pace(self, chat_id: int, sender_id: int) -> None:
        if not chat_id or chat_id > 0 or not sender_id or int(sender_id) == int(self.settings.owner_id or 0):
            return
        hist_map = self.__dict__.setdefault("_sender_turn_pace", {})
        key = (int(chat_id), int(sender_id))
        now = time.time()
        stamps = [ts for ts in (hist_map.get(key) or ()) if (now - ts) <= 600.0]
        stamps.append(now)
        hist_map[key] = stamps[-24:]

    async def _is_triggered(self, event, text: str, chat: dict[str, Any], is_dm: bool) -> bool:
        kind = await self._classify_trigger(event, text, chat, is_dm)
        if kind:
            cid = int(chat.get("chat_id") or getattr(event, "chat_id", 0) or 0)
            mid = int(getattr(event, "id", 0) or 0)
            if cid and mid:
                tk = getattr(self, "_trigger_kinds", None)
                if tk is None:
                    tk = OrderedDict()
                    self._trigger_kinds = tk
                tk[(cid, mid)] = kind
                while len(tk) > 256:
                    tk.popitem(last=False)
            return True
        return False

