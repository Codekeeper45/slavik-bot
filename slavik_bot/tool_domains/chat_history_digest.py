"""Chat digest & Decision-1 semantic ant-search extracted from `chat_history.py` to keep domain modules well below 2,000 lines."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any, Optional

from ..memory import name_match_score
from ..telemetry import emit_event
from ._shared import TZ_LOCAL, _sanitize_llm_msg_ids

log = logging.getLogger("slavik.tools")


async def run_chat_digest(
    executor: Any,
    period: str = "recent",
    limit: int = 120,
    *,
    date_from: str = "",
    date_to: str = "",
    focus: str = "",
    topic_ids: Any = None,
) -> str:
    start_dt, end_dt, _ = executor._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
    sel_topics, topic_title_map = await executor._resolve_topic_ids(topic_ids)
    # Effective topic allowlist: None -> current c.thread_id if set; [] -> all topics; [t1..] -> explicit topics
    if sel_topics is None:
        eff_tids = {int(executor.ctx.thread_id)} if int(getattr(executor.ctx, "thread_id", 0) or 0) > 0 else set()
    elif len(sel_topics) == 0:
        eff_tids = set()
    else:
        eff_tids = {int(t) for t in sel_topics if int(t or 0) > 0}

    def _topic_allowed(row_tid: int) -> bool:
        return (not eff_tids) or (int(row_tid or 0) in eff_tids)

    rows, label = await executor._fetch_tg_history(period=period, date_from=date_from, date_to=date_to, limit=limit, topic_ids=topic_ids)
    used_local_fallback = False
    if not rows:
        used_local_fallback = True
        db_rows = await executor.ctx.db.get_recent_messages(executor.ctx.chat_id, limit=min(250, max(int(limit or 120), 250)))
        filtered_db: list[dict[str, Any]] = []
        s_ts = start_dt.timestamp() if start_dt else 0.0
        e_ts = end_dt.timestamp() if end_dt else float("inf")
        for r in db_rows:
            r_tid = int(r.get("thread_id") or r.get("topic_id") or 0)
            if not _topic_allowed(r_tid):
                continue
            if start_dt is not None or end_dt is not None:
                if not (s_ts <= float(r.get("ts") or 0) < e_ts):
                    continue
            r_copy = dict(r)
            r_copy["topic_id"] = r_tid
            r_copy["topic_title"] = topic_title_map.get(r_tid, "")
            filtered_db.append(r_copy)
        rows = filtered_db[: int(limit or 120)]
        if not rows:
            scope_s = (
                f", разделы: {', '.join(topic_title_map.get(t, f'#{t}') for t in sorted(eff_tids))}"
                if eff_tids
                else ""
            )
            return f"За период «{label}»{scope_s} в локальном кэше (до 250 последних) и Telegram сообщений не найдено."

    raw_count = len(rows)
    rows = sorted({r["msg_id"]: r for r in rows}.values(), key=lambda r: r["msg_id"])
    duplicates = raw_count - len(rows)
    formatted_items: list[tuple[dict[str, Any], str]] = []
    for r in rows:
        tm = r.get("date_local") or datetime.fromtimestamp(float(r.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
        who = "Славик (ты)" if r.get("is_bot") else (r.get("sender_name") or str(r.get("sender_id") or "?"))
        tt = f" [Раздел: {r['topic_title']}]" if r.get("topic_title") else ""
        txt = (r.get("text") or "").replace("\n", " ").strip()
        mk = r.get("media_kind") or r.get("media_type") or ""
        md = (r.get("media_desc") or "").replace("\n", " ").strip()[:220]
        if md:
            m_tag = f" [{mk or 'медиа'}: {md}]"
        else:
            m_tag = f" [{mk}]" if mk and not txt else (f" [+{mk}]" if mk else "")
        if txt or m_tag:
            formatted_items.append((r, f"[#{r['msg_id']} {tm}]{tt} {who}:{m_tag} {txt[:260]}".strip()))

    if not formatted_items:
        return f"За период «{label}» нет текстовых сообщений."

    formatted = [ln for _, ln in formatted_items]
    joined_all = "\n".join(formatted)

    def _row_tm(row_d: dict[str, Any]) -> str:
        return str(row_d.get("date_local") or datetime.fromtimestamp(float(row_d.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M"))

    fetched_unique_rows: list[dict[str, Any]] = []
    _seen_fetch: set[int] = set()
    for r in rows:
        rmid = int(r.get("msg_id") or 0)
        if rmid > 0 and rmid not in _seen_fetch:
            _seen_fetch.add(rmid)
            fetched_unique_rows.append(r)
    fetched_n = len(fetched_unique_rows) or len(rows)
    first_tm = _row_tm(rows[0])
    last_tm = _row_tm(rows[-1])
    cov_src = "локальный кэш (до 250 последних)" if used_local_fallback else "Telegram + локальный архив"
    scope_desc = (
        f"разделы={','.join(topic_title_map.get(t, f'#{t}') for t in sorted(eff_tids))}"
        if eff_tids
        else "область=весь чат"
    )
    gap_count = 0
    for idx_r in range(1, len(fetched_unique_rows)):
        ts_prev = float(fetched_unique_rows[idx_r - 1].get("ts") or 0)
        ts_cur = float(fetched_unique_rows[idx_r].get("ts") or 0)
        if ts_prev > 0 and ts_cur > 0 and (ts_cur - ts_prev) > 6 * 3600:
            gap_count += 1
    scope_desc += f", пересечений={duplicates}, без содержимого={len(rows)-len(formatted)}"
    clipped = sum(len(str(r.get("text") or "").strip()) > 260 for r in rows)
    if clipped:
        scope_desc += f", укорочено до 260 символов: {clipped}"
    if used_local_fallback or fetched_n >= int(limit or 120):
        scope_desc += ", покрытие всего периода не проверено"
    if gap_count:
        scope_desc += f", пауз>6ч={gap_count}"
    if not focus.strip() and len(formatted) <= 85 and len(joined_all) <= 13000:
        cov_line = (
            f"[Охват: источник={cov_src}; извлечено уникальных={fetched_n}; реально обработано={len(formatted)}; "
            f"период={first_tm} (#{rows[0]['msg_id']}) … {last_tm} (#{rows[-1]['msg_id']}); {scope_desc}"
            + (f"; продолжить раньше: chat_read_history(before_id={rows[0]['msg_id']})" if fetched_n >= int(limit or 120) else "")
            + "]"
        )
        return f"Реальная история чата ({label}, всего {len(formatted)} сообщ.):\n{cov_line}\n" + joined_all

    chunk_entries: list[tuple[list[dict[str, Any]], str]] = []
    cur_rows: list[dict[str, Any]] = []
    cur_buf: list[str] = []
    cur_len = 0
    chunk_char_cap = 8000 if focus.strip() else 16000
    for row_item, line in formatted_items:
        if cur_len + len(line) > chunk_char_cap and cur_buf:
            chunk_entries.append((cur_rows, "\n".join(cur_buf)))
            cur_rows = []
            cur_buf = []
            cur_len = 0
        cur_rows.append(row_item)
        cur_buf.append(line)
        cur_len += len(line) + 1
    if cur_buf:
        chunk_entries.append((cur_rows, "\n".join(cur_buf)))

    chunks = [txt for _, txt in chunk_entries]
    use_entries = chunk_entries[:6]
    scout_note = ""
    if focus.strip() and len(chunks) > 3:
        try:
            scored, smeta = await executor.ctx.llm.score_chat_chunks(
                chunks,
                focus.strip(),
                model="gemini-decision-1",
                fallback_models=await executor._search_fallback_models(),
                allow_nsfw=bool((executor.ctx.chat or {}).get("allow_nsfw", 0)),
            )
            picked = [idx for idx, prob in scored if prob >= 0.25][:5] or [idx for idx, _ in scored[:3]]
            picked.sort()
            use_entries = [chunk_entries[i] for i in picked]
            scout_note = f" (отбор по фокусу «{focus.strip()}» через {smeta['model']}: {len(use_entries)}/{len(chunks)} кусков)"
        except Exception as e:
            log.warning("Digest focus scout fallback: %s", e)

    use_chunks = [txt for _, txt in use_entries]
    processed_rows: list[dict[str, Any]] = []
    processed_ids: set[int] = set()
    for cr, _ in use_entries:
        for r in cr:
            rmid = int(r.get("msg_id") or 0)
            if rmid > 0 and rmid not in processed_ids:
                processed_ids.add(rmid)
                processed_rows.append(r)
    uncovered_rows = [r for r in fetched_unique_rows if int(r.get("msg_id") or 0) not in processed_ids]
    processed_n = len(processed_ids)

    aux_mdl = executor.ctx.chat.get("aux_model_override") or await executor.ctx.db.get_setting(
        "aux_model", executor.ctx.settings.default_aux_model
    )
    n_ch = len(use_chunks)

    failed_chunks = set()

    async def _summarize_chunk(idx_c: int, ch_txt: str) -> str:
        focus_clause = f" Особый фокус на теме: «{focus.strip()}»." if focus.strip() else ""
        chunk_valid_ids = {int(x) for x in re.findall(r"\[#(\d+)\s", ch_txt)}
        p_prompt = (
            f"Сделай подробную фактическую выжимку части {idx_c}/{n_ch} реального лога Telegram-чата за «{label}».{focus_clause}\n"
            "Укажи: ключевые темы/события по хронологии, кто участвовал (точные имена), мемы, споры, арты, договорённости, интересные цитаты и #msg_id. "
            "Используй ТОЛЬКО реальные #msg_id из лога ниже — НИКОГДА не выдумывай и не угадывай номера сообщений! Ничего не выдумывай, опирайся строго на лог. "
            "Автора каждого упомянутого сообщения бери строго из строки с этим #msg_id. "
            "Личные беды участников (здоровье, семья, конфликты дома, паника) не пересказывай: максимум «был тяжёлый личный разговор», без имён и подробностей.\n\n"
            + ch_txt
        )
        try:
            res = await executor.ctx.llm.chat_complete(
                [{"role": "user", "content": p_prompt}],
                model=aux_mdl,
                temperature=0.15,
                reasoning_effort="none",
                max_tokens=900,
                session_key="chat_digest",
            )
            body = (res.get("content") or "").strip()
            if body:
                body, dropped_ids = _sanitize_llm_msg_ids(body, chunk_valid_ids)
                if dropped_ids:
                    emit_event(
                        "aux_hallucinated_msg_ids",
                        chat_id=executor.ctx.chat_id,
                        turn_id=executor.ctx.turn_id,
                        ok=False,
                        data={"tool": "get_chat_digest", "chunk": idx_c, "dropped_ids": dropped_ids[:12]},
                    )
                return f"--- Часть {idx_c}/{n_ch} ---\n" + body
        except Exception as e:
            log.warning("Digest chunk %d/%d failed: %s", idx_c, n_ch, e)
        failed_chunks.add(idx_c - 1)
        lines_ch = ch_txt.splitlines()
        snippet = "\n".join(lines_ch[:15] + (["..."] + lines_ch[-15:] if len(lines_ch) > 30 else lines_ch[15:]))
        return f"--- Часть {idx_c}/{n_ch} (фрагмент) ---\n" + snippet

    partials = list(await asyncio.gather(*(_summarize_chunk(i, ch) for i, ch in enumerate(use_chunks, 1))))

    if failed_chunks:
        processed_ids = {r["msg_id"] for idx, (group, _) in enumerate(use_entries)
                         if idx not in failed_chunks for r in group}
        processed_rows = [r for r in fetched_unique_rows if r["msg_id"] in processed_ids]
        uncovered_rows = [r for r in fetched_unique_rows if r["msg_id"] not in processed_ids]
        processed_n = len(processed_ids)
    if uncovered_rows:
        from ..harness import record_call_effect
        record_call_effect("status", "partial")
        proc_first = processed_rows[0] if processed_rows else rows[0]
        proc_last = processed_rows[-1] if processed_rows else rows[-1]
        first_uncov = uncovered_rows[0]
        gaps = []
        for pos, row in enumerate(fetched_unique_rows):
            mid = int(row["msg_id"])
            if mid in processed_ids:
                continue
            if not gaps or gaps[-1][2] != pos - 1:
                gaps.append([mid, mid, pos])
            else:
                gaps[-1][1:] = [mid, pos]
        ranges = ", ".join(f"#{lo}..#{hi}" for lo, hi, _ in gaps)
        cont_after = max(0, int(first_uncov["msg_id"]) - 1)
        cov_line = (
            f"[Охват: ЧАСТИЧНЫЙ — источник={cov_src}; извлечено уникальных={fetched_n} (#{rows[0]['msg_id']}..#{rows[-1]['msg_id']}); "
            f"реально обработано суммаризатором={processed_n} ({_row_tm(proc_first)} #{proc_first['msg_id']} … {_row_tm(proc_last)} #{proc_last['msg_id']}); "
            f"НЕ вошло в сводку={len(uncovered_rows)} сообщ. ({ranges}); {scope_desc}; "
            f"продолжить с первой необработанной части: chat_read_history(mode='range', order='oldest', after_id={cont_after}, before_id={gaps[0][1]+1}) — начинается с #{first_uncov['msg_id']} ({_row_tm(first_uncov)})]"
        )
        title_line = (
            f"Частичная сводка реальной истории чата за «{label}» "
            f"(обработано {processed_n} из {fetched_n} извлечённых сообщ.){scout_note}"
        )
    else:
        cov_line = (
            f"[Охват: источник={cov_src}; извлечено уникальных={fetched_n}; реально обработано={processed_n} (100% извлечённого среза); "
            f"период={first_tm} (#{rows[0]['msg_id']}) … {last_tm} (#{rows[-1]['msg_id']}); {scope_desc}"
            + (f"; продолжить раньше: chat_read_history(before_id={rows[0]['msg_id']})" if fetched_n >= int(limit or 120) else "")
            + "]"
        )
        title_line = f"Сводка реальной истории чата за «{label}»{scout_note}"

    return (
        f"{title_line}\n{cov_line}\n\n"
        + "\n\n".join(partials)
        + _cited_authors_footer("\n".join(partials), processed_rows or rows)
    )


def _cited_authors_footer(summary: str, rows: list[dict[str, Any]], cap: int = 30) -> str:
    """Provenance for the summary: who actually wrote every #msg_id it cites (from the log itself), so the agent can
    check attributions before repeating them (review 06.12: #26304 by Max was retold as spino's photos)."""
    by_id = {int(r["msg_id"]): r for r in rows if r.get("msg_id")}
    seen: list[int] = []
    for m in re.finditer(r"#(\d+)", summary):
        mid = int(m.group(1))
        if mid in by_id and mid not in seen:
            seen.append(mid)
    if not seen:
        return ""
    parts = []
    for mid in seen[:cap]:
        r = by_id[mid]
        who = "Славик (ты)" if r.get("is_bot") else (r.get("sender_name") or str(r.get("sender_id") or "?"))
        mk = r.get("media_kind") or r.get("media_type") or ""
        parts.append(f"#{mid} {who}" + (f" [{mk}]" if mk else ""))
    more = f" (+{len(seen) - cap})" if len(seen) > cap else ""
    return "\n\nАвторы упомянутых сообщений по логу (сверяй, прежде чем приписывать): " + "; ".join(parts) + more


async def run_chat_ant_search(
    executor: Any,
    query: str,
    limit: int = 600,
    period: str = "recent",
    *,
    date_from: str = "",
    date_to: str = "",
    sender: str = "",
    topic_ids: Any = None,
) -> str:
    """Gemini Decision 1 Scout + deep extractor over up to 1500 real Telegram messages + all-time server & vector candidates!"""
    lim = max(50, min(6000, int(limit or 600)))
    start_dt, end_dt, _ = executor._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
    sel_topics, topic_title_map = await executor._resolve_topic_ids(topic_ids)
    if sel_topics is None:
        eff_tids = {int(executor.ctx.thread_id)} if int(getattr(executor.ctx, "thread_id", 0) or 0) > 0 else set()
    elif len(sel_topics) == 0:
        eff_tids = set()
    else:
        eff_tids = {int(t) for t in sel_topics if int(t or 0) > 0}

    def _topic_ok(row_tid: int) -> bool:
        return (not eff_tids) or (int(row_tid or 0) in eff_tids)

    uid_f: Optional[int] = None
    if sender.strip():
        try:
            uid_f, _, _ = await executor._resolve_user(sender.strip())
        except Exception:
            uid_f = None

    def _sender_matches(r: dict[str, Any]) -> bool:
        if not sender.strip():
            return True
        if uid_f:
            return int(r.get("sender_id") or 0) == int(uid_f)
        return name_match_score(sender.strip(), r.get("sender_name") or "", r.get("sender_username") or "") >= 0.72

    if start_dt is not None and hasattr(executor, "_ensure_period_coverage"):
        # Long periods: make sure the local archive holds them so vector/FTS candidates + neighbours exist.
        try:
            await executor._ensure_period_coverage(start_dt.timestamp(), end_dt.timestamp() if end_dt else None, time_budget_sec=45.0)
        except Exception as e:
            log.debug("ant_search coverage skipped: %s", e)
    rows, label = await executor._fetch_tg_history(
        period=period, date_from=date_from, date_to=date_to, limit=lim, sender=sender, parallel=True, topic_ids=topic_ids
    )
    used_local_fallback = False
    if not rows:
        used_local_fallback = True
        db_rows = await executor.ctx.db.get_recent_messages(executor.ctx.chat_id, limit=min(250, lim))
        s_ts = start_dt.timestamp() if start_dt else 0.0
        e_ts = end_dt.timestamp() if end_dt else float("inf")
        rows = []
        for r in db_rows:
            r_tid = int(r.get("thread_id") or r.get("topic_id") or 0)
            if not _topic_ok(r_tid):
                continue
            if (start_dt is not None or end_dt is not None) and not (s_ts <= float(r.get("ts") or 0) < e_ts):
                continue
            if sender.strip() and not _sender_matches(r):
                continue
            r_c = dict(r)
            r_c["topic_id"] = r_tid
            r_c["topic_title"] = topic_title_map.get(r_tid, "")
            rows.append(r_c)

    s_lim = start_dt.timestamp() if start_dt is not None else None
    e_lim = end_dt.timestamp() if end_dt is not None else None

    def _in_period(ts_v: float) -> bool:
        if not ts_v:
            return s_lim is None and e_lim is None
        return (s_lim is None or ts_v >= s_lim) and (e_lim is None or ts_v < e_lim)

    if (query or "").strip():
        existing_ids = {int(r["msg_id"]) for r in rows}
        extra_rows: list[dict[str, Any]] = []
        kw_toks = [
            t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{4,}", query)
            if t.lower() not in ("когда", "какие", "какой", "какая", "сколько", "можно", "чтобы", "очень", "просто", "вообще", "здесь", "были", "было", "этом", "чате", "истории", "найди", "поищи", "скажи")
        ][:3]
        if kw_toks:
            try:
                srv_hits = await executor._do_chat_search(
                    queries=kw_toks,
                    sender=sender,
                    limit=40,
                    max_return=40,
                    period=period,
                    date_from=date_from,
                    date_to=date_to,
                    topic_ids=topic_ids,
                )
                for sh in srv_hits:
                    mid = int(sh["msg_id"])
                    if not _in_period(float(sh.get("ts") or 0)):
                        continue
                    sh_tid = int(sh.get("topic_id") or sh.get("thread_id") or 0)
                    if eff_tids and sh_tid == 0 and mid > 0 and executor.ctx.db is not None:
                        try:
                            m_sh = await executor.ctx.db.get_message_by_id(executor.ctx.chat_id, mid)
                            if m_sh:
                                sh_tid = int(m_sh.get("thread_id") or 0)
                        except Exception:
                            pass
                    if not _topic_ok(sh_tid):
                        continue
                    cand_s = {
                        "msg_id": mid,
                        "ts": float(sh.get("ts") or 0),
                        "date_local": sh.get("date_local") or "",
                        "sender_id": int(sh.get("sender_id") or 0),
                        "sender_name": sh.get("sender") or "",
                        "sender_username": sh.get("username") or "",
                        "text": sh.get("text") or "",
                        "media_type": sh.get("media_type") or "",
                        "media_desc": sh.get("media_desc") or "",
                        "is_bot": False,
                        "topic_id": sh_tid,
                        "topic_title": sh.get("topic_title") or topic_title_map.get(sh_tid, ""),
                    }
                    if sender.strip() and not _sender_matches(cand_s):
                        continue
                    if mid not in existing_ids:
                        existing_ids.add(mid)
                        extra_rows.append(cand_s)
            except Exception as e:
                log.debug("ant_search all-time server blend skipped: %s", e)
            # Also search local SQLite messages directly so freshly synced rows (not yet in vec_index) are found.
            try:
                for tok in kw_toks[:2]:
                    db_hits = await executor.ctx.db.search_messages(executor.ctx.chat_id, tok, limit=15)
                    for dh in db_hits:
                        mid = int(dh.get("msg_id") or 0)
                        dh_tid = int(dh.get("thread_id") or 0)
                        if not mid or mid in existing_ids or not _in_period(float(dh.get("ts") or 0)) or not _topic_ok(dh_tid):
                            continue
                        if sender.strip() and not _sender_matches(dh):
                            continue
                        existing_ids.add(mid)
                        extra_rows.append({
                            "msg_id": mid,
                            "ts": float(dh.get("ts") or 0),
                            "date_local": "",
                            "sender_id": int(dh.get("sender_id") or 0),
                            "sender_name": dh.get("sender_name") or "",
                            "sender_username": dh.get("sender_username") or "",
                            "text": dh.get("text") or "",
                            "media_type": dh.get("media_type") or "",
                            "media_desc": dh.get("media_desc") or "",
                            "is_bot": bool(dh.get("is_bot")),
                            "topic_id": dh_tid,
                            "topic_title": topic_title_map.get(dh_tid, ""),
                        })
            except Exception as e:
                log.debug("ant_search local sql blend skipped: %s", e)
        if executor.ctx.vec_mem is not None:
            try:
                vres = await executor.ctx.vec_mem.hybrid_search(executor.ctx.chat_id, query, kinds=["msg"], limit=25)
                for vh in (vres.get("hits") or []):
                    mid = int(vh.get("ref_id") or 0)
                    if not _in_period(float(vh.get("ts") or 0)):
                        continue
                    vh_tid = int(vh.get("thread_id") or 0)
                    # Vector rows may only carry a display name, which cannot establish authorship.
                    m_chk = None
                    if (uid_f or (eff_tids and vh_tid == 0)) and mid > 0 and executor.ctx.db is not None:
                        try:
                            m_chk = await executor.ctx.db.get_message_by_id(executor.ctx.chat_id, mid)
                            if m_chk:
                                vh_tid = int(m_chk.get("thread_id") or 0)
                        except Exception:
                            pass
                    if not _topic_ok(vh_tid):
                        continue
                    cand_v = {
                        "msg_id": mid,
                        "ts": float(vh.get("ts") or 0),
                        "date_local": vh.get("date_local") or "",
                        "sender_id": int((m_chk or {}).get("sender_id") or vh.get("sender_id") or 0),
                        "sender_name": (m_chk or {}).get("sender_name") or vh.get("author") or "",
                        "sender_username": (m_chk or {}).get("sender_username") or "",
                        "text": vh.get("text") or "",
                        "media_type": "",
                        "media_desc": "",
                        "is_bot": False,
                        "topic_id": vh_tid,
                        "topic_title": topic_title_map.get(vh_tid, ""),
                    }
                    if sender.strip() and not _sender_matches(cand_v):
                        continue
                    if mid and mid not in existing_ids:
                        existing_ids.add(mid)
                        extra_rows.append(cand_v)
            except Exception as e:
                log.debug("ant_search vector blend skipped: %s", e)
        # Each far candidate is useless alone ("Ты про что?"): bring its SAME-TOPIC local neighbours so Decision-1 and
        # the extractor see the exchange around it without bleeding across forum topics!
        if extra_rows and executor.ctx.db is not None and getattr(executor.ctx.db, "conn", None) is not None:
            try:
                nb_rows: list[dict[str, Any]] = []
                for cand in sorted(extra_rows, key=lambda x: int(x["msg_id"]))[:30]:
                    cmid = int(cand["msg_id"])
                    cand_tid = int(cand.get("topic_id") or 0)
                    cur_nb = await executor.ctx.db.conn.execute(
                        """SELECT msg_id, ts, sender_id, sender_name, sender_username, text, media_type, media_desc, is_bot, thread_id
                           FROM messages WHERE chat_id = ? AND msg_id BETWEEN ? AND ? ORDER BY msg_id""",
                        (int(executor.ctx.chat_id), cmid - 5, cmid + 5),
                    )
                    for nb in await cur_nb.fetchall():
                        nmid = int(nb[0])
                        ntid = int(nb[9] or 0)
                        if nmid in existing_ids:
                            continue
                        if not _topic_ok(ntid):
                            continue
                        if cand_tid > 0 and ntid > 0 and ntid != cand_tid:
                            continue
                        nb_obj = {
                            "msg_id": nmid, "ts": float(nb[1] or 0),
                            "date_local": datetime.fromtimestamp(float(nb[1] or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M"),
                            "sender_id": int(nb[2] or 0), "sender_name": nb[3] or "", "sender_username": nb[4] or "",
                            "text": nb[5] or "", "media_type": nb[6] or "", "media_desc": nb[7] or "", "is_bot": bool(nb[8]),
                            "topic_id": ntid, "topic_title": topic_title_map.get(ntid, ""),
                        }
                        if sender.strip() and not _sender_matches(nb_obj):
                            # Preserve neighbour from another speaker strictly labeled as surrounding context (never attributed to sender!)
                            nb_obj["_is_context_neighbor"] = True
                        existing_ids.add(nmid)
                        nb_rows.append(nb_obj)
                extra_rows.extend(nb_rows)
            except Exception as e:
                log.debug("ant_search neighbour expansion skipped: %s", e)
        if extra_rows:
            rows = sorted(extra_rows + rows, key=lambda x: int(x["msg_id"]))
            label = f"{label} + {len(extra_rows)} давних кандидатов из всей истории"

    if sender.strip() and rows:
        rows = [r for r in rows if _sender_matches(r) or r.get("_is_context_neighbor")]

    scope_desc = (
        f"разделы: {', '.join(topic_title_map.get(t, f'#{t}') for t in sorted(eff_tids))}"
        if eff_tids
        else "весь чат"
    )
    if sender.strip():
        scope_desc += f"; автор: {sender.strip()}"
    if not rows:
        src_lbl = "локальный кэш (до 250 последних)" if used_local_fallback else "Telegram + локальный архив"
        return (
            f"За период «{label}» (область: {scope_desc}; источник: {src_lbl}) доступных сообщений не найдено. "
            "Это не означает, что тема никогда не обсуждалась за пределами проверенного окна."
        )

    formatted: list[str] = []
    for r in rows:
        tm = r.get("date_local") or datetime.fromtimestamp(float(r.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
        who = "Славик (ты)" if r.get("is_bot") else (r.get("sender_name") or str(r.get("sender_id") or "?"))
        ctx_tag = " [контекст рядом]" if r.get("_is_context_neighbor") else ""
        tt = f" [Раздел: {r['topic_title']}]" if r.get("topic_title") else ""
        txt = (r.get("text") or "").replace("\n", " ").strip()
        mk = r.get("media_kind") or r.get("media_type") or ""
        md = (r.get("media_desc") or "").replace("\n", " ").strip()[:220]
        if md:
            m_tag = f" [{mk or 'медиа'}: {md}]"
        else:
            m_tag = f" [{mk}]" if mk and not txt else (f" [+{mk}]" if mk else "")
        if txt or m_tag:
            formatted.append(f"[#{r['msg_id']} {tm}]{tt}{ctx_tag} {who}:{m_tag} {txt[:280]}".strip())

    first_tm_a = rows[0].get("date_local") or datetime.fromtimestamp(float(rows[0].get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
    last_tm_a = rows[-1].get("date_local") or datetime.fromtimestamp(float(rows[-1].get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
    cov_src_a = "локальный кэш (до 250 последних)" if used_local_fallback else "Telegram + локальный архив"
    ant_cov_line = (
        f"[Охват поиска: область={scope_desc}; источник={cov_src_a}; уникальных сообщ.={len(rows)}; "
        f"период={first_tm_a} (#{rows[0]['msg_id']}) … {last_tm_a} (#{rows[-1]['msg_id']})"
        + (f"; продолжить раньше: chat_search(..., before_id={rows[0]['msg_id']})" if len(rows) >= lim else "")
        + "]"
    )

    if not formatted:
        return f"За период «{label}» текстовых сообщений не найдено."

    win_size = 25
    step = 22
    chunks: list[str] = []
    for i in range(0, len(formatted), step):
        seg = formatted[i : i + win_size]
        if seg:
            chunks.append("\n".join(seg))
        if i + win_size >= len(formatted):
            break

    selected_blocks: list[str] = []
    scout_header = ""
    try:
        scored, smeta = await executor.ctx.llm.score_chat_chunks(
            chunks,
            query,
            model="gemini-decision-1",
            fallback_models=await executor._search_fallback_models(),
            allow_nsfw=bool((executor.ctx.chat or {}).get("allow_nsfw", 0)),
        )
        try:
            await executor.ctx.db.log_audit(
                chat_id=executor.ctx.chat_id,
                user_id=executor.ctx.sender_id,
                kind="decision_scout",
                model=smeta["model"],
                prompt_tokens=smeta["input_tokens"],
                completion_tokens=0,
                latency_ms=smeta["latency_ms"],
                summary=f"q={query[:60]!r} period={label} chunks={len(chunks)} top_p={smeta['top_prob']}",
            )
        except Exception:
            pass

        picked_indices = [idx for idx, prob in scored if prob >= 0.28][:5]
        if not picked_indices and scored and scored[0][1] >= 0.14:
            picked_indices = [idx for idx, _ in scored[:3]]

        q_toks = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{4,}", query.lower())]
        if q_toks and len(picked_indices) < 6:
            for ci, ctxt in enumerate(chunks):
                if ci in picked_indices:
                    continue
                clow = ctxt.lower()
                if any(tk in clow for tk in q_toks):
                    picked_indices.append(ci)
                    if len(picked_indices) >= 6:
                        break

        if not picked_indices:
            return (
                f"{ant_cov_line}\n"
                f"Разведчик {smeta['model']} просканировал {len(formatted)} сообщений за «{label}» "
                f"({len(chunks)} окон, макс. релевантность {smeta['top_prob']:.2f}) — по запросу «{query}» ничего не найдено."
            )

        prob_by_idx = dict(scored)
        picked_indices.sort()
        for ci in picked_indices:
            selected_blocks.append(f"=== Релевантный фрагмент #{ci+1} (вероятность {prob_by_idx.get(ci, 0.0):.2f}) ===\n{chunks[ci]}")
        scout_header = (
            f"{ant_cov_line}\n"
            f"Разведчик {smeta['model']} проверил {len(formatted)} сообщений ({len(chunks)} окон за {smeta['latency_ms']} мс) "
            f"за «{label}» и отобрал {len(picked_indices)} лучших фрагментов (макс. p={smeta['top_prob']:.2f}):\n\n"
        )
    except Exception as e:
        log.warning("Gemini Decision 1 scout fallback to aux_model: %s", e)
        buf_lines = formatted[-180:]
        selected_blocks = ["\n".join(buf_lines)]
        scout_header = f"{ant_cov_line}\nПоиск по {len(buf_lines)} сообщениям за «{label}»:\n\n"

    aux_mdl = executor.ctx.chat.get("aux_model_override") or await executor.ctx.db.get_setting(
        "aux_model", executor.ctx.settings.default_aux_model
    )
    blocks_payload = "\n\n".join(selected_blocks)[:34000]
    ant_valid_ids = {int(x) for x in re.findall(r"\[#(\d+)\s", blocks_payload)}
    prompt = (
        f"Перед тобой отобранные фрагменты реального Telegram-чата за «{label}».\n"
        f"Задача: найди и точно выпиши ВСЕ релевантные сообщения по запросу: «{query}».\n"
        "Объедини результаты по событиям и авторам. Различай участников эпизода и тех, кто его пересказывает. "
        "Для каждого пункта укажи: [#msg_id YYYY-MM-DD HH:MM], точного автора и точную суть/цитату (до 12 пунктов, строго по фактам из текста). "
        "Используй ТОЛЬКО реальные #msg_id из фрагментов ниже — НИКОГДА не выдумывай номера сообщений! "
        "Если в фрагментах реально нет ответа на запрос — честно напиши «Ничего не найдено».\n\n"
        + blocks_payload
    )
    from ..llm import is_policy_refusal
    fb_chain = [aux_mdl]
    for fm in await executor._search_fallback_models():
        if fm not in fb_chain:
            fb_chain.append(fm)
    ext_txt = ""
    last_ext_err: Optional[Exception] = None
    for ext_m in fb_chain:
        try:
            res = await executor.ctx.llm.chat_complete(
                [{"role": "user", "content": prompt}],
                model=ext_m,
                temperature=0.1,
                reasoning_effort="none",
                max_tokens=850,
                session_key="ant_search",
                allow_fallback=False,
            )
            cand_txt = (res.get("content") or "").strip()
            if cand_txt and not is_policy_refusal(cand_txt, is_error=False):
                ext_txt = cand_txt
                break
            log.warning("ant_search extractor %s refused/empty, trying next fallback", ext_m)
        except Exception as e_ext:
            last_ext_err = e_ext
            log.warning("ant_search extractor %s failed (%s), trying next fallback", ext_m, str(e_ext)[:140])
    if not ext_txt:
        if last_ext_err is not None:
            return scout_header + "Поиск по этим фрагментам отклонён фильтром моделей (включая основную) — значит не судьба."
        return scout_header + "Ничего не найдено"
    ext_txt, dropped_ant = _sanitize_llm_msg_ids(ext_txt, ant_valid_ids)
    if dropped_ant:
        emit_event(
            "aux_hallucinated_msg_ids",
            chat_id=executor.ctx.chat_id,
            turn_id=executor.ctx.turn_id,
            ok=False,
            data={"tool": "chat_ant_search", "dropped_ids": dropped_ant[:12]},
        )
    return scout_header + ext_txt
