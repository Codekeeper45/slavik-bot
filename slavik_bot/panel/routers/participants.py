"""Participants 360° router (/api/v2/chats/{chat_id}/people/* & /api/v2/memory/{id}/changes)."""
from __future__ import annotations

import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...memory_engine import AuthorityTier, MemoryEngine, VersionConflictError
from ...memory_engine.engine import _norm_alias
from ...memory_engine.relationships import compute_relationship_stage
from ..deps import PanelContext


class PortraitPatchReq(BaseModel):
    display_name: str = ""
    username: str = ""
    portrait: str = ""
    debate_style: str = ""
    dynamic_note: str = ""
    respect: int = 0
    trust: int = 0
    friction: int = 0


class MemoryChangeReq(BaseModel):
    op: str  # pin | unpin | supersede | archive
    expected_version: Optional[int] = None
    statement: str = ""
    cues: Optional[list[str]] = None
    reason: str = ""


class AliasAddReq(BaseModel):
    alias: str


class ForgetReq(BaseModel):
    all_chats: bool = False


class FactCreateReq(BaseModel):
    statement: str
    slot_key: str = ""
    cues: list[str] = []
    authority_tier: int = int(AuthorityTier.ADMIN_POLICY)
    pinned: bool = False
    share_scope: str = "federated"  # federated | local


class RelEventCreateReq(BaseModel):
    kind: str = "moment"  # joke | debate | help | conflict | moment | milestone
    summary: str
    msg_id: int = 0
    salience: int = 6


class DossierPatchReq(BaseModel):
    entity_kind: str = "person"
    user_id: int = 0
    owner_user_id: int = 0
    display_name: str = ""
    username: str = ""
    visual_entity_slug: str = ""
    sections: dict[str, dict[str, Any]] = {}
    share_scope: str = ""
    merge_lists: bool = False
    expected_updated_at: Optional[float] = None


class RelationUpsertReq(BaseModel):
    src_key: str
    dst_key: str
    src_label: str = ""
    dst_label: str = ""
    rel_type: str = "ship"
    status: str = "canon"
    ship_name: str = ""
    note: str = ""
    source_msg_id: int = 0


