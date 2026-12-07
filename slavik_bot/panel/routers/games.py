"""Chat Games & «Башня» (Clocktower SnV) live operator control router (/api/v2/games/*)."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from ...clocktower import (
    DEFAULT_NIGHT_TIMEOUT_SEC,
    build_public_board,
    build_storyteller_grimoire,
    get_current_awaited_dm_uid,
    get_player,
    render_grimoire_reveal,
    render_town_square,
)
from ..deps import PanelContext


class TimeoutPatchReq(BaseModel):
    seconds: int


def _summarize_game(g: dict[str, Any], chat_title: str = "", has_timer: bool = False) -> dict[str, Any]:
    st = g.get("state") if isinstance(g.get("state"), dict) else {}
    gt = str(g.get("game_type") or "")
    now = time.time()
    updated = float(g.get("updated_at") or g.get("created_at") or now)
    created = float(g.get("created_at") or updated)
    players = st.get("players") or []
    awaited_uid = 0
    awaited_name = ""
    night_elapsed = 0
    night_timeout = int(st.get("night_timeout_sec") or DEFAULT_NIGHT_TIMEOUT_SEC)
    if gt == "clocktower":
        awaited_uid = get_current_awaited_dm_uid(st)
        if awaited_uid:
            ap = get_player(st, awaited_uid)
            awaited_name = str(ap.get("name") or f"id={awaited_uid}") if ap else f"id={awaited_uid}"
            step_started = float(st.get("night_step_started_at") or 0.0)
            if step_started > 0:
                night_elapsed = max(0, int(now - step_started))
    return {
        "id": int(g.get("id") or 0),
        "chat_id": int(g.get("chat_id") or 0),
        "chat_title": chat_title or str(st.get("chat_title") or g.get("chat_id") or ""),
        "game_type": gt,
        "status": str(g.get("status") or "active"),
        "phase": str(st.get("phase") or "playing"),
        "thread_id": int(st.get("thread_id") or 0),
        "starter_id": int(st.get("starter_id") or 0),
        "players_count": len(players) if isinstance(players, list) else 0,
        "alive_count": sum(1 for p in players if isinstance(p, dict) and p.get("alive", True)) if isinstance(players, list) else 0,
        "day_num": int(st.get("day_num") or 0),
        "night_num": int(st.get("night_num") or 0),
        "topic": str(st.get("topic") or st.get("riddle") or "")[:120],
        "awaited_uid": awaited_uid,
        "awaited_name": awaited_name,
        "night_timeout_sec": night_timeout,
        "night_elapsed_sec": night_elapsed,
        "watchdog_running": bool(has_timer),
        "idle_sec": max(0, int(now - updated)),
        "age_sec": max(0, int(now - created)),
        "created_at": created,
        "updated_at": updated,
    }


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(tags=["games"])

    @router.get("/games/active")
    async def list_active_games() -> dict[str, Any]:
        active = await pctx.db.list_active_games()
        chats_map = {int(c["chat_id"]): str(c.get("title") or c["chat_id"]) for c in await pctx.db.list_chats()}
        timers = getattr(getattr(pctx.bot, "games", None), "_night_timers", {}) or {}
        items = [
            _summarize_game(
                g,
                chat_title=chats_map.get(int(g["chat_id"]), ""),
                has_timer=bool(int(g["chat_id"]) in timers and not timers[int(g["chat_id"])].done()),
            )
            for g in active
        ]
        return {"count": len(items), "games": items}

    @router.get("/games/recent")
    async def list_recent_games(chat_id: Optional[int] = None, limit: int = 25) -> dict[str, Any]:
        lim = max(1, min(100, int(limit or 25)))
        chats_map = {int(c["chat_id"]): str(c.get("title") or c["chat_id"]) for c in await pctx.db.list_chats()}
        if chat_id is not None:
            cur = await pctx.db.ro_conn.execute(
                "SELECT * FROM game_sessions WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (int(chat_id), lim),
            )
        else:
            cur = await pctx.db.ro_conn.execute(
                "SELECT * FROM game_sessions ORDER BY id DESC LIMIT ?",
                (lim,),
            )
        import json
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["state"] = json.loads(d.get("state_json") or "{}")
            except Exception:
                d["state"] = {}
            out.append(_summarize_game(d, chat_title=chats_map.get(int(d["chat_id"]), "")))
        return {"count": len(out), "games": out}

    @router.get("/games/{chat_id}/grimoire")
    async def get_game_grimoire(chat_id: int) -> dict[str, Any]:
        g = await pctx.db.get_active_game(int(chat_id))
        if not g:
            raise HTTPException(status_code=404, detail="Активной игры в этом чате нет")
        st = g.get("state") if isinstance(g.get("state"), dict) else {}
        gt = str(g.get("game_type") or "")
        chat_row = await pctx.db.get_chat(int(chat_id)) or {}
        timers = getattr(getattr(pctx.bot, "games", None), "_night_timers", {}) or {}
        summary = _summarize_game(
            g,
            chat_title=str(chat_row.get("title") or chat_id),
            has_timer=bool(int(chat_id) in timers and not timers[int(chat_id)].done()),
        )
        if gt == "clocktower":
            return {
                "summary": summary,
                "public_board": build_public_board(st),
                "grimoire": build_storyteller_grimoire(st),
                "night_queue": st.get("night_queue") or [],
                "night_idx": int(st.get("night_idx") or 0),
                "public_log": (st.get("public_log") or [])[-25:],
                "grimoire_log": (st.get("grimoire_log") or [])[-25:],
            }
        return {
            "summary": summary,
            "host_state": st,
        }

    @router.get("/games/{chat_id}/board.png")
    async def get_game_board_png(chat_id: int, reveal: int = 0) -> Response:
        g = await pctx.db.get_active_game(int(chat_id))
        if not g or g.get("game_type") != "clocktower":
            raise HTTPException(status_code=404, detail="Активной партии «Башни» в этом чате нет")
        st = g.get("state") if isinstance(g.get("state"), dict) else {}
        fn = render_grimoire_reveal if int(reveal or 0) else render_town_square
        png = await asyncio.to_thread(fn, st)
        return Response(
            content=png,
            media_type="image/png",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; img-src 'self'; sandbox",
            },
        )

    @router.post("/games/{chat_id}/stop")
    async def stop_active_game(chat_id: int) -> dict[str, Any]:
        gm = getattr(pctx.bot, "games", None)
        if gm is None:
            g = await pctx.db.get_active_game(int(chat_id))
            if not g:
                return {"ok": False, "message": "Активной игры в этом чате нет."}
            await pctx.db.finish_game(g["id"], status="stopped")
            return {"ok": True, "game_type": g.get("game_type"), "message": "Игра остановлена."}
        return await gm.stop_game(int(chat_id))

    @router.patch("/games/{chat_id}/timeout")
    async def patch_game_timeout(chat_id: int, req: TimeoutPatchReq) -> dict[str, Any]:
        sec = max(60, min(600, int(req.seconds)))
        gm = getattr(pctx.bot, "games", None)
        if gm is not None:
            res = await gm.advance_action(int(chat_id), "set_timeout", data={"seconds": sec})
            if not res.get("ok"):
                raise HTTPException(status_code=400, detail=res.get("message") or "Не удалось обновить таймер")
            return res
        g = await pctx.db.get_active_game(int(chat_id))
        if not g:
            raise HTTPException(status_code=404, detail="Активной игры нет")
        st = dict(g.get("state") or {})
        st["night_timeout_sec"] = sec
        await pctx.db.update_game_state(g["id"], st)
        return {"ok": True, "night_timeout_sec": sec}

    @router.get("/games/{chat_id}/leaderboard")
    async def get_game_leaderboard(chat_id: int, limit: int = 15) -> dict[str, Any]:
        rows = await pctx.db.get_game_leaderboard(int(chat_id), limit=max(1, min(50, int(limit))))
        return {"chat_id": int(chat_id), "leaderboard": rows}

    return router
