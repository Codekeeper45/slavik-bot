"""Forensic Observability, Cost Metering, Benchmark Trends, Exams & AI Reviewer router (/api/v2/telemetry/*)."""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from ...benchmark_suite import run_slavik_exam
from ...evolution_scoring import compute_evolution_payload
from ...omni_polygon import polygon_summary_metadata, record_polygon_verdict
from ...shadow_bench import (
    ShadowJobManager,
    catalog_summary,
    compute_regression_matrix,
    delete_shadow_branch,
    gc_expired_shadow_branches,
    list_shadow_branches,
    shadow_branches_root,
)
from ...telemetry import get_bot_version, get_telemetry
from ...telemetry_analytics import (
    build_review_pack,
    compute_benchmark_payload,
    format_review_pack_markdown,
    jsonl_storage_stats,
    take_benchmark_snapshot,
)
from ..deps import PanelContext, verify_same_origin


class SceneGrade(BaseModel):
    scores: dict[str,float]
    evidence: str = Field(min_length=1,max_length=4000)
    confidence: str = Field(max_length=80)
    alternative: str = Field(default="",max_length=2000)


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
    reviewed_ids: list[int] = Field(default_factory=list)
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


class ShadowArtifactForwardReq(BaseModel):
    filename: str
    chat_id: int
    caption: str = ""
    as_document: bool = False


class PolygonVerdictReq(BaseModel):
    cases: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    bot_version: str = ""
    examiner: str = "antigravity"
    total_ms: int = 0
    total_tokens: int = 0
    total_cost_rub: float = 0.0
    drop_snapshot: bool = True


class ShadowBenchRunReq(BaseModel):
    suite: str = "smoke"
    media_mode: str = "mock"   # mock | real
    replay_mode: str = "case"  # case | both | at_msg_id | at_tip
    tool_group: str = ""
    chat_id: Optional[int] = None
    case_ids: Optional[list[str]] = None
    max_cases: Optional[int] = None


class ShadowExaminerOverlayReq(BaseModel):
    cases: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    examiner: str = "antigravity"


