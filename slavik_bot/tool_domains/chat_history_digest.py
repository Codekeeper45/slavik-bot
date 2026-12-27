"""Chat digest & Decision-1 semantic ant-search extracted from `chat_history.py` to keep domain modules well below 2,000 lines."""
from __future__ import annotations

from ..chat_scan import ScanReport

import asyncio
import logging
import re
import time
from datetime import datetime
from typing import Any, Optional

from ..memory import name_match_score
from ..telemetry import emit_event
from ._shared import TZ_LOCAL, _sanitize_llm_msg_ids, MAX_ARCHIVE_OUTPUT_CHARS, wrap_untrusted

log = logging.getLogger("slavik.tools")

DIGEST_PARALLEL = 10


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
        rid_d = int(r.get("reply_to_msg_id") or 0)
        rep_tag = f" ->#{rid_d}" if rid_d > 0 else ""
        txt = (r.get("text") or "").replace("\n", " ").strip()
        mk = r.get("media_kind") or r.get("media_type") or ""
        md = (r.get("media_desc") or "").replace("\n", " ").strip()[:220]
        fn = (r.get("file_name") or "").replace("\n", " ").strip()[:120]
        if md:
            if fn and fn.lower() not in md.lower():
                m_tag = f" [{mk or 'медиа'}: {md} | файл: {fn}]"
            else:
                m_tag = f" [{mk or 'медиа'}: {md}]"
        elif fn:
            m_tag = f" [{mk or 'файл'}: {fn}]"
        else:
            m_tag = f" [{mk}]" if mk and not txt else (f" [+{mk}]" if mk else "")
        if txt or m_tag:
            formatted_items.append((r, f"[#{r['msg_id']}{rep_tag} {tm}]{tt} {who}:{m_tag} {txt[:260]}".strip()))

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
            f"[Охват: источник={cov_src}; извлечено уникальных={fetched_n}; реально обработано={len(formatted_items)}; вспомогательными моделями=0 (прямая выдача); передано с источниками={len({r['msg_id'] for r, _ in formatted_items})}; "
            f"период={first_tm} (#{rows[0]['msg_id']}) … {last_tm} (#{rows[-1]['msg_id']}); {scope_desc}"
            + (f"; продолжить раньше: chat_read_history(before_id={rows[0]['msg_id']})" if fetched_n >= int(limit or 120) else "")
            + "]"
        )
        return f"Реальная история чата ({label}, всего {len(formatted)} сообщ.):\n{cov_line}\n" + joined_all

    chunk_entries: list[tuple[list[dict[str, Any]], str]] = []
    cur_rows: list[dict[str, Any]] = []
    cur_buf: list[str] = []
    cur_len = 0
    chunk_char_cap = 16000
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

    # Every chunk is read, focus or not: until 22.12 only the first 6 (5 with focus) were, and the evening of a busy day
    # never reached the picture of that day (turns 6555 and 6579: 917 and 380 of 3000 messages).
    use_entries = chunk_entries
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
    gate = asyncio.Semaphore(DIGEST_PARALLEL)

    async def _summarize_chunk(idx_c: int, ch_txt: str) -> str:
        async with gate:
            return await _summarize_chunk_now(idx_c, ch_txt)

    async def _summarize_chunk_now(idx_c: int, ch_txt: str) -> str:
        focus_clause = f" Особый фокус на теме: «{focus.strip()}»." if focus.strip() else ""
        chunk_valid_ids = {int(row["msg_id"]) for row in use_entries[idx_c - 1][0]}
        p_prompt = (
            f"Сделай подробную, но компактную фактическую выжимку части {idx_c}/{n_ch} реального лога Telegram-чата за «{label}» (уложись в 10–18 чётких пунктов).{focus_clause}\n"
            "Укажи: ключевые темы/события по хронологии, кто участвовал (точные имена), мемы, споры, арты, договорённости, интересные цитаты и #msg_id. "
            "Используй ТОЛЬКО реальные #msg_id из лога ниже — НИКОГДА не выдумывай и не угадывай номера сообщений! Ничего не выдумывай, опирайся строго на лог. "
            "Автора каждого упомянутого сообщения бери строго из строки с этим #msg_id. "
            "Личные беды участников (здоровье, семья, конфликты дома, паника) не пересказывай: максимум «был тяжёлый личный разговор», без имён и подробностей.\n\n"
            + ch_txt
        )
        chunk_models = [aux_mdl]
        if str(aux_mdl or "").strip().lower() != "gpt-6-luna":
            chunk_models.append("gpt-6-luna")
        chunk_deadline = time.monotonic() + 32.0
        for _cm_idx, _cm in enumerate(chunk_models):
            rem_chunk = chunk_deadline - time.monotonic()
            if rem_chunk <= 2.0:
                break
            req_to = min(28.0 if _cm_idx == 0 else rem_chunk, max(2.0, rem_chunk - 0.5))
            try:
                res = await asyncio.wait_for(
                    executor.ctx.llm.chat_complete(
                        [{"role": "user", "content": p_prompt}],
                        model=_cm,
                        temperature=0.15,
                        reasoning_effort="none",
                        max_tokens=2400,
                        timeout=req_to,
                        session_key="chat_digest",
                    ),
                    timeout=max(2.5, rem_chunk),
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
                    finish = str(res.get("finish_reason") or "").lower()
                    if finish not in ("", "stop", "end_turn", "completed"):
                        failed_chunks.add(idx_c - 1)
                        return f"--- Часть {idx_c}/{n_ch} (неполная, {finish}) ---\n" + body
                    return f"--- Часть {idx_c}/{n_ch} ---\n" + body
                log.warning("Digest chunk %d/%d returned empty body from %s", idx_c, n_ch, _cm)
            except Exception as e:
                log.warning("Digest chunk %d/%d failed on %s: %s", idx_c, n_ch, _cm, e)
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
    covered_ranges = [
        f"#{group[0]['msg_id']}..#{group[-1]['msg_id']}"
        for idx, (group, _) in enumerate(use_entries)
        if group and idx not in failed_chunks
    ]
    failed_ranges = [
        f"#{group[0]['msg_id']}..#{group[-1]['msg_id']}"
        for idx, (group, _) in enumerate(use_entries)
        if group and idx in failed_chunks
    ]
    from ..harness import record_call_effect
    record_call_effect(
        "digest_coverage",
        {
            "partial": bool(uncovered_rows),
            "covered_ranges": covered_ranges,
            "failed_ranges": failed_ranges,
            "processed_messages": processed_n,
            "fetched_messages": fetched_n,
        },
    )
    if uncovered_rows:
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
            f"(обработано {processed_n} из {fetched_n} извлечённых сообщ.)"
        )
    else:
        cov_line = (
            f"[Охват: источник={cov_src}; извлечено уникальных={fetched_n}; реально обработано={processed_n} (100% извлечённого среза); "
            f"период={first_tm} (#{rows[0]['msg_id']}) … {last_tm} (#{rows[-1]['msg_id']}); {scope_desc}"
            + (f"; продолжить раньше: chat_read_history(before_id={rows[0]['msg_id']})" if fetched_n >= int(limit or 120) else "")
            + "]"
        )
        title_line = f"Сводка реальной истории чата за «{label}»"

    # Count only references that survive the same display cap as ToolExecutor.
    summary = "\n\n".join(partials)
    prefix = f"{title_line}\n{cov_line}\n[Передано с источниками={{count}}]\n\n"
    width = len(str(fetched_n))
    head = wrap_untrusted("реальная история чата из Telegram", prefix.format(count="0" * width))
    available = MAX_ARCHIVE_OUTPUT_CHARS - len(head) + len("\n⟦КОНЕЦ ДАННЫХ⟧")
    visible = summary[:max(0, available)]
    known = {int(r["msg_id"]) for r in fetched_unique_rows}
    cited = {int(m[1]) for m in re.finditer(r"#(\d+)", summary) if m.end() <= len(visible)} & known
    return (prefix.format(count=str(len(cited)).ljust(width)) + summary
            + _cited_authors_footer(summary, fetched_unique_rows))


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
    limit: int = 2000,
    period: str = "recent",
    *,
    criteria: Optional[list[str]] = None,
    before_id: int = 0,
    date_from: str = "",
    date_to: str = "",
    sender: str = "",
    topic_ids: Any = None,
) -> ScanReport:
    """Batched Decision-model chat scanner (delegates to unified `chat_scan.run_batched_chat_scan`)."""
    from ..chat_scan import run_batched_chat_scan

    return await run_batched_chat_scan(
        executor,
        query=query,
        limit=limit,
        period=period,
        criteria=criteria,
        before_id=before_id,
        date_from=date_from,
        date_to=date_to,
        sender=sender,
        topic_ids=topic_ids,
    )
