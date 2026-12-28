"""Extracted tool-dispatch handlers for chat history reading, search, mention counts, and thread context.

Keeps `tool_domains/dispatch.py` cleanly below the 2,000-line monolith ceiling while preserving exact
formatting, untrusted-data wrapping, thread-aware forum links, and cursor/coverage metadata.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..burst_sender import build_tg_msg_url
from ..time_parser import TZ_LOCAL
from .batch_helpers import format_reactions_inline
from ._shared import wrap_untrusted

_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\b")


def _compact_time_windows(timestamps: list[float], *, gap_sec: float = 3600.0, max_windows: int = 5) -> str:
    """Group sorted Unix timestamps into compact local HH:MM–HH:MM activity intervals."""
    if not timestamps:
        return ""
    spans: list[tuple[float, float]] = []
    cur_s = cur_e = timestamps[0]
    for ts in timestamps[1:]:
        if (ts - cur_e) > gap_sec:
            spans.append((cur_s, cur_e))
            cur_s = cur_e = ts
        else:
            cur_e = ts
    spans.append((cur_s, cur_e))
    parts: list[str] = []
    for s_ts, e_ts in spans[:max_windows]:
        s_hm = datetime.fromtimestamp(s_ts, TZ_LOCAL).strftime("%H:%M")
        e_hm = datetime.fromtimestamp(e_ts, TZ_LOCAL).strftime("%H:%M")
        parts.append(s_hm if s_hm == e_hm else f"{s_hm}–{e_hm}")
    if len(spans) > max_windows:
        parts.append("…")
    return ", ".join(parts)


async def _empty_history_facts(
    executor: Any,
    df: str,
    dt_: str,
    snd_f: str,
) -> str:
    """Return objective coverage/activity facts on an empty history query (zero guesses or imperative nudges)."""
    c = executor.ctx
    rc = getattr(c.db, "ro_conn", None) if c.db is not None else None
    if rc is None:
        return ""
    facts: list[str] = []
    try:
        cur_c = await rc.execute(
            "SELECT COUNT(*) AS cnt, MIN(ts) AS mn, MAX(ts) AS mx FROM messages WHERE chat_id = ?",
            (int(c.chat_id),),
        )
        crow = await cur_c.fetchone()
        if crow and int(crow["cnt"] or 0) > 0 and crow["mn"] and crow["mx"]:
            mn_d = datetime.fromtimestamp(float(crow["mn"]), TZ_LOCAL).strftime("%Y-%m-%d")
            mx_d = datetime.fromtimestamp(float(crow["mx"]), TZ_LOCAL).strftime("%Y-%m-%d")
            facts.append(
                f"Кэш чата: {int(crow['cnt'])} сообщ., период {mn_d}..{mx_d} UTC+5 "
                "(более ранние даты доступны через Telegram API)."
            )
    except Exception:
        pass

    if snd_f:
        uid: Optional[int] = None
        try:
            uid, _, _ = await executor._resolve_user(snd_f)
        except Exception:
            uid = None
        if uid:
            try:
                cur_a = await rc.execute(
                    "SELECT COUNT(*) AS cnt, MIN(ts) AS mn, MAX(ts) AS mx FROM messages WHERE chat_id = ? AND sender_id = ?",
                    (int(c.chat_id), int(uid)),
                )
                arow = await cur_a.fetchone()
                a_cnt = int(arow["cnt"] or 0) if arow else 0
                if a_cnt > 0 and arow["mn"] and arow["mx"]:
                    a_mn = datetime.fromtimestamp(float(arow["mn"]), TZ_LOCAL).strftime("%Y-%m-%d")
                    a_mx = datetime.fromtimestamp(float(arow["mx"]), TZ_LOCAL).strftime("%Y-%m-%d")
                    facts.append(f"Автор «{snd_f}» в кэше: {a_cnt} сообщ., даты {a_mn}..{a_mx} UTC+5.")
                else:
                    facts.append(f"Автор «{snd_f}» в кэше чата: 0 сообщ.")
            except Exception:
                pass
            m_day = _ISO_DATE_PREFIX_RE.match(df or dt_ or "")
            if m_day:
                try:
                    yy, mm, dd = (int(x) for x in m_day.groups())
                    day_start = datetime(yy, mm, dd, 0, 0, tzinfo=TZ_LOCAL).timestamp()
                    day_end = (datetime(yy, mm, dd, 0, 0, tzinfo=TZ_LOCAL) + timedelta(days=1)).timestamp()
                    cur_d = await rc.execute(
                        "SELECT ts FROM messages WHERE chat_id = ? AND sender_id = ? AND ts >= ? AND ts < ? ORDER BY ts",
                        (int(c.chat_id), int(uid), day_start, day_end),
                    )
                    day_ts = [float(r["ts"]) for r in await cur_d.fetchall() if r["ts"]]
                    q_day = f"{yy:04d}-{mm:02d}-{dd:02d}"
                    if day_ts:
                        wins = _compact_time_windows(day_ts)
                        facts.append(f"За {q_day} в кэше у автора: {len(day_ts)} сообщ. (окна активности: {wins} UTC+5).")
                    else:
                        facts.append(f"За {q_day} в кэше у автора: 0 сообщ.")
                except Exception:
                    pass
    return ("\n" + "\n".join(facts)) if facts else ""


async def dispatch_chat_history_tool(executor: Any, name: str, args: dict[str, Any]) -> Optional[str]:
    """Handle `chat_read_history`, `count_mentions`, `chat_search`, `chat_read_context`. Returns None if unhandled."""
    c = executor.ctx

    if name == "chat_read_history":
        mode = str(args.get("mode") or "oldest").strip().lower()
        if mode == "message":
            mid = int(args.get("message_id") or 0)
            if not mid:
                return "Укажи message_id для mode='message'."
            m = await c.client.get_messages(c.chat_id, ids=mid)
            if not m:
                return f"Сообщение #{mid} в этом чате не найдено (возможно, удалено)."
            _, sname, suname = await executor._extract_tg_sender(m)
            m_dt = m.date
            if m_dt is not None and m_dt.tzinfo is None:
                m_dt = m_dt.replace(tzinfo=timezone.utc)
            dt_s = m_dt.astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if m_dt else ""
            med = type(m.media).__name__ if m.media else ""
            rep = f" ->#{m.reply_to_msg_id}" if m.reply_to_msg_id else ""
            allow_links = bool(c.chat.get("allow_tg_links", 1))
            mtid_1 = executor._msg_topic_id(m)
            link = build_tg_msg_url(c.chat_id, m.id, str(c.chat.get("username") or ""), thread_id=mtid_1) if allow_links else ""
            body = f"[#{m.id} {dt_s}]{rep} {sname}{(' @'+suname) if suname else ''}{(' ['+med+']') if med else ''}: {(m.raw_text or '').strip()}"
            if link:
                body += f"\nСсылка: {link}"
            if med:
                body += "\n(Если нужен сам оригинал картинки/файла, а ссылка недоступна — можешь переслать/отправить через media_vault или chat_inspect_image.)"
            return wrap_untrusted("сообщение из истории чата", body)

        lim = max(1, min(150, int(args.get("limit") or 30)))
        df = str(args.get("date_from") or "").strip()
        dt_ = str(args.get("date_to") or "").strip()
        per = str(args.get("period") or "").strip()
        after_id = int(args.get("after_id") or 0)
        before_id = int(args.get("before_id") or 0)
        snd_f = str(args.get("sender") or "").strip()
        inc_srv = bool(args.get("include_service", False))
        order = str(args.get("order") or "").strip().lower()
        if mode == "oldest":
            rev = True
        elif mode == "latest":
            rev = False
        else:
            rev = (order == "oldest") or (bool(df) and not dt_ and order != "newest")
        rows, lbl = await executor._fetch_tg_history(
            period=(per or ("recent" if not df and not dt_ else "")),
            date_from=df,
            date_to=dt_,
            limit=lim,
            offset_id=before_id,
            min_id=after_id,
            reverse=rev,
            sender=snd_f,
            parallel=(not rev and lim >= 400),
            include_service=inc_srv,
            topic_ids=args.get("topic_ids"),
        )
        if not rows:
            if "не найден среди текущих участников" in lbl:
                return f"Не найдено: {lbl}."
            facts = await _empty_history_facts(executor, df, dt_, snd_f)
            return f"По заданным параметрам (mode={mode}, {lbl}) сообщений в истории чата не найдено.{facts}"
        allow_links = bool(c.chat.get("allow_tg_links", 1))
        sample_link = (
            build_tg_msg_url(
                c.chat_id,
                rows[0]["msg_id"],
                str(c.chat.get("username") or ""),
                thread_id=int(rows[0].get("topic_id") or c.thread_id or 0),
            )
            if allow_links
            else ""
        )
        link_hdr = f"(Ссылки на сообщения: [описание](#msg_id) или #msg_id — напр. {sample_link})\n" if sample_link else ""
        snip = 150 if len(rows) > 50 else 280
        lines = []
        for r in rows:
            who = "Славик (ты)" if r.get("is_bot") else r["sender_name"]
            un = f" @{r['sender_username']}" if r.get("sender_username") else ""
            tt = f" [Раздел: {r['topic_title']}]" if r.get("topic_title") else ""
            mk = f" [{r['media_kind']}]" if r.get("media_kind") else ""
            rep = f" ->#{r['reply_to_msg_id']}" if r.get("reply_to_msg_id") else ""
            txt = (r.get("text") or "").replace("\n", " ")[:snip]
            md = f" ({r['media_desc'][:120]})" if r.get("media_desc") else ""
            rx = format_reactions_inline(r.get("reactions"), owner_id=int(c.settings.owner_id or 0))
            rx_s = f" [реакции: {rx}]" if rx else ""
            bt_s = ""
            if r.get("buttons_json"):
                from ..bot_buttons import format_buttons_tag
                _bt_h = format_buttons_tag(r.get("buttons_json"))
                if _bt_h:
                    bt_s = f" {_bt_h}"
            lines.append(f"[#{r['msg_id']} {r['date_local']}]{tt}{rep} {who}{un}{mk}: {txt}{md}{bt_s}{rx_s}".strip())
        uniq_n = len({int(r["msg_id"]) for r in rows})
        cursor_hint = (
            f"next_cursor: after_id={rows[-1]['msg_id']}"
            if rev
            else f"next_cursor: before_id={rows[0]['msg_id']}"
        )
        footer = (
            f"\n— Охват: уникальных сообщ.={uniq_n} ({lbl}), период: "
            f"{rows[0]['date_local']} (#{rows[0]['msg_id']}) … {rows[-1]['date_local']} (#{rows[-1]['msg_id']}) | {cursor_hint}."
        )
        if mode == "oldest" and not after_id and not df and not snd_f:
            footer += f" Это самые ранние доступные сообщения чата! Чтобы читать дальше вперёд — передай after_id={rows[-1]['msg_id']}."
        elif not rev and len(rows) >= lim:
            footer += f" Чтобы полистать ещё глубже в прошлое — передай before_id={rows[0]['msg_id']}."
        if snd_f and c.db is not None and getattr(c.db, "ro_conn", None) is not None:
            try:
                _uid_cnt = None
                try:
                    _uid_cnt, _, _ = await executor._resolve_user(snd_f)
                except Exception:
                    _uid_cnt = None
                if _uid_cnt:
                    _cur_a = await c.db.ro_conn.execute(
                        "SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ? AND sender_id = ?",
                        (int(c.chat_id), int(_uid_cnt)),
                    )
                    _arow = await _cur_a.fetchone()
                    _tot_author = int(_arow["cnt"] or 0) if _arow else 0
                    if _tot_author > 0:
                        footer += f" У автора в архиве {_tot_author} сообщ., прочитано {uniq_n}."
                        if _tot_author > uniq_n:
                            footer += (
                                " Для смыслового скана по всем репликам автора (сразу до 8 критериев) — "
                                "chat_ant_search(sender=..., criteria=[...], limit=5000)."
                            )
            except Exception:
                pass
        if len(rows) >= lim and (df or dt_ or per):
            est_total = await executor._estimate_period_size(per, df, dt_)
            if est_total > len(rows):
                footer += (
                    f" ВНИМАНИЕ: в Telegram за этот период примерно {est_total} сообщ., фактически прочитано только {uniq_n} уникальных. "
                    "В ответе называй фактическое число и период, НЕ округляй до всей истории! Для полного охвата: chat_analytics / chat_sql с date_from "
                    "или продолжай по курсору."
                )
        return wrap_untrusted("реальная история чата из Telegram", link_hdr + "\n".join(lines) + footer)

    if name == "count_mentions":
        res_cm = await executor._do_count_mentions(
            query=str(args.get("query") or ""),
            queries=(args.get("queries") if isinstance(args.get("queries"), list) else None),
            topic_ids=args.get("topic_ids", "all"),
            sender=str(args.get("sender") or ""),
            max_scan=int(args.get("max_scan") or 3000),
        )
        allow_links = bool(c.chat.get("allow_tg_links", 1))
        tot_m = res_cm["unique_matched_messages"]
        if tot_m == 0:
            return f"По запросу {res_cm['terms']} во всей истории чата совпадений не найдено (0)."
        tot_occ = int(res_cm.get("total_occurrences") or tot_m)
        uniq_snd = int(res_cm.get("unique_senders") or len(res_cm.get("top_senders") or []))
        lines_cm = [
            f"📊 ТОЧНЫЙ ПОДСЧЁТ УПОМИНАНИЙ ({', '.join(res_cm['terms'])}):",
            f"• Вхождений слова/фразы: {tot_occ} | Уникальных сообщений: {tot_m} | Уникальных авторов: {uniq_snd}"
            + (" (достигнут потолок скана)" if res_cm.get("hit_cap") else ""),
        ]
        if res_cm.get("server_totals"):
            st_str = ", ".join(f"{k}: {v}" for k, v in res_cm["server_totals"].items())
            lines_cm.append(f"• Серверные счётчики Telegram: {st_str}")
        if res_cm.get("oldest") and res_cm.get("newest"):
            o_m, n_m = res_cm["oldest"], res_cm["newest"]
            lines_cm.append(f"• Диапазон: {o_m['date']} (#{o_m['msg_id']}) … {n_m['date']} (#{n_m['msg_id']})")
        if res_cm.get("top_senders"):
            ts_s = ", ".join(f"{x['sender']}: {x['count']}" for x in res_cm["top_senders"][:12])
            lines_cm.append(f"• Топ авторов: {ts_s}")
        if res_cm.get("top_topics") and len(res_cm["top_topics"]) > 1:
            tt_s = ", ".join(f"{x['topic']}: {x['count']}" for x in res_cm["top_topics"][:10])
            lines_cm.append(f"• По разделам: {tt_s}")
        if res_cm.get("samples"):
            lines_cm.append("• Примеры (первые и последние):")
            for sm in res_cm["samples"]:
                tp = f" [{sm['topic_title']}]" if sm.get("topic_title") else ""
                lines_cm.append(f"  [#{sm['msg_id']} {sm['date_local']}]{tp} {sm['sender']}: {sm['text'][:140]}")
        if allow_links and res_cm.get("samples"):
            s0 = res_cm["samples"][0]
            sample_url = build_tg_msg_url(
                c.chat_id,
                s0["msg_id"],
                str(c.chat.get("username") or ""),
                thread_id=int(s0.get("topic_id") or c.thread_id or 0),
            )
            lines_cm.insert(0, f"(Ссылки на сообщения: [текст](#msg_id) — напр. {sample_url})")
        return wrap_untrusted("точный подсчёт упоминаний в истории чата", "\n".join(lines_cm))

    if name == "chat_search":
        is_deep = bool(args.get("deep", False))
        is_rev = bool(args.get("reverse", False))
        is_exact = bool(args.get("exact", False))
        q_arg = str(args.get("query") or "").strip()
        qs_arg = [str(x).strip() for x in (args.get("queries") or []) if str(x).strip()] if isinstance(args.get("queries"), list) else []
        snd_arg = str(args.get("sender") or "").strip()
        mf_arg = str(args.get("media_filter") or "all").strip().lower()
        min_ch_arg = max(0, int(args.get("min_chars") or 0))
        is_timeline = bool(args.get("timeline", False))
        has_filter = bool(
            q_arg or qs_arg or snd_arg or mf_arg != "all" or min_ch_arg > 0 or is_timeline
            or args.get("date_from") or args.get("date_to") or args.get("period")
        )
        if not has_filter and (is_deep or is_exact):
            return (
                "Ошибка: chat_search вызван с deep=true/exact=true БЕЗ поискового запроса (query/queries пустые)! "
                "Передай конкретные слова в query='...' или queries=['...'] (или используй count_mentions(query='...', topic_ids=['all']) для подсчёта упоминаний, "
                "а chat_read_history — для чтения ленты без фильтра)."
            )
        req_lim = max(1, min(250, int(args.get("limit") or (80 if (is_deep or is_timeline) else 40))))
        hits, stats = await executor._do_chat_search(
            query=str(args.get("query") or ""),
            queries=(args.get("queries") if isinstance(args.get("queries"), list) else None),
            before_id=int(args.get("before_id") or 0),
            min_id=int(args.get("min_id") or 0),
            reverse=is_rev,
            deep=is_deep,
            max_return=req_lim,
            sender=str(args.get("sender") or ""),
            media_filter=str(args.get("media_filter") or "all"),
            limit=req_lim,
            date_from=str(args.get("date_from") or ""),
            date_to=str(args.get("date_to") or ""),
            period=str(args.get("period") or ""),
            exact=bool(args.get("exact", False)),
            case_sensitive=bool(args.get("case_sensitive", False)),
            regex=bool(args.get("regex", False)),
            topic_ids=args.get("topic_ids"),
            min_chars=min_ch_arg,
            timeline=is_timeline,
            _return_stats=True,
        )
        if not hits:
            unres = str((stats or {}).get("unresolved_sender") or "").strip()
            if unres:
                cands = list((stats or {}).get("sender_candidates") or [])
                cand_s = (
                    " Похожие участники в чате: "
                    + ", ".join(
                        f"{x['name']}" + (f" (@{x['username']})" if x.get("username") else "") + f" [id={x['user_id']}]"
                        for x in cands[:5]
                    )
                    + " — повтори `chat_search` с точным `sender` или `user_id` из списка!"
                    if cands
                    else " Поищи упоминания этого имени БЕЗ `sender` (`chat_search(queries=[...], deep=True)`): автоподтяжка реплаев покажет его настоящий аккаунт/id!"
                )
                return f"⚠️ Автор «{unres}» не найден точно среди участников этого чата (поиск по автору не выполнился).{cand_s}"
            bef_mc = int((stats or {}).get("total_before_min_chars") or 0)
            if min_ch_arg > 0 and bef_mc > 0:
                return (
                    f"По фильтру min_chars={min_ch_arg} длинных сообщений не найдено (хотя коротких совпадений было {bef_mc}). "
                    f"Повтори `chat_search` с меньшим `min_chars` (например, 80 или 0) или с `timeline=True`."
                )
            res_snd_empty = (stats or {}).get("resolved_sender")
            if isinstance(res_snd_empty, dict) and res_snd_empty.get("user_id") and (q_arg or qs_arg):
                rs_nm = str(res_snd_empty.get("name") or snd_arg)
                q_disp = ", ".join(([q_arg] if q_arg else []) + qs_arg)[:90]
                return (
                    f"У автора «{rs_nm}» [id={res_snd_empty['user_id']}] точных совпадений по словам «{q_disp}» не нашлось. "
                    f"Если ищешь его посты/разборы без привязки к буквальной фразе, вызови "
                    f"`chat_search(sender='{rs_nm}', min_chars=180, timeline=True)` БЕЗ `query`/`queries` "
                    "(или проверь по смыслу через `hybrid_search`)."
                )
            return (
                "По этому запросу в ленте чата точных совпадений не найдено. "
                "Если искал по смыслу, локальный мем, лор или медиа-сейф — проверь через `hybrid_search(query=...)` "
                "(либо повтори `chat_search` с синонимами в `queries=[...]`, а если термин внешний — проверь через `web_search`)."
            )
        from ..search_notebook import format_day_clusters_block, record_search_finding

        allow_links = bool(c.chat.get("allow_tg_links", 1))
        sample_link = (
            build_tg_msg_url(
                c.chat_id,
                hits[0]["msg_id"],
                str(c.chat.get("username") or ""),
                thread_id=int(hits[0].get("topic_id") or c.thread_id or 0),
            )
            if allow_links
            else ""
        )
        link_hdr = f"(Кликабельные ссылки на сообщения этого чата: пиши [описание](#msg_id) или #msg_id — напр. {sample_link})\n" if sample_link else ""
        hdr_bits: list[str] = []
        res_snd = (stats or {}).get("resolved_sender")
        if isinstance(res_snd, dict) and res_snd.get("user_id"):
            rs_un = f" (@{res_snd['username']})" if res_snd.get("username") else ""
            srv_tot = ((stats or {}).get("server_overview") or {}).get("server_total")
            srv_note = f" | всего на сервере Telegram: {srv_tot}" if srv_tot is not None else ""
            hdr_bits.append(f"👤 Автор: {res_snd.get('name','')}{rs_un} [id={res_snd['user_id']}]{srv_note}")
        srv_cnts = ((stats or {}).get("server_overview") or {}).get("counters") or {}
        if srv_cnts:
            cnt_s = ", ".join(f"{k}={v}" for k, v in srv_cnts.items() if v)
            if cnt_s:
                hdr_bits.append(f"📦 Счётчики чата (Telegram): {cnt_s}")
        if stats and (is_deep or is_timeline or stats.get("total_matched", 0) > len(hits)):
            top_s = ", ".join(f"{nm}: {cnt}" for nm, cnt in (stats.get("top_senders") or [])[:12])
            hdr_bits.append(
                f"📊 СВОДКА ПО ВСЕМ НАЙДЕННЫМ ({stats.get('oldest_date','?')} #{stats.get('oldest_id',0)} … "
                f"{stats.get('newest_date','?')} #{stats.get('newest_id',0)}): "
                f"всего совпадений={stats.get('total_matched', len(hits))}, "
                f"уникальных авторов={stats.get('unique_senders', 0)}. "
                f"Топ авторов: {top_s}."
            )
        bq = (stats or {}).get("by_query_counts") or {}
        if isinstance(bq, dict) and len(bq) > 1:
            bq_s = ", ".join(f"«{k}»={v}" for k, v in bq.items())
            hdr_bits.append(f"🔎 По каждому запросу: {bq_s}.")
        dropped_q = (stats or {}).get("dropped_queries") or []
        if dropped_q:
            hdr_bits.append(f"⚠️ Превышен лимит 10 запросов за вызов — не искались: {', '.join(dropped_q[:10])} (запусти их отдельной пачкой!).")
        clusters = list((stats or {}).get("day_clusters") or [])
        if clusters and (is_timeline or (res_snd and len(clusters) >= 2)):
            cl_blk = format_day_clusters_block(clusters)
            if cl_blk:
                hdr_bits.append(cl_blk)
        stats_hdr = ("\n".join(hdr_bits) + "\n") if hdr_bits else ""
        snip_len = 130 if len(hits) > 40 else 280
        body_lines: list[str] = []
        for h in hits:
            rep_bit = ""
            if h.get("reply_to_id") and h.get("reply_to_snippet"):
                rp_un = f" (@{h['reply_to_username']})" if h.get("reply_to_username") else ""
                rep_bit = f" [↳ #{h['reply_to_id']} {h.get('reply_to_sender','')}{rp_un}: «{str(h['reply_to_snippet'])[:95]}»]"
            md_raw = str(h.get("media_desc") or "")
            md_cap = 160 if md_raw.lower().startswith("файл:") else 80
            body_lines.append(
                f"[#{h['msg_id']}{(' '+h['date_local']) if h.get('date_local') else ''}]"
                f"{(' [Раздел: '+h['topic_title']+']') if h.get('topic_title') else ''} "
                f"{h['sender']}{(' @'+h['username']) if h['username'] else ''}"
                f"{(' ['+h['media_type']+']') if h['media_type'] else ''}: "
                f"{(h['text'] or '').replace(chr(10), ' ')[:snip_len]} {md_raw[:md_cap]}{rep_bit}"
            )
        min_id_all = stats.get("oldest_id") or hits[0]["msg_id"]
        min_dt_all = stats.get("oldest_date") or hits[0].get("date_local", "?")
        max_id_all = stats.get("newest_id") or hits[-1]["msg_id"]
        max_dt_all = stats.get("newest_date") or hits[-1].get("date_local", "?")
        total_all = stats.get("total_matched") or len(hits)
        uniq_shown = len({int(h["msg_id"]) for h in hits})
        # Persist finding into Search Working Memory sliding window across turns!
        q_desc_parts = [x for x in (
            f"q={q_arg}" if q_arg else (f"qs={','.join(qs_arg[:3])}" if qs_arg else ""),
            f"sender={res_snd['name'] if isinstance(res_snd, dict) and res_snd.get('name') else snd_arg}" if snd_arg else "",
            f"{args.get('date_from') or ''}..{args.get('date_to') or ''}".strip(".") if (args.get("date_from") or args.get("date_to")) else (str(args.get("period") or "")),
            f"min_chars={min_ch_arg}" if min_ch_arg else "",
        ) if x]
        q_summary = " ".join(q_desc_parts) or "поиск по чату"
        key_mids = [int(h["msg_id"]) for h in hits[:25]]
        key_people = list(dict.fromkeys(
            ([f"{res_snd['name']} (@{res_snd.get('username','')})"] if isinstance(res_snd, dict) and res_snd.get("name") else [])
            + [f"{h['sender']}" + (f" (@{h['username']})" if h.get("username") else "") for h in hits[:8]]
            + [f"{h['reply_to_sender']}" for h in hits[:8] if h.get("reply_to_sender")]
        ))[:10]
        day_hint = (
            f" пики: {', '.join(cl['date'] for cl in clusters[:5])};"
            if clusters and len(clusters) >= 2
            else ""
        )
        sample_snips = "; ".join(f"#{h['msg_id']}: {(h.get('text') or '')[:55]}" for h in hits[:3])
        compact_dig = f"{total_all} совп. ({min_dt_all[:10]}..{max_dt_all[:10]});{day_hint} {sample_snips}"[:380]
        raw_out_body = stats_hdr + "\n".join(body_lines)
        fid = await record_search_finding(
            c.db,
            chat_id=c.chat_id,
            thread_id=int(c.thread_id or 0),
            tool_name="chat_search",
            query_summary=q_summary,
            compact_digest=compact_dig,
            full_payload=raw_out_body,
            msg_ids=key_mids,
            people=key_people,
        )
        f_tag = f" | рабочая тетрадь: F-{fid} (memory_open)" if fid else ""
        footer = (
            f"\n— Охват: {min_dt_all} (#{min_id_all}) … {max_dt_all} (#{max_id_all}), "
            f"показано уникальных={uniq_shown} из {total_all} | next_cursor: before_id={min_id_all}{f_tag}."
        )
        if stats.get("hit_cap") or len(hits) >= req_lim:
            footer += (
                f" ⚠️ Достигнут потолок сканирования — в истории могут быть ещё БОЛЕЕ РАННИЕ сообщения! "
                f"Чтобы докопаться ещё глубже, вызови chat_search(..., before_id={min_id_all}, deep=True)."
            )
        return wrap_untrusted("поиск по чату", link_hdr + raw_out_body + footer)

    if name == "chat_read_context":
        before_n = int(args.get("before") or 8)
        after_n = int(args.get("after") or 8)
        ctx_mode = str(args.get("mode") or "window").strip().lower()
        if ctx_mode not in ("window", "thread", "full"):
            ctx_mode = "window"
        mids_ctx: list[int] = []
        if isinstance(args.get("message_ids"), list):
            for x in args.get("message_ids"):
                try:
                    xi = int(x)
                    if xi > 0 and xi not in mids_ctx:
                        mids_ctx.append(xi)
                except Exception:
                    pass
        single_mid = int(args.get("message_id") or 0)
        if single_mid > 0 and single_mid not in mids_ctx:
            mids_ctx.insert(0, single_mid)
        if not mids_ctx:
            return "Укажи message_id или message_ids для чтения контекста."
        if len(mids_ctx) >= 2:
            all_batches = await asyncio.gather(
                *(executor._do_chat_read_context(m_i, before=before_n, after=after_n, mode=ctx_mode) for m_i in mids_ctx[:6])
            )
            merged_by_id: dict[int, dict[str, Any]] = {}
            for b_rows in all_batches:
                for r in (b_rows or ()):
                    rid = int(r["msg_id"])
                    if rid not in merged_by_id or r.get("is_target") or (merged_by_id[rid].get("relation") == "neighbor" and r.get("relation") != "neighbor"):
                        merged_by_id[rid] = r
            rows = [merged_by_id[k] for k in sorted(merged_by_id.keys())]
        else:
            rows = await executor._do_chat_read_context(mids_ctx[0], before=before_n, after=after_n, mode=ctx_mode)
        if not rows:
            return "Не удалось загрузить контекст вокруг сообщения."
        allow_links = bool(c.chat.get("allow_tg_links", 1))
        tgt_tid_c = next((int(r.get("topic_id") or 0) for r in rows if r.get("is_target")), int(c.thread_id or 0))
        sample_link = build_tg_msg_url(c.chat_id, rows[0]["msg_id"], str(c.chat.get("username") or ""), thread_id=tgt_tid_c) if allow_links else ""
        link_hdr = f"(Ссылки на сообщения этого чата: [текст](#msg_id) или #msg_id — напр. {sample_link})\n" if sample_link else ""
        rel_labels = {
            "target": ">>> ЦЕЛЬ",
            "parent": "РОДИТЕЛЬ",
            "ancestor": "ПРЕДОК",
            "reply": "ОТВЕТ",
            "neighbor": "СОСЕД",
        }
        thread_parts = sorted({str(r["sender"]) for r in rows if r.get("relation") in ("target", "parent", "ancestor", "reply") and r.get("sender")})
        hdr_ctx = (
            f"[Режим: {ctx_mode}"
            + (f" | Раздел: #{tgt_tid_c}" if tgt_tid_c > 0 else "")
            + (f" | Участники ветки: {', '.join(thread_parts)}" if thread_parts else "")
            + " — метка [СОСЕД] означает просто соседнее по времени сообщение, возможно из параллельного разговора!]\n"
        )
        fmt_lines: list[str] = []
        for r in rows:
            rl = rel_labels.get(str(r.get("relation") or "neighbor"), "СОСЕД")
            rep_to = f" ->#{r['reply_to']}" + (f" ({r['reply_to_sender']})" if r.get("reply_to_sender") else "") if r.get("reply_to") else ""
            bt_c = ""
            if r.get("buttons_json"):
                from ..bot_buttons import format_buttons_tag
                _bt_c = format_buttons_tag(r.get("buttons_json"))
                if _bt_c:
                    bt_c = f" {_bt_c}"
            fmt_lines.append(
                f"[{rl}] [#{r['msg_id']}{(' '+r['date_local']) if r.get('date_local') else ''}]{rep_to} {r['sender']}: {r['text']}"
                f"{(' ['+r['media_type']+']') if r['has_media'] else ''}{bt_c}"
            )
        ctx_body = hdr_ctx + "\n".join(fmt_lines)
        # Save historical/multi-msg context reads into Search Working Memory sliding window
        try:
            from ..search_notebook import record_search_finding
            if rows and (len(mids_ctx) >= 2 or (int(c.msg_id or 0) - int(mids_ctx[0])) > 60):
                tgt_preview = next((f"#{r['msg_id']} {r['sender']}: {str(r.get('text') or '')[:90]}" for r in rows if r.get("is_target")), "")
                fid_c = await record_search_finding(
                    c.db,
                    chat_id=c.chat_id,
                    thread_id=int(c.thread_id or 0),
                    tool_name="chat_read_context",
                    query_summary=",".join(f"#{x}" for x in mids_ctx[:4]),
                    compact_digest=f"{len(rows)} сообщ. вокруг {','.join(f'#{x}' for x in mids_ctx[:3])}; {tgt_preview}"[:360],
                    full_payload=ctx_body,
                    msg_ids=[int(r["msg_id"]) for r in rows[:30]],
                    people=thread_parts[:10],
                )
                if fid_c:
                    ctx_body += f"\n(Сохранено в рабочую тетрадь: F-{fid_c})"
        except Exception:
            pass
        from ..harness import set_call_raw_out
        from ._shared import MAX_TOOL_OUTPUT_CHARS

        full_payload = link_hdr + ctx_body
        set_call_raw_out(full_payload)
        wrapped_cap = max(4000, MAX_TOOL_OUTPUT_CHARS - 200)
        if len(full_payload) <= wrapped_cap:
            meta_line = f"total_chars={len(full_payload)} truncated=false\n"
            return wrap_untrusted("контекст чата", meta_line + full_payload)
        meta_line = f"total_chars={len(full_payload)} truncated=true next_offset={wrapped_cap}\n"
        return wrap_untrusted("контекст чата", meta_line + full_payload[:wrapped_cap])

    return None
