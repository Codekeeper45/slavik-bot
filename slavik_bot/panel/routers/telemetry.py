"""Forensic Observability & Behavioral Telemetry router (/api/v2/telemetry/*).

Provides full correlation across `turn_traces`, `decision_log`, `chat_feedback`,
and persisted `slavik_events.jsonl` (+ rotated `.gz` archives) for inspecting
how Slavik retrieves/writes memory, calls tools, decides to speak, and how chats react.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException

from ...telemetry import get_telemetry
from ..deps import PanelContext

TZ_LOCAL = timezone(timedelta(hours=5))


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * max(0.0, min(1.0, pct))
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return float(s[lo])
    return float(s[lo] + (s[hi] - s[lo]) * (k - lo))


def _grade(score: Optional[float]) -> str:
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


def _status_for(score: Optional[float]) -> str:
    if score is None:
        return "nodata"
    if score >= 80.0:
        return "ok"
    if score >= 60.0:
        return "warn"
    return "danger"


def _jsonl_storage_stats() -> dict[str, Any]:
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


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(prefix="/telemetry", tags=["telemetry"])

    @router.get("/summary")
    async def telemetry_summary(
        chat_id: Optional[int] = None,
        hours: float = 24.0,
    ) -> dict[str, Any]:
        h = max(0.5, min(24.0 * 30.0, float(hours or 24.0)))
        summary = await pctx.db.get_behavior_summary(chat_id=chat_id, hours=h)
        summary["storage"] = _jsonl_storage_stats()
        return summary

    @router.get("/turns")
    async def telemetry_turns(
        chat_id: Optional[int] = None,
        trigger_kind: Optional[str] = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        lim = max(1, min(150, int(limit or 30)))
        turns = await pctx.db.list_turn_traces(
            limit=lim,
            chat_id=chat_id,
            trigger_kind=(trigger_kind or None),
        )
        # Attach correlated feedback per turn_id in one lightweight batch query
        tids = [str(t.get("turn_id") or "") for t in turns if t.get("turn_id")]
        fb_by_tid: dict[str, list[dict[str, Any]]] = {}
        if tids and pctx.db.conn is not None:
            ph = ",".join("?" for _ in tids)
            cur = await pctx.db.conn.execute(
                f"""SELECT id, ts, chat_id, turn_id, trigger_kind, bot_msg_id, actor_user_id, actor_name,
                           feedback_kind, emoji, sentiment, delay_sec, preview
                    FROM chat_feedback
                    WHERE turn_id IN ({ph})
                    ORDER BY ts ASC""",
                tids,
            )
            for r in await cur.fetchall():
                d = dict(r)
                fb_by_tid.setdefault(str(d["turn_id"]), []).append(d)
        for t in turns:
            t["feedback"] = fb_by_tid.get(str(t.get("turn_id") or ""), [])
        return {"count": len(turns), "turns": turns}

    @router.get("/turn/{turn_ref}")
    async def telemetry_turn_dossier(
        turn_ref: str,
        include_rotated: bool = True,
        event_limit: int = 400,
    ) -> dict[str, Any]:
        """Full forensic dossier for a turn: trace + decision_log + chat_feedback + chronological JSONL events."""
        ref_clean = (turn_ref or "").strip()
        if not ref_clean:
            raise HTTPException(status_code=400, detail="Empty turn_id")

        trace = await pctx.db.get_turn_trace_by_turn_id(ref_clean)
        if trace is None and ref_clean.isdigit() and pctx.db.conn is not None:
            cur = await pctx.db.conn.execute("SELECT * FROM turn_traces WHERE id = ?", (int(ref_clean),))
            row = await cur.fetchone()
            if row is not None:
                trace = pctx.db._hydrate_turn_trace_row(row)

        tid = str((trace or {}).get("turn_id") or ref_clean)
        decisions: list[dict[str, Any]] = []
        feedback: list[dict[str, Any]] = []
        if pctx.db.conn is not None:
            if trace is not None and trace.get("chat_id") and trace.get("trigger_msg_id"):
                cur_d = await pctx.db.conn.execute(
                    """SELECT * FROM decision_log
                       WHERE turn_id = ? OR (chat_id = ? AND msg_id = ?)
                       ORDER BY ts ASC LIMIT 30""",
                    (tid, int(trace["chat_id"]), int(trace["trigger_msg_id"])),
                )
            else:
                cur_d = await pctx.db.conn.execute(
                    "SELECT * FROM decision_log WHERE turn_id = ? ORDER BY ts ASC LIMIT 30",
                    (tid,),
                )
            for dr in await cur_d.fetchall():
                d = dict(dr)
                import json as _json
                try:
                    d["meta"] = _json.loads(d.pop("meta_json", "{}") or "{}")
                except Exception:
                    d["meta"] = {}
                decisions.append(d)
            feedback = await pctx.db.list_chat_feedback(turn_id=tid, limit=100)

        tel = get_telemetry()
        events: list[dict[str, Any]] = []
        if tel is not None:
            events = await asyncio.to_thread(
                tel.query_jsonl,
                turn_id=tid,
                limit=max(10, min(1000, int(event_limit or 400))),
                include_rotated=bool(include_rotated),
                chronological=True,
            )
            if not events:
                events = [e for e in tel.recent(limit=500, turn_id=tid)]

        if trace is None and not decisions and not feedback and not events:
            raise HTTPException(status_code=404, detail=f"Turn {ref_clean!r} not found")

        return {
            "turn_id": tid,
            "trace": trace,
            "decisions": decisions,
            "feedback": feedback,
            "events_count": len(events),
            "events": events,
        }

    @router.get("/decisions")
    async def telemetry_decisions(
        chat_id: Optional[int] = None,
        subsystem: Optional[str] = None,
        decision: Optional[str] = None,
        hours: Optional[float] = 24.0,
        limit: int = 50,
    ) -> dict[str, Any]:
        since_ts = (time.time() - max(0.1, float(hours)) * 3600.0) if hours else None
        rows = await pctx.db.list_decisions(
            chat_id=chat_id,
            subsystem=(subsystem or None),
            decision=(decision or None),
            since_ts=since_ts,
            limit=max(1, min(300, int(limit or 50))),
        )
        return {"count": len(rows), "decisions": rows}

    @router.get("/feedback")
    async def telemetry_feedback(
        chat_id: Optional[int] = None,
        turn_id: Optional[str] = None,
        feedback_kind: Optional[str] = None,
        hours: Optional[float] = 24.0,
        limit: int = 100,
    ) -> dict[str, Any]:
        since_ts = (time.time() - max(0.1, float(hours)) * 3600.0) if (hours and not turn_id) else None
        rows = await pctx.db.list_chat_feedback(
            chat_id=chat_id,
            turn_id=(turn_id or None),
            feedback_kind=(feedback_kind or None),
            since_ts=since_ts,
            limit=max(1, min(500, int(limit or 100))),
        )
        return {"count": len(rows), "feedback": rows}

    @router.get("/events")
    async def telemetry_events(
        chat_id: Optional[int] = None,
        event: Optional[str] = None,
        turn_id: Optional[str] = None,
        hours: Optional[float] = 24.0,
        limit: int = 200,
        source: str = "jsonl",
        include_rotated: bool = False,
    ) -> dict[str, Any]:
        lim = max(1, min(1000, int(limit or 200)))
        tel = get_telemetry()
        if tel is None:
            return {"count": 0, "source": source, "events": []}
        ev_f = str(event or "")
        tid_f = str(turn_id or "")
        if str(source or "jsonl").lower() == "ring":
            items = tel.recent(limit=lim, chat_id=chat_id, event_type=ev_f, turn_id=tid_f)
        else:
            since_ts = (time.time() - max(0.1, float(hours)) * 3600.0) if (hours and not tid_f) else 0.0
            items = await asyncio.to_thread(
                tel.query_jsonl,
                limit=lim,
                chat_id=chat_id,
                event_type=ev_f,
                turn_id=tid_f,
                since_ts=since_ts,
                include_rotated=bool(include_rotated),
                chronological=False,
            )
            if not items and not tel.log_path:
                items = tel.recent(limit=lim, chat_id=chat_id, event_type=ev_f, turn_id=tid_f)
        return {"count": len(items), "source": source, "events": items}

    @router.get("/benchmark")
    async def telemetry_benchmark(
        chat_id: Optional[int] = None,
        hours: float = 24.0,
    ) -> dict[str, Any]:
        """Compute composite Slavik Index (0-100) + 6 transparent subsystem benchmarks + timeline + bottlenecks."""
        h = max(0.5, min(24.0 * 30.0, float(hours or 24.0)))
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
        if pctx.db.conn is not None:
            cur_t = await pctx.db.conn.execute(
                f"SELECT * FROM turn_traces WHERE ts >= ? {cw} ORDER BY ts DESC LIMIT 1500",
                params,
            )
            turns = [pctx.db._hydrate_turn_trace_row(r) for r in await cur_t.fetchall()]

            cur_d = await pctx.db.conn.execute(
                f"SELECT * FROM decision_log WHERE ts >= ? {cw} ORDER BY ts DESC LIMIT 2000",
                params,
            )
            decisions = [dict(r) for r in await cur_d.fetchall()]

            cur_f = await pctx.db.conn.execute(
                f"SELECT * FROM chat_feedback WHERE ts >= ? {cw} ORDER BY ts DESC LIMIT 2000",
                params,
            )
            feedback = [dict(r) for r in await cur_f.fetchall()]

            try:
                if chat_id is not None:
                    r_m = await (await pctx.db.conn.execute(
                        "SELECT COUNT(*) AS n FROM memory_items WHERE scope_chat_id = ? AND status IN ('active','cooling') AND superseded_by_id IS NULL",
                        (int(chat_id),),
                    )).fetchone()
                    r_e = await (await pctx.db.conn.execute(
                        "SELECT COUNT(*) AS tot, SUM(CASE WHEN active = 1 AND suppressed_by_admin = 0 THEN 1 ELSE 0 END) AS act FROM memory_edges WHERE chat_id = ?",
                        (int(chat_id),),
                    )).fetchone()
                    r_v = await (await pctx.db.conn.execute(
                        "SELECT COUNT(*) AS n FROM vec_index WHERE chat_id = ?",
                        (int(chat_id),),
                    )).fetchone()
                else:
                    r_m = await (await pctx.db.conn.execute(
                        "SELECT COUNT(*) AS n FROM memory_items WHERE status IN ('active','cooling') AND superseded_by_id IS NULL"
                    )).fetchone()
                    r_e = await (await pctx.db.conn.execute(
                        "SELECT COUNT(*) AS tot, SUM(CASE WHEN active = 1 AND suppressed_by_admin = 0 THEN 1 ELSE 0 END) AS act FROM memory_edges"
                    )).fetchone()
                    r_v = await (await pctx.db.conn.execute("SELECT COUNT(*) AS n FROM vec_index")).fetchone()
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
        silent_turns = sum(1 for t in turns if (t.get("suppressed_reason") or "") == "silent_opt_out")
        latencies = [float(t.get("total_ms") or 0) for t in turns if int(t.get("total_ms") or 0) > 0]
        p50_ms = round(_percentile(latencies, 0.50), 1)
        p95_ms = round(_percentile(latencies, 0.95), 1)
        tot_pt = sum(int(t.get("prompt_tokens") or 0) for t in turns)
        tot_ct = sum(int(t.get("cached_tokens") or 0) for t in turns)
        cache_pct = round(100.0 * tot_ct / max(1, tot_pt), 1) if tot_pt else 0.0
        fb_cnt = ev_counts["llm_fallback"]
        by_kind = Counter(str(t.get("trigger_kind") or "direct") for t in turns)
        if n_turns > 0:
            succ_r = (n_turns - err_turns) / n_turns
            cache_r = min(1.0, cache_pct / 65.0) if tot_pt > 0 else 0.75
            lat_r = 1.0 if p50_ms <= 4500 else max(0.0, 1.0 - (p50_ms - 4500.0) / 22000.0)
            fall_r = max(0.0, 1.0 - (fb_cnt / max(1, n_turns)) * 1.5)
            core_score: Optional[float] = round(100.0 * (0.45 * succ_r + 0.25 * cache_r + 0.20 * lat_r + 0.10 * fall_r), 1)
            if err_turns / n_turns >= 0.10:
                alerts.append({"level": "danger", "subsystem": "Ядро и LLM", "msg": f"Высокий процент ошибок ходов: {err_turns}/{n_turns} ({round(100*err_turns/n_turns,1)}%)"})
            if tot_pt > 5000 and cache_pct < 35.0:
                alerts.append({"level": "warn", "subsystem": "Ядро и LLM", "msg": f"Низкий KV-Cache hit: {cache_pct}% — проверь стабильность системного префикса"})
            if fb_cnt >= 3:
                alerts.append({"level": "warn", "subsystem": "Ядро и LLM", "msg": f"Сработало {fb_cnt} переключений на fallback-модели"})
        else:
            core_score = None

        # --- 2. Memory & Graph Benchmark (weight 0.20) ---
        recall_evs = [e for e in events if e.get("event") == "memory_recall"]
        recall_ms_list = [float((e.get("data") or {}).get("elapsed_ms") or 0.0) for e in recall_evs]
        if not recall_evs:
            # Fallback to turn_traces.recall if JSONL has not accumulated recall events yet
            for t in turns:
                rc = t.get("recall") or {}
                if rc:
                    recall_ms_list.append(float(rc.get("elapsed_ms") or 0.0))
        n_recalls = len(recall_evs) if recall_evs else len(recall_ms_list)
        recall_timeouts = sum(1 for e in recall_evs if (e.get("data") or {}).get("timed_out"))
        recall_p95_ms = round(_percentile(recall_ms_list, 0.95), 2)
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
                "p95_ms": int(_percentile(ms_l, 0.95)) if ms_l else 0,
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
        self_deletes = fb_by_kind.get("bot_msg_deleted", 0)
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
                "subtitle": "Успешность ходов, KV-кэш, задержка и фоллбэки",
                "weight": 0.22,
                "score": core_score,
                "status": _status_for(core_score),
                "samples": n_turns,
                "metrics": {
                    "turns": n_turns,
                    "errors": err_turns,
                    "p50_ms": p50_ms,
                    "p95_ms": p95_ms,
                    "cache_hit_pct": cache_pct,
                    "fallbacks": fb_cnt,
                    "by_kind": dict(by_kind),
                },
            },
            {
                "key": "memory_graph",
                "title": "Память и Граф",
                "subtitle": "System 1 recall (бюджет ≤50ms), Eq.2 граф и записи",
                "weight": 0.20,
                "score": mem_score,
                "status": _status_for(mem_score),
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
                "status": _status_for(tools_score),
                "samples": n_tools_samples,
                "metrics": {
                    "tool_calls": tot_tool_calls,
                    "tool_errors": tot_tool_errs,
                    "tool_ok_pct": round(100.0 * (tot_tool_calls - tot_tool_errs) / max(1, tot_tool_calls), 1) if tot_tool_calls else None,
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
                "status": _status_for(dec_score),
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
                "status": _status_for(exp_score),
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
                "status": _status_for(vis_score),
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

        # Composite weighted Slavik Index (redistributing weight across active subsystems only!)
        active_subs = [s for s in subsystems if s["score"] is not None]
        if active_subs:
            w_sum = sum(float(s["weight"]) for s in active_subs)
            overall_index: Optional[float] = round(
                sum(float(s["score"]) * float(s["weight"]) for s in active_subs) / max(1e-6, w_sum),
                1,
            )
        else:
            overall_index = None

        confidence = "high" if n_turns >= 20 else ("medium" if n_turns >= 5 else "low")

        # 12-bucket timeline sparkline
        n_buckets = 12
        span = max(60.0, h * 3600.0)
        b_size = span / n_buckets
        buckets: list[dict[str, Any]] = []
        for bi in range(n_buckets):
            b_start = since_ts + bi * b_size
            lbl = datetime.fromtimestamp(b_start + b_size * 0.5, TZ_LOCAL).strftime("%H:%M" if h <= 48 else "%d.%m")
            buckets.append({
                "label": lbl,
                "turns": 0,
                "errors": 0,
                "decisions_reply": 0,
                "decisions_skip": 0,
                "_pt": 0,
                "_ct": 0,
            })
        for t in turns:
            idx_b = min(n_buckets - 1, max(0, int((float(t.get("ts") or since_ts) - since_ts) / b_size)))
            bk = buckets[idx_b]
            bk["turns"] += 1
            if (t.get("error") or "").strip():
                bk["errors"] += 1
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
                "decisions_reply": b["decisions_reply"],
                "decisions_skip": b["decisions_skip"],
                "cache_pct": round(100.0 * b["_ct"] / b["_pt"], 1) if b["_pt"] > 0 else 0.0,
            }
            for b in buckets
        ]

        return {
            "chat_id": chat_id,
            "hours": h,
            "overall_index": overall_index,
            "grade": _grade(overall_index),
            "status": _status_for(overall_index),
            "confidence": confidence,
            "active_subsystems": len(active_subs),
            "subsystems": subsystems,
            "top_tools": top_tools,
            "event_counts": dict(ev_counts.most_common(30)),
            "alerts": alerts[:10],
            "timeline": timeline,
            "corpus": corpus,
            "storage": _jsonl_storage_stats(),
        }

    return router
