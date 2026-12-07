"""Associative Graph Explorer router (/api/v2/chats/{c}/neighborhood & /api/v2/edges/*)."""
from __future__ import annotations

import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...memory_engine import EDGE_WEIGHTS, MemoryEngine
from ...telemetry import emit_event
from ..deps import PanelContext


class EdgeCreateReq(BaseModel):
    chat_id: int
    src_version: int
    dst_version: int
    edge_type: str = "verified_relation"
    direction: str = "directed"
    basis: str = "admin_manual"


class EdgeSuppressReq(BaseModel):
    reason: str = "noisy_link"


def _get_engine(pctx: PanelContext) -> MemoryEngine:
    eng = pctx.memory_engine or getattr(pctx.bot, "memory_engine", None)
    if eng is None:
        eng = MemoryEngine(pctx.db)
        pctx.memory_engine = eng
    return eng


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(tags=["graph"])

    @router.get("/chats/{chat_id}/neighborhood")
    async def get_neighborhood(chat_id: int, ref: int = 0, depth: int = 1, include_suppressed: bool = False) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        cid = int(chat_id)
        d = max(1, min(2, int(depth)))
        sup_sql = "" if include_suppressed else "AND suppressed_by_admin = 0"

        if ref > 0:
            cur_ref = await eng.ro_conn.execute(
                """SELECT 1 FROM memory_items
                   WHERE id = ? AND scope_chat_id IN (0, ?) AND status NOT IN ('erased', 'quarantined')
                   LIMIT 1""",
                (int(ref), cid),
            )
            if (await cur_ref.fetchone()) is None:
                return {"chat_id": cid, "center": int(ref), "depth": d, "nodes": [], "edges": []}
            visited: set[int] = {int(ref)}
            frontier: set[int] = {int(ref)}
            edges_out: dict[int, dict[str, Any]] = {}
            for _ in range(d):
                if not frontier:
                    break
                ph = ",".join("?" for _ in frontier)
                vals = list(frontier)
                cur = await eng.ro_conn.execute(
                    f"""SELECT * FROM memory_edges
                        WHERE chat_id = ? AND active = 1 {sup_sql}
                          AND (src_version IN ({ph}) OR dst_version IN ({ph}))
                        LIMIT 60""",
                    (cid, *vals, *vals),
                )
                nxt: set[int] = set()
                for r in await cur.fetchall():
                    ed = dict(r)
                    edges_out[int(ed["id"])] = ed
                    for nid in (int(ed["src_version"]), int(ed["dst_version"])):
                        if nid not in visited:
                            visited.add(nid)
                            nxt.add(nid)
                frontier = nxt
            edges = list(edges_out.values())
            others = sorted(nid for nid in visited if nid != int(ref))
            node_ids = [int(ref)] + others[:44]
        else:
            cur = await eng.ro_conn.execute(
                f"SELECT * FROM memory_edges WHERE chat_id = ? AND active = 1 {sup_sql} ORDER BY id DESC LIMIT 60",
                (cid,),
            )
            edges = [dict(r) for r in await cur.fetchall()]
            nset: set[int] = set()
            for e in edges:
                nset.add(int(e["src_version"]))
                nset.add(int(e["dst_version"]))
            node_ids = sorted(nset)[:45]

        nodes: list[dict[str, Any]] = []
        allowed_node_ids: set[int] = set()
        if node_ids:
            ph = ",".join("?" for _ in node_ids)
            cur_n = await eng.ro_conn.execute(
                f"""SELECT id, family, kind, status, statement, subject_user_id, pinned
                    FROM memory_items
                    WHERE id IN ({ph})
                      AND scope_chat_id IN (0, ?)
                      AND status NOT IN ('erased', 'quarantined')""",
                (*node_ids, cid),
            )
            for nr in await cur_n.fetchall():
                nd = dict(nr)
                nd["label"] = (nd.get("statement") or "")[:72]
                nodes.append(nd)
                allowed_node_ids.add(int(nd["id"]))
        edges = [
            e for e in edges
            if int(e["src_version"]) in allowed_node_ids and int(e["dst_version"]) in allowed_node_ids
        ]
        return {"chat_id": cid, "center": int(ref), "depth": d, "nodes": nodes, "edges": edges}

    @router.post("/edges")
    async def create_edge(req: EdgeCreateReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        cid = int(req.chat_id)
        src_v, dst_v = int(req.src_version), int(req.dst_version)
        if src_v <= 0 or dst_v <= 0 or src_v == dst_v:
            raise HTTPException(status_code=400, detail="src_version и dst_version должны быть разными положительными ID")
        et = str(req.edge_type or "").strip()
        if et not in EDGE_WEIGHTS:
            raise HTTPException(status_code=400, detail=f"Неизвестный edge_type: {et}")
        direction = str(req.direction or "directed").strip().lower()
        if direction not in ("directed", "symmetric"):
            raise HTTPException(status_code=400, detail=f"Некорректный direction: {direction}")
        cur_chk = await eng.ro_conn.execute(
            """SELECT id FROM memory_items
               WHERE id IN (?, ?)
                 AND scope_chat_id IN (0, ?)
                 AND status NOT IN ('erased', 'quarantined')""",
            (src_v, dst_v, cid),
        )
        found_ids = {int(r["id"]) for r in await cur_chk.fetchall()}
        if src_v not in found_ids or dst_v not in found_ids:
            raise HTTPException(status_code=404, detail="Узлы ребра не найдены в этом чате или находятся в карантине")
        w = EDGE_WEIGHTS[et]
        now = time.time()
        async with pctx.db._write_lock:
            cur = await eng.conn.execute(
                """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, 1, 0, ?)
                   ON CONFLICT(chat_id, src_version, dst_version, edge_type) DO UPDATE SET
                     active=1, suppressed_by_admin=0, direction=excluded.direction, weight=excluded.weight, basis=excluded.basis
                   RETURNING id""",
                (cid, src_v, dst_v, et, direction, w, req.basis[:120], now),
            )
            row_e = await cur.fetchone()
            await eng.conn.commit()
            eid = int(row_e["id"]) if row_e else int(cur.lastrowid or 0)
        emit_event(
            "graph_edge_write",
            chat_id=cid,
            ok=True,
            echo_info=True,
            data={
                "action": "create",
                "edge_id": eid,
                "src_version": src_v,
                "dst_version": dst_v,
                "edge_type": et,
                "direction": direction,
                "weight": w,
                "basis": req.basis[:120],
            },
        )
        return {"ok": True, "edge_id": eid, "weight": w}

    @router.post("/edges/{edge_id}/suppress")
    async def suppress_edge(edge_id: int, req: EdgeSuppressReq) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        async with pctx.db._write_lock:
            cur_i = await eng.conn.execute("SELECT chat_id, src_version, dst_version, edge_type FROM memory_edges WHERE id = ?", (int(edge_id),))
            info = await cur_i.fetchone()
            cur = await eng.conn.execute(
                "UPDATE memory_edges SET suppressed_by_admin = 1, suppress_reason = ? WHERE id = ?",
                (req.reason[:200], int(edge_id)),
            )
            await eng.conn.commit()
            if (cur.rowcount or 0) == 0:
                raise HTTPException(status_code=404, detail="Edge not found")
        emit_event(
            "graph_edge_write",
            chat_id=int(info["chat_id"]) if info else None,
            ok=True,
            echo_info=True,
            data={
                "action": "suppress",
                "edge_id": int(edge_id),
                "src_version": int(info["src_version"]) if info else None,
                "dst_version": int(info["dst_version"]) if info else None,
                "edge_type": str(info["edge_type"]) if info else "",
                "reason": req.reason[:200],
            },
        )
        return {"ok": True, "edge_id": int(edge_id), "suppressed": True}

    @router.post("/edges/{edge_id}/restore")
    async def restore_edge(edge_id: int) -> dict[str, Any]:
        eng = _get_engine(pctx)
        await eng.ensure_schema()
        async with pctx.db._write_lock:
            cur_i = await eng.conn.execute("SELECT chat_id, src_version, dst_version, edge_type FROM memory_edges WHERE id = ?", (int(edge_id),))
            info = await cur_i.fetchone()
            cur = await eng.conn.execute(
                "UPDATE memory_edges SET suppressed_by_admin = 0, suppress_reason = '' WHERE id = ?",
                (int(edge_id),),
            )
            await eng.conn.commit()
            if (cur.rowcount or 0) == 0:
                raise HTTPException(status_code=404, detail="Edge not found")
        emit_event(
            "graph_edge_write",
            chat_id=int(info["chat_id"]) if info else None,
            ok=True,
            echo_info=True,
            data={
                "action": "restore",
                "edge_id": int(edge_id),
                "src_version": int(info["src_version"]) if info else None,
                "dst_version": int(info["dst_version"]) if info else None,
                "edge_type": str(info["edge_type"]) if info else "",
            },
        )
        return {"ok": True, "edge_id": int(edge_id), "suppressed": False}

    return router
