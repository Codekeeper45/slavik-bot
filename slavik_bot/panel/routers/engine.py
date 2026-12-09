"""Flexible Policy, Jobs, Exports, Backups & Artifacts router (/api/v2/policy/*, /jobs, /exports, /backups)."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...memory_engine import MemoryEngine
from ...memory_engine.dream import run_chat_dream
from ...providers_health import collect_providers_health, invalidate_providers_health_cache
from ..deps import PanelContext


class PolicyPatchReq(BaseModel):
    mode: Optional[str] = None  # legacy | lite | pro | ultra
    patch: Optional[dict[str, Any]] = None


class JobCreateReq(BaseModel):
    chat_id: int = 0
    job_type: str  # migrate_chat | publish_snapshot | defrag_plan | reindex_fts


class ExportReq(BaseModel):
    chat_id: int
    format: str = "json"  # json | markdown


class FederationLinkReq(BaseModel):
    chat_a: int
    chat_b: int
    status: str  # linked | blocked | auto


class CliproxyPasswordReq(BaseModel):
    password: str = ""


def _get_engine(pctx: PanelContext) -> MemoryEngine:
    eng = pctx.memory_engine or getattr(pctx.bot, "memory_engine", None)
    if eng is None:
        eng = MemoryEngine(pctx.db)
        pctx.memory_engine = eng
    return eng


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(tags=["engine"])

    @router.get("/policy/{scope_chat_id}")
    async def get_policy(scope_chat_id: int) -> dict[str, Any]:
        eng = _get_engine(pctx)
        return await eng.get_effective_policy(int(scope_chat_id))

    @router.patch("/policy/{scope_chat_id}")
    async def patch_policy(scope_chat_id: int, req: PolicyPatchReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        try:
            return await eng.set_policy(int(scope_chat_id), mode=req.mode, patch=req.patch)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))

    @router.delete("/policy/{scope_chat_id}")
    async def reset_policy(scope_chat_id: int) -> dict[str, Any]:
        eng = _get_engine(pctx)
        res = await eng.reset_policy(int(scope_chat_id))
        return {"ok": True, **res}

    @router.get("/dreams")
    async def list_dreams(chat_id: Optional[int] = None, limit: int = 20) -> dict[str, Any]:
        eng = _get_engine(pctx)
        logs = await eng.list_dream_logs(chat_id=chat_id, limit=max(1, min(50, int(limit or 20))))
        return {"count": len(logs), "dreams": logs}

    @router.post("/dreams/{chat_id}/run")
    async def trigger_dream(chat_id: int, dry_run: int = 1) -> dict[str, Any]:
        eng = _get_engine(pctx)
        if pctx.llm is None:
            raise HTTPException(status_code=503, detail="LLM client unavailable")
        return await run_chat_dream(pctx.db, eng, pctx.llm, int(chat_id), dry_run=bool(int(dry_run)))

    @router.get("/evolution")
    async def list_self_evolution(chat_id: int = 0, status: str = "all", limit: int = 30) -> dict[str, Any]:
        from ...memory_engine.evolution import list_evolution_entries
        rows = await list_evolution_entries(pctx.db, int(chat_id), include_global=True, status=status, limit=limit)
        return {"count": len(rows), "entries": rows}

    @router.post("/evolution/{evo_id}/archive")
    async def archive_self_evolution(evo_id: int, chat_id: int = 0) -> dict[str, Any]:
        from ...memory_engine.evolution import change_evolution_entry
        return await change_evolution_entry(pctx.db, chat_id=int(chat_id), ref=f"E-{int(evo_id)}", op="archive", is_owner=True)

    @router.post("/evolution/{evo_id}/restore")
    async def restore_self_evolution(evo_id: int, chat_id: int = 0) -> dict[str, Any]:
        from ...memory_engine.evolution import change_evolution_entry
        return await change_evolution_entry(pctx.db, chat_id=int(chat_id), ref=f"E-{int(evo_id)}", op="restore", is_owner=True)

    @router.get("/search-findings")
    async def list_search_findings(chat_id: int, hours: float = 24.0, limit: int = 15) -> dict[str, Any]:
        from ...search_notebook import list_recent_findings
        rows = await list_recent_findings(pctx.db, int(chat_id), max_age_sec=float(hours) * 3600.0, limit=limit)
        return {"count": len(rows), "findings": rows}

    @router.get("/jobs")
    async def list_jobs(limit: int = 30) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        cur = await pctx.db.ro_conn.execute(
            "SELECT * FROM memory_jobs ORDER BY created_at DESC LIMIT ?",
            (max(1, min(100, int(limit))),),
        )
        rows = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["result"] = json.loads(d.pop("result_json", "{}") or "{}")
            except Exception:
                d["result"] = {}
            rows.append(d)
        return {"jobs": rows}

    @router.post("/jobs")
    async def create_job(req: JobCreateReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        return await eng.create_and_run_job(chat_id=int(req.chat_id), job_type=req.job_type)

    @router.delete("/jobs/{job_id}")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        async with pctx.db._write_lock:
            await pctx.db.conn.execute(
                "UPDATE memory_jobs SET status = 'cancelled' WHERE id = ? AND status IN ('queued', 'running')",
                (str(job_id),),
            )
            await pctx.db.conn.commit()
        return {"ok": True, "id": job_id}

    @router.post("/exports")
    async def export_memory(req: ExportReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        return await eng.export_chat_memory(int(req.chat_id), fmt=req.format)

    @router.post("/backups")
    async def create_backup() -> dict[str, Any]:
        eng = _get_engine(pctx)
        bak_dir = pctx.settings.db_path.parent / "backups"
        return await asyncio.to_thread(eng.verified_online_backup, bak_dir)

    @router.get("/chats/{chat_id}/federation")
    async def get_chat_federation(chat_id: int) -> dict[str, Any]:
        eng = _get_engine(pctx)
        return await eng.list_federation_overview(int(chat_id))

    @router.post("/federation/links")
    async def update_federation_link(req: FederationLinkReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        try:
            return await eng.set_federation_link(int(req.chat_a), int(req.chat_b), req.status)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))

    @router.post("/federation/recompute")
    async def recompute_federation() -> dict[str, Any]:
        eng = _get_engine(pctx)
        bot_me = getattr(pctx.bot, "me", None)
        bot_self_id = int(getattr(bot_me, "id", 0) or 0)
        return await eng.recompute_chat_federation(bot_self_id=bot_self_id)

    @router.get("/chats/{chat_id}/artifacts")
    async def list_artifacts(chat_id: int, limit: int = 30) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        cur = await pctx.db.ro_conn.execute(
            "SELECT * FROM artifact_versions WHERE chat_id = ? ORDER BY created_at DESC LIMIT ?",
            (int(chat_id), max(1, min(100, int(limit)))),
        )
        return {"artifacts": [dict(r) for r in await cur.fetchall()]}

    @router.get("/providers/health")
    async def get_providers_health(probe_limits: int = 0, force: int = 0) -> dict[str, Any]:
        """Live health across CliProxy (+ optional account limits), OpenCode Go, OpenRouter, Fish, Google STT & Studio."""
        return await collect_providers_health(
            pctx.settings,
            pctx.db,
            pctx.llm,
            pctx.bot,
            probe_cliproxy_limits=bool(int(probe_limits or 0)),
            force=bool(int(force or 0)),
        )

    @router.post("/providers/cliproxy-password")
    async def set_cliproxy_management_password(req: CliproxyPasswordReq) -> dict[str, Any]:
        """Store or clear CliProxy Management API password in SQLite (never echoed back in any API)."""
        pw = str(req.password or "").strip()[:512]
        await pctx.db.set_setting("cliproxy_management_password", pw)
        invalidate_providers_health_cache()
        env_set = bool(str(getattr(pctx.settings, "cliproxy_management_password", "") or "").strip())
        return {"ok": True, "configured": bool(pw or env_set)}

    return router
