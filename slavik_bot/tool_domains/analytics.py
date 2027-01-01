"""Fast local SQLite chat & user analytics engine (`chat_analytics` tool).

Runs 100% locally over SQLite `messages` (0 Telegram RPCs, ~30-200ms) and is available
in ALL chats including `sandbox_owner_only=1` groups.
"""
from __future__ import annotations

import asyncio
import re
import statistics
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

TZ_LOCAL = timezone(timedelta(hours=5))

_WORD_RE = re.compile(r"[a-zа-яё]{3,}", re.I)
_LAUGH_RE = re.compile(r"(?:аха+х*|хаха+|хпха+|лол|кек|ржу|ор+у|😂|🤣|😆)", re.I)
_URL_RE = re.compile(r"https?://\S+", re.I)

_STOP_WORDS: frozenset[str] = frozenset({
    "это", "как", "так", "что", "все", "всё", "она", "они", "оно", "его", "её", "ему", "ею", "них", "ним",
    "мне", "меня", "мой", "моя", "моё", "мои", "твоя", "твой", "твое", "наш", "ваш", "себя", "себе", "сам",
    "там", "тут", "где", "когда", "потом", "теперь", "уже", "ещё", "еще", "или", "если", "чтобы", "чтоб",
    "только", "просто", "вообще", "кстати", "типа", "короче", "ладно", "давай", "можно", "нужно", "надо",
    "было", "будет", "быть", "есть", "нету", "нет", "очень", "даже", "тоже", "более", "почти", "вроде",
    "потому", "поэтому", "зачем", "почему", "какой", "какая", "какие", "какое", "такой", "такая", "такие",
    "этот", "эта", "эти", "этого", "этом", "этой", "этим", "того", "том", "той", "тем", "тех", "вот", "нуу",
    "для", "про", "при", "под", "над", "без", "через", "после", "перед", "между", "около", "из-за",
    "кто", "кого", "кому", "кем", "чем", "чего", "чему", "куда", "откуда", "здесь", "сюда", "туда",
    "был", "была", "были", "буду", "будем", "будут", "стал", "стала", "стали", "может", "могу", "могут",
    "хочу", "хочет", "знаю", "знает", "думаю", "кажется", "сказал", "говорит", "пишет", "сделал", "делает",
    "the", "and", "for", "that", "this", "with", "from", "have", "not", "you", "are", "was", "but", "all",
    "славик", "славика", "славику", "славиком",
})

_RU_CASE_TAIL = r"(?:а|я|у|ю|ы|и|е|о|ой|ей|ом|ем|ов|ев|ах|ях|ам|ям)?"


def compile_term_pattern(term: str) -> Optional[re.Pattern[str]]:
    """Build a strict word-boundary regex for an exact term (with safe Cyrillic case endings for >=5 char words).

    Guarantees distinct entities like `Гемма` vs `Гемини` never cross-match.
    """
    raw = str(term or "").strip().lower().replace("ё", "е")
    if not raw:
        return None
    if " " not in raw and len(raw) >= 5 and re.fullmatch(r"[а-я]+", raw):
        if raw[-1] in "аяоеуюыи":
            stem = raw[:-1]
            if len(stem) >= 4:
                return re.compile(rf"(?<![a-zа-яё0-9]){re.escape(stem)}{_RU_CASE_TAIL}(?![a-zа-яё0-9])", re.I)
        return re.compile(rf"(?<![a-zа-яё0-9]){re.escape(raw)}{_RU_CASE_TAIL}(?![a-zа-яё0-9])", re.I)
    return re.compile(rf"(?<![a-zа-яё0-9]){re.escape(raw)}(?![a-zа-яё0-9])", re.I)


def _is_bot_row(r: dict[str, Any]) -> bool:
    if bool(r.get("is_bot")):
        return True
    uname = str(r.get("sender_username") or "").lower()
    return uname.endswith("bot")


def _clean_text_for_words(text: str) -> str:
    return _URL_RE.sub(" ", str(text or "")).lower().replace("ё", "е")


