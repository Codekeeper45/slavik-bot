"""Chat World, L2 Situations, L3 Culture Card & Visual Entities router (/api/v2/chats/{c}/world*)."""
from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...memory_engine import AuthorityTier, MemoryEngine
from ...ref_engine import RefEngine
from ..deps import PanelContext


class SituationCreateReq(BaseModel):
    title: str
    statement: str
    cues: list[str] = []
    participants: list[int] = []
    salience: int = 7
    pinned: bool = False
    source_msg_id: int = 0


class CultureAddReq(BaseModel):
    statement: str
    cues: list[str] = []
    pinned: bool = False
    source_msg_id: int = 0


class VisualEntityReq(BaseModel):
    slug: str
    name: str
    aliases: str = ""
    namespace: str = "community_oc"  # community_oc | public_canon | real_person
    anchor_media_ids: list[int] = []
    must_have: str = ""
    not_to_confuse_with: str = ""
    canon_source_url: str = ""


def _engines(pctx: PanelContext) -> tuple[MemoryEngine, RefEngine]:
    eng = pctx.memory_engine or getattr(pctx.bot, "memory_engine", None)
    if eng is None:
        eng = MemoryEngine(pctx.db)
        pctx.memory_engine = eng
    ref = pctx.ref_engine or getattr(pctx.bot, "ref_engine", None)
    if ref is None:
        ref = RefEngine(pctx.db, pctx.llm, eng)
        pctx.ref_engine = ref
    return eng, ref


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(tags=["world"])

    @router.get("/chats/{chat_id}/world")
    async def get_chat_world(chat_id: int) -> dict[str, Any]:
        eng, ref = _engines(pctx)
        await eng.ensure_schema()
        cid = int(chat_id)

        cur_c = await pctx.db.ro_conn.execute(
            """SELECT * FROM memory_items
               WHERE scope_chat_id = ? AND family = 'culture' AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
               ORDER BY pinned DESC, id ASC""",
            (cid,),
        )
        culture = [dict(r) for r in await cur_c.fetchall()]

        cur_s = await pctx.db.ro_conn.execute(
            """SELECT m.*, s.title, s.stage, s.heat, s.last_obs_at, s.last_use_at
               FROM memory_items m
               JOIN situation_details s ON s.item_version_id = m.id
               WHERE m.scope_chat_id = ? AND m.family = 'situation' AND m.status NOT IN ('erased', 'quarantined', 'superseded')
               ORDER BY CASE s.stage WHEN 'active' THEN 0 WHEN 'cooling' THEN 1 ELSE 2 END, s.heat DESC, m.id DESC
               LIMIT 60""",
            (cid,),
        )
        situations = [dict(r) for r in await cur_s.fetchall()]

        cur_o = await pctx.db.ro_conn.execute(
            """SELECT * FROM memory_items
               WHERE scope_chat_id = ? AND kind = 'open_loop' AND status = 'active'
               ORDER BY authored_at DESC LIMIT 30""",
            (cid,),
        )
        open_loops = [dict(r) for r in await cur_o.fetchall()]

        cur_sn = await pctx.db.ro_conn.execute("SELECT * FROM memory_snapshots WHERE chat_id = ?", (cid,))
        sn_row = await cur_sn.fetchone()
        snapshot = dict(sn_row) if sn_row else None
        if snapshot:
            try:
                snapshot["included_ids"] = json.loads(snapshot.get("included_ids") or "[]")
            except Exception:
                snapshot["included_ids"] = []

        summary = await pctx.db.get_summary(cid) or {}
        visual_entities = await ref.list_visual_entities(cid)
        return {
            "chat_id": cid,
            "culture": culture,
            "situations": situations,
            "open_loops": open_loops,
            "snapshot": snapshot,
            "rolling_summary": summary.get("rolling_summary") or "",
            "daily_pulse": summary.get("daily_pulse") or "",
            "visual_entities": visual_entities,
        }

    @router.post("/chats/{chat_id}/situations")
    async def create_situation(chat_id: int, req: SituationCreateReq) -> dict[str, Any]:
        eng, _ = _engines(pctx)
        if not req.title.strip() or not req.statement.strip():
            raise HTTPException(status_code=400, detail="title and statement required")
        res = await eng.upsert_memory_item(
            chat_id=int(chat_id),
            family="situation",
            kind="situation",
            title=req.title.strip(),
            statement=req.statement.strip(),
            associative_cues=req.cues,
            mentioned_user_ids=req.participants,
            speaker_user_id=int(pctx.settings.owner_id or 0),
            provenance="admin_policy",
            authority_tier=int(AuthorityTier.ADMIN_POLICY),
            salience=req.salience,
            pinned=req.pinned,
            source_msg_id=req.source_msg_id,
        )
        snap = await eng.publish_world_snapshot(int(chat_id), force=True)
        return {"ok": True, "item": res, "snapshot": snap}

    @router.post("/chats/{chat_id}/culture")
    async def add_culture_item(chat_id: int, req: CultureAddReq) -> dict[str, Any]:
        eng, _ = _engines(pctx)
        if not req.statement.strip():
            raise HTTPException(status_code=400, detail="statement required")
        res = await eng.upsert_memory_item(
            chat_id=int(chat_id),
            family="culture",
            kind="culture",
            statement=req.statement.strip(),
            associative_cues=req.cues,
            speaker_user_id=int(pctx.settings.owner_id or 0),
            provenance="admin_policy",
            authority_tier=int(AuthorityTier.ADMIN_POLICY),
            pinned=req.pinned,
            source_msg_id=req.source_msg_id,
        )
        snap = await eng.publish_world_snapshot(int(chat_id), force=True)
        return {"ok": True, "item": res, "snapshot": snap}

    @router.post("/chats/{chat_id}/culture/publish")
    async def publish_world(chat_id: int) -> dict[str, Any]:
        eng, _ = _engines(pctx)
        return await eng.publish_world_snapshot(int(chat_id), force=True)

    @router.post("/chats/{chat_id}/visual-entities")
    async def upsert_visual_entity(chat_id: int, req: VisualEntityReq) -> dict[str, Any]:
        _, ref = _engines(pctx)
        return await ref.upsert_visual_entity(
            chat_id=int(chat_id),
            slug=req.slug,
            name=req.name,
            aliases=req.aliases,
            namespace=req.namespace,
            anchor_media_ids=req.anchor_media_ids,
            must_have=req.must_have,
            not_to_confuse_with=req.not_to_confuse_with,
            canon_source_url=req.canon_source_url,
        )

    @router.delete("/chats/{chat_id}/visual-entities/{slug}")
    async def delete_visual_entity(chat_id: int, slug: str) -> dict[str, Any]:
        _, ref = _engines(pctx)
        await ref.delete_visual_entity(int(chat_id), slug)
        return {"ok": True}

    return router