def split_decision_scores(row: dict[str, Any]) -> dict[str, Any]:
    """Decision-1 v2 asks three questions at once. Their scores sit in `meta`; private chats and rows written
    before v2 have none, and then every field is `None` instead of a made-up zero."""
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    if row.get("subsystem") != "context_ai" or "interject_score" not in meta:
        return {"addressed": None, "other_1on1": None, "reply_score": None, "veto": None, "brake": None}
    veto = "other_1on1" if meta.get("other_veto") else "reply_to_other" if meta.get("addressed_reply_other_veto") else ""
    return {
        "addressed": meta.get("addressed_score"),
        "other_1on1": meta.get("other_score"),
        "reply_score": meta.get("interject_score"),
        "veto": veto,
        "brake": {
            "active": bool(meta.get("interject_in_cooldown")),
            "cooldown_sec": int(meta.get("eff_interject_cd") or meta.get("cooldown_sec") or 0),
            "ignored_in_row": int(meta.get("consecutive_ignored") or 0),
        },
    }


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(prefix="/telemetry", tags=["telemetry"])
    data_dir = Path(pctx.settings.db_path).parent if getattr(pctx, "settings", None) and getattr(pctx.settings, "db_path", None) else Path("data")
    shadow_jobs = ShadowJobManager(data_dir)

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
        if tids and pctx.db.ro_conn is not None:
            ph = ",".join("?" for _ in tids)
            cur = await pctx.db.ro_conn.execute(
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

    from ... import scenes

    @router.get("/scene")
    async def inspect_scene(ref: str, chat_id: int = 0, before: int = 30, after: int = 15):
        result = await scenes.scene(pctx.db,ref,chat_id,before,after)
        if not result:
            raise HTTPException(404, "Для этого сообщения нет сохранённого хода")
        return result

    @router.get("/compare")
    async def compare_versions(chat_id: int = 0, since: float = 0):
        return await scenes.compare(pctx.db,chat_id,since)

    @router.get("/export")
    async def export_page(chat_id: int = 0, after: int = 0, through: Optional[int] = None,
                          limit: int = 100, version: str = "", category: str = "",
                          since: float = 0, until: float = 0, pending: bool = True):
        return await scenes.page(pctx.db,chat_id=chat_id,after=after,through=through,limit=limit,
                                 version=version,category=category,since=since,until=until,pending=pending)

    @router.post("/scene/{tid}/grade")
    async def grade(tid: str, req: SceneGrade):
        from ...flight import clean
        db = pctx.db
        if not req.scores or any(not 0<=x<=10 for x in req.scores.values()):
            raise HTTPException(422,"Оценки от 0 до 10")
        async with db._write_lock:
            r=await db.conn.execute("""INSERT INTO scene_evaluations(turn_id,ts,scores,evidence,confidence,alternative)
                SELECT turn_id,?,?,?,?,? FROM turn_traces WHERE turn_id=? AND chat_id<0 LIMIT 1""",
                (time.time(),json.dumps(req.scores),clean(req.evidence),clean(req.confidence),clean(req.alternative),tid))
            await db.conn.commit()
            if not r.rowcount:
                raise HTTPException(404,"Нужен ход из группы")
        return {"saved":True}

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
        if trace is None and ref_clean.isdigit() and pctx.db.ro_conn is not None:
            cur = await pctx.db.ro_conn.execute("SELECT * FROM turn_traces WHERE id = ?", (int(ref_clean),))
            row = await cur.fetchone()
            if row is not None:
                trace = pctx.db._hydrate_turn_trace_row(row)

        tid = str((trace or {}).get("turn_id") or ref_clean)
        decisions: list[dict[str, Any]] = []
        feedback: list[dict[str, Any]] = []
        usage_rows: list[dict[str, Any]] = []
        if pctx.db.ro_conn is not None:
            if trace is not None and trace.get("chat_id") and trace.get("trigger_msg_id"):
                cur_d = await pctx.db.ro_conn.execute(
                    """SELECT * FROM decision_log
                       WHERE turn_id = ? OR (chat_id = ? AND msg_id = ?)
                       ORDER BY ts ASC LIMIT 30""",
                    (tid, int(trace["chat_id"]), int(trace["trigger_msg_id"])),
                )
            else:
                cur_d = await pctx.db.ro_conn.execute(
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
            cur_u = await pctx.db.ro_conn.execute(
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
        titles = {int(c["chat_id"]): str(c.get("title") or "") for c in await pctx.db.list_chats()}
        for r in rows:
            r.update(split_decision_scores(r), chat_title=titles.get(int(r.get("chat_id") or 0), ""))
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

    # ---- v8.8: Model/Subsystem Usage & Cost Analytics (Psikom-style histogram + editable pricing) ----

    @router.get("/usage")
    async def telemetry_usage(
        chat_id: Optional[int] = None,
        hours: float = 24.0,
    ) -> dict[str, Any]:
        return await pctx.db.get_model_usage_analytics(chat_id=chat_id, hours=hours)

    @router.post("/pricing")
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

    # ---- v8.8 / v9.1: Examiner-First Evolution Scoring, Omni AI Polygon & Trend Snapshots ----

    async def _split_latest_evals() -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        runs = await pctx.db.list_eval_runs(limit=30)
        det_run = next((r for r in runs if str(r.get("mode") or "") == "deterministic"), None)
        poly_run = next((r for r in runs if str(r.get("mode") or "") in ("shadow_bench", "polygon", "live")), None)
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

    @router.post("/polygon/verdict")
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

    @router.post("/snapshots")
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

    @router.post("/evals/run")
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

    # ---- v9.3: Shadow Branch Multi-Chat Benchmark, Regression Matrix & 24h Branch GC ----

    @router.get("/shadow/catalog")
    async def telemetry_shadow_catalog() -> dict[str, Any]:
        return catalog_summary()

    @router.post("/shadow/run")
    async def telemetry_shadow_run(req: ShadowBenchRunReq) -> dict[str, Any]:
        try:
            job = await shadow_jobs.start_job(
                suite=req.suite,
                media_mode=req.media_mode,
                replay_mode=req.replay_mode,
                tool_group=req.tool_group,
                chat_id=req.chat_id,
                case_ids=req.case_ids,
                max_cases=req.max_cases,
            )
            return {"ok": True, "job": job}
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @router.get("/shadow/jobs")
    async def telemetry_shadow_jobs() -> dict[str, Any]:
        jobs = shadow_jobs.list_jobs()
        return {"active": shadow_jobs.has_active_job(), "count": len(jobs), "jobs": jobs}

    @router.post("/shadow/jobs/{job_id}/cancel")
    async def telemetry_shadow_job_cancel(job_id: str) -> dict[str, Any]:
        res = await shadow_jobs.cancel_job(job_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error") or "Job not found")
        return res

    @router.get("/shadow/branches")
    async def telemetry_shadow_branches() -> dict[str, Any]:
        items = await asyncio.to_thread(list_shadow_branches, data_dir)
        return {"count": len(items), "branches": items}

    @router.delete("/shadow/branches/{branch_id}")
    async def telemetry_shadow_branch_delete(branch_id: str) -> dict[str, Any]:
        res = await asyncio.to_thread(delete_shadow_branch, data_dir, branch_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error") or "Branch not found")
        return res

    @router.post("/shadow/branches/gc")
    async def telemetry_shadow_branches_gc(force_all: bool = False) -> dict[str, Any]:
        res = await asyncio.to_thread(gc_expired_shadow_branches, data_dir, force_all=bool(force_all))
        return {"ok": True, **res}

    @router.get("/shadow/branches/{branch_id}/report")
    async def telemetry_shadow_branch_report(branch_id: str) -> dict[str, Any]:
        root = shadow_branches_root(data_dir).resolve()
        rp = (root / branch_id / "report.json").resolve()
        if root not in rp.parents or not rp.exists():
            raise HTTPException(status_code=404, detail="Shadow branch report not found")
        return json.loads(rp.read_text(encoding="utf-8"))

    @router.get("/shadow/branches/{branch_id}/examiner-pack")
    async def telemetry_shadow_branch_pack(branch_id: str) -> PlainTextResponse:
        root = shadow_branches_root(data_dir).resolve()
        pp = (root / branch_id / "examiner_pack.md").resolve()
        if root not in pp.parents or not pp.exists():
            raise HTTPException(status_code=404, detail="Examiner pack not found")
        return PlainTextResponse(pp.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")

    @router.get("/shadow/branches/{branch_id}/artifact/{filename}")
    async def telemetry_shadow_branch_artifact(branch_id: str, filename: str) -> FileResponse:
        root = shadow_branches_root(data_dir).resolve()
        art_dir = (root / branch_id / "artifacts").resolve()
        target = (art_dir / filename).resolve()
        if root not in art_dir.parents or art_dir not in target.parents or not target.is_file():
            raise HTTPException(status_code=404, detail="Artifact not found")
        resp = FileResponse(str(target), filename=target.name)
        resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; sandbox"
        return resp

    @router.post("/shadow/branches/{branch_id}/forward")
    async def telemetry_shadow_branch_forward(branch_id: str, req: ShadowArtifactForwardReq) -> dict[str, Any]:
        """Forward a rendered shadow artifact (video/image/file) to a Telegram chat via the active bot session."""
        import io as _io
        from telethon.tl.types import DocumentAttributeVideo
        from ...video_studio import VIDEO_EXTS, prepare_telegram_video

        bot = pctx.bot
        if not bot or not getattr(bot, "client", None) or not getattr(bot, "authorized", False):
            raise HTTPException(status_code=503, detail="Telegram client is not connected")
        root = shadow_branches_root(data_dir).resolve()
        art_dir = (root / branch_id / "artifacts").resolve()
        target = (art_dir / req.filename).resolve()
        if root not in art_dir.parents or art_dir not in target.parents or not target.is_file():
            raise HTTPException(status_code=404, detail="Artifact not found")

        cap = str(req.caption or "").strip()[:1000] or None
        send_kw: dict[str, Any] = {"caption": cap, "allow_tg_links": True}
        if target.suffix.lower() in VIDEO_EXTS:
            prep = await prepare_telegram_video(target, as_document=bool(req.as_document), filename=target.name)
            if not prep.get("ok"):
                raise HTTPException(status_code=500, detail=prep.get("error") or "Video preparation failed")
            bio = _io.BytesIO(prep["data"])
            bio.name = str(prep.get("filename") or target.name)
            send_kw["thumb"] = prep.get("thumb") or None
            if req.as_document:
                send_kw["force_document"] = True
                send_kw["action"] = "document"
            else:
                send_kw["supports_streaming"] = True
                send_kw["action"] = "video"
                send_kw["attributes"] = [
                    DocumentAttributeVideo(
                        duration=int(prep.get("duration") or 1),
                        w=int(prep.get("width") or 640),
                        h=int(prep.get("height") or 360),
                        supports_streaming=True,
                    )
                ]
        else:
            bio = _io.BytesIO(await asyncio.to_thread(target.read_bytes))
            bio.name = target.name
            send_kw["force_document"] = bool(req.as_document)
            send_kw["action"] = "document" if req.as_document else "photo"

        sent_id = await bot.sender.send_file_safe(bot.client, int(req.chat_id), bio, **send_kw)
        return {"ok": bool(sent_id), "msg_id": int(sent_id or 0), "chat_id": int(req.chat_id), "filename": bio.name}

    @router.get("/shadow/matrix/{run_id}")
    async def telemetry_shadow_matrix(run_id: int, baseline_id: Optional[int] = None) -> dict[str, Any]:
        cur = await pctx.db.get_eval_run(int(run_id))
        if not cur:
            raise HTTPException(status_code=404, detail="Eval run not found")
        base = None
        if baseline_id:
            base = await pctx.db.get_eval_run(int(baseline_id))
        else:
            runs = await pctx.db.list_eval_runs(limit=40)
            cur_suite = str((cur.get("meta") or {}).get("suite") or "")
            cand = next(
                (
                    r for r in runs
                    if int(r["id"]) < int(cur["id"])
                    and str(r.get("mode") or "") == str(cur.get("mode") or "")
                    and (not cur_suite or str((r.get("meta") or {}).get("suite") or "") == cur_suite)
                ),
                None,
            ) or next(
                (r for r in runs if int(r["id"]) < int(cur["id"]) and str(r.get("mode") or "") == str(cur.get("mode") or "")),
                None,
            )
            if cand:
                base = await pctx.db.get_eval_run(int(cand["id"]))
        return compute_regression_matrix(cur, base)

    @router.post("/shadow/runs/{run_id}/examiner")
    async def telemetry_shadow_examiner_overlay(run_id: int, req: ShadowExaminerOverlayReq) -> dict[str, Any]:
        updated = await pctx.db.update_eval_run_examiner_overlay(
            int(run_id),
            case_overrides=req.cases,
            summary=req.summary,
            examiner=req.examiner,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Eval run not found")
        await take_benchmark_snapshot(pctx.db, chat_id=None, window_hours=24.0, note=f"shadow_examiner#{run_id}")
        return {"ok": True, "run": updated}

    # ---- v8.8: Antigravity Qualitative AI Reviewer Closed Loop ----

    @router.get("/reviews/status")
    async def telemetry_reviewer_status(chat_id: Optional[int] = None) -> dict[str, Any]:
        return await pctx.db.get_ai_reviewer_status(chat_id=chat_id)

    @router.post("/reviews/config")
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

    @router.post("/reviews")
    async def telemetry_reviews_submit(req: AIReviewSubmitReq) -> dict[str, Any]:
        bench = await compute_benchmark_payload(pctx.db, chat_id=req.chat_id or None, hours=24.0)
        to_tid = int(req.to_trace_id or 0)
        from_tid = int(req.from_trace_id or 0)
        turns_rev = int(req.turns_reviewed or 0)
        anom_rev = int(req.anomalies_reviewed or 0)
        auto_idx = req.auto_index_at_review if req.auto_index_at_review is not None else bench.get("overall_index")

        rev_id = await pctx.db.save_ai_review(
            chat_id=int(req.chat_id or 0),
            reviewer=req.reviewer or "antigravity",
            bot_version=req.bot_version or get_bot_version(),
            reviewed_ids=req.reviewed_ids,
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

    @router.get("/runtime-health")
    async def telemetry_runtime_health() -> dict[str, Any]:
        """Live health of SandboxWarmPool, disk, SQLite WAL/locks, active games, and Toster Archive."""
        import shutil as _shutil
        from contextlib import closing
        sbx_stats: dict[str, Any] = {}
        sbx_obj = getattr(getattr(pctx, "bot", None), "sandbox", None)
        if sbx_obj is not None and hasattr(sbx_obj, "stats"):
            try:
                sbx_stats = sbx_obj.stats()
            except Exception:
                sbx_stats = {}
        disk_info: dict[str, Any] = {}
        try:
            du = _shutil.disk_usage(str(data_dir))
            disk_info = {
                "total_gb": round(du.total / (1024 ** 3), 2),
                "free_gb": round(du.free / (1024 ** 3), 2),
                "used_pct": round(100.0 * (du.total - du.free) / max(1, du.total), 1),
            }
        except Exception:
            pass
        branches = await asyncio.to_thread(list_shadow_branches, data_dir)
        sb_mb = round(sum(float(b.get("size_mb") or 0.0) for b in branches), 1)

        # SQLite & live runtime telemetry
        db_p = Path(pctx.settings.db_path)
        wal_p = Path(f"{db_p}-wal")
        sqlite_info = {
            "db_mb": round(db_p.stat().st_size / (1024 * 1024), 2) if db_p.is_file() else 0.0,
            "wal_mb": round(wal_p.stat().st_size / (1024 * 1024), 2) if wal_p.is_file() else 0.0,
            "write_lock_locked": bool(getattr(pctx.db, "_write_lock", None) and pctx.db._write_lock.locked()),
            "ro_conn_active": bool(getattr(pctx.db, "_ro_conn", None) is not None),
        }
        bot_obj = getattr(pctx, "bot", None)
        active_games = await pctx.db.list_active_games() if hasattr(pctx.db, "list_active_games") else []
        timers_map = getattr(getattr(bot_obj, "games", None), "_night_timers", {}) or {}
        runtime_info = {
            "active_turns_count": int(getattr(bot_obj, "_active_turns_count", 0) or 0),
            "bg_tasks_count": len(getattr(bot_obj, "_bg_tasks", set()) or ()),
            "active_games_count": len(active_games),
            "active_night_timers": sum(1 for t in timers_map.values() if not t.done()),
        }

        def _probe_toster_archive() -> dict[str, Any]:
            ta_path = str(getattr(pctx.settings, "toster_archive_db", "") or "").strip()
            allowed_raw = str(getattr(pctx.settings, "toster_archive_chats", "") or "").strip()
            out_ta: dict[str, Any] = {
                "configured": bool(ta_path),
                "available": False,
                "allowed_chats": allowed_raw,
                "videos_in_archive": 0,
                "videos_known": 0,
                "vectors_loaded": 0,
            }
            if not ta_path:
                return out_ta
            try:
                from ...tool_domains.toster_archive import TosterArchive
                arch = TosterArchive.get(ta_path)
                if not arch.available():
                    return out_ta
                out_ta["available"] = True
                out_ta["vectors_loaded"] = int(len(getattr(arch, "_p_ids", ())))
                with closing(arch._conn()) as conn_ta:
                    vids = arch._videos(conn_ta)
                    cov = arch._coverage(vids)
                    out_ta["videos_in_archive"] = int(cov.get("videos_in_archive") or 0)
                    out_ta["videos_known"] = int(cov.get("videos_known") or 0)
            except Exception as e_ta:
                out_ta["error"] = str(e_ta)[:120]
            return out_ta

        toster_info = await asyncio.to_thread(_probe_toster_archive)
        return {
            "ok": True,
            "sandbox": sbx_stats,
            "disk": disk_info,
            "sqlite": sqlite_info,
            "runtime": runtime_info,
            "toster_archive": toster_info,
            "shadow_branches_count": len(branches),
            "shadow_branches_mb": sb_mb,
        }

    @router.post("/traces/{turn_id}/promote-case")
    async def telemetry_promote_trace_to_case(turn_id: str) -> dict[str, Any]:
        """v9.6 1-Click Promote Trace -> Shadow Bench Case draft JSON."""
        tr = await pctx.db.get_turn_trace_by_turn_id(turn_id)
        if not tr:
            raise HTTPException(status_code=404, detail="Turn trace not found")
        cid = int(tr.get("chat_id") or 0)
        mid = int(tr.get("trigger_msg_id") or 0)
        chat_row = await pctx.db.get_chat(cid) if cid else None
        if cid > 0:
            raise HTTPException(403,"Личные сообщения не включаются в кейсы")
        msg_row = await pctx.db.get_message_by_id(cid, mid) if (cid and mid) else None
        steps = [s for s in (tr.get("steps") or []) if isinstance(s, dict) and s.get("tool") not in ("final_answer", "")]
        used_tools = list(dict.fromkeys(str(s["tool"]) for s in steps))
        slug = re.sub(r"[^a-z0-9_]+", "_", f"promoted_t{tr.get('id', 0)}_{turn_id[:6]}".lower()).strip("_")
        draft = {
            "case_id": slug,
            "tier": "A",
            "tool_group": "general_regression",
            "tags": ["promoted_from_live", "regression"],
            "title": f"Живой трейс #{tr.get('id')} ({str(tr.get('trigger_text') or '')[:55]})",
            "chat_id": cid,
            "chat_title": str((chat_row or {}).get("title") or f"Chat {cid}"),
            "context_mode": "at_msg_id" if mid > 0 else "at_tip",
            "origin_trace_id": int(tr.get("id") or 0),
            "origin_msg_id": mid,
            "reply_to_msg_id": (msg_row or {}).get("reply_to_msg_id"),
            "sender_id": int(tr.get("user_id") or 0),
            "sender_name": str((msg_row or {}).get("sender_name") or "Участник"),
            "is_owner": int(tr.get("user_id") or 0) == int(pctx.settings.owner_id or 0),
            "prompts": [str(tr.get("trigger_text") or "")],
            "checks": {
                "expected_tools_any": used_tools[:4] if used_tools else [],
                "forbid_empty": True,
            },
            "pass_rubric": f"Исправляет проблему живого трейса #{tr.get('id')} (флаги: {', '.join(tr.get('flags') or [])}). Ответ точный, без галлюцинаций и лишних шагов.",
        }
        return {"ok": True, "case_draft": draft}

    @router.patch("/reviews/{review_id}/action/{item_id}")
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