async def run_chat_analytics(
    db: Any,
    chat_id: int,
    *,
    chat_title: str = "",
    target_user: str = "",
    resolved_user: Optional[tuple[int, str, str]] = None,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
    period_label: str = "last_7d",
    terms: Optional[Sequence[str]] = None,
    top_n: int = 12,
    include_bots: bool = False,
    thread_id: int = 0,
) -> dict[str, Any]:
    """Compute comprehensive local SQLite analytics for a chat or specific participant."""
    cid = int(chat_id)
    tid = int(thread_id or 0)
    top_k = max(3, min(30, int(top_n or 12)))

    clauses = ["chat_id = ?"]
    params: list[Any] = [cid]
    if tid > 0:
        clauses.append("thread_id = ?")
        params.append(tid)
    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(float(start_ts))
    if end_ts is not None:
        clauses.append("ts < ?")
        params.append(float(end_ts))

    cur = await db.ro_conn.execute(
        f"""SELECT msg_id, sender_id, sender_name, sender_username, reply_to_msg_id,
                   text, media_type, is_bot, ts
            FROM messages
            WHERE {' AND '.join(clauses)}
            ORDER BY ts ASC, msg_id ASC""",
        params,
    )
    rows = await cur.fetchall()
    # Counting words of tens of thousands of messages takes up to a second: not on the event loop.
    return await asyncio.to_thread(
        _summarize_messages, rows, cid, chat_title=chat_title, target_user=target_user, resolved_user=resolved_user,
        period_label=period_label, terms=terms, top_k=top_k, include_bots=include_bots,
    )


