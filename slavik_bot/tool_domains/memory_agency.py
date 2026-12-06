"""Active Memory 3.0 Agency tool handlers (`recall`, `memory_open`, `remember`, `memory_change`, `forget_me`).

Pure module-level functions delegated from `ToolExecutor._execute_inner` so `ToolExecutor`
stays clean while preserving 100% of static AST facade guarantees.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..db import is_bot_generated_media_item
from ..harness import record_call_effect
from ..memory import name_match_score, normalize_owner_name

TZ_LOCAL = timezone(timedelta(hours=5))

MEMORY_TOOL_NAMES: frozenset[str] = frozenset({
    "recall",
    "memory_open",
    "remember",
    "memory_change",
    "forget_me",
})


async def handle_memory_tool(
    executor: Any,
    name: str,
    args: dict[str, Any],
    *,
    wrap_untrusted: Any,
) -> Optional[str]:
    """Execute one of the 5 Memory 3.0 agency tools; return None if `name` is not handled here."""
    c = executor.ctx
    if name == "recall":
        if c.memory_engine is None:
            return json.dumps({"ok": False, "error": "MemoryEngine не инициализирован"}, ensure_ascii=False)
        q_m = str(args.get("query") or "").strip()
        lane = str(args.get("lane") or args.get("kind") or "all").strip().lower()
        mode_ov = str(args.get("mode") or "").strip().lower() or None
        if lane == "my_trace":
            traces = await c.db.list_turn_traces(limit=15, chat_id=c.chat_id)
            lines_t: list[str] = []
            for tr in traces:
                t_steps = [s for s in (tr.get("steps") or []) if s.get("tool") not in ("final_answer", "")]
                if not t_steps:
                    continue
                dt_s = datetime.fromtimestamp(float(tr.get("ts") or 0), TZ_LOCAL).strftime("%H:%M")
                step_txts = [
                    f"{s.get('tool','')}({str(s.get('args','')).replace(chr(10),' ')[:160]})"
                    + (f" → {str(s.get('out','')).replace(chr(10),' ')[:140]}" if s.get("out") else "")
                    for s in t_steps[:6]
                ]
                lines_t.append(f"[{dt_s} на #{tr.get('trigger_msg_id', 0)}] " + " ; ".join(step_txts))
                if len(lines_t) >= 10:
                    break
            if not lines_t:
                return "В этом чате пока нет записанных цепочек действий."
            return wrap_untrusted(
                "история твоих прошлых шагов",
                "Твои последние цепочки действий в этом чате (пересказывай людям простыми словами без тех-названий!):\n"
                + "\n".join(lines_t),
            )
        if lane == "lessons":
            lessons = await c.memory_engine.list_active_lessons(c.chat_id, include_global=True, limit=12)
            return wrap_untrusted("уроки памяти", json.dumps({"ok": True, "lane": "lessons", "lessons": lessons}, ensure_ascii=False))
        if lane == "lore":
            lore = await c.db.search_lore(q_m, limit=6, chat_id=c.chat_id, kind="community")
            self_notes = await c.db.search_lore(q_m, limit=4, chat_id=c.chat_id, kind="self")
            if not self_notes and not q_m:
                all_l = await c.db.list_lore()
                self_notes = [
                    r for r in all_l
                    if str(r.get("slug") or "").startswith("self_note_")
                    and str(r.get("scope") or "global") in ("global", f"chat_{int(c.chat_id)}")
                ][:6]
            media = await c.db.search_media_vault(q_m, limit=5, chat_id=c.chat_id, exclude_generated=False)
            for m_it in media:
                m_it["is_bot_generated"] = is_bot_generated_media_item(m_it, bot_name=c.settings.bot_name)
            return wrap_untrusted(
                "лор и медиа-сейф чата",
                json.dumps({"ok": True, "lane": "lore", "lore": lore, "self_lore": self_notes, "media_vault": media}, ensure_ascii=False, default=str),
            )
        focused_rec: list[int] = [c.sender_id] if c.sender_id > 0 else []
        if q_m:
            try:
                await c.memory_engine.ensure_schema()
                cur_pn = await c.memory_engine.conn.execute(
                    """SELECT m.subject_user_id AS uid, COALESCE(p.display_name, '') AS dn, COALESCE(p.username, '') AS un
                       FROM memory_items m
                       LEFT JOIN portrait_details p ON p.item_version_id = m.id
                       WHERE m.scope_chat_id = ? AND m.family = 'portrait' AND m.status = 'active' AND m.superseded_by_id IS NULL""",
                    (int(c.chat_id),),
                )
                q_toks_r = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{3,}", q_m)][:8]
                for pr_n in await cur_pn.fetchall():
                    u_p = int(pr_n["uid"] or 0)
                    if u_p <= 0 or u_p in focused_rec:
                        continue
                    dn_p, un_p = str(pr_n["dn"] or ""), str(pr_n["un"] or "")
                    if name_match_score(q_m, dn_p, un_p) >= 0.72 or any(
                        name_match_score(tk, dn_p, un_p) >= 0.72 for tk in q_toks_r
                    ):
                        focused_rec.append(u_p)
                        if len(focused_rec) >= 6:
                            break
            except Exception:
                pass
        s1 = await c.memory_engine.recall_system1(
            chat_id=c.chat_id, query=q_m, sender_id=c.sender_id, thread_id=c.thread_id,
            mode_override=mode_ov, focused_user_ids=focused_rec, owner_id=int(c.settings.owner_id or 0),
        )
        d_s1 = s1.to_dict()
        if lane == "facts":
            d_s1["facts_situations"] = [x for x in d_s1["facts_situations"] if x["family"] == "atomic"]
            d_s1["portraits"] = []
            d_s1["open_loops"] = []
            d_s1["graph_pointers"] = []
        elif lane == "situations":
            d_s1["facts_situations"] = [x for x in d_s1["facts_situations"] if x["family"] == "situation"]
            d_s1["portraits"] = []
            d_s1["open_loops"] = []
        elif lane == "portraits":
            d_s1["facts_situations"] = []
            d_s1["open_loops"] = []
            d_s1["graph_pointers"] = []
        elif lane == "open_loops":
            d_s1["facts_situations"] = []
            d_s1["portraits"] = []
            d_s1["graph_pointers"] = []
        d_s1["counts"] = {
            "facts_situations": len(d_s1["facts_situations"]),
            "portraits": len(d_s1["portraits"]),
            "open_loops": len(d_s1["open_loops"]),
            "graph_pointers": len(d_s1["graph_pointers"]),
        }
        return wrap_untrusted("записи памяти чата", json.dumps(d_s1, ensure_ascii=False))

    if name == "memory_open":
        if c.memory_engine is None:
            return json.dumps({"ok": False, "error": "MemoryEngine не инициализирован"}, ensure_ascii=False)
        refs_in: list[str] = []
        if isinstance(args.get("refs"), list):
            for rf in args.get("refs"):
                s = str(rf or "").strip()
                if s and s not in refs_in:
                    refs_in.append(s)
        ref_single = str(args.get("ref") or "").strip()
        if ref_single and ref_single not in refs_in:
            refs_in.insert(0, ref_single)
        view_s = str(args.get("view") or "summary").strip().lower()
        if len(refs_in) >= 2:
            import asyncio as _asyncio
            results_o = list(
                await _asyncio.gather(
                    *(c.memory_engine.memory_open(chat_id=c.chat_id, ref=rf, view=view_s) for rf in refs_in[:6])
                )
            )
            read_r: list[str] = []
            for rf, res_o in zip(refs_in[:6], results_o):
                if isinstance(res_o, dict) and res_o.get("ok"):
                    read_r.extend([rf, str(res_o.get("id") or "")])
            if read_r:
                record_call_effect("read_refs", read_r)
            return wrap_untrusted("детали записей памяти (batch)", json.dumps({"ok": True, "items": results_o}, ensure_ascii=False))
        ref_s = refs_in[0] if refs_in else ""
        res_o = await c.memory_engine.memory_open(chat_id=c.chat_id, ref=ref_s, view=view_s)
        if res_o.get("ok"):
            record_call_effect("read_refs", [ref_s, str(res_o.get("id") or "")])
        return wrap_untrusted("детали записи памяти", json.dumps(res_o, ensure_ascii=False))

    if name == "remember":
        if c.memory_engine is None:
            return json.dumps({"ok": False, "error": "MemoryEngine не инициализирован"}, ensure_ascii=False)
        from ..memory_engine import AuthorityTier
        stmt = normalize_owner_name(str(args.get("statement") or "").strip())
        if not stmt:
            return "Ошибка: нужен непустой statement."
        fam = str(args.get("family") or "atomic").strip().lower()
        if fam not in ("atomic", "situation", "culture", "experience", "portrait"):
            fam = "atomic"
        kind = str(args.get("kind") or ("portrait_note" if fam == "portrait" else ("situation" if fam == "situation" else ("lesson" if fam == "experience" else "fact")))).strip().lower()
        scope_raw = str(args.get("scope") or "chat").strip().lower()
        target_cid = 0 if (scope_raw == "global" and c.is_owner) else int(c.chat_id)
        sub_uid = c.sender_id if fam in ("atomic", "portrait") else 0
        cues = [str(x) for x in (args.get("cues") if isinstance(args.get("cues"), list) else [])]
        target_u = str(args.get("target_user") or "").strip()
        t_name_res = c.sender_name or ""
        t_uname_res = ""
        if target_u:
            try:
                t_uid, t_name, t_uname = await executor._resolve_user(target_u)
                sub_uid = int(t_uid)
                t_name_res = t_name or target_u
                t_uname_res = t_uname or ""
                for x in (t_name, t_uname):
                    if x and x not in cues:
                        cues.append(x)
            except Exception:
                cues.append(target_u[:48])
        if fam == "portrait" or kind in ("portrait_note", "portrait_trait", "portrait"):
            if int(sub_uid or 0) <= 0:
                return json.dumps({"ok": False, "error": "Не удалось определить target_user для portrait_note"}, ensure_ascii=False)
            res_p = await c.memory_engine.nudge_portrait(
                chat_id=int(c.chat_id),
                user_id=int(sub_uid),
                display_name=t_name_res[:64],
                username=t_uname_res[:64],
                dynamic_note=stmt[:220],
                authority_tier=int(AuthorityTier.ADMIN_POLICY if c.is_owner else AuthorityTier.PEER_ASSERTION),
            )
            if res_p.get("ok") and res_p.get("id"):
                record_call_effect("written_refs", [f"P-{res_p['id']}"])
            return json.dumps(res_p, ensure_ascii=False)
        res_r = await c.memory_engine.upsert_memory_item(
            chat_id=target_cid,
            family=fam,
            kind=kind,
            subject_user_id=sub_uid,
            speaker_user_id=c.sender_id,
            slot_key=str(args.get("slot_key") or "").strip(),
            statement=stmt,
            title=str(args.get("title") or "").strip(),
            associative_cues=cues,
            provenance="self_asserted" if (c.is_owner or sub_uid == c.sender_id) else "peer_report",
            authority_tier=int(AuthorityTier.ADMIN_POLICY if c.is_owner else (AuthorityTier.EXPLICIT_SELF_CONFIRMATION if sub_uid == c.sender_id else AuthorityTier.PEER_ASSERTION)),
            source_msg_id=int(args.get("source_msg_id") or c.msg_id or 0),
            share_scope=str(args.get("share_scope") or ("local" if kind == "open_loop" else "federated")).strip().lower(),
        )
        if res_r.get("ok") and res_r.get("id"):
            record_call_effect("written_refs", [f"M-{res_r['id']}"])
        if res_r.get("ok") and fam in ("culture", "situation", "experience"):
            try:
                if target_cid == 0:
                    await c.memory_engine.refresh_global_snapshots()
                else:
                    await c.memory_engine.publish_world_snapshot(c.chat_id, force=False)
            except Exception:
                pass
        return json.dumps(res_r, ensure_ascii=False)

    if name == "memory_change":
        if c.memory_engine is None:
            return json.dumps({"ok": False, "error": "MemoryEngine 3.0 не инициализирован"}, ensure_ascii=False)
        from ..memory_engine import AuthorityTier, VersionConflictError
        ref_s = str(args.get("ref") or "").strip()
        op_s = str(args.get("op") or "").strip().lower()
        # Constitution Art. 9: allow editing/deleting Slavik's self_note_* lore entries directly via memory_change
        if ref_s.lower().startswith("self_"):
            slug = ref_s.strip()
            all_l = await c.db.list_lore()
            hit = next((r for r in all_l if str(r.get("slug") or "") == slug), None)
            if not hit:
                return json.dumps({"ok": False, "error": f"Запись лора `{slug}` не найдена"}, ensure_ascii=False)
            if not slug.startswith("self_note_") and not c.is_owner:
                return json.dumps({"ok": False, "error": "forbidden", "detail": "Базовый канон self_* может менять только Owner"}, ensure_ascii=False)
            hit_scope = str(hit.get("scope") or "global")
            if hit_scope != "global" and hit_scope != f"chat_{int(c.chat_id)}" and not c.is_owner:
                return json.dumps({"ok": False, "error": "forbidden", "detail": "Чужая чат-запись self_note_*"}, ensure_ascii=False)
            if op_s in ("delete", "archive", "retract", "remove"):
                await c.db.delete_lore(slug)
                record_call_effect("written_refs", [slug])
                return json.dumps({"ok": True, "slug": slug, "op": "deleted"}, ensure_ascii=False)
            new_stmt = normalize_owner_name(str(args.get("statement") or "").strip())
            if not new_stmt:
                return json.dumps({"ok": False, "error": "Нужен непустой statement для правки self_note"}, ensure_ascii=False)
            prev_c = str(hit.get("content") or "").split(" Раньше думал:")[0].strip()
            if prev_c and prev_c.split(" (сам сказал")[0].strip() != new_stmt:
                updated_c = f"{new_stmt} Раньше думал: {prev_c[:200]}"
            else:
                updated_c = new_stmt
            await c.db.upsert_lore(
                slug,
                str(hit.get("title") or slug)[:60],
                str(hit.get("aliases") or "")[:240],
                updated_c[:700],
                str(hit.get("image_path") or ""),
                hit_scope,
            )
            record_call_effect("written_refs", [slug])
            return json.dumps({"ok": True, "slug": slug, "op": "updated", "content": updated_c[:700]}, ensure_ascii=False)
        iid = int(re.sub(r"[^0-9]", "", ref_s) or 0)
        if not iid:
            return "Ошибка: нужен корректный ref (#id или self_note_*)."
        exp_v = int(args["expected_version"]) if args.get("expected_version") is not None else None
        raw_mrefs = args.get("merge_refs") if isinstance(args.get("merge_refs"), list) else []
        merge_ids = [
            int(re.sub(r"[^0-9]", "", str(r or "")) or 0)
            for r in raw_mrefs
        ]
        merge_ids = [m for m in merge_ids if m > 0 and m != iid]
        try:
            res_c = await c.memory_engine.change_item(
                item_id=iid,
                op=op_s,
                expected_version=exp_v,
                statement=normalize_owner_name(str(args.get("statement") or "")),
                source_msg_id=int(c.msg_id or 0),
                actor_user_id=int(c.sender_id or 0),
                authority_tier=int(AuthorityTier.ADMIN_POLICY if c.is_owner else AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
                reason=str(args.get("reason") or ""),
                expected_chat_id=int(c.chat_id),
                merge_ids=merge_ids or None,
            )
            if res_c.get("ok"):
                wrefs = [f"M-{res_c.get('new_id') or res_c.get('id') or iid}"]
                record_call_effect("written_refs", wrefs)
            return json.dumps(res_c, ensure_ascii=False)
        except PermissionError as pe:
            return json.dumps({"ok": False, "error": "forbidden", "detail": str(pe)}, ensure_ascii=False)
        except VersionConflictError as vce:
            return json.dumps({"ok": False, "error": "stale_ref", "detail": str(vce), "current": vce.current_item}, ensure_ascii=False)
        except Exception as exc:
            return f"Ошибка memory_change: {exc}"

    if name == "forget_me":
        if c.memory_engine is None:
            return "MemoryEngine не инициализирован."
        scope = str(args.get("scope") or "chat").strip().lower()
        all_c = (scope == "all") and bool(c.is_dm)
        rcpt = await c.memory_engine.forget_user(chat_id=c.chat_id, user_id=c.sender_id, all_chats=all_c)
        scope_lbl = "во всех чатах" if all_c else "в этом чате"
        return (
            f"Готово ({scope_lbl}): стёрто записей памяти={rcpt['erased_items']}, "
            f"общих в карантине={rcpt['quarantined_shared_items']} (+ поставлен барьер забвения)."
        )

    return None
