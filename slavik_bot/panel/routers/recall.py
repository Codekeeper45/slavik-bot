"""Recall Workbench router (/api/v2/recall/* & /api/v2/turns/*).

Strictly zero side-effects on preview: NEVER mutates heat, verified_uses,
embedding cache, job queues, or experience recall counters.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...persona import DEFAULT_PERSONAS, build_dynamic_context_block, build_static_system_prompt
from ...prompt_assembler import assemble_chat_messages, estimate_tokens
from ..deps import PanelContext


class RecallPreviewReq(BaseModel):
    chat_id: int
    query: str
    sender_id: int = 0
    sender_name: str = ""
    sender_username: str = ""
    thread_id: int = 0
    mode_override: Optional[str] = None  # lite | pro | ultra


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(tags=["recall"])

    @router.post("/recall/preview")
    async def recall_preview(req: RecallPreviewReq) -> dict[str, Any]:
        """Dry-run recall & prompt assembly with ZERO DB writes or side-effects."""
        t0 = time.monotonic()
        chat = await pctx.db.get_chat(int(req.chat_id))
        if not chat:
            chat = {
                "chat_id": int(req.chat_id),
                "title": f"Chat {req.chat_id}",
                "chat_type": "group",
                "persona_id": "slavik",
                "allow_stickers": 1,
                "allow_tg_links": 1,
            }
        persona_id = str(chat.get("persona_id") or "slavik")
        persona = await pctx.db.get_persona(persona_id) or DEFAULT_PERSONAS[0]
        stickers = await pctx.db.list_stickers(approved_only=True)
        static_sys = build_static_system_prompt(persona=persona, chat=chat, stickers=stickers)

        sender_id = int(req.sender_id or pctx.settings.owner_id or 0)
        sender_name = (req.sender_name or ("Owner" if sender_id == pctx.settings.owner_id else f"user_{sender_id}")).strip()
        sender_username = (req.sender_username or (pctx.settings.owner_username if sender_id == pctx.settings.owner_id else "")).strip()

        engine = pctx.memory_engine or getattr(pctx.bot, "memory_engine", None)
        s1_report: dict[str, Any] = {}
        stable_world_block = ""

        if engine is not None:
            s1 = await engine.recall_system1(
                chat_id=int(req.chat_id),
                query=req.query,
                sender_id=sender_id,
                thread_id=int(req.thread_id or 0),
                mode_override=req.mode_override,
                dry_run=True,
            )
            s1_report = s1.to_dict()
            stable_world_block = s1.stable_world_block
            dyn_ctx = s1.rendered_dynamic_block
        else:
            # v5.1 transitional preview over existing tables (strictly read-only!)
            summary_row = await pctx.db.get_summary(int(req.chat_id)) or {}
            recent_raw = await pctx.db.get_recent_messages(int(req.chat_id), limit=20)
            uids = {sender_id} | {int(m.get("sender_id") or 0) for m in recent_raw if m.get("sender_id")}
            uids.discard(0)
            dossiers = await pctx.db.get_dossiers_for_users(sorted(uids)[:8], chat_id=int(req.chat_id))
            portraits = await pctx.db.get_chat_portraits(int(req.chat_id), sorted(uids)[:8], owner_id=pctx.settings.owner_id)
            exps = await pctx.db.list_active_experiences(chat_id=int(req.chat_id), include_global=True, limit=6)
            palace = await pctx.db.search_palace(int(req.chat_id), req.query, limit=6) if hasattr(pctx.db, "search_palace") else []
            lore = await pctx.db.match_lore(req.query, chat_id=int(req.chat_id)) if hasattr(pctx.db, "match_lore") else []
            dyn_ctx = build_dynamic_context_block(
                chat=chat,
                owner_id=pctx.settings.owner_id,
                owner_username=pctx.settings.owner_username,
                sender_id=sender_id,
                sender_name=sender_name,
                sender_username=sender_username,
                summary_row=summary_row,
                dossiers=dossiers,
                matched_lore=lore,
                palace_drawers=palace,
                person_portraits=portraits,
                experiences=exps,
            )
            s1_report = {
                "engine": "legacy_v51_readonly",
                "mode": req.mode_override or "legacy",
                "channels": {
                    "dossiers": len(dossiers),
                    "portraits": len(portraits),
                    "experiences": len(exps),
                    "palace": len(palace),
                    "lore": len(lore),
                },
            }

        win_meta: Optional[dict[str, Any]] = None
        if engine is not None:
            win_meta = await engine.resolve_sliding_window(
                chat_id=int(req.chat_id),
                thread_id=int(req.thread_id or 0),
                dry_run=True,
            )
            recent_msgs = list(win_meta.get("messages") or [])
        else:
            recent_msgs = await pctx.db.get_recent_messages(int(req.chat_id), limit=50)
        assembled = assemble_chat_messages(
            static_sys=static_sys,
            dyn_ctx=dyn_ctx,
            recent_msgs=recent_msgs,
            sender_name=sender_name,
            msg_id=0,
            trigger_text=req.query,
            owner_id=int(pctx.settings.owner_id or 0),
            char_budget=int((win_meta or {}).get("char_budget") or getattr(pctx.settings, "live_context_char_budget", 42000)),
            tail_count=len(recent_msgs) if win_meta else 50,
            stable_world_block=stable_world_block,
            window_meta=win_meta,
            pure_dialogue_window=bool(win_meta),
        )
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        win_summary = {
            k: v for k, v in (win_meta or {}).items() if k != "messages"
        } if win_meta else None
        return {
            "ok": True,
            "side_effects": 0,
            "elapsed_ms": elapsed_ms,
            "chat_id": int(req.chat_id),
            "query": req.query,
            "sender_id": sender_id,
            "recall": s1_report,
            "window": win_summary,
            "prompt_stats": assembled.stats(),
            "rendered_blocks": {
                "stable_world": stable_world_block,
                "dynamic_ctx": dyn_ctx,
                "static_sys_chars": len(static_sys),
                "static_sys_est_tokens": estimate_tokens(static_sys),
            },
        }

    @router.get("/turns")
    async def list_turns(chat_id: Optional[int] = None, limit: int = 30) -> dict[str, Any]:
        lim = max(1, min(100, int(limit)))
        if chat_id is not None:
            cur = await pctx.db.conn.execute(
                """SELECT t.*, m.sender_name AS msg_sender, m.text AS msg_text
                   FROM turn_traces t
                   LEFT JOIN messages m ON m.chat_id = t.chat_id AND m.msg_id = t.trigger_msg_id
                   WHERE t.chat_id = ? ORDER BY t.id DESC LIMIT ?""",
                (int(chat_id), lim),
            )
        else:
            cur = await pctx.db.conn.execute(
                """SELECT t.*, m.sender_name AS msg_sender, m.text AS msg_text
                   FROM turn_traces t
                   LEFT JOIN messages m ON m.chat_id = t.chat_id AND m.msg_id = t.trigger_msg_id
                   ORDER BY t.id DESC LIMIT ?""",
                (lim,),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        out: list[dict[str, Any]] = []
        for r in rows:
            pt = int(r.get("prompt_tokens") or 0)
            ct = int(r.get("cached_tokens") or 0)
            out.append({
                "id": int(r["id"]),
                "chat_id": int(r.get("chat_id") or 0),
                "trigger_msg_id": int(r.get("trigger_msg_id") or 0),
                "sender_name": r.get("msg_sender") or (f"uid:{r.get('user_id')}" if r.get("user_id") else ""),
                "model": r.get("model") or "",
                "latency_ms": int(r.get("total_ms") or r.get("latency_ms") or 0),
                "prompt_tokens": pt,
                "cached_tokens": ct,
                "cache_hit_pct": round((ct / pt) * 100.0, 1) if pt > 0 else None,
                "completion_tokens": int(r.get("completion_tokens") or 0),
                "created_at": r.get("ts") or r.get("created_at") or 0,
                "trigger_preview": str(r.get("msg_text") or r.get("trigger_text") or "")[:140],
            })
        return {"turns": out}

    @router.get("/turns/{trace_id}/recall")
    async def turn_recall_detail(trace_id: int) -> dict[str, Any]:
        cur = await pctx.db.conn.execute(
            """SELECT t.*, m.sender_name AS msg_sender, m.text AS msg_text
               FROM turn_traces t
               LEFT JOIN messages m ON m.chat_id = t.chat_id AND m.msg_id = t.trigger_msg_id
               WHERE t.id = ?""",
            (int(trace_id),),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Trace not found")
        d = dict(row)
        steps = []
        if d.get("steps_json"):
            try:
                steps = json.loads(d["steps_json"])
            except Exception:
                steps = []
        pt = int(d.get("prompt_tokens") or 0)
        ct = int(d.get("cached_tokens") or 0)
        return {
            "id": int(d["id"]),
            "chat_id": int(d.get("chat_id") or 0),
            "trigger_msg_id": int(d.get("trigger_msg_id") or 0),
            "sender_name": d.get("msg_sender") or (f"uid:{d.get('user_id')}" if d.get("user_id") else ""),
            "model": d.get("model") or "",
            "prompt_tokens": pt,
            "cached_tokens": ct,
            "cache_hit_pct": round((ct / pt) * 100.0, 1) if pt > 0 else None,
            "completion_tokens": int(d.get("completion_tokens") or 0),
            "latency_ms": int(d.get("total_ms") or d.get("latency_ms") or 0),
            "trigger_text": d.get("msg_text") or d.get("trigger_text") or "",
            "final_preview": str(d.get("error") or d.get("final_text") or "")[:600],
            "steps": steps,
            "note": "historical_text_unavailable: полные приватные промпты не хранятся на диске ради приватности; используй Preview для живого разбора текущего состояния.",
        }

    return router