def _get_engine(pctx: PanelContext) -> MemoryEngine:
    eng = pctx.memory_engine or getattr(pctx.bot, "memory_engine", None)
    if eng is None:
        eng = MemoryEngine(pctx.db)
        pctx.memory_engine = eng
    return eng


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(tags=["participants"])

    @router.get("/chats/{chat_id}/people")
    async def list_people(chat_id: int, q: str = "", limit: int = 80) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        cid = int(chat_id)
        people: dict[int, dict[str, Any]] = {}

        # Unified MemoryEngine participants (portraits + L1 facts + aliases + stage — lock-free ro_conn!)
        cur_p = await pctx.db.ro_conn.execute(
            """SELECT m.subject_user_id AS uid, m.statement, m.id AS item_id,
                      p.display_name, p.username, p.respect, p.trust, p.friction, p.debate_style, p.dynamic_note, p.stage
               FROM memory_items m
               LEFT JOIN portrait_details p ON p.item_version_id = m.id
               WHERE m.scope_chat_id = ? AND m.family = 'portrait' AND m.status = 'active'""",
            (cid,),
        )
        owner_id_i = int(getattr(pctx.settings, "owner_id", 0) or 0)
        for r in await cur_p.fetchall():
            uid = int(r["uid"] or 0)
            if uid:
                rv, tv, fv = int(r["respect"] or 0), int(r["trust"] or 0), int(r["friction"] or 0)
                st_code, st_lbl = compute_relationship_stage(rv, tv, fv, 0, prev_stage=str(r["stage"] or ""), is_owner=(uid == owner_id_i))
                people[uid] = {
                    "user_id": uid,
                    "display_name": r["display_name"] or "",
                    "username": r["username"] or "",
                    "portrait": r["statement"] or "",
                    "respect": rv,
                    "trust": tv,
                    "friction": fv,
                    "stage": st_code,
                    "stage_label": st_lbl,
                    "fact_count": 0,
                }

        cur_fc = await pctx.db.ro_conn.execute(
            """SELECT subject_user_id AS uid, COUNT(*) AS cnt
               FROM memory_items
               WHERE scope_chat_id = ? AND family = 'atomic' AND status IN ('active', 'cooling') AND subject_user_id > 0
               GROUP BY subject_user_id""",
            (cid,),
        )
        for r in await cur_fc.fetchall():
            uid = int(r["uid"])
            ent = people.setdefault(uid, {"user_id": uid, "display_name": "", "username": "", "portrait": "", "respect": 0, "trust": 0, "friction": 0, "stage": "stranger", "stage_label": "знакомый", "fact_count": 0})
            ent["fact_count"] = int(r["cnt"] or 0)

        # Enrich missing display names from entity_aliases and recent chat messages
        missing_uids = [uid for uid, ent in people.items() if not ent["display_name"]]
        if missing_uids:
            ph_m = ",".join("?" for _ in missing_uids)
            cur_al = await pctx.db.ro_conn.execute(
                f"SELECT user_id, display FROM entity_aliases WHERE chat_id = ? AND user_id IN ({ph_m})",
                (cid, *missing_uids),
            )
            for r in await cur_al.fetchall():
                ent = people.get(int(r["user_id"]))
                if ent and not ent["display_name"] and r["display"]:
                    ent["display_name"] = str(r["display"])
            cur_nm = await pctx.db.ro_conn.execute(
                f"""SELECT sender_id, sender_name, sender_username, MAX(ts) AS last_ts
                    FROM messages
                    WHERE chat_id = ? AND sender_id IN ({ph_m})
                    GROUP BY sender_id""",
                (cid, *missing_uids),
            )
            for r in await cur_nm.fetchall():
                ent = people.get(int(r["sender_id"] or 0))
                if ent and not ent["display_name"] and r["sender_name"]:
                    ent["display_name"] = str(r["sender_name"])
                if ent and not ent["username"] and r["sender_username"]:
                    ent["username"] = str(r["sender_username"])

        rows = list(people.values())
        ql = (q or "").strip().lower()
        if ql:
            rows = [
                x for x in rows
                if ql in f"{x['user_id']} {x['display_name']} {x['username']} {x['portrait']}".lower()
            ]
        rows.sort(key=lambda x: (-x["fact_count"], -(1 if x["portrait"] else 0), x["display_name"] or str(x["user_id"])))
        return {"chat_id": cid, "people": rows[: max(1, min(200, int(limit)))]}

    @router.get("/chats/{chat_id}/people/{user_id}")
    async def get_person_360(chat_id: int, user_id: int) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        cid, uid = int(chat_id), int(user_id)

        cur_al = await pctx.db.ro_conn.execute(
            "SELECT id, alias_norm, display, confidence FROM entity_aliases WHERE chat_id = ? AND user_id = ?",
            (cid, uid),
        )
        aliases = [dict(r) for r in await cur_al.fetchall()]

        cur_port = await pctx.db.ro_conn.execute(
            """SELECT m.*, p.display_name, p.username, p.respect, p.trust, p.friction, p.debate_style, p.dynamic_note, p.stage
               FROM memory_items m
               LEFT JOIN portrait_details p ON p.item_version_id = m.id
               WHERE m.scope_chat_id = ? AND m.subject_user_id = ? AND m.family = 'portrait' AND m.status = 'active'
               ORDER BY m.id DESC LIMIT 1""",
            (cid, uid),
        )
        port_row = await cur_port.fetchone()
        portrait = dict(port_row) if port_row else None

        cur_facts = await pctx.db.ro_conn.execute(
            """SELECT * FROM memory_items
               WHERE scope_chat_id = ? AND subject_user_id = ? AND family = 'atomic'
                 AND status NOT IN ('erased', 'quarantined')
               ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'shadow' THEN 1 ELSE 2 END, pinned DESC, id DESC
               LIMIT 80""",
            (cid, uid),
        )
        facts = []
        for fr in await cur_facts.fetchall():
            fd = dict(fr)
            c_ev = await pctx.db.ro_conn.execute(
                "SELECT msg_id, speaker_user_id, polarity, authority_tier, snippet FROM memory_evidence WHERE item_version_id = ?",
                (int(fd["id"]),),
            )
            fd["evidence"] = [dict(e) for e in await c_ev.fetchall()]
            facts.append(fd)

        cur_sits = await pctx.db.ro_conn.execute(
            """SELECT DISTINCT m.id, s.title, s.stage, s.heat, m.statement
               FROM memory_item_people mp
               JOIN memory_items m ON m.id = mp.item_version_id
               JOIN situation_details s ON s.item_version_id = m.id
               WHERE mp.user_id = ? AND m.scope_chat_id = ? AND m.family = 'situation' AND m.status NOT IN ('erased', 'quarantined', 'superseded')
               ORDER BY s.heat DESC LIMIT 20""",
            (uid, cid),
        )
        situations = [dict(r) for r in await cur_sits.fetchall()]
        rel_events = await eng.get_relationship_events(cid, uid, limit=25)
        owner_id_i = int(getattr(pctx.settings, "owner_id", 0) or 0)
        st_code, st_lbl = compute_relationship_stage(
            int((portrait or {}).get("respect") or 0),
            int((portrait or {}).get("trust") or 0),
            int((portrait or {}).get("friction") or 0),
            len(rel_events),
            prev_stage=str((portrait or {}).get("stage") or ""),
            is_owner=(uid == owner_id_i),
        )
        g_ep, c_ep = await eng.get_memory_epoch(cid, uid)
        from ...memory_engine.dossiers import get_dossier_360
        dossier_360 = await get_dossier_360(eng, cid, user_id=uid, include_slavik_private=False)
        return {
            "chat_id": cid,
            "user_id": uid,
            "epochs": {"global": g_ep, "chat": c_ep},
            "aliases": aliases,
            "portrait": portrait,
            "dossier": dossier_360,
            "relationship_stage": st_code,
            "relationship_stage_label": st_lbl,
            "relationship_events": rel_events,
            "facts": facts,
            "situations": situations,
        }

    @router.post("/chats/{chat_id}/people/{user_id}/relationship-events")
    async def create_relationship_event(chat_id: int, user_id: int, req: RelEventCreateReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        if not req.summary.strip():
            raise HTTPException(status_code=400, detail="summary is required")
        return await eng.add_relationship_event(
            chat_id=int(chat_id),
            user_id=int(user_id),
            kind=req.kind.strip() or "moment",
            summary=req.summary.strip()[:280],
            msg_id=int(req.msg_id or 0),
            salience=max(1, min(10, int(req.salience or 6))),
        )

    @router.delete("/chats/{chat_id}/people/{user_id}/relationship-events/{event_id}")
    async def delete_relationship_event(chat_id: int, user_id: int, event_id: int) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        async with pctx.db._write_lock:
            cur = await pctx.db.conn.execute(
                "DELETE FROM relationship_events WHERE id = ? AND chat_id = ? AND user_id = ?",
                (int(event_id), int(chat_id), int(user_id)),
            )
            await pctx.db.conn.commit()
        return {"ok": True, "deleted": int(cur.rowcount or 0)}

    @router.patch("/chats/{chat_id}/people/{user_id}/portrait")
    async def patch_portrait(chat_id: int, user_id: int, req: PortraitPatchReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        res = await eng.upsert_portrait(
            chat_id=int(chat_id),
            user_id=int(user_id),
            display_name=req.display_name,
            username=req.username,
            portrait=req.portrait,
            debate_style=req.debate_style,
            dynamic_note=req.dynamic_note,
            respect=req.respect,
            trust=req.trust,
            friction=req.friction,
            authority_tier=int(AuthorityTier.ADMIN_POLICY),
            provenance="admin_policy",
        )
        return {"ok": True, **res}

    @router.post("/chats/{chat_id}/people/{user_id}/facts")
    async def add_person_fact(chat_id: int, user_id: int, req: FactCreateReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        if not req.statement.strip():
            raise HTTPException(status_code=400, detail="statement is required")
        tier_req = max(0, min(4, int(req.authority_tier)))
        # Preserve admin-chosen T2/T3 self-authority tiers without accidental downgrade to T1
        spk_uid = int(user_id) if tier_req in (2, 3) else int(pctx.settings.owner_id or 0)
        prov = "self_confirmed" if tier_req == 3 else ("self_asserted" if tier_req == 2 else "admin_policy")
        return await eng.upsert_memory_item(
            chat_id=int(chat_id),
            family="atomic",
            kind="fact",
            subject_user_id=int(user_id),
            speaker_user_id=spk_uid,
            slot_key=req.slot_key.strip(),
            statement=req.statement.strip(),
            associative_cues=req.cues,
            provenance=prov,
            authority_tier=tier_req,
            pinned=bool(req.pinned),
            share_scope=req.share_scope,
        )

    @router.post("/chats/{chat_id}/people/{user_id}/aliases")
    async def add_alias(chat_id: int, user_id: int, req: AliasAddReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        cid, uid = int(chat_id), int(user_id)
        an = _norm_alias(req.alias)
        if len(an) < 2:
            raise HTTPException(status_code=400, detail="Alias too short")
        async with pctx.db._write_lock:
            await eng.conn.execute(
                "INSERT OR IGNORE INTO entity_aliases(chat_id, alias_norm, display, user_id, valid_from, confidence) VALUES(?, ?, ?, ?, ?, 1.0)",
                (cid, an, req.alias.strip()[:64], uid, time.time()),
            )
            cur_it = await eng.conn.execute(
                "SELECT id FROM memory_items WHERE scope_chat_id = ? AND subject_user_id = ? AND status IN ('active', 'cooling')",
                (cid, uid),
            )
            for ir in await cur_it.fetchall():
                await eng._sync_fts_row(int(ir["id"]))
            await eng.conn.commit()
        eng._bump_corpus_rev(cid)
        if hasattr(eng, "invalidate_alias_cache"):
            eng.invalidate_alias_cache(cid)
        return {"ok": True, "alias_norm": an}

    @router.post("/memory/{item_id}/changes")
    async def change_memory_item(item_id: int, req: MemoryChangeReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        try:
            return await eng.change_item(
                item_id=int(item_id),
                op=req.op,
                expected_version=req.expected_version,
                statement=req.statement,
                associative_cues=req.cues,
                actor_user_id=int(pctx.settings.owner_id or 0),
                authority_tier=int(AuthorityTier.ADMIN_POLICY),
                reason=req.reason,
            )
        except VersionConflictError as vce:
            raise HTTPException(status_code=409, detail={"error": "stale_ref", "message": str(vce), "current": vce.current_item})
        except KeyError as ke:
            raise HTTPException(status_code=404, detail=str(ke))
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))

    @router.post("/chats/{chat_id}/people/{user_id}/forget")
    async def forget_person(chat_id: int, user_id: int, req: ForgetReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        rcpt = await eng.forget_user(chat_id=int(chat_id), user_id=int(user_id), all_chats=bool(req.all_chats))
        return {"ok": True, "receipt": rcpt}

    @router.get("/chats/{chat_id}/dossiers")
    async def list_dossiers_ep(chat_id: int, entity_kind: str = "", limit: int = 60) -> dict[str, Any]:
        eng = _get_engine(pctx)
        from ...memory_engine.dossiers import list_chat_dossiers
        return await list_chat_dossiers(eng, int(chat_id), entity_kind=entity_kind, include_relations=True, limit=limit)

    @router.patch("/chats/{chat_id}/dossiers/{entity_key:path}")
    async def patch_dossier_ep(chat_id: int, entity_key: str, req: DossierPatchReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        from ...memory_engine.dossiers import upsert_dossier_fields
        res_p = await upsert_dossier_fields(
            eng,
            chat_id=int(chat_id),
            entity_kind=req.entity_kind,
            entity_key=entity_key,
            user_id=int(req.user_id or 0),
            owner_user_id=int(req.owner_user_id or 0),
            display_name=req.display_name,
            username=req.username,
            visual_entity_slug=req.visual_entity_slug,
            sections_patch=req.sections,
            stance="admin",
            authority_tier=int(AuthorityTier.ADMIN_POLICY),
            actor_uid=int(pctx.settings.owner_id or 0),
            is_admin=True,
            share_scope=req.share_scope,
            merge_lists=bool(req.merge_lists),
            expected_updated_at=req.expected_updated_at,
        )
        if res_p.get("conflict"):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "stale_dossier",
                    "message": "Анкета была обновлена после открытия карточки — перезагрузи карточку перед сохранением.",
                    "current_updated_at": res_p.get("current_updated_at"),
                },
            )
        return res_p

    @router.post("/chats/{chat_id}/relations")
    async def upsert_relation_ep(chat_id: int, req: RelationUpsertReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        from ...memory_engine.dossiers import upsert_relation
        res = await upsert_relation(
            eng,
            chat_id=int(chat_id),
            src_key=req.src_key,
            dst_key=req.dst_key,
            src_label=req.src_label,
            dst_label=req.dst_label,
            rel_type=req.rel_type,
            status=req.status,
            ship_name=req.ship_name,
            note=req.note,
            actor_uid=int(pctx.settings.owner_id or 0),
            is_admin=True,
            source_msg_id=int(req.source_msg_id or 0),
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("detail") or res.get("error") or "failed")
        return res

    @router.delete("/chats/{chat_id}/relations/{rel_id}")
    async def delete_relation_ep(chat_id: int, rel_id: int) -> dict[str, Any]:
        eng = _get_engine(pctx)
        from ...memory_engine.dossiers import delete_relation
        return await delete_relation(eng, chat_id=int(chat_id), rel_id=int(rel_id))

    return router
