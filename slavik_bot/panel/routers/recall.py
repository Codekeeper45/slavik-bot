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

    def skill_engine():
        engine = pctx.memory_engine or getattr(pctx.bot, "memory_engine", None)
        if engine is None:
            from ...memory_engine import MemoryEngine
            engine = pctx.memory_engine = MemoryEngine(pctx.db)
        return engine

    @router.get("/recall/skills")
    async def list_skills(chat_id: int, user_id: int = 0):
        store = skill_engine().skills
        await store.ensure_schema()
        return {"skills": [
            {"id": r["id"], "version": r["version_num"], "scope_chat_id": r["scope_chat_id"],
             "subject_user_id": r["subject_user_id"], "capability": r["capability"],
             "task_family": r["task_family"], "routing": json.loads(r["routing_json"]),
             "execution": json.loads(r["execution_json"])}
            for r in await store.routes(chat_id)
            if r["subject_user_id"] in (0, user_id)
        ]}

    @router.delete("/recall/skills/{skill_id}")
    async def revoke_skill(skill_id: int, chat_id: int):
        owner = int(pctx.settings.owner_id or 0)
        if not owner:
            raise HTTPException(403, "Владелец не настроен")
        try:
            return await skill_engine().skills.revoke(skill_id, chat_id=chat_id, actor_uid=owner,
                is_owner=True, mutation_key=f"panel:revoke:{skill_id}")
        except (PermissionError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc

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
        sender_name = (req.sender_name or ("Embro" if sender_id == pctx.settings.owner_id else f"user_{sender_id}")).strip()
        sender_username = (req.sender_username or (pctx.settings.owner_username if sender_id == pctx.settings.owner_id else "")).strip()

        engine = pctx.memory_engine or getattr(pctx.bot, "memory_engine", None)
        if engine is None:
            from ...memory_engine import MemoryEngine
            engine = MemoryEngine(pctx.db)
            pctx.memory_engine = engine
        s1 = await engine.recall_system1(
            chat_id=int(req.chat_id),
            query=req.query,
            sender_id=sender_id,
            thread_id=int(req.thread_id or 0),
            mode_override=req.mode_override,
            dry_run=True,
            focused_user_ids=[sender_id],
            owner_id=int(pctx.settings.owner_id or 0),
        )
        s1_report = s1.to_dict()
        stable_world_block = s1.stable_world_block

        # Mirror live tg_client.py volatile dyn_ctx (read-only, zero side-effects!)
        summary_row = await pctx.db.get_summary(int(req.chat_id))
        from ...knowledge_base import search_lore_hybrid
        matched_lore = (
            await search_lore_hybrid(
                pctx.db,
                getattr(pctx.bot, "vec_mem", None),
                query=req.query,
                focus_text=req.query,
                chat_id=int(req.chat_id),
                limit=5,
                kind="community",
            )
            if req.query
            else []
        )
        self_lore = await pctx.db.search_lore(req.query, limit=2, chat_id=int(req.chat_id), kind="self") if req.query else []
        vault_items = await pctx.db.list_media_vault(chat_id=int(req.chat_id), limit=9)
        raw_traces = await pctx.db.list_turn_traces(limit=10, chat_id=int(req.chat_id))
        recent_actions = [
            tr for tr in raw_traces
            if any(s.get("tool") not in ("final_answer", "") for s in (tr.get("steps") or []))
        ][:4]
        living_hint = ""
        living = getattr(pctx.bot, "living", None)
        if living is not None and hasattr(living, "get_cached_daily_life") and hasattr(living, "format_daily_life_hint"):
            try:
                dl = living.get_cached_daily_life()
                if dl:
                    living_hint = living.format_daily_life_hint(dl)
            except Exception:
                living_hint = ""
        base_dyn = build_dynamic_context_block(
            chat=chat,
            owner_id=int(pctx.settings.owner_id or 0),
            owner_username=str(pctx.settings.owner_username or ""),
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            summary_row=summary_row,
            matched_lore=matched_lore,
            self_lore=self_lore,
            daily_life_hint=living_hint,
            vault_items=vault_items,
            recent_actions=recent_actions,
        )
        dyn_ctx = (base_dyn + ("\n\n" + s1.rendered_dynamic_block if s1.rendered_dynamic_block else "")).strip()

        win_meta = await engine.resolve_sliding_window(
            chat_id=int(req.chat_id),
            thread_id=int(req.thread_id or 0),
            dry_run=True,
        )
        recent_msgs = list(win_meta.get("messages") or [])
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
            cur = await pctx.db.ro_conn.execute(
                """SELECT t.*, m.sender_name AS msg_sender, m.text AS msg_text
                   FROM turn_traces t
                   LEFT JOIN messages m ON m.chat_id = t.chat_id AND m.msg_id = t.trigger_msg_id
                   WHERE t.chat_id = ? ORDER BY t.id DESC LIMIT ?""",
                (int(chat_id), lim),
            )
        else:
            cur = await pctx.db.ro_conn.execute(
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
        cur = await pctx.db.ro_conn.execute(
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
