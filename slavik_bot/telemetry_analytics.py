"""Shared Telemetry Benchmark Engine, Snapshot Runner & Antigravity Review Pack Builder (v8.8).

Kept separate from FastAPI routers so `main.py` (background hourly snapshots),
`panel/routers/telemetry.py` (HTTP API), and `scripts/ai_review_cli.py` (CLI)
share one single source of truth without importing FastAPI.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .db import Database
from .telemetry import get_bot_version, get_telemetry

TZ_LOCAL = timezone(timedelta(hours=5))


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * max(0.0, min(1.0, pct))
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return float(s[lo])
    return float(s[lo] + (s[hi] - s[lo]) * (k - lo))


def grade_for(score: Optional[float]) -> str:
    if score is None:
        return "—"
    if score >= 92.0:
        return "S"
    if score >= 82.0:
        return "A"
    if score >= 70.0:
        return "B"
    if score >= 55.0:
        return "C"
    return "D"


def status_for(score: Optional[float]) -> str:
    if score is None:
        return "nodata"
    if score >= 80.0:
        return "ok"
    if score >= 60.0:
        return "warn"
    return "danger"


def jsonl_storage_stats() -> dict[str, Any]:
    tel = get_telemetry()
    if tel is None or not tel.log_path:
        return {"enabled": False}
    base = tel.log_path
    active_bytes = base.stat().st_size if base.is_file() else 0
    rotated_files = sorted(base.parent.glob(f"{base.name}.*")) if base.parent.is_dir() else []
    rotated_bytes = sum(p.stat().st_size for p in rotated_files if p.is_file())
    return {
        "enabled": bool(tel.enabled),
        "path": str(base),
        "active_bytes": active_bytes,
        "rotated_count": len(rotated_files),
        "rotated_bytes": rotated_bytes,
        "total_bytes": active_bytes + rotated_bytes,
        "ring_buffered": len(tel._ring),
    }


async def compute_benchmark_payload(
    db: Database,
    *,
    chat_id: Optional[int] = None,
    hours: float = 24.0,
) -> dict[str, Any]:
    """Compute composite Slavik Index (0-100) + 6 subsystem benchmarks + efficiency + timeline + reviewer status."""
    h = max(0.5, min(24.0 * 30.0, float(hours or 24.0)))
    # Normalize chat_id=0 (global sentinel) -> None so global snapshots never query WHERE chat_id = 0!
    if chat_id is not None and int(chat_id) == 0:
        chat_id = None
    now = time.time()
    since_ts = now - h * 3600.0
    cw = "AND chat_id = ?" if chat_id is not None else ""
    params = [since_ts] + ([int(chat_id)] if chat_id is not None else [])

    turns: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    feedback: list[dict[str, Any]] = []
    corpus: dict[str, int] = {
        "active_memory_items": 0,
        "active_edges": 0,
        "total_edges": 0,
        "vec_items": 0,
    }
    if db.conn is not None:
        cur_t = await db.bg_ro_conn.execute(
            f"SELECT * FROM turn_traces WHERE ts >= ? {cw} ORDER BY ts DESC LIMIT 1500",
            params,
        )
        all_traces = [Database._hydrate_turn_trace_row(r) for r in await cur_t.fetchall()]
        # Separate background art delivery traces so they never skew core LLM latency/token averages
        turns = [
            t for t in all_traces
            if str(t.get("trigger_kind") or "") != "art_bg"
            and not str(t.get("turn_id") or "").startswith("art-")
            and not (
                str(t.get("model") or "").startswith(("gpt-image", "custom/gpt-image", "art_", "muse/"))
                and int(t.get("prompt_tokens") or 0) == 0
            )
        ]

        cur_d = await db.bg_ro_conn.execute(
            f"SELECT * FROM decision_log WHERE ts >= ? {cw} ORDER BY ts DESC LIMIT 2000",
            params,
        )
        decisions = [dict(r) for r in await cur_d.fetchall()]

        cur_f = await db.bg_ro_conn.execute(
            f"SELECT * FROM chat_feedback WHERE ts >= ? {cw} ORDER BY ts DESC LIMIT 2000",
            params,
        )
        feedback = [dict(r) for r in await cur_f.fetchall()]

        try:
            if chat_id is not None:
                r_m = await (await db.bg_ro_conn.execute(
                    "SELECT COUNT(*) AS n FROM memory_items WHERE scope_chat_id = ? AND status IN ('active','cooling') AND superseded_by_id IS NULL",
                    (int(chat_id),),
                )).fetchone()
                r_e = await (await db.bg_ro_conn.execute(
                    "SELECT COUNT(*) AS tot, SUM(CASE WHEN active = 1 AND suppressed_by_admin = 0 THEN 1 ELSE 0 END) AS act FROM memory_edges WHERE chat_id = ?",
                    (int(chat_id),),
                )).fetchone()
                r_v = await (await db.bg_ro_conn.execute(
                    "SELECT COUNT(*) AS n FROM vec_index WHERE chat_id = ?",
                    (int(chat_id),),
                )).fetchone()
            else:
                r_m = await (await db.bg_ro_conn.execute(
                    "SELECT COUNT(*) AS n FROM memory_items WHERE status IN ('active','cooling') AND superseded_by_id IS NULL"
                )).fetchone()
                r_e = await (await db.bg_ro_conn.execute(
                    "SELECT COUNT(*) AS tot, SUM(CASE WHEN active = 1 AND suppressed_by_admin = 0 THEN 1 ELSE 0 END) AS act FROM memory_edges"
                )).fetchone()
                r_v = await (await db.bg_ro_conn.execute("SELECT COUNT(*) AS n FROM vec_index")).fetchone()
            corpus["active_memory_items"] = int((r_m["n"] if r_m else 0) or 0)
            corpus["total_edges"] = int((r_e["tot"] if r_e else 0) or 0)
            corpus["active_edges"] = int((r_e["act"] if r_e else 0) or 0)
            corpus["vec_items"] = int((r_v["n"] if r_v else 0) or 0)
        except Exception:
            pass

    tel = get_telemetry()
    events: list[dict[str, Any]] = []
    if tel is not None:
        events = await asyncio.to_thread(
            tel.query_jsonl,
            limit=2000,
            chat_id=chat_id,
            since_ts=since_ts,
            include_rotated=(h > 24.0),
            chronological=False,
        )
        if not events:
            events = [
                e for e in tel.recent(limit=1500, chat_id=chat_id)
                if float(e.get("ts") or 0) >= since_ts
            ]

    ev_counts = Counter(str(e.get("event") or "") for e in events)
    alerts: list[dict[str, str]] = []

    # --- 1. Core / LLM Benchmark (weight 0.22) ---
    n_turns = len(turns)
    err_turns = sum(1 for t in turns if (t.get("error") or "").strip())
    anomalies_cnt = sum(1 for t in turns if int(t.get("anomaly_score") or 0) >= 20 or (t.get("error") or "").strip())
    silent_turns = sum(1 for t in turns if (t.get("suppressed_reason") or "") == "silent_opt_out")
    latencies = [float(t.get("total_ms") or 0) for t in turns if int(t.get("total_ms") or 0) > 0]
    p50_ms = round(percentile(latencies, 0.50), 1)
    p95_ms = round(percentile(latencies, 0.95), 1)
    tot_pt = sum(int(t.get("prompt_tokens") or 0) for t in turns)
    tot_cat = sum(int(t.get("cached_tokens") or 0) for t in turns)
    tot_ct = sum(int(t.get("completion_tokens") or 0) for t in turns)
    tot_rt = sum(int(t.get("reasoning_tokens") or 0) for t in turns)
    tot_rub = round(sum(float(t.get("cost_rub") or 0.0) for t in turns), 2)
    cache_pct = round(100.0 * tot_cat / max(1, tot_pt), 1) if tot_pt else 0.0
    fb_cnt = ev_counts["llm_fallback"]
    by_kind = Counter(str(t.get("trigger_kind") or "direct") for t in turns)

    avg_rounds = round(sum(int(t.get("llm_rounds") or 1) for t in turns) / max(1, n_turns), 2) if n_turns else 0.0
    avg_tools_per_turn = round(sum(int(t.get("tool_calls_count") or 0) for t in turns) / max(1, n_turns), 2) if n_turns else 0.0
    total_dup_tools = sum(int(t.get("duplicate_tool_calls") or 0) for t in turns)
    avg_recall_ms = round(sum(int(t.get("recall_ms") or 0) for t in turns) / max(1, n_turns), 1) if n_turns else 0.0
    avg_llm_ms = round(sum(int(t.get("llm_ms") or 0) for t in turns) / max(1, n_turns), 1) if n_turns else 0.0
    avg_tools_ms = round(sum(int(t.get("tools_ms") or 0) for t in turns) / max(1, n_turns), 1) if n_turns else 0.0

    if n_turns > 0:
        high_anom_cnt = sum(
            1 for t in turns
            if (t.get("error") or "").strip() or int(t.get("anomaly_score") or 0) >= 25
        )
        succ_r = (n_turns - err_turns) / n_turns
        anom_r = max(0.0, 1.0 - (high_anom_cnt / max(1, n_turns)) * 1.15)
        cache_r = min(1.0, cache_pct / 65.0) if tot_pt > 0 else 0.75
        lat_r = 1.0 if p50_ms <= 4500 else max(0.0, 1.0 - (p50_ms - 4500.0) / 22000.0)
        fall_r = max(0.0, 1.0 - (fb_cnt / max(1, n_turns)) * 1.5)
        core_score: Optional[float] = round(
            100.0 * (0.35 * succ_r + 0.20 * anom_r + 0.20 * cache_r + 0.15 * lat_r + 0.10 * fall_r),
            1,
        )
        if err_turns / n_turns >= 0.10:
            alerts.append({"level": "danger", "subsystem": "Ядро и LLM", "msg": f"Высокий процент ошибок ходов: {err_turns}/{n_turns} ({round(100*err_turns/n_turns,1)}%)"})
        if tot_pt > 5000 and cache_pct < 35.0:
            alerts.append({"level": "warn", "subsystem": "Ядро и LLM", "msg": f"Низкий KV-Cache hit: {cache_pct}% — проверь стабильность системного префикса"})
        if fb_cnt >= 3:
            alerts.append({"level": "warn", "subsystem": "Ядро и LLM", "msg": f"Сработало {fb_cnt} переключений на fallback-модели"})
        if total_dup_tools >= 2:
            alerts.append({"level": "warn", "subsystem": "Эффективность", "msg": f"Зафиксировано {total_dup_tools} повторных дублей вызовов тулов внутри ходов"})
    else:
        core_score = None

    # --- 2. Memory & Graph Benchmark (weight 0.20) ---
    recall_evs = [e for e in events if e.get("event") == "memory_recall"]
    recall_ms_list = [float((e.get("data") or {}).get("elapsed_ms") or 0.0) for e in recall_evs]
    if not recall_evs:
        for t in turns:
            rc = t.get("recall") or {}
            if rc:
                recall_ms_list.append(float(rc.get("elapsed_ms") or 0.0))
    n_recalls = len(recall_evs) if recall_evs else len(recall_ms_list)
    recall_timeouts = sum(1 for e in recall_evs if (e.get("data") or {}).get("timed_out"))
    recall_p95_ms = round(percentile(recall_ms_list, 0.95), 2)
    recall_avg_ms = round(sum(recall_ms_list) / len(recall_ms_list), 2) if recall_ms_list else 0.0
    recalls_with_hit = 0
    recalls_with_graph = 0
    total_admitted = 0
    total_rejected = 0
    for e in recall_evs:
        ed = e.get("data") or {}
        adm = ed.get("admitted") or []
        ports = ed.get("portrait_uids") or []
        loops = ed.get("open_loop_ids") or []
        gpts = ed.get("graph_pointers") or []
        rej = ed.get("rejected_sample") or []
        total_admitted += len(adm)
        total_rejected += len(rej)
        if adm or ports or loops or gpts:
            recalls_with_hit += 1
        if gpts:
            recalls_with_graph += 1
    mem_writes = ev_counts["memory_write"] + ev_counts["portrait_write"] + ev_counts["memory_mutate"]
    verified_uses = ev_counts["memory_verified_use"]
    edge_health = (corpus["active_edges"] / corpus["total_edges"]) if corpus["total_edges"] > 0 else 1.0
    if n_recalls > 0:
        spd_r = 1.0 if recall_p95_ms <= 50.0 else max(0.0, 1.0 - (recall_p95_ms - 50.0) / 250.0)
        to_r = 1.0 - (recall_timeouts / max(1, n_recalls))
        hit_r = min(1.0, (recalls_with_hit / max(1, len(recall_evs))) / 0.60) if recall_evs else 0.8
        gr_r = min(1.0, 0.65 * edge_health + 0.35 * (1.0 if (recalls_with_graph > 0 or mem_writes > 0) else 0.65))
        mem_score: Optional[float] = round(100.0 * (0.30 * spd_r + 0.20 * to_r + 0.25 * hit_r + 0.25 * gr_r), 1)
        if recall_p95_ms > 80.0:
            alerts.append({"level": "warn", "subsystem": "Память и Граф", "msg": f"System 1 recall p95={recall_p95_ms}ms превышает целевой бюджет 50ms"})
        if recall_evs and (recalls_with_hit / len(recall_evs)) < 0.25 and corpus["active_memory_items"] >= 10:
            alerts.append({"level": "danger", "subsystem": "Память и Граф", "msg": f"Низкий hit-rate System 1 ({round(100*recalls_with_hit/len(recall_evs),1)}%) при {corpus['active_memory_items']} активных записях"})
    else:
        mem_score = None

    # --- 3. Tools & Link Grounding Benchmark (weight 0.20) ---
    tool_evs = [e for e in events if e.get("event") == "tool_exec"]
    tool_agg: dict[str, dict[str, Any]] = {}
    for te in tool_evs:
        td = te.get("data") or {}
        tn = str(td.get("tool") or "unknown")
        st = tool_agg.setdefault(tn, {"calls": 0, "errors": 0, "ms_list": []})
        st["calls"] += 1
        if not te.get("ok", True):
            st["errors"] += 1
        st["ms_list"].append(float(te.get("ms") or 0))
    if not tool_agg and turns:
        for t in turns:
            for step_d in (t.get("steps") or []):
                if not isinstance(step_d, dict):
                    continue
                tn = str(step_d.get("tool") or "")
                if not tn or tn == "final_answer":
                    continue
                st = tool_agg.setdefault(tn, {"calls": 0, "errors": 0, "ms_list": []})
                st["calls"] += 1
                if step_d.get("ok") is False:
                    st["errors"] += 1
                st["ms_list"].append(float(step_d.get("ms") or 0))

    tot_tool_calls = sum(v["calls"] for v in tool_agg.values())
    tot_tool_errs = sum(v["errors"] for v in tool_agg.values())
    top_tools = []
    for tn, st in sorted(tool_agg.items(), key=lambda kv: (-kv[1]["calls"], kv[0]))[:20]:
        ms_l = st["ms_list"]
        err_p = round(100.0 * st["errors"] / max(1, st["calls"]), 1)
        top_tools.append({
            "tool": tn,
            "calls": st["calls"],
            "errors": st["errors"],
            "error_pct": err_p,
            "avg_ms": int(sum(ms_l) / len(ms_l)) if ms_l else 0,
            "p95_ms": int(percentile(ms_l, 0.95)) if ms_l else 0,
        })
        if st["calls"] >= 3 and err_p >= 30.0:
            alerts.append({"level": "warn", "subsystem": "Инструменты", "msg": f"Инструмент `{tn}` падает в {err_p}% вызовов ({st['errors']}/{st['calls']})"})

    link_evs = [e for e in events if e.get("event") in ("link_verify", "invalid_msg_links_unlinked")]
    cand_links = 0
    unlinked_cnt = 0
    for le in link_evs:
        ld = le.get("data") or {}
        cands = ld.get("candidates") or []
        unl = ld.get("unlinked_ids") or []
        cand_links += max(len(cands), len(unl))
        unlinked_cnt += len(unl)
    link_integrity = (1.0 - unlinked_cnt / cand_links) if cand_links > 0 else 1.0
    grounding_retries = ev_counts["grounding_retry"]
    n_tools_samples = tot_tool_calls + cand_links
    if n_tools_samples > 0:
        tool_ok_r = ((tot_tool_calls - tot_tool_errs) / tot_tool_calls) if tot_tool_calls > 0 else 1.0
        gr_clean_r = max(0.0, 1.0 - grounding_retries / max(1, n_turns)) if n_turns > 0 else 1.0
        tools_score: Optional[float] = round(100.0 * (0.60 * tool_ok_r + 0.25 * link_integrity + 0.15 * gr_clean_r), 1)
        if cand_links >= 3 and link_integrity < 0.85:
            alerts.append({"level": "warn", "subsystem": "Инструменты", "msg": f"Перехвачено {unlinked_cnt}/{cand_links} битых/удалённых #msg_id ссылок"})
    else:
        tools_score = None

    # --- 4. Decision-1 & Autonomy Benchmark (weight 0.18) ---
    ctx_decs = [d for d in decisions if d.get("subsystem") == "context_ai"]
    dec_by_out = Counter(str(d.get("decision") or "") for d in ctx_decs)
    dec_hist = {"0.00-0.30": 0, "0.30-0.50": 0, "0.50-0.68": 0, "0.68-0.85": 0, "0.85-1.00": 0}
    dec_lats = [float(d.get("latency_ms") or 0) for d in ctx_decs if int(d.get("latency_ms") or 0) > 0]
    for d in ctx_decs:
        sc = d.get("score")
        if sc is None:
            continue
        scf = float(sc)
        if scf < 0.30:
            dec_hist["0.00-0.30"] += 1
        elif scf < 0.50:
            dec_hist["0.30-0.50"] += 1
        elif scf < 0.68:
            dec_hist["0.50-0.68"] += 1
        elif scf < 0.85:
            dec_hist["0.68-0.85"] += 1
        else:
            dec_hist["0.85-1.00"] += 1

    auto_turn_ids = {
        str(t.get("turn_id"))
        for t in turns
        if t.get("turn_id")
        and t.get("trigger_kind") in ("context_ai", "spontaneous")
        and (t.get("suppressed_reason") or "") != "silent_opt_out"
    }
    engaged_auto_ids = {
        str(f.get("turn_id"))
        for f in feedback
        if str(f.get("turn_id") or "") in auto_turn_ids
        and (
            f.get("feedback_kind") == "reply_to_bot"
            or (f.get("feedback_kind") == "reaction" and f.get("sentiment") in ("positive", "funny"))
        )
    }
    auto_eng_pct = round(100.0 * len(engaged_auto_ids) / len(auto_turn_ids), 1) if auto_turn_ids else None
    dec_avg_ms = round(sum(dec_lats) / len(dec_lats), 1) if dec_lats else 0.0
    n_dec = len(ctx_decs)
    if n_dec > 0:
        dec_errs = dec_by_out.get("error", 0)
        api_ok = (n_dec - dec_errs) / n_dec
        dlat_r = 1.0 if dec_avg_ms <= 1200 else max(0.0, 1.0 - (dec_avg_ms - 1200.0) / 4500.0)
        if auto_turn_ids:
            eng_r = min(1.0, (len(engaged_auto_ids) / len(auto_turn_ids)) / 0.55)
            opt_pen = min(0.25, (silent_turns / max(1, len(auto_turn_ids) + silent_turns)) * 0.25)
            prec_r = max(0.35, 0.35 + 0.65 * eng_r - opt_pen)
        else:
            prec_r = 0.82
        dec_score: Optional[float] = round(100.0 * (0.35 * api_ok + 0.20 * dlat_r + 0.45 * prec_r), 1)
        if dec_errs / n_dec >= 0.15:
            alerts.append({"level": "danger", "subsystem": "Decision-1", "msg": f"Ошибки Decision-1 API: {dec_errs}/{n_dec} вызовов"})
    else:
        dec_score = None

    # --- 5. Chat Experience / Feedback Benchmark (weight 0.12) ---
    fb_by_kind = Counter(str(f.get("feedback_kind") or "") for f in feedback)
    react_pos = sum(1 for f in feedback if f.get("feedback_kind") == "reaction" and f.get("sentiment") in ("positive", "funny"))
    react_neg = sum(1 for f in feedback if f.get("feedback_kind") == "reaction" and f.get("sentiment") == "negative")
    react_neu = sum(1 for f in feedback if f.get("feedback_kind") == "reaction" and f.get("sentiment") == "neutral")
    replies_to_bot = fb_by_kind.get("reply_to_bot", 0)
    self_deletes = sum(
        1 for f in feedback
        if f.get("feedback_kind") == "bot_msg_deleted" and f.get("sentiment", "negative") == "negative"
    )
    n_fb = len(feedback)
    if n_fb > 0:
        pol_den = react_pos + react_neg
        pol_r = (react_pos / pol_den) if pol_den > 0 else 0.85
        pos_signals = react_pos + replies_to_bot
        neg_signals = react_neg + self_deletes * 2
        eng_bal = (pos_signals / max(1, pos_signals + neg_signals)) if (pos_signals + neg_signals) > 0 else 0.8
        exp_score: Optional[float] = round(100.0 * (0.50 * pol_r + 0.50 * eng_bal), 1)
        if self_deletes >= 2:
            alerts.append({"level": "warn", "subsystem": "Опыт чата", "msg": f"Славик удалял свои сообщения {self_deletes} раз(а) за период"})
    else:
        exp_score = None

    # --- 6. Visual, Vector & Art Benchmark (weight 0.08) ---
    vec_evs = [e for e in events if e.get("event") == "vector_search"]
    ref_evs = [e for e in events if e.get("event") == "ref_deep_search"]
    art_evs = [e for e in events if e.get("event") == "art_job_result"]
    safety_evs = [e for e in events if e.get("event") == "decision_image_safety"]
    vec_hits_ok = sum(1 for e in vec_evs if int((e.get("data") or {}).get("hits_count") or 0) > 0)
    art_ok = sum(1 for e in art_evs if e.get("ok", True))
    art_fail = len(art_evs) - art_ok
    ref_traps = sum(int((e.get("data") or {}).get("caption_traps_caught") or 0) for e in ref_evs)
    n_vis = len(vec_evs) + len(ref_evs) + len(art_evs) + len(safety_evs)
    if n_vis > 0:
        parts_v: list[float] = []
        if vec_evs:
            parts_v.append(min(1.0, (vec_hits_ok / len(vec_evs)) / 0.70))
        if art_evs:
            parts_v.append(art_ok / len(art_evs))
        if ref_evs:
            ref_ok = sum(1 for e in ref_evs if int((e.get("data") or {}).get("exact_matches_count") or 0) > 0)
            parts_v.append(max(0.5, ref_ok / len(ref_evs)))
        if safety_evs:
            parts_v.append(0.95)
        vis_score: Optional[float] = round(100.0 * (sum(parts_v) / max(1, len(parts_v))), 1)
        if art_fail >= 1:
            alerts.append({"level": "warn", "subsystem": "Визуал и Арт", "msg": f"Сбои генерации арта: {art_fail}/{len(art_evs)}"})
    else:
        vis_score = None

    subsystems = [
        {
            "key": "core_llm",
            "title": "Ядро и LLM",
            "subtitle": "Успешность ходов, KV-кэш, задержка, раунды и фоллбэки",
            "weight": 0.22,
            "score": core_score,
            "status": status_for(core_score),
            "samples": n_turns,
            "metrics": {
                "turns": n_turns,
                "errors": err_turns,
                "anomalies": anomalies_cnt,
                "p50_ms": p50_ms,
                "p95_ms": p95_ms,
                "cache_hit_pct": cache_pct,
                "fallbacks": fb_cnt,
                "avg_rounds": avg_rounds,
                "avg_tools": avg_tools_per_turn,
                "dup_tools": total_dup_tools,
                "prompt_tokens": tot_pt,
                "completion_tokens": tot_ct,
                "reasoning_tokens": tot_rt,
                "cost_rub": tot_rub,
                "by_kind": dict(by_kind),
            },
        },
        {
            "key": "memory_graph",
            "title": "Память и Граф",
            "subtitle": "System 1 recall (бюджет ≤50ms), Eq.2 граф и записи",
            "weight": 0.20,
            "score": mem_score,
            "status": status_for(mem_score),
            "samples": n_recalls,
            "metrics": {
                "recalls": n_recalls,
                "avg_ms": recall_avg_ms,
                "p95_ms": recall_p95_ms,
                "timeouts": recall_timeouts,
                "hit_rate_pct": round(100.0 * recalls_with_hit / max(1, len(recall_evs)), 1) if recall_evs else None,
                "avg_admitted": round(total_admitted / max(1, len(recall_evs)), 2) if recall_evs else 0.0,
                "avg_near_miss": round(total_rejected / max(1, len(recall_evs)), 2) if recall_evs else 0.0,
                "graph_pointer_turns": recalls_with_graph,
                "writes": mem_writes,
                "verified_uses": verified_uses,
                "active_items": corpus["active_memory_items"],
                "active_edges": corpus["active_edges"],
            },
        },
        {
            "key": "tools_grounding",
            "title": "Инструменты и Ссылки",
            "subtitle": "Точность вызовов тулов, валидация #msg_id и grounding",
            "weight": 0.20,
            "score": tools_score,
            "status": status_for(tools_score),
            "samples": n_tools_samples,
            "metrics": {
                "tool_calls": tot_tool_calls,
                "tool_errors": tot_tool_errs,
                "tool_ok_pct": round(100.0 * (tot_tool_calls - tot_tool_errs) / max(1, tot_tool_calls), 1) if tot_tool_calls else None,
                "dup_tool_calls": total_dup_tools,
                "candidate_links": cand_links,
                "unlinked_broken": unlinked_cnt,
                "link_integrity_pct": round(100.0 * link_integrity, 1),
                "grounding_retries": grounding_retries,
            },
        },
        {
            "key": "decision_engine",
            "title": "Decision-1 и Автономность",
            "subtitle": "Калибровка порогов вклинивания, [SILENT] и отклик",
            "weight": 0.18,
            "score": dec_score,
            "status": status_for(dec_score),
            "samples": n_dec,
            "metrics": {
                "evaluated": n_dec,
                "replies": dec_by_out.get("reply", 0),
                "skips": dec_by_out.get("skip", 0),
                "errors": dec_by_out.get("error", 0),
                "avg_ms": dec_avg_ms,
                "silent_opt_outs": silent_turns,
                "autonomous_turns": len(auto_turn_ids),
                "autonomous_engaged_pct": auto_eng_pct,
                "histogram": dec_hist,
            },
        },
        {
            "key": "chat_experience",
            "title": "Живой отклик чата",
            "subtitle": "Реакции на сообщения Славика, реплаи и самоудаления",
            "weight": 0.12,
            "score": exp_score,
            "status": status_for(exp_score),
            "samples": n_fb,
            "metrics": {
                "total_signals": n_fb,
                "positive_funny": react_pos,
                "negative": react_neg,
                "neutral": react_neu,
                "replies_to_bot": replies_to_bot,
                "post_auto_followups": fb_by_kind.get("post_autonomous_followup", 0),
                "self_deletes": self_deletes,
            },
        },
        {
            "key": "visual_search",
            "title": "Вектор, Рефы и Арт",
            "subtitle": "Гибридный поиск, пиксель-судья RefEngine и арт-пайплайн",
            "weight": 0.08,
            "score": vis_score,
            "status": status_for(vis_score),
            "samples": n_vis,
            "metrics": {
                "vector_searches": len(vec_evs),
                "vector_hit_pct": round(100.0 * vec_hits_ok / max(1, len(vec_evs)), 1) if vec_evs else None,
                "ref_searches": len(ref_evs),
                "caption_traps_caught": ref_traps,
                "art_jobs": len(art_evs),
                "art_ok": art_ok,
                "art_failed": art_fail,
                "image_safety_checks": len(safety_evs),
                "vec_indexed_rows": corpus["vec_items"],
            },
        },
    ]

    active_subs = [s for s in subsystems if s["score"] is not None]
    if active_subs:
        w_sum = sum(float(s["weight"]) for s in active_subs)
        runtime_index: Optional[float] = round(
            sum(float(s["score"]) * float(s["weight"]) for s in active_subs) / max(1e-6, w_sum),
            1,
        )
    else:
        runtime_index = None

    reviewer_status = await db.get_ai_reviewer_status(chat_id=chat_id) if db.conn is not None else {}
    last_rev = reviewer_status.get("last_review") if isinstance(reviewer_status, dict) else None
    examiner_score: Optional[float] = (
        float(last_rev["overall_score"])
        if isinstance(last_rev, dict) and last_rev.get("overall_score") is not None
        else None
    )
    if runtime_index is not None and examiner_score is not None:
        overall_index: Optional[float] = round(0.50 * runtime_index + 0.50 * examiner_score, 1)
    else:
        overall_index = runtime_index

    confidence = "high" if n_turns >= 20 else ("medium" if n_turns >= 5 else "low")

    n_buckets = 12
    span = max(60.0, h * 3600.0)
    b_size = span / n_buckets
    buckets: list[dict[str, Any]] = []
    for bi in range(n_buckets):
        b_start = since_ts + bi * b_size
        lbl = datetime.fromtimestamp(b_start + b_size * 0.5, TZ_LOCAL).strftime("%H:%M" if h <= 48 else "%d.%m")
        buckets.append({
            "label": lbl, "turns": 0, "errors": 0, "anomalies": 0,
            "decisions_reply": 0, "decisions_skip": 0, "_pt": 0, "_ct": 0,
        })
    for t in turns:
        idx_b = min(n_buckets - 1, max(0, int((float(t.get("ts") or since_ts) - since_ts) / b_size)))
        bk = buckets[idx_b]
        bk["turns"] += 1
        if (t.get("error") or "").strip():
            bk["errors"] += 1
        if int(t.get("anomaly_score") or 0) >= 20:
            bk["anomalies"] += 1
        bk["_pt"] += int(t.get("prompt_tokens") or 0)
        bk["_ct"] += int(t.get("cached_tokens") or 0)
    for d in ctx_decs:
        idx_b = min(n_buckets - 1, max(0, int((float(d.get("ts") or since_ts) - since_ts) / b_size)))
        if d.get("decision") == "reply":
            buckets[idx_b]["decisions_reply"] += 1
        elif d.get("decision") == "skip":
            buckets[idx_b]["decisions_skip"] += 1
    timeline = [
        {
            "label": b["label"],
            "turns": b["turns"],
            "errors": b["errors"],
            "anomalies": b["anomalies"],
            "decisions_reply": b["decisions_reply"],
            "decisions_skip": b["decisions_skip"],
            "cache_pct": round(100.0 * b["_ct"] / b["_pt"], 1) if b["_pt"] > 0 else 0.0,
        }
        for b in buckets
    ]

    # --- v9.6 Extended Telemetry Intelligence: Waterfall, KV-Cache by Model, SLA Tiers, Batching, Memory Precision & Chat Vibe ---
    wf_sums: dict[str, int] = {
        "pre_turn_db_ms": 0, "recall_ms": 0, "llm_ms": 0, "tools_ms": 0, "sandbox_boot_ms": 0, "sender_pacing_ms": 0
    }
    wf_cnt = 0
    unbatched_turns = 0
    batch_eff_vals: list[float] = []
    model_cache_map: dict[str, dict[str, Any]] = {}
    sla_buckets: dict[str, list[dict[str, Any]]] = {"banter_0tool": [], "lookup_light": [], "heavy_sandbox": []}
    mem_admitted_tot = 0
    mem_with_recall = 0
    for t in turns:
        ph = t.get("phases") if isinstance(t.get("phases"), dict) else {}
        if ph:
            wf_cnt += 1
            for pk in wf_sums:
                wf_sums[pk] += max(0, int(ph.get(pk) or 0))
        eff_d = t.get("efficiency") if isinstance(t.get("efficiency"), dict) else {}
        t_flags = t.get("flags") if isinstance(t.get("flags"), list) else []
        if "unbatched_serial_calls" in t_flags:
            unbatched_turns += 1
        if eff_d.get("batching_efficiency_pct") is not None:
            batch_eff_vals.append(float(eff_d["batching_efficiency_pct"]))
        mdl_k = str(t.get("model") or "unknown")
        mc = model_cache_map.setdefault(mdl_k, {"model": mdl_k, "turns": 0, "prompt_tokens": 0, "cached_tokens": 0, "llm_ms_sum": 0, "cost_rub": 0.0})
        mc["turns"] += 1
        mc["prompt_tokens"] += int(t.get("prompt_tokens") or 0)
        mc["cached_tokens"] += int(t.get("cached_tokens") or 0)
        mc["llm_ms_sum"] += int(t.get("llm_ms") or 0)
        mc["cost_rub"] = round(mc["cost_rub"] + float(t.get("cost_rub") or 0.0), 4)
        # SLA tier bucketing
        tc_n = int(t.get("tool_calls_count") or 0)
        step_tools = [str(s.get("tool") or "") for s in (t.get("steps") or []) if isinstance(s, dict)]
        is_heavy = any(tn in ("python_repl", "generate_art", "generate_sticker_set", "video_to_meme") for tn in step_tools)
        b_key = "heavy_sandbox" if is_heavy else ("banter_0tool" if tc_n == 0 else "lookup_light")
        sla_buckets[b_key].append({"ms": int(t.get("total_ms") or 0), "rub": float(t.get("cost_rub") or 0.0)})
        rc_d = t.get("recall") if isinstance(t.get("recall"), dict) else {}
        adm_ids = rc_d.get("admitted_ids") or []
        if adm_ids:
            mem_with_recall += 1
            mem_admitted_tot += len(adm_ids)

    waterfall_avg_ms = {k: int(round(v / max(1, wf_cnt))) for k, v in wf_sums.items()} if wf_cnt else {
        "pre_turn_db_ms": 0, "recall_ms": avg_recall_ms, "llm_ms": avg_llm_ms, "tools_ms": avg_tools_ms, "sandbox_boot_ms": 0, "sender_pacing_ms": 0
    }
    cache_by_model = sorted(
        [
            {
                "model": v["model"],
                "turns": v["turns"],
                "cache_hit_pct": round(100.0 * v["cached_tokens"] / max(1, v["prompt_tokens"]), 1) if v["prompt_tokens"] else 0.0,
                "avg_llm_ms": int(round(v["llm_ms_sum"] / max(1, v["turns"]))),
                "cost_rub": round(v["cost_rub"], 2),
            }
            for v in model_cache_map.values()
        ],
        key=lambda x: -x["turns"],
    )[:10]
    _sla_targets = {"banter_0tool": 3500, "lookup_light": 9000, "heavy_sandbox": 28000}
    _sla_labels = {"banter_0tool": "0-тул общение", "lookup_light": "Поиск / аналитика", "heavy_sandbox": "Песочница / медиа"}
    sla_tiers = []
    for sk in ("banter_0tool", "lookup_light", "heavy_sandbox"):
        arr_m = [float(x["ms"]) for x in sla_buckets[sk]]
        tgt = _sla_targets[sk]
        p50_v = int(round(percentile(arr_m, 0.50))) if arr_m else 0
        p90_v = int(round(percentile(arr_m, 0.90))) if arr_m else 0
        p95_v = int(round(percentile(arr_m, 0.95))) if arr_m else 0
        avg_r = round(sum(x["rub"] for x in sla_buckets[sk]) / max(1, len(arr_m)), 2) if arr_m else 0.0
        st_v = "idle" if not arr_m else ("ok" if p50_v <= tgt else ("warn" if p50_v <= tgt * 1.6 else "breach"))
        sla_tiers.append({
            "key": sk, "label": _sla_labels[sk], "samples": len(arr_m), "target_ms": tgt,
            "p50_ms": p50_v, "p90_ms": p90_v, "p95_ms": p95_v, "avg_cost_rub": avg_r, "status": st_v,
        })

    # Per-chat Vibe Pulse
    vibe_by_cid: dict[int, dict[str, int]] = {}
    for fb in feedback:
        fcid = int(fb.get("chat_id") or 0)
        vb = vibe_by_cid.setdefault(fcid, {"pos": 0, "neg": 0, "replies": 0, "deletes": 0})
        fk = str(fb.get("feedback_kind") or "")
        if fk == "reaction":
            if fb.get("sentiment") in ("positive", "funny"):
                vb["pos"] += 1
            elif fb.get("sentiment") == "negative":
                vb["neg"] += 1
        elif fk == "reply_to_bot":
            vb["replies"] += 1
        elif fk == "bot_msg_deleted" and fb.get("sentiment", "negative") == "negative":
            vb["deletes"] += 1
    chat_vibe = sorted(
        [
            {
                "chat_id": k,
                **v,
                "vibe_score": round(100.0 * (v["pos"] + v["replies"]) / max(1, v["pos"] + v["replies"] + v["neg"] + v["deletes"] * 2), 1),
            }
            for k, v in vibe_by_cid.items()
        ],
        key=lambda x: -(x["pos"] + x["replies"] + x["neg"]),
    )[:12]

    return {
        "chat_id": chat_id,
        "hours": h,
        "bot_version": get_bot_version(),
        "overall_index": overall_index,
        "runtime_index": runtime_index,
        "examiner_score": examiner_score,
        "grade": grade_for(overall_index),
        "status": status_for(overall_index),
        "confidence": confidence,
        "active_subsystems": len(active_subs),
        "anomalies_count": anomalies_cnt,
        "efficiency": {
            "avg_rounds": avg_rounds,
            "avg_tools_per_turn": avg_tools_per_turn,
            "duplicate_tool_calls": total_dup_tools,
            "avg_recall_ms": avg_recall_ms,
            "avg_llm_ms": avg_llm_ms,
            "avg_tools_ms": avg_tools_ms,
            "total_tokens": tot_pt + tot_ct,
            "total_cost_rub": tot_rub,
            "batching_efficiency_pct": round(sum(batch_eff_vals) / len(batch_eff_vals), 1) if batch_eff_vals else 100.0,
            "unbatched_turns": unbatched_turns,
        },
        "waterfall_avg_ms": waterfall_avg_ms,
        "cache_by_model": cache_by_model,
        "sla_tiers": sla_tiers,
        "memory_precision": {
            "turns_with_recall": mem_with_recall,
            "avg_admitted_per_turn": round(mem_admitted_tot / max(1, mem_with_recall), 2) if mem_with_recall else 0.0,
        },
        "chat_vibe": chat_vibe,
        "subsystems": subsystems,
        "top_tools": top_tools,
        "event_counts": dict(ev_counts.most_common(30)),
        "alerts": alerts[:10],
        "timeline": timeline,
        "corpus": corpus,
        "storage": jsonl_storage_stats(),
        "reviewer": reviewer_status,
    }


async def take_benchmark_snapshot(
    db: Database,
    *,
    chat_id: Optional[int] = None,
    window_hours: float = 24.0,
    note: str = "",
    ai_review_score: Optional[float] = None,
) -> dict[str, Any]:
    """Compute current benchmark + usage and persist a historical snapshot row."""
    eff_cid = None if (chat_id is None or int(chat_id) == 0) else int(chat_id)
    bench = await compute_benchmark_payload(db, chat_id=eff_cid, hours=window_hours)
    usage = await db.get_model_usage_analytics(chat_id=eff_cid, hours=window_hours)
    sub_map = {str(s["key"]): s.get("score") for s in bench.get("subsystems") or ()}
    if ai_review_score is None:
        lr = (bench.get("reviewer") or {}).get("last_review")
        if isinstance(lr, dict) and lr.get("overall_score") is not None:
            ai_review_score = float(lr["overall_score"])
    turns_cnt = int(((bench.get("subsystems") or [{}])[0].get("metrics") or {}).get("turns") or 0)
    snap_id = await db.save_benchmark_snapshot(
        chat_id=int(chat_id or 0),
        window_hours=float(window_hours or 24.0),
        bot_version=str(bench.get("bot_version") or get_bot_version()),
        overall_index=bench.get("overall_index"),
        grade=str(bench.get("grade") or "—"),
        subsystems=sub_map,
        turns_count=turns_cnt,
        anomalies_count=int(bench.get("anomalies_count") or 0),
        total_tokens=int((usage.get("summary") or {}).get("total_tokens") or 0),
        total_cost_rub=float((usage.get("summary") or {}).get("total_cost_rub") or 0.0),
        ai_review_score=ai_review_score,
        note=note,
    )
    return {
        "id": snap_id,
        "overall_index": bench.get("overall_index"),
        "grade": bench.get("grade"),
        "turns_count": turns_cnt,
        "bot_version": bench.get("bot_version"),
    }


async def build_review_pack(
    db: Database,
    *,
    chat_id: Optional[int] = None,
    limit_anomalies: int = 20,
    limit_sample: int = 10,
    include_all_recent: bool = False,
) -> dict[str, Any]:
    """Build a compact, high-signal Forensic Dossier for Antigravity qualitative AI review."""
    status = await db.get_ai_reviewer_status(chat_id=chat_id)
    watermark = 0 if include_all_recent else int(status.get("watermark_trace_id") or 0)
    bench = await compute_benchmark_payload(db, chat_id=chat_id, hours=24.0)
    usage = await db.get_model_usage_analytics(chat_id=chat_id, hours=24.0)
    evals = await db.list_eval_runs(limit=3)

    from .scenes import page
    batch = await page(db,chat_id=chat_id or 0,after=watermark,limit=200,pending=not include_all_recent)
    unrev_chrono = batch["turns"]
    cap_anom = max(1,min(40,int(limit_anomalies or 20)))
    anomalous_sel = [t for t in unrev_chrono if t.get("error") or t.get("anomaly_score",0)>=20][:cap_anom]
    anomalous_sel.sort(key=lambda x: (-int(x.get("anomaly_score") or 0), -int(x.get("id") or 0)))
    anom_ids = {int(t["id"]) for t in anomalous_sel}

    clean_pool = [t for t in unrev_chrono if int(t["id"]) not in anom_ids]
    # Stratified sampling of normal turns: autonomous, tool-using, and direct
    normal_sel: list[dict[str, Any]] = []
    cap_norm = max(0, min(25, int(limit_sample or 10)))
    buckets_norm = [
        [t for t in clean_pool if t.get("trigger_kind") in ("context_ai", "spontaneous")],
        [t for t in clean_pool if int(t.get("tool_calls_count") or 0) > 0 or len([s for s in (t.get("steps") or []) if s.get("tool") != "final_answer"]) > 0],
        clean_pool,
    ]
    picked_ids: set[int] = set()
    for pool in buckets_norm:
        for t in reversed(pool):
            if len(normal_sel) >= cap_norm:
                break
            tid_i = int(t["id"])
            if tid_i not in picked_ids:
                picked_ids.add(tid_i)
                normal_sel.append(t)

    # Hydrate feedback & decisions for all selected turns in batch
    selected_all = anomalous_sel + normal_sel
    turn_ids = [str(t.get("turn_id") or "") for t in selected_all if t.get("turn_id")]
    fb_by_tid: dict[str, list[dict[str, Any]]] = {}
    dec_by_tid: dict[str, list[dict[str, Any]]] = {}
    if turn_ids and db.conn is not None:
        ph = ",".join("?" for _ in turn_ids)
        cur_f = await db.bg_ro_conn.execute(
            f"SELECT ts, turn_id, feedback_kind, sentiment, emoji, delay_sec, actor_name, preview FROM chat_feedback WHERE turn_id IN ({ph}) ORDER BY ts ASC",
            turn_ids,
        )
        for r in await cur_f.fetchall():
            d = dict(r)
            fb_by_tid.setdefault(str(d["turn_id"]), []).append(d)
        cur_d = await db.bg_ro_conn.execute(
            f"SELECT ts, turn_id, subsystem, decision, score, threshold, latency_ms, reason FROM decision_log WHERE turn_id IN ({ph}) ORDER BY ts ASC",
            turn_ids,
        )
        for r in await cur_d.fetchall():
            d = dict(r)
            dec_by_tid.setdefault(str(d["turn_id"]), []).append(d)

    def _compact_turn(t: dict[str, Any]) -> dict[str, Any]:
        tid_s = str(t.get("turn_id") or f"id:{t['id']}")
        steps_clean = []
        for s in (t.get("steps") or []):
            if not isinstance(s, dict):
                continue
            steps_clean.append({
                "step": s.get("step"),
                "tool": s.get("tool"),
                "args": str(s.get("args") or "")[:360] if s.get("tool") != "final_answer" else "",
                "out": str(s.get("out") or "")[:240] if s.get("tool") != "final_answer" else "",
                "ms": s.get("ms"),
                "ok": s.get("ok"),
                "dup": bool(s.get("dup", False)),
            })
        return {
            "trace_id": int(t["id"]),
            "turn_id": tid_s,
            "ts": datetime.fromtimestamp(float(t.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M:%S"),
            "chat_id": int(t.get("chat_id") or 0),
            "trigger_kind": t.get("trigger_kind") or "direct",
            "model": t.get("model") or "",
            "bot_version": t.get("bot_version") or "",
            "anomaly_score": int(t.get("anomaly_score") or 0),
            "flags": t.get("flags") or [],
            "tokens": {
                "in": int(t.get("prompt_tokens") or 0),
                "cached": int(t.get("cached_tokens") or 0),
                "out": int(t.get("completion_tokens") or 0),
                "reasoning": int(t.get("reasoning_tokens") or 0),
                "cost_rub": float(t.get("cost_rub") or 0.0),
            },
            "timing_ms": {
                "total": int(t.get("total_ms") or 0),
                "recall": int(t.get("recall_ms") or 0),
                "llm": int(t.get("llm_ms") or 0),
                "tools": int(t.get("tools_ms") or 0),
            },
            "counts": {
                "llm_rounds": int(t.get("llm_rounds") or 0),
                "tool_calls": int(t.get("tool_calls_count") or 0),
                "tool_errors": int(t.get("tool_errors_count") or 0),
                "dup_tools": int(t.get("duplicate_tool_calls") or 0),
            },
            "trigger_text": str(t.get("trigger_text") or "")[:500],
            "final_text": str(t.get("final_text") or "")[:700],
            "error": str(t.get("error") or ""),
            "suppressed_reason": str(t.get("suppressed_reason") or ""),
            "decision_score": t.get("decision_score"),
            "recall": t.get("recall") or {},
            "steps": steps_clean,
            "reasoning_preview": str(t.get("reasoning_preview") or "")[:700],
            "decisions": dec_by_tid.get(str(t.get("turn_id") or ""), []),
            "feedback": fb_by_tid.get(str(t.get("turn_id") or ""), []),
        }

    # Borderline Decision-1 calls (0.45..0.82) to calibrate thresholds
    borderline_decs: list[dict[str, Any]] = []
    if db.conn is not None:
        cw_d = "AND chat_id = ?" if chat_id is not None else ""
        p_d = [time.time() - 48 * 3600.0] + ([int(chat_id)] if chat_id is not None else [])
        cur_bd = await db.bg_ro_conn.execute(
            f"""SELECT ts, chat_id, msg_id, turn_id, decision, score, threshold, latency_ms, reason, input_state
                FROM decision_log
                WHERE subsystem = 'context_ai' AND ts >= ? {cw_d}
                  AND score IS NOT NULL AND score BETWEEN 0.45 AND 0.82
                ORDER BY id DESC LIMIT 12""",
            p_d,
        )
        for r in await cur_bd.fetchall():
            d = dict(r)
            d["ts"] = datetime.fromtimestamp(float(d.get("ts") or 0), TZ_LOCAL).strftime("%m-%d %H:%M")
            d["input_state"] = str(d.get("input_state") or "")[-450:]
            borderline_decs.append(d)

    from_tid = min((int(t["id"]) for t in unrev_chrono), default=watermark)
    to_tid = max((int(t["id"]) for t in unrev_chrono), default=watermark)

    return {
        "pack_version": "v8.8",
        "generated_at": datetime.now(TZ_LOCAL).strftime("%Y-%m-%d %H:%M:%S UTC+5"),
        "bot_version": get_bot_version(),
        "chat_id": chat_id,
        "page": batch,
        "watermark": {
            "prev_trace_id": watermark,
            "from_trace_id": from_tid,
            "to_trace_id": to_tid,
            "unreviewed_total": int(status.get("unreviewed_turns") or len(unrev_chrono)),
            "unreviewed_anomalies": int(status.get("unreviewed_anomalies") or len(anomalous_sel)),
        },
        "reviewer_status": status,
        "benchmark_24h": {
            "overall_index": bench.get("overall_index"),
            "grade": bench.get("grade"),
            "anomalies_count": bench.get("anomalies_count"),
            "efficiency": bench.get("efficiency"),
            "subsystems": {s["key"]: {"score": s["score"], "metrics": s["metrics"]} for s in bench.get("subsystems") or ()},
            "alerts": bench.get("alerts") or [],
        },
        "usage_24h": {
            "summary": usage.get("summary"),
            "by_model": (usage.get("by_model") or [])[:8],
            "by_subsystem": (usage.get("by_subsystem") or [])[:8],
        },
        "latest_eval_run": evals[0] if evals else None,
        "anomalous_turns": [_compact_turn(t) for t in anomalous_sel],
        "normal_sample_turns": [_compact_turn(t) for t in normal_sel],
        "borderline_decisions": borderline_decs,
    }


def format_review_pack_markdown(pack: dict[str, Any]) -> str:
    """Render concise Markdown forensic pack ready to paste or read by Antigravity."""
    wm = pack.get("watermark") or {}
    b24 = pack.get("benchmark_24h") or {}
    us = (pack.get("usage_24h") or {}).get("summary") or {}
    lines = [
        f"# Пакет для ИИ-Оценщика (Antigravity) · Славик `{pack.get('bot_version')}`",
        f"- Сгенерировано: {pack.get('generated_at')} · Scope: `{pack.get('chat_id') or 'ALL'}`",
        f"- Диапазон trace_id: `{wm.get('from_trace_id')}..{wm.get('to_trace_id')}` · новых ходов: **{wm.get('unreviewed_total')}** · аномалий: **{wm.get('unreviewed_anomalies')}**",
        f"- Авто-Индекс (24ч): **{b24.get('overall_index')} ({b24.get('grade')})** · Расход 24ч: **{us.get('total_cost_rub', 0)} ₽** ({us.get('total_tokens', 0):,} ток., {us.get('total_requests', 0)} запр.)",
        "",
        "## Подсистемы (24ч)",
    ]
    for k, v in (b24.get("subsystems") or {}).items():
        lines.append(f"- `{k}`: **{v.get('score')}**")
    if b24.get("alerts"):
        lines.append("\n## Авто-алерты")
        for a in b24["alerts"]:
            lines.append(f"- [{a.get('level')}] {a.get('subsystem')}: {a.get('msg')}")

    def _emit_turn_list(title: str, items: list[dict[str, Any]]) -> None:
        lines.append(f"\n## {title} ({len(items)})")
        if not items:
            lines.append("_Нет записей._")
            return
        for t in items:
            tok = t.get("tokens") or {}
            tm = t.get("timing_ms") or {}
            cnt = t.get("counts") or {}
            fl = ", ".join(t.get("flags") or ()) or "clean"
            lines.append(
                f"\n### `{t['turn_id']}` (trace #{t['trace_id']}, {t['ts']}, {t['trigger_kind']}, anomaly={t['anomaly_score']} [{fl}])"
            )
            lines.append(
                f"- Модель: `{t['model']}` · Токены: in={tok.get('in')} (cache={tok.get('cached')}) out={tok.get('out')} reas={tok.get('reasoning')} · **{tok.get('cost_rub')} ₽**"
            )
            lines.append(
                f"- Время: total={tm.get('total')}ms (recall={tm.get('recall')}ms / llm={tm.get('llm')}ms / tools={tm.get('tools')}ms) · раундов={cnt.get('llm_rounds')}, тулов={cnt.get('tool_calls')}, дублей={cnt.get('dup_tools')}, ошибок={cnt.get('tool_errors')}"
            )
            lines.append(f"- Вход: {t.get('trigger_text', '').replace(chr(10), ' ')[:300]}")
            lines.append(f"- Ответ: {t.get('final_text', '').replace(chr(10), ' ')[:360]}")
            if t.get("error"):
                lines.append(f"- Ошибка: `{t['error']}`")
            rec = t.get("recall") or {}
            adm = rec.get("admitted_previews") or []
            if adm:
                lines.append("- Память (admitted): " + " | ".join(f"#{x.get('id')}:{x.get('stmt','')[:70]}" for x in adm[:5]))
            rej = rec.get("rejected_sample") or []
            if rej:
                lines.append(f"- Память (отсеяно near-miss: {rec.get('rejected_count', len(rej))}): " + str(rej[:3])[:260])
            for st in t.get("steps") or ():
                if st.get("tool") == "final_answer":
                    continue
                dup_tag = " [DUP!]" if st.get("dup") else ""
                ok_tag = "OK" if st.get("ok") else "ERR"
                lines.append(
                    f"  - s{st.get('step')} `{st.get('tool')}` [{ok_tag}{dup_tag}, {st.get('ms')}ms] args=`{st.get('args','')[:180]}` → {st.get('out','')[:160]}"
                )
            if t.get("feedback"):
                lines.append("- Отклик чата: " + ", ".join(f"{f.get('feedback_kind')}:{f.get('emoji') or f.get('sentiment')}" for f in t["feedback"]))

    _emit_turn_list("Подозрительные / Нерациональные ходы", pack.get("anomalous_turns") or [])
    _emit_turn_list("Выборка обычных ходов (проверка тихой нерациональности)", pack.get("normal_sample_turns") or [])

    bds = pack.get("borderline_decisions") or []
    if bds:
        lines.append(f"\n## Пограничные решения Decision-1 (0.45..0.82, {len(bds)} шт.)")
        for d in bds[:8]:
            lines.append(f"- [{d['ts']}] `{d['decision']}` score={d['score']} / thr={d['threshold']} ({d['latency_ms']}ms): {str(d.get('input_state','')).replace(chr(10), ' | ')[-220:]}")

    return "\n".join(lines)
