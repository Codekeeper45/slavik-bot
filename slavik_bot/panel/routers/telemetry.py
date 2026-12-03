"""Forensic Observability, Cost Metering, Benchmark Trends, Exams & AI Reviewer router (/api/v2/telemetry/*)."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from ...benchmark_suite import run_slavik_exam
from ...evolution_scoring import compute_evolution_payload
from ...omni_polygon import polygon_summary_metadata, record_polygon_verdict
from ...telemetry import get_bot_version, get_telemetry
from ...telemetry_analytics import (
    build_review_pack,
    compute_benchmark_payload,
    format_review_pack_markdown,
    jsonl_storage_stats,
    take_benchmark_snapshot,
)
from ..deps import PanelContext, verify_same_origin


class PricingUpdateReq(BaseModel):
    usd_to_rub: Optional[float] = None
    models: Optional[dict[str, dict[str, float]]] = None


class SnapshotCreateReq(BaseModel):
    chat_id: Optional[int] = None
    hours: float = 24.0
    note: str = ""


class EvalRunReq(BaseModel):
    mode: str = "deterministic"  # deterministic | live
    model: Optional[str] = None


class ReviewerConfigReq(BaseModel):
    threshold_turns: Optional[int] = None
    threshold_anomalies: Optional[int] = None
    dm_enabled: Optional[bool] = None


class AIReviewSubmitReq(BaseModel):
    chat_id: int = 0
    reviewer: str = "antigravity"
    bot_version: str = ""
    from_trace_id: int = 0
    to_trace_id: int = 0
    turns_reviewed: int = 0
    anomalies_reviewed: int = 0
    overall_score: float = Field(..., ge=0.0, le=100.0)
    auto_index_at_review: Optional[float] = None
    scores: dict[str, float] = Field(default_factory=dict)
    summary: str = ""
    findings: list[dict[str, Any]] = Field(default_factory=list)
    action_items: list[dict[str, Any]] = Field(default_factory=list)


class ActionItemStatusReq(BaseModel):
    status: str = "done"  # open | done | ignored


class PolygonVerdictReq(BaseModel):
    cases: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    bot_version: str = ""
    examiner: str = "antigravity"
    total_ms: int = 0
    total_tokens: int = 0
    total_cost_rub: float = 0.0
    drop_snapshot: bool = True


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(prefix="/telemetry", tags=["telemetry"])

    @router.get("/summary")
    async def telemetry_summary(
        chat_id: Optional[int] = None,
        hours: float = 24.0,
    ) -> dict[str, Any]:
        h = max(0.5, min(24.0 * 30.0, float(hours or 24.0)))
        summary = await pctx.db.get_behavior_summary(chat_id=chat_id, hours=h)
        summary["storage"] = jsonl_storage_stats()
        return summary

    @router.get("/turns")
    async def telemetry_turns(
        chat_id: Optional[int] = None,
        trigger_kind: Optional[str] = None,
        only_anomalies: bool = False,
        limit: int = 40,
    ) -> dict[str, Any]:
        lim = max(1, min(150, int(limit or 40)))
        turns = await pctx.db.list_turn_traces(
            limit=lim,
            chat_id=chat_id,
            trigger_kind=(trigger_kind or ""),
            only_anomalies=bool(only_anomalies),
        )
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
        """Full forensic dossier for a turn: trace + usage + decision_log + chat_feedback + JSONL events."""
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
        usage_rows: list[dict[str, Any]] = []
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
                try:
                    d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
                except Exception:
                    d["meta"] = {}
                decisions.append(d)
            feedback = await pctx.db.list_chat_feedback(turn_id=tid, limit=100)
            cur_u = await pctx.db.conn.execute(
                "SELECT * FROM model_usage_log WHERE turn_id = ? ORDER BY ts ASC LIMIT 40",
                (tid,),
            )
            usage_rows = [dict(r) for r in await cur_u.fetchall()]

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
            "usage_calls": usage_rows,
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
        return await compute_benchmark_payload(pctx.db, chat_id=chat_id, hours=hours)

    # ---- v8.8: Model/Subsystem Usage & Cost Analytics (Orbitum-style histogram + editable pricing) ----

    @router.get("/usage")
    async def telemetry_usage(
        chat_id: Optional[int] = None,
        hours: float = 24.0,
    ) -> dict[str, Any]:
        return await pctx.db.get_model_usage_analytics(chat_id=chat_id, hours=hours)

    @router.post("/pricing", dependencies=[Depends(verify_same_origin)])
    async def telemetry_update_pricing(req: PricingUpdateReq) -> dict[str, Any]:
        cur = await pctx.db.get_pricing_config()
        patch: dict[str, Any] = {
            "usd_to_rub": req.usd_to_rub if req.usd_to_rub is not None else cur.get("usd_to_rub"),
            "models": dict(cur.get("models") or {}),
        }
        if req.models:
            patch["models"].update(req.models)
        saved = await pctx.db.set_pricing_config(patch)
        return {"ok": True, "pricing": saved}

    # ---- v8.8 / v9.1: Examiner-First Evolution Scoring, AI Lab Polygon & Trend Snapshots ----

    async def _split_latest_evals() -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        runs = await pctx.db.list_eval_runs(limit=30)
        det_run = next((r for r in runs if str(r.get("mode") or "") == "deterministic"), None)
        poly_run = next((r for r in runs if str(r.get("mode") or "") in ("polygon", "live")), None)
        return det_run, poly_run

    @router.get("/evolution")
    async def telemetry_evolution(
        chat_id: Optional[int] = None,
        hours: float = 24.0,
    ) -> dict[str, Any]:
        bench = await compute_benchmark_payload(pctx.db, chat_id=chat_id, hours=hours)
        det_eval, poly_eval = await _split_latest_evals()
        reviews = await pctx.db.list_ai_reviews(chat_id=chat_id, limit=1)
        return compute_evolution_payload(
            live_benchmark=bench,
            latest_eval=det_eval,
            latest_polygon_eval=poly_eval,
            latest_review=(reviews[0] if reviews else None),
        )

    @router.get("/polygon")
    async def telemetry_polygon() -> dict[str, Any]:
        meta = polygon_summary_metadata()
        _, poly_eval = await _split_latest_evals()
        meta["latest_run"] = poly_eval
        return meta

    @router.post("/polygon/verdict", dependencies=[Depends(verify_same_origin)])
    async def telemetry_polygon_verdict(req: PolygonVerdictReq) -> dict[str, Any]:
        run = await record_polygon_verdict(
            pctx.db,
            case_results=req.cases,
            summary=req.summary,
            bot_version=req.bot_version,
            examiner=req.examiner,
            total_ms=req.total_ms,
            total_tokens=req.total_tokens,
            total_cost_rub=req.total_cost_rub,
            drop_snapshot=req.drop_snapshot,
        )
        return {"ok": True, "run": run}

    @router.get("/snapshots")
    async def telemetry_snapshots(
        chat_id: Optional[int] = None,
        hours: float = 168.0,
        limit: int = 240,
    ) -> dict[str, Any]:
        cid = int(chat_id or 0)
        snaps = await pctx.db.list_benchmark_snapshots(chat_id=cid, hours=hours, limit=limit)
        if not snaps and cid != 0:
            snaps = await pctx.db.list_benchmark_snapshots(chat_id=0, hours=hours, limit=limit)
        # Drop zero-turn bug artifacts when genuine traffic snapshots exist (always keeping AI review markers)
        if any(int(s.get("turns_count") or 0) > 0 for s in snaps):
            snaps = [
                s for s in snaps
                if int(s.get("turns_count") or 0) > 0 or str(s.get("note") or "").startswith("ai_review#")
            ]
        reviews = await pctx.db.list_ai_reviews(chat_id=chat_id, limit=40)
        det_eval, poly_eval = await _split_latest_evals()
        bench = await compute_benchmark_payload(pctx.db, chat_id=(None if cid == 0 else cid), hours=24.0)
        evolution = compute_evolution_payload(
            live_benchmark=bench,
            latest_eval=det_eval,
            latest_polygon_eval=poly_eval,
            latest_review=(reviews[0] if reviews else None),
        )
        return {
            "chat_id": cid,
            "count": len(snaps),
            "snapshots": snaps,
            "evolution": evolution,
            "ai_reviews_points": [
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "overall_score": r["overall_score"],
                    "auto_index": r.get("auto_index_at_review"),
                    "bot_version": r.get("bot_version") or "",
                }
                for r in reversed(reviews)
            ],
        }

    @router.post("/snapshots", dependencies=[Depends(verify_same_origin)])
    async def telemetry_create_snapshot(req: SnapshotCreateReq) -> dict[str, Any]:
        res = await take_benchmark_snapshot(
            pctx.db,
            chat_id=req.chat_id,
            window_hours=req.hours,
            note=req.note or "manual",
        )
        return {"ok": True, "snapshot": res}

    # ---- v8.8: «Экзамен Славика» (Scenario Benchmark Suite) ----

    @router.get("/evals")
    async def telemetry_evals_list(limit: int = 20) -> dict[str, Any]:
        runs = await pctx.db.list_eval_runs(limit=limit)
        diff = None
        if len(runs) >= 2:
            cur_r, prev_r = runs[0], runs[1]
            cat_diff: dict[str, float] = {}
            c_cur = cur_r.get("category_scores") or {}
            c_prev = prev_r.get("category_scores") or {}
            for k in set(c_cur.keys()) | set(c_prev.keys()):
                s1 = float((c_cur.get(k) or {}).get("score") or 0.0)
                s0 = float((c_prev.get(k) or {}).get("score") or 0.0)
                cat_diff[k] = round(s1 - s0, 1)
            diff = {
                "current_id": cur_r["id"],
                "prev_id": prev_r["id"],
                "current_version": cur_r.get("bot_version"),
                "prev_version": prev_r.get("bot_version"),
                "overall_delta": round(float(cur_r.get("overall_score") or 0) - float(prev_r.get("overall_score") or 0), 1),
                "category_deltas": cat_diff,
            }
        return {"count": len(runs), "runs": runs, "latest_diff": diff}

    @router.get("/evals/{run_id}")
    async def telemetry_eval_detail(run_id: int) -> dict[str, Any]:
        run = await pctx.db.get_eval_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Eval run not found")
        return run

    @router.post("/evals/run", dependencies=[Depends(verify_same_origin)])
    async def telemetry_eval_run(req: EvalRunReq) -> dict[str, Any]:
        mode = "live" if (req.mode or "").strip().lower() == "live" else "deterministic"
        res = await run_slavik_exam(
            db=pctx.db,
            llm=pctx.llm if mode == "live" else None,
            mode=mode,
            model=req.model,
            persist=True,
        )
        return {"ok": True, "run": res}

    # ---- v8.8: Antigravity Qualitative AI Reviewer Closed Loop ----

    @router.get("/reviews/status")
    async def telemetry_reviewer_status(chat_id: Optional[int] = None) -> dict[str, Any]:
        return await pctx.db.get_ai_reviewer_status(chat_id=chat_id)

    @router.post("/reviews/config", dependencies=[Depends(verify_same_origin)])
    async def telemetry_reviewer_config(req: ReviewerConfigReq) -> dict[str, Any]:
        if req.threshold_turns is not None:
            v = max(5, min(500, int(req.threshold_turns)))
            await pctx.db.set_setting("ai_review_threshold_turns", str(v))
        if req.threshold_anomalies is not None:
            v = max(1, min(100, int(req.threshold_anomalies)))
            await pctx.db.set_setting("ai_review_threshold_anomalies", str(v))
        if req.dm_enabled is not None:
            await pctx.db.set_setting("ai_review_dm_enabled", "1" if req.dm_enabled else "0")
        return {"ok": True, "status": await pctx.db.get_ai_reviewer_status()}

    @router.get("/review-pack")
    async def telemetry_review_pack(
        chat_id: Optional[int] = None,
        format: str = "json",
        limit_anomalies: int = 20,
        limit_sample: int = 10,
        include_all_recent: bool = False,
    ) -> Any:
        pack = await build_review_pack(
            pctx.db,
            chat_id=chat_id,
            limit_anomalies=limit_anomalies,
            limit_sample=limit_sample,
            include_all_recent=include_all_recent,
        )
        if str(format or "json").strip().lower() in ("md", "markdown"):
            return PlainTextResponse(format_review_pack_markdown(pack), media_type="text/markdown; charset=utf-8")
        return pack

    @router.get("/reviews")
    async def telemetry_reviews_list(
        chat_id: Optional[int] = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        items = await pctx.db.list_ai_reviews(chat_id=chat_id, limit=limit)
        status = await pctx.db.get_ai_reviewer_status(chat_id=chat_id)
        return {"count": len(items), "reviews": items, "status": status}

    @router.post("/reviews", dependencies=[Depends(verify_same_origin)])
    async def telemetry_reviews_submit(req: AIReviewSubmitReq) -> dict[str, Any]:
        st = await pctx.db.get_ai_reviewer_status(chat_id=req.chat_id or None)
        bench = await compute_benchmark_payload(pctx.db, chat_id=req.chat_id or None, hours=24.0)
        to_tid = int(req.to_trace_id or st.get("latest_trace_id") or 0)
        from_tid = int(req.from_trace_id or st.get("watermark_trace_id") or 0)
        turns_rev = int(req.turns_reviewed or st.get("unreviewed_turns") or 0)
        anom_rev = int(req.anomalies_reviewed or st.get("unreviewed_anomalies") or 0)
        auto_idx = req.auto_index_at_review if req.auto_index_at_review is not None else bench.get("overall_index")

        rev_id = await pctx.db.save_ai_review(
            chat_id=int(req.chat_id or 0),
            reviewer=req.reviewer or "antigravity",
            bot_version=req.bot_version or get_bot_version(),
            from_trace_id=from_tid,
            to_trace_id=to_tid,
            turns_reviewed=turns_rev,
            anomalies_reviewed=anom_rev,
            overall_score=req.overall_score,
            auto_index_at_review=auto_idx,
            scores=req.scores,
            summary=req.summary,
            findings=req.findings,
            action_items=req.action_items,
        )
        # Also drop a benchmark snapshot stamped with this Antigravity AI score so the trend chart overlays it immediately!
        await take_benchmark_snapshot(
            pctx.db,
            chat_id=req.chat_id or None,
            window_hours=24.0,
            note=f"ai_review#{rev_id}",
            ai_review_score=float(req.overall_score),
        )
        review = await pctx.db.get_ai_review(rev_id)
        return {"ok": True, "review": review, "status": await pctx.db.get_ai_reviewer_status(chat_id=req.chat_id or None)}

    @router.patch("/reviews/{review_id}/action/{item_id}", dependencies=[Depends(verify_same_origin)])
    async def telemetry_review_action_update(
        review_id: int,
        item_id: str,
        req: ActionItemStatusReq,
    ) -> dict[str, Any]:
        updated = await pctx.db.update_ai_review_action_status(review_id, item_id, req.status)
        if not updated:
            raise HTTPException(status_code=404, detail="Review or action item not found")
        return {"ok": True, "review": updated}

    return router
