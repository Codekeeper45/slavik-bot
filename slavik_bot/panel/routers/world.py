"""Chat World, L2 Situations, L3 Culture Card & Visual Entities router (/api/v2/chats/{c}/world*)."""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...chat_learner import (
    is_curiosity_inflight,
    is_study_inflight,
    run_chat_curiosity_pass,
    study_chat_domain,
    upsert_chat_domain_passport,
)
from ...knowledge_base import (
    AUTO_DOMAIN_LORE_PREFIX,
    LIVE_STATUS_LORE_PREFIX,
    delete_lore_from_vector_index,
    sync_lore_vector_index,
)
from ...memory_engine import AuthorityTier, MemoryEngine
from ...ref_engine import RefEngine
from ..deps import PanelContext


class KnowledgeStudyReq(BaseModel):
    mode: str = "full"  # full | refresh_live
    run_curiosity: bool = False


class PassportUpdateReq(BaseModel):
    statement: str


class KnowledgeLoreReq(BaseModel):
    slug: str = ""
    title: str
    aliases: str = ""
    content: str
    scope: str = "chat"  # "chat" | "global"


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

    # ---- v13.4 Chat Knowledge Base 2.0 (Passport + Live Status + Local/Auto/Global Lore + Study/Curiosity) ----
    @router.get("/chats/{chat_id}/knowledge")
    async def get_chat_knowledge(chat_id: int) -> dict[str, Any]:
        eng, _ = _engines(pctx)
        await eng.ensure_schema()
        cid = int(chat_id)
        local_scope = f"chat_{cid}"
        live_slug = f"{LIVE_STATUS_LORE_PREFIX}{abs(cid)}"

        cur_p = await pctx.db.ro_conn.execute(
            """SELECT id, slot_key, statement, pinned, version_num, modified_at, authored_at
               FROM memory_items
               WHERE scope_chat_id = ? AND family = 'culture' AND kind = 'domain'
                 AND status = 'active' AND superseded_by_id IS NULL
               ORDER BY pinned DESC, id DESC LIMIT 1""",
            (cid,),
        )
        p_row = await cur_p.fetchone()
        passport = dict(p_row) if p_row else None

        all_lore = await pctx.db.list_lore(raw=True)
        live_status = None
        chat_curated: list[dict[str, Any]] = []
        chat_auto: list[dict[str, Any]] = []
        global_culture: list[dict[str, Any]] = []
        for r in all_lore:
            sl = str(r.get("slug") or "")
            sc = str(r.get("scope") or "global").strip()
            if sl.startswith("self_"):
                continue
            if sc == local_scope:
                if sl == live_slug:
                    live_status = r
                elif sl.startswith(AUTO_DOMAIN_LORE_PREFIX):
                    chat_auto.append(r)
                else:
                    chat_curated.append(r)
            elif sc in ("global", ""):
                global_culture.append(r)

        try:
            study_meta = json.loads(await pctx.db.get_setting(f"chat_study_meta_{cid}", "{}") or "{}")
            if not isinstance(study_meta, dict):
                study_meta = {}
        except Exception:
            study_meta = {}
        try:
            curiosity_meta = json.loads(await pctx.db.get_setting(f"chat_curiosity_meta_{cid}", "{}") or "{}")
            if not isinstance(curiosity_meta, dict):
                curiosity_meta = {}
        except Exception:
            curiosity_meta = {}

        return {
            "chat_id": cid,
            "passport": passport,
            "live_status": live_status,
            "chat_curated_lore": chat_curated,
            "chat_auto_lore": chat_auto,
            "global_culture_lore": global_culture,
            "study_meta": study_meta,
            "curiosity_meta": curiosity_meta,
            "study_inflight": is_study_inflight(cid),
            "curiosity_inflight": is_curiosity_inflight(cid),
        }

    @router.post("/chats/{chat_id}/knowledge/study")
    async def run_chat_study(chat_id: int, req: KnowledgeStudyReq) -> dict[str, Any]:
        eng, _ = _engines(pctx)
        cid = int(chat_id)
        res = await study_chat_domain(
            pctx.db,
            eng,
            pctx.llm,
            cid,
            mode=req.mode,
            tg_client=getattr(pctx.bot, "client", None),
            vec_mem=getattr(pctx.bot, "vec_mem", None),
        )
        cur_res = None
        if req.run_curiosity:
            cur_res = await run_chat_curiosity_pass(
                pctx.db,
                eng,
                pctx.llm,
                cid,
                settings=pctx.settings,
                vec_mem=getattr(pctx.bot, "vec_mem", None),
            )
        return {"ok": bool(res.get("ok")), "study": res, "curiosity": cur_res}

    @router.post("/chats/{chat_id}/knowledge/curiosity")
    async def run_chat_curiosity(chat_id: int) -> dict[str, Any]:
        eng, _ = _engines(pctx)
        return await run_chat_curiosity_pass(
            pctx.db,
            eng,
            pctx.llm,
            int(chat_id),
            settings=pctx.settings,
            vec_mem=getattr(pctx.bot, "vec_mem", None),
        )

    @router.post("/chats/{chat_id}/knowledge/passport")
    async def save_chat_passport(chat_id: int, req: PassportUpdateReq) -> dict[str, Any]:
        eng, _ = _engines(pctx)
        stmt = (req.statement or "").strip()
        if len(stmt) < 15:
            raise HTTPException(status_code=400, detail="Паспорт чата должен быть не короче 15 символов")
        return await upsert_chat_domain_passport(pctx.db, eng, int(chat_id), stmt, reason="panel_passport_edit")

    @router.post("/chats/{chat_id}/knowledge/lore")
    async def save_chat_knowledge_lore(chat_id: int, req: KnowledgeLoreReq) -> dict[str, Any]:
        cid = int(chat_id)
        title = (req.title or "").strip()[:80]
        content = (req.content or "").strip()[:1400]
        if not title or not content:
            raise HTTPException(status_code=400, detail="Нужны title и content")
        raw_scope = (req.scope or "chat").strip().lower()
        scope = "global" if raw_scope == "global" else f"chat_{cid}"
        raw_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", (req.slug or "").strip())[:64]
        if not raw_slug:
            import hashlib as _hl
            h = _hl.sha1(f"{scope}:{title.lower()}".encode("utf-8")).hexdigest()[:8]
            raw_slug = f"chat_domain_{abs(cid)}_{h}" if scope != "global" else f"tg_custom_{h}"
        if raw_slug.startswith("self_"):
            raise HTTPException(status_code=400, detail="Для канона self_* используй отдельный редактор")
        await pctx.db.upsert_lore(raw_slug, title, (req.aliases or "").strip()[:260], content, "", scope)
        try:
            await sync_lore_vector_index(pctx.db, getattr(pctx.bot, "vec_mem", None), slugs=[raw_slug], compute_embeddings=True)
        except Exception:
            pass
        return {"ok": True, "slug": raw_slug, "scope": scope}

    @router.delete("/chats/{chat_id}/knowledge/lore/{slug}")
    async def delete_chat_knowledge_lore(chat_id: int, slug: str) -> dict[str, Any]:
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", slug or "")
        if not safe or safe != slug or safe.startswith("self_"):
            raise HTTPException(status_code=400, detail="Некорректный slug")
        row = await pctx.db.get_lore(safe, raw=True)
        if not row:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        await pctx.db.delete_lore(safe)
        await delete_lore_from_vector_index(pctx.db, row_id=int(row["id"]), slug=safe)
        return {"ok": True, "slug": safe}

    return router
