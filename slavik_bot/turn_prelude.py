"""Turn pipeline stage: turn_prelude (extracted from SlavikUserbot._generate_and_send_reply)."""
from __future__ import annotations

from .turn_state import TurnState
from .tg_client import (
    Any,
    DEFAULT_PERSONAS,
    Optional,
    format_history_lines,
    log,
    mark_other_topic_rows,
    name_match_score,
    re,
    time,
    without_bot_name,
)


async def run_turn_prelude(self, ts: TurnState) -> None:
    from . import flight
    from .telemetry import current_scope
    ts.turn_id = current_scope()["turn_id"]
    ts._pre_t0 = time.monotonic()
    # Where the time before the coach goes, step by step (20.12: 2.4 s median, not yet broken down)
    ts._pre_marks: list[tuple[str, float]] = [("start", ts._pre_t0)]
    self._last_turn_activity_ts = ts._pre_t0
    flight.record("started", dict(trigger=ts.trigger_text, kind=ts.trigger_kind))
    try:
        if ts.decision_log_id and hasattr(self.db, "link_decision_turn"):
            try:
                await self.db.link_decision_turn(int(ts.decision_log_id), ts.turn_id)
            except Exception:
                pass
    except Exception:
        pass
    ts.eff_is_owner = (int(ts.sender_id) == int(self.settings.owner_id)) if ts.is_owner is None else bool(ts.is_owner)
    from .persona import NSFW_ONLY_PERSONA_IDS
    if not ts.chat.get("allow_nsfw") and ts.chat.get("persona_id") in NSFW_ONLY_PERSONA_IDS:
        ts.chat = {**ts.chat, "persona_id": "slavik"}
    ts.persona = await self.db.get_persona(ts.chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
    ts.win_meta: Optional[dict[str, Any]] = None
    try:
        ts.win_meta = await self.memory_engine.resolve_sliding_window(chat_id=ts.chat_id, thread_id=ts.thread_id)
        if ts.thread_id and int(ts.win_meta.get("window_count") or 0) < 10:
            ts.win_meta = await self.memory_engine.resolve_sliding_window(chat_id=ts.chat_id, thread_id=0)
        ts.recent = list(ts.win_meta.get("messages") or [])
    except Exception as w_e:
        log.debug("Sliding window fallback to legacy recent: %s", w_e)
        ts.recent = await self.db.get_recent_messages(ts.chat_id, limit=66, thread_id=(ts.thread_id or None))
        if ts.thread_id and len(ts.recent) < 10:
            ts.recent = await self.db.get_recent_messages(ts.chat_id, limit=66)
    # A quiet forum topic borrows the whole chat as context: mark what was said in OTHER topics, so Slavik never
    # takes art he sent to another topic for something «выше» in this one (06.12, #26842).
    ts.recent = mark_other_topic_rows(ts.recent, ts.thread_id, general=not ts.thread_id)
    # v37.18 (#8668/#8669): If the same sender posted a follow-up media message AFTER msg_id whose vision
    # description is still pending, _series_followups intentionally leaves it for its own turn — hide it from
    # `recent` here so the current turn doesn't prematurely answer it and cause a double reply.
    if ts.msg_id and ts.sender_id:
        _trig_mid_i = int(ts.msg_id)
        _trig_uid_i = int(ts.sender_id)
        _trig_thr_i = int(ts.thread_id or 0)
        ts.recent = [
            r for r in ts.recent
            if not (
                not r.get("is_bot")
                and int(r.get("msg_id") or 0) > _trig_mid_i
                and int(r.get("sender_id") or 0) == _trig_uid_i
                and int(r.get("thread_id") or 0) == _trig_thr_i
                and str(r.get("media_type") or "").strip()
                and not str(r.get("media_desc") or "").strip()
            )
        ]
    ts.summary_row = await self.db.get_summary(ts.chat_id)
    ts.tgt_for_recall = await self.db.get_message_by_id(ts.chat_id, int(ts.reply_to_id)) if ts.reply_to_id else None
    ts._pre_marks.append(("history", time.monotonic()))
    # Focused dossier selection: current sender + reply target + up to 5 active recent participants + mentioned users
    ts.focused_uids: list[int] = [int(ts.sender_id)]
    if ts.tgt_for_recall and not ts.tgt_for_recall.get("is_bot") and int(ts.tgt_for_recall.get("sender_id") or 0) > 0:
        t_uid = int(ts.tgt_for_recall["sender_id"])
        if t_uid not in ts.focused_uids:
            ts.focused_uids.append(t_uid)
    for m_r in reversed(ts.recent[-18:]):
        if m_r.get("is_bot"):
            continue
        uid_r = int(m_r.get("sender_id") or 0)
        if uid_r > 0 and uid_r not in ts.focused_uids:
            ts.focused_uids.append(uid_r)
            if len(ts.focused_uids) >= 7:
                break
    trig_toks = [
        t for t in re.findall(r"@?[A-Za-zА-Яа-яЁё0-9_]{3,}", ts.trigger_text or "")
        if len(t.lstrip("@")) >= 3
    ][:16]
    if trig_toks:
        for m_r in reversed(ts.recent):
            if len(ts.focused_uids) >= 10:
                break
            if m_r.get("is_bot"):
                continue
            uid_r = int(m_r.get("sender_id") or 0)
            if uid_r <= 0 or uid_r in ts.focused_uids:
                continue
            sn_r = str(m_r.get("sender_name") or "").strip()
            un_r = str(m_r.get("sender_username") or "").strip()
            matched_mention = any(
                name_match_score(tok.lstrip("@"), sn_r, un_r) >= 0.78
                for tok in trig_toks
            )
            if matched_mention:
                ts.focused_uids.append(uid_r)
    # Hydrate out-of-window reply targets in chronological order across the whole window so KV prefix stays stable
    recent_id_set = {int(m["msg_id"]) for m in ts.recent if m.get("msg_id")}
    missing_rids: list[int] = []
    for m_r in reversed(ts.recent):
        rid_m = int(m_r.get("reply_to_msg_id") or 0)
        if rid_m > 0 and rid_m not in recent_id_set and rid_m not in missing_rids:
            missing_rids.append(rid_m)
            if len(missing_rids) >= 12:
                break
    ts.extra_reply_targets = await self.db.get_messages_by_ids(ts.chat_id, missing_rids) if missing_rids else {}
    ts.tail_hist_lines = format_history_lines(
        ts.recent[-6:],
        char_budget=2400,
        owner_id=self.settings.owner_id,
        extra_reply_targets=ts.extra_reply_targets,
    )
    ts.recall_query = " ".join(filter(None, [
        ts.trigger_text,
        ts.quote_text,
        (ts.tgt_for_recall.get("text") or "")[:300] if ts.tgt_for_recall else "",
        " ".join(ts.tail_hist_lines[-3:]),
    ]))
    # Relationship habituation query MUST exclude Slavik's own previous replies so Slavik's
    # own repeated gag never falsely lifts refractory fatigue!
    _human_tgt_txt = (
        (ts.tgt_for_recall.get("text") or "")[:300]
        if (ts.tgt_for_recall and not ts.tgt_for_recall.get("is_bot"))
        else ""
    )
    ts.rel_query = " ".join(filter(None, [ts.trigger_text, ts.quote_text, _human_tgt_txt]))
    # Pictures are looked up by what people said, without Slavik's name: «Давай, Славик» under a photo is not its subject.
    ts.meme_q = without_bot_name(ts.rel_query)
