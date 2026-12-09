"""Extracted tool-dispatch handlers for chat history reading, search, mention counts, and thread context.

Keeps `tool_domains/dispatch.py` cleanly below the 2,000-line monolith ceiling while preserving exact
formatting, untrusted-data wrapping, thread-aware forum links, and cursor/coverage metadata.
"""
from __future__ import annotations

import asyncio
from datetime import timezone
from typing import Any, Optional

from ..burst_sender import build_tg_msg_url
from ..time_parser import TZ_LOCAL
from .batch_helpers import format_reactions_inline
from ._shared import wrap_untrusted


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
            return f"По заданным параметрам (mode={mode}, {lbl}) сообщений в истории чата не найдено."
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
        has_filter = bool(q_arg or qs_arg or snd_arg or mf_arg != "all" or args.get("date_from") or args.get("date_to") or args.get("period"))
        if not has_filter and (is_deep or is_exact):
            return (
                "Ошибка: chat_search вызван с deep=true/exact=true БЕЗ поискового запроса (query/queries пустые)! "
                "Передай конкретные слова в query='...' или queries=['...'] (или используй count_mentions(query='...', topic_ids=['all']) для подсчёта упоминаний, "
                "а chat_read_history — для чтения ленты без фильтра)."
            )
        req_lim = max(1, min(150, int(args.get("limit") or (60 if is_deep else 40))))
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
            _return_stats=True,
        )
        if not hits:
            return (
                "По этому запросу в ленте чата точных совпадений не найдено. "
                "Если искал по смыслу, локальный мем, лор или медиа-сейф — проверь через `hybrid_search(query=...)` "
                "(либо повтори `chat_search` с синонимами в `queries=[...]`, а если термин внешний — проверь через `web_search`)."
            )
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
        stats_hdr = ""
        if stats and (is_deep or stats.get("total_matched", 0) > len(hits)):
            top_s = ", ".join(f"{nm}: {cnt}" for nm, cnt in (stats.get("top_senders") or [])[:12])
            stats_hdr = (
                f"📊 СВОДКА ПО ВСЕМ НАЙДЕННЫМ ({stats.get('oldest_date','?')} #{stats.get('oldest_id',0)} … "
                f"{stats.get('newest_date','?')} #{stats.get('newest_id',0)}): "
                f"всего совпадений={stats.get('total_matched', len(hits))}, "
                f"уникальных авторов={stats.get('unique_senders', 0)}. "
                f"Топ авторов: {top_s}.\n"
            )
        snip_len = 130 if len(hits) > 40 else 280
        body_lines = [
            f"[#{h['msg_id']}{(' '+h['date_local']) if h.get('date_local') else ''}]"
            f"{(' [Раздел: '+h['topic_title']+']') if h.get('topic_title') else ''} "
            f"{h['sender']}{(' @'+h['username']) if h['username'] else ''}"
            f"{(' ['+h['media_type']+']') if h['media_type'] else ''}: {(h['text'] or '').replace(chr(10), ' ')[:snip_len]} {(h['media_desc'] or '')[:80]}"
            for h in hits
        ]
        min_id_all = stats.get("oldest_id") or hits[0]["msg_id"]
        min_dt_all = stats.get("oldest_date") or hits[0].get("date_local", "?")
        max_id_all = stats.get("newest_id") or hits[-1]["msg_id"]
        max_dt_all = stats.get("newest_date") or hits[-1].get("date_local", "?")
        total_all = stats.get("total_matched") or len(hits)
        uniq_shown = len({int(h["msg_id"]) for h in hits})
        footer = (
            f"\n— Охват: {min_dt_all} (#{min_id_all}) … {max_dt_all} (#{max_id_all}), "
            f"показано уникальных={uniq_shown} из {total_all} | next_cursor: before_id={min_id_all}."
        )
        if stats.get("hit_cap") or len(hits) >= req_lim:
            footer += (
                f" ⚠️ Достигнут потолок сканирования — в истории могут быть ещё БОЛЕЕ РАННИЕ сообщения! "
                f"Чтобы докопаться ещё глубже, вызови chat_search(..., before_id={min_id_all}, deep=True)."
            )
        return wrap_untrusted("поиск по чату", link_hdr + stats_hdr + "\n".join(body_lines) + footer)

    if name == "chat_read_context":
        before_n = int(args.get("before") or 8)
        after_n = int(args.get("after") or 8)
        ctx_mode = str(args.get("mode") or "window").strip().lower()
        if ctx_mode not in ("window", "thread"):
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
        return wrap_untrusted("контекст чата", link_hdr + hdr_ctx + "\n".join(fmt_lines))

    return None