def _summarize_messages(
    raw_rows: Sequence[Any],
    cid: int,
    *,
    chat_title: str,
    target_user: str,
    resolved_user: Optional[tuple[int, str, str]],
    period_label: str,
    terms: Optional[Sequence[str]],
    top_k: int,
    include_bots: bool,
) -> dict[str, Any]:
    all_rows = [dict(r) for r in raw_rows]
    if not all_rows:
        return {
            "ok": True,
            "chat_id": cid,
            "chat_title": chat_title,
            "period": period_label,
            "total_messages": 0,
            "note": "В локальной базе за этот период сообщений не найдено.",
        }

    # Build msg_id -> (sender_id, display_name) across ALL rows (including bots) for reply graph resolution
    msg_author: dict[int, tuple[int, str, str]] = {}
    name_by_uid: dict[int, tuple[str, str]] = {}
    for r in all_rows:
        uid_r = int(r.get("sender_id") or 0)
        dn_r = str(r.get("sender_name") or "").strip() or (f"id={uid_r}" if uid_r else "Неизвестный")
        un_r = str(r.get("sender_username") or "").strip().lstrip("@")
        msg_author[int(r["msg_id"])] = (uid_r, dn_r, un_r)
        if uid_r > 0 and dn_r:
            name_by_uid[uid_r] = (dn_r, un_r)

    bots_excluded = 0
    rows: list[dict[str, Any]] = []
    for r in all_rows:
        if not include_bots and _is_bot_row(r):
            bots_excluded += 1
            continue
        rows.append(r)

    min_ts = float(all_rows[0].get("ts") or 0.0)
    max_ts = float(all_rows[-1].get("ts") or 0.0)
    db_from = datetime.fromtimestamp(min_ts, TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if min_ts else ""
    db_to = datetime.fromtimestamp(max_ts, TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if max_ts else ""

    # Prepare compiled exact-boundary term patterns
    term_patterns: list[tuple[str, re.Pattern[str]]] = []
    for t_raw in list(terms or ())[:15]:
        t_clean = str(t_raw or "").strip()
        pat = compile_term_pattern(t_clean)
        if pat is not None:
            term_patterns.append((t_clean, pat))

    def _compute_term_stats(subset: list[dict[str, Any]]) -> dict[str, Any]:
        out_t: dict[str, Any] = {}
        for t_lbl, pat in term_patterns:
            msg_cnt = 0
            occ_cnt = 0
            by_author: Counter[str] = Counter()
            for r in subset:
                txt = str(r.get("text") or "").replace("ё", "е").replace("Ё", "Е")
                if not txt:
                    continue
                matches = pat.findall(txt)
                if matches:
                    msg_cnt += 1
                    occ_cnt += len(matches)
                    by_author[str(r.get("sender_name") or f"id={r.get('sender_id')}")] += len(matches)
            out_t[t_lbl] = {
                "messages": msg_cnt,
                "occurrences": occ_cnt,
                "top_authors": [{"name": k, "count": v} for k, v in by_author.most_common(5)],
            }
        return out_t

    # --- Single-user deep profile mode ---
    if target_user.strip() or resolved_user is not None:
        t_uid = int(resolved_user[0]) if resolved_user else 0
        t_q = target_user.strip().lower().lstrip("@")
        # Include bots if explicitly targeting a bot!
        search_pool = all_rows if (t_uid and any(int(r.get("sender_id") or 0) == t_uid and _is_bot_row(r) for r in all_rows)) else rows
        u_rows: list[dict[str, Any]] = []
        for r in search_pool:
            uid_r = int(r.get("sender_id") or 0)
            dn_l = str(r.get("sender_name") or "").lower()
            un_l = str(r.get("sender_username") or "").lower().lstrip("@")
            if t_uid > 0 and uid_r == t_uid:
                u_rows.append(r)
            elif t_uid <= 0 and t_q and (t_q == un_l or t_q in dn_l or t_q == str(uid_r)):
                u_rows.append(r)

        if not u_rows:
            return {
                "ok": True,
                "chat_id": cid,
                "chat_title": chat_title,
                "period": period_label,
                "target_user": target_user,
                "db_span_utc5": f"{db_from} .. {db_to}",
                "total_chat_messages": len(rows),
                "user_messages": 0,
                "note": f"Участник «{target_user}» не найден в локальной истории за период ({period_label}).",
            }

        eff_uid = t_uid or int(u_rows[-1].get("sender_id") or 0)
        eff_name = (resolved_user[1] if resolved_user and resolved_user[1] else "") or str(u_rows[-1].get("sender_name") or f"id={eff_uid}")
        eff_uname = (resolved_user[2] if resolved_user and resolved_user[2] else "") or str(u_rows[-1].get("sender_username") or "").lstrip("@")

        u_msg_ids = {int(r["msg_id"]) for r in u_rows}
        words_total = 0
        chars_total = 0
        char_lens: list[int] = []
        reply_cnt = 0
        q_cnt = 0
        excl_cnt = 0
        caps_cnt = 0
        laugh_cnt = 0
        media_cnt = 0
        media_types: Counter[str] = Counter()
        hourly: Counter[int] = Counter()
        daily: Counter[str] = Counter()
        words_c: Counter[str] = Counter()
        bigrams_c: Counter[str] = Counter()
        replies_to: Counter[str] = Counter()
        replied_by: Counter[str] = Counter()
        quote_candidates: list[tuple[int, dict[str, Any]]] = []

        for r in u_rows:
            txt = str(r.get("text") or "").strip()
            dt_l = datetime.fromtimestamp(float(r.get("ts") or 0.0), TZ_LOCAL)
            hourly[dt_l.hour] += 1
            daily[dt_l.strftime("%Y-%m-%d")] += 1
            mt = str(r.get("media_type") or "").strip()
            if mt:
                media_cnt += 1
                media_types[mt] += 1
            rtid = r.get("reply_to_msg_id")
            if rtid:
                reply_cnt += 1
                tgt_a = msg_author.get(int(rtid))
                if tgt_a and tgt_a[0] != eff_uid:
                    lbl = f"{tgt_a[1]} (@{tgt_a[2]})" if tgt_a[2] else tgt_a[1]
                    replies_to[lbl] += 1
            if txt:
                c_len = len(txt)
                chars_total += c_len
                char_lens.append(c_len)
                toks = _WORD_RE.findall(_clean_text_for_words(txt))
                words_total += len(toks)
                if "?" in txt:
                    q_cnt += 1
                if "!" in txt:
                    excl_cnt += 1
                letters = [ch for ch in txt if ch.isalpha()]
                if len(letters) >= 6 and sum(1 for ch in letters if ch.isupper()) / len(letters) >= 0.7:
                    caps_cnt += 1
                if _LAUGH_RE.search(txt):
                    laugh_cnt += 1
                sig_toks = [w for w in toks if len(w) >= 4 and w not in _STOP_WORDS]
                words_c.update(sig_toks)
                for a_w, b_w in zip(sig_toks, sig_toks[1:]):
                    if a_w != b_w:
                        bigrams_c[f"{a_w} {b_w}"] += 1
                if len(txt) >= 24 and not txt.startswith("/"):
                    quote_candidates.append((min(len(txt), 280), r))

        # Who replies to this user most (scan all_rows once)
        for r in all_rows:
            rtid = r.get("reply_to_msg_id")
            if rtid and int(rtid) in u_msg_ids and int(r.get("sender_id") or 0) != eff_uid:
                dn_o = str(r.get("sender_name") or f"id={r.get('sender_id')}")
                un_o = str(r.get("sender_username") or "").lstrip("@")
                replied_by[f"{dn_o} (@{un_o})" if un_o else dn_o] += 1

        n_u = len(u_rows)
        night_msgs = sum(hourly[h] for h in range(0, 6))
        peak_hours = [f"{h:02d}:00 ({cnt})" for h, cnt in hourly.most_common(4)]
        peak_day = daily.most_common(1)[0] if daily else ("", 0)

        # Pick diverse representative quotes across time (prefer substantive medium-long messages)
        quote_candidates.sort(key=lambda x: (-x[0], -int(x[1]["msg_id"])))
        picked_quotes: list[dict[str, Any]] = []
        used_days: Counter[str] = Counter()
        for _sc, qr in quote_candidates:
            d_s = datetime.fromtimestamp(float(qr.get("ts") or 0.0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
            day_k = d_s[:10]
            if used_days[day_k] >= 2 and len(quote_candidates) > 12:
                continue
            used_days[day_k] += 1
            picked_quotes.append({
                "msg_id": int(qr["msg_id"]),
                "date_utc5": d_s,
                "text": str(qr.get("text") or "").replace("\n", " ")[:240],
            })
            if len(picked_quotes) >= 8:
                break

        res_u: dict[str, Any] = {
            "ok": True,
            "mode": "user_profile",
            "chat_id": cid,
            "chat_title": chat_title,
            "period": period_label,
            "db_span_utc5": f"{db_from} .. {db_to}",
            "total_chat_messages": len(rows),
            "user": {
                "user_id": eff_uid,
                "display_name": eff_name,
                "username": eff_uname,
                "messages": n_u,
                "share_of_chat_pct": round(100.0 * n_u / max(1, len(rows)), 2),
                "words_total": words_total,
                "chars_total": chars_total,
                "avg_words_per_msg": round(words_total / max(1, n_u), 2),
                "median_chars": int(statistics.median(char_lens)) if char_lens else 0,
                "max_chars": max(char_lens) if char_lens else 0,
            },
            "style_signals": {
                "reply_pct": round(100.0 * reply_cnt / max(1, n_u), 1),
                "question_pct": round(100.0 * q_cnt / max(1, n_u), 1),
                "exclamation_pct": round(100.0 * excl_cnt / max(1, n_u), 1),
                "caps_pct": round(100.0 * caps_cnt / max(1, n_u), 1),
                "laughter_pct": round(100.0 * laugh_cnt / max(1, n_u), 1),
                "media_pct": round(100.0 * media_cnt / max(1, n_u), 1),
                "media_breakdown": dict(media_types.most_common(8)),
            },
            "social_graph": {
                "replies_to_top": [{"user": k, "count": v} for k, v in replies_to.most_common(6)],
                "replied_by_top": [{"user": k, "count": v} for k, v in replied_by.most_common(6)],
            },
            "time_rhythm_utc5": {
                "active_days": len(daily),
                "peak_day": {"date": peak_day[0], "msgs": peak_day[1]} if peak_day[0] else None,
                "peak_hours": peak_hours,
                "night_share_00_05_pct": round(100.0 * night_msgs / max(1, n_u), 1),
                "hourly": {f"{h:02d}": hourly.get(h, 0) for h in range(24)},
                "daily_last_14": [{"date": d, "msgs": c_d} for d, c_d in sorted(daily.items())[-14:]],
            },
            "vocabulary": {
                "top_words": [{"word": w, "count": c_w} for w, c_w in words_c.most_common(20)],
                "top_bigrams": [{"phrase": p, "count": c_p} for p, c_p in bigrams_c.most_common(10) if c_p >= 2],
            },
            "sample_quotes": picked_quotes,
        }
        if term_patterns:
            res_u["term_counts"] = _compute_term_stats(u_rows)
        return res_u

    # --- Chat-wide overview mode ---
    author_stats: dict[int, dict[str, Any]] = {}
    author_hourly: dict[int, Counter[int]] = {}
    hourly_all: Counter[int] = Counter()
    daily_all: Counter[str] = Counter()
    media_all: Counter[str] = Counter()
    words_all: Counter[str] = Counter()
    reply_pairs: Counter[tuple[str, str]] = Counter()

    for r in rows:
        uid_r = int(r.get("sender_id") or 0)
        dn_r = str(r.get("sender_name") or "").strip() or f"id={uid_r}"
        un_r = str(r.get("sender_username") or "").strip().lstrip("@")
        st_a = author_stats.get(uid_r)
        if st_a is None:
            st_a = {
                "user_id": uid_r,
                "name": dn_r,
                "username": un_r,
                "msgs": 0,
                "words": 0,
                "chars": 0,
                "replies": 0,
                "media": 0,
                "night_msgs": 0,
                "morning_msgs": 0,
            }
            author_stats[uid_r] = st_a
            author_hourly[uid_r] = Counter()
        st_a["name"] = dn_r
        if un_r:
            st_a["username"] = un_r
        st_a["msgs"] += 1
        txt = str(r.get("text") or "").strip()
        if txt:
            st_a["chars"] += len(txt)
            toks = _WORD_RE.findall(_clean_text_for_words(txt))
            st_a["words"] += len(toks)
            words_all.update(w for w in toks if len(w) >= 4 and w not in _STOP_WORDS)
        rtid = r.get("reply_to_msg_id")
        if rtid:
            st_a["replies"] += 1
            tgt_a = msg_author.get(int(rtid))
            if tgt_a and tgt_a[0] != uid_r:
                reply_pairs[(dn_r, tgt_a[1])] += 1
        mt = str(r.get("media_type") or "").strip()
        if mt:
            st_a["media"] += 1
            media_all[mt] += 1
        dt_l = datetime.fromtimestamp(float(r.get("ts") or 0.0), TZ_LOCAL)
        hr = dt_l.hour
        hourly_all[hr] += 1
        author_hourly[uid_r][hr] += 1
        if 0 <= hr < 6:
            st_a["night_msgs"] += 1
        elif 6 <= hr < 12:
            st_a["morning_msgs"] += 1
        daily_all[dt_l.strftime("%Y-%m-%d")] += 1

    total_n = len(rows)

    def _peak_hr_str(uid_k: int) -> str:
        hc = author_hourly.get(uid_k)
        if not hc:
            return ""
        h_top, h_cnt = hc.most_common(1)[0]
        return f"{h_top:02d}:00 ({h_cnt})"

    ranked_authors = sorted(author_stats.values(), key=lambda x: (-x["msgs"], -x["words"]))[:top_k]
    top_authors_out = [
        {
            "user_id": a["user_id"],
            "name": a["name"],
            "username": a["username"],
            "msgs": a["msgs"],
            "share_pct": round(100.0 * a["msgs"] / max(1, total_n), 2),
            "words": a["words"],
            "avg_words": round(a["words"] / max(1, a["msgs"]), 1),
            "reply_pct": round(100.0 * a["replies"] / max(1, a["msgs"]), 1),
            "media": a["media"],
            "night_msgs_00_05": a["night_msgs"],
            "night_pct": round(100.0 * a["night_msgs"] / max(1, a["msgs"]), 1),
            "peak_hour": _peak_hr_str(a["user_id"]),
        }
        for a in ranked_authors
    ]

    # Pre-computed night owls (00:00–05:59) & early birds (06:00–11:59) so 1 single call answers rhythm questions!
    night_pool = [a for a in author_stats.values() if a["night_msgs"] > 0]
    night_pool.sort(key=lambda x: (-x["night_msgs"], -(x["night_msgs"] / max(1, x["msgs"]))))
    night_owls_out = [
        {
            "name": a["name"],
            "night_msgs_00_05": a["night_msgs"],
            "total_msgs": a["msgs"],
            "night_pct": round(100.0 * a["night_msgs"] / max(1, a["msgs"]), 1),
            "peak_hour": _peak_hr_str(a["user_id"]),
        }
        for a in night_pool[:6]
    ]

    morning_pool = [a for a in author_stats.values() if a["morning_msgs"] > 0]
    morning_pool.sort(key=lambda x: (-x["morning_msgs"], -(x["morning_msgs"] / max(1, x["msgs"]))))
    early_birds_out = [
        {
            "name": a["name"],
            "morning_msgs_06_11": a["morning_msgs"],
            "total_msgs": a["msgs"],
            "morning_pct": round(100.0 * a["morning_msgs"] / max(1, a["msgs"]), 1),
            "peak_hour": _peak_hr_str(a["user_id"]),
        }
        for a in morning_pool[:5]
    ]

    res_chat: dict[str, Any] = {
        "ok": True,
        "mode": "chat_overview",
        "chat_id": cid,
        "chat_title": chat_title,
        "period": period_label,
        "db_span_utc5": f"{db_from} .. {db_to}",
        "total_messages": total_n,
        "bots_excluded": bots_excluded,
        "unique_authors": len(author_stats),
        "time_rhythm_utc5": {
            "active_days": len(daily_all),
            "peak_hours": [f"{h:02d}:00 ({cnt})" for h, cnt in hourly_all.most_common(4)],
            "night_owls_00_05": night_owls_out,
            "early_birds_06_11": early_birds_out,
            "hourly": {f"{h:02d}": hourly_all.get(h, 0) for h in range(24)},
            "daily_last_14": [{"date": d, "msgs": c_d} for d, c_d in sorted(daily_all.items())[-14:]],
        },
        "top_authors": top_authors_out,
        "top_interactions": [
            {"from": a, "to": b, "replies": cnt}
            for (a, b), cnt in reply_pairs.most_common(8)
        ],
        "media_breakdown": dict(media_all.most_common(10)),
        "top_words": [{"word": w, "count": c_w} for w, c_w in words_all.most_common(20)],
    }
    if term_patterns:
        res_chat["term_counts"] = _compute_term_stats(rows)
    return res_chat
