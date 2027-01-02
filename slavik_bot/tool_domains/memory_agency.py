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
    "manage_operational_skill",
    "forget_me",
    "dossier",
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
    if name == "manage_operational_skill":
        return json.dumps(await manage_operational_skill(c, args), ensure_ascii=False)
    if name == "recall":
        if c.memory_engine is None:
            return json.dumps({"ok": False, "error": "MemoryEngine не инициализирован"}, ensure_ascii=False)
        q_m = str(args.get("query") or "").strip()
        lane = str(args.get("lane") or args.get("kind") or "all").strip().lower()
        mode_ov = str(args.get("mode") or "").strip().lower() or None
        if lane == "my_trace":
            traces = await c.db.list_turn_traces(limit=300, chat_id=c.chat_id) if hasattr(c.db, "list_turn_traces") else []
            has_older_traces = len(traces) >= 300
            q_toks = [t.lower() for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{3,}", q_m)][:8]
            mid_q_m = re.search(r"#?(\d{2,10})", q_m)
            mid_q = int(args.get("msg_id") or args.get("message_id") or 0) or (int(mid_q_m.group(1)) if mid_q_m else 0)
            # 11.12: the voice of #27276 sat 770 turns back, past the newest-300 window; older turns are searched too
            if has_older_traces and (mid_q > 0 or q_toks) and hasattr(c.db, "search_turn_traces"):
                try:
                    oldest_id = min(int(t.get("id") or 0) for t in traces)
                    traces = traces + await c.db.search_turn_traces(
                        c.chat_id, before_id=oldest_id, msg_id=mid_q, words=q_toks, limit=40,
                    )
                    has_older_traces = False
                except Exception:
                    pass

            # Resolve optional participant mentioned in query for targeted matching
            q_uid = 0
            if q_m and hasattr(executor, "_resolve_user"):
                for tk in q_toks[:4]:
                    try:
                        ru, _, _ = await executor._resolve_user(tk)
                        if ru:
                            q_uid = int(ru)
                            break
                    except Exception:
                        pass

            # Batch-fetch immediate human follow-up replies to Slavik's delivered msg_ids!
            all_sent_mids: list[int] = []
            for tr in traces[:80]:
                for smid in (tr.get("sent_msg_ids") or []):
                    try:
                        mi = int(smid)
                        if mi > 0:
                            all_sent_mids.append(mi)
                    except Exception:
                        pass
            followups_by_parent: dict[int, list[dict[str, Any]]] = {}
            if all_sent_mids and getattr(c.db, "ro_conn", None) is not None:
                try:
                    uniq_mids = list(dict.fromkeys(all_sent_mids))[:150]
                    ph = ",".join("?" for _ in uniq_mids)
                    cur_fu = await c.db.ro_conn.execute(
                        f"""SELECT msg_id, reply_to_msg_id, sender_name, text, ts
                            FROM messages WHERE chat_id=? AND is_bot=0 AND reply_to_msg_id IN ({ph})
                            ORDER BY msg_id ASC LIMIT 80""",
                        [int(c.chat_id), *uniq_mids],
                    )
                    for fr in await cur_fu.fetchall():
                        p_id = int(fr["reply_to_msg_id"] or 0)
                        followups_by_parent.setdefault(p_id, []).append({
                            "msg_id": int(fr["msg_id"]),
                            "sender": str(fr["sender_name"] or ""),
                            "text": str(fr["text"] or "")[:180],
                        })
                except Exception:
                    pass

            scored_traces: list[tuple[float, dict[str, Any]]] = []
            for idx_tr, tr in enumerate(traces):
                t_steps = [s for s in (tr.get("steps") or []) if s.get("tool") not in ("final_answer", "")]
                final_txt = str(tr.get("final_text") or "").strip()
                trig_txt = str(tr.get("trigger_text") or "").strip()
                sent_ids = [int(x) for x in (tr.get("sent_msg_ids") or []) if str(x).isdigit()]
                if not t_steps and not final_txt and not sent_ids:
                    continue
                fu_list: list[dict[str, Any]] = []
                for smid in sent_ids:
                    fu_list.extend(followups_by_parent.get(smid, []))
                step_blob = " ".join(f"{s.get('tool','')} {s.get('args','')} {s.get('out','')}" for s in t_steps[:6])
                fu_blob = " ".join(f"{f['sender']} {f['text']}" for f in fu_list[:3])
                hay = f"{trig_txt} {final_txt} {step_blob} {fu_blob}".lower()

                score = 0.0
                if mid_q > 0 and (int(tr.get("trigger_msg_id") or 0) == mid_q or mid_q in sent_ids):
                    score += 10.0
                if q_uid > 0 and int(tr.get("user_id") or 0) == q_uid:
                    score += 2.5
                if q_toks:
                    hits_k = sum(1 for tk in q_toks if tk in hay)
                    if hits_k == 0 and score == 0.0:
                        continue
                    score += hits_k * 2.0 + (0.5 if hits_k == len(q_toks) else 0.0)
                else:
                    score = 1.0 - idx_tr * 0.005
                scored_traces.append((score, {"tr": tr, "steps": t_steps, "followups": fu_list}))

            scored_traces.sort(key=lambda x: (-x[0], -int(x[1]["tr"].get("id") or 0)))
            picked = scored_traces[:12]
            if not picked:
                return (
                    f"По запросу «{q_m}» среди последних {len(traces)} ходов Славика в этом чате совпадений не найдено."
                    if q_m
                    else "В этом чате пока нет записанных ходов Славика."
                )
            lines_t: list[str] = []
            for _, item in picked:
                tr = item["tr"]
                dt_s = datetime.fromtimestamp(float(tr.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
                trig_id = int(tr.get("trigger_msg_id") or 0)
                uid_t = int(tr.get("user_id") or 0)
                who_t = ""
                if uid_t > 0 and hasattr(c.db, "resolve_known_user_name"):
                    try:
                        who_t = await c.db.resolve_known_user_name(c.chat_id, uid_t)
                    except Exception:
                        who_t = ""
                req_s = str(tr.get("trigger_text") or "").replace("\n", " ").strip()[:160]
                fin_s = str(tr.get("final_text") or "").replace("\n", " ").strip()[:200]
                sent_ids = [int(x) for x in (tr.get("sent_msg_ids") or []) if str(x).isdigit()]
                step_txts = [
                    f"{s.get('tool','')}({str(s.get('args','')).replace(chr(10),' ')[:110]})"
                    + (f"→{str(s.get('out','')).replace(chr(10),' ')[:90]}" if s.get("out") else "")
                    for s in item["steps"][:4]
                ]
                err_s = str(tr.get("error") or "").strip()
                sup_s = str(tr.get("suppressed_reason") or "").strip()
                _delivery_tools = {
                    "send_voice", "send_sticker", "send_web_image", "generate_art",
                    "reply_to_message", "media_vault", "send_fandom_image", "video_to_meme",
                }
                _has_delivery_tool = any(str(s.get("tool") or "") in _delivery_tools for s in item["steps"])
                if err_s:
                    status_lbl = f"ошибка: {err_s[:80]}"
                elif sup_s:
                    status_lbl = f"пропущено: {sup_s}"
                elif sent_ids:
                    status_lbl = "доставлено " + ",".join(f"#{i}" for i in sent_ids)
                elif _has_delivery_tool:
                    status_lbl = "выполнено через медиа-инструмент (проверь доставку по шагам)"
                else:
                    status_lbl = "доставка не подтверждена (нет подтверждённых #msg_id отправки)"
                parts_l = [f"[{dt_s} запрос #{trig_id}{(' от ' + who_t) if who_t else ''}] «{req_s}»"]
                if step_txts:
                    parts_l.append("действия: " + "; ".join(step_txts))
                if fin_s:
                    parts_l.append(f"ответ Славика: «{fin_s}»")
                parts_l.append(f"исход: {status_lbl}")
                if item["followups"]:
                    fu_s = "; ".join(f"#{f['msg_id']} {f['sender']}: «{f['text'][:100]}»" for f in item["followups"][:2])
                    parts_l.append(f"реакция человека: {fu_s}")
                lines_t.append(" | ".join(parts_l))
            older_note = " (в истории могут быть более ранние ходы)" if has_older_traces else ""
            hdr_t = (
                f"Поиск по собственному опыту Славика (проверено последних ходов: {len(traces)}{older_note}, "
                f"совпадений: {len(picked)}" + (f", запрос: «{q_m}»" if q_m else "") + "):\n"
            )
            return wrap_untrusted(
                "история твоих прошлых слов и действий",
                hdr_t + "\n".join(lines_t) + "\n(Пересказывай людям простыми словами без тех-названий инструментов!)",
            )

        if lane == "artifact_history":
            # Reconstruct strict lineage of a specific delivered artifact (NO time-proximity merging & NO unrelated fallback!).
            raw_mid_arg = args.get("msg_id") or args.get("message_id") or 0
            try:
                explicit_mid = int(raw_mid_arg or 0)
            except (TypeError, ValueError):
                explicit_mid = 0
            # A number is a message only when written as one: "11 голоса" asked for the history of message 11.
            mid_m = re.search(r"(?:#|msg_id\s*[=:]\s*)(\d{2,10})", q_m) or re.fullmatch(r"\s*(\d{2,10})\s*", q_m)
            reply_mid = int(getattr(c, "reply_to_id", 0) or getattr(c, "reply_to_msg_id", 0) or 0)
            target_mid = explicit_mid or (int(mid_m.group(1)) if mid_m else 0) or reply_mid
            gaps: list[str] = []
            versions: list[dict[str, Any]] = []
            art_rows: list[dict[str, Any]] = []
            mode_ah = "targeted" if (target_mid > 0 or bool(q_m)) else "recent_index"

            def _extract_ref_keys(ag_row: dict[str, Any]) -> tuple[set[int], set[int]]:
                mids_r: set[int] = set()
                vids_r: set[int] = set()
                refs_l = ag_row.get("refs")
                if isinstance(refs_l, str):
                    try:
                        refs_l = json.loads(refs_l)
                    except Exception:
                        refs_l = []
                for ro in (refs_l if isinstance(refs_l, list) else ()):
                    if isinstance(ro, dict):
                        if ro.get("msg_id") and str(ro.get("msg_id")).isdigit():
                            mids_r.add(int(ro["msg_id"]))
                        vid_val = ro.get("vault_id") or ro.get("media_id")
                        if vid_val and str(vid_val).isdigit():
                            vids_r.add(int(vid_val))
                return mids_r, vids_r

            recent_ags: list[dict[str, Any]] = []
            if hasattr(c.db, "list_recent_art_generations"):
                recent_ags = await c.db.list_recent_art_generations(c.chat_id, limit=40)
            ag_by_mid: dict[int, dict[str, Any]] = {
                int(ag["msg_id"]): ag for ag in recent_ags if int(ag.get("msg_id") or 0) > 0
            }

            if target_mid > 0:
                ag_direct = ag_by_mid.get(target_mid)
                if ag_direct is None and hasattr(c.db, "get_art_generation"):
                    ag_direct = await c.db.get_art_generation(c.chat_id, target_mid)
                if ag_direct:
                    art_rows.append(ag_direct)
                    ag_by_mid[int(ag_direct["msg_id"])] = ag_direct
                else:
                    # Check if target_mid is a reply to an art generation (up to 3 ancestor hops) or a source ref cited by one
                    walk_mid = target_mid
                    visited_w: set[int] = set()
                    for _ in range(3):
                        if walk_mid <= 0 or walk_mid in visited_w:
                            break
                        visited_w.add(walk_mid)
                        mrow_w = await c.db.get_message_by_id(c.chat_id, walk_mid)
                        if not mrow_w:
                            break
                        p_mid = int(mrow_w.get("reply_to_msg_id") or 0)
                        if p_mid > 0:
                            ag_p = ag_by_mid.get(p_mid) or (
                                await c.db.get_art_generation(c.chat_id, p_mid)
                                if hasattr(c.db, "get_art_generation")
                                else None
                            )
                            if ag_p:
                                art_rows.append(ag_p)
                                ag_by_mid[int(ag_p["msg_id"])] = ag_p
                                break
                        walk_mid = p_mid
                    if not art_rows:
                        for ag in recent_ags:
                            r_mids, _ = _extract_ref_keys(ag)
                            if target_mid in r_mids:
                                art_rows.append(ag)

                # Expand strictly via EXPLICIT lineage links (parent_art_msg_id, ref msg_id, shared edit source ref, same job_id, direct reply chain).
                # NEVER merge unrelated drawings merely because their timestamps are close!
                if art_rows:
                    # Walk explicit parent_art_msg_id ancestors even if older than recent_ags window (up to 8 hops)
                    if hasattr(c.db, "get_art_generation"):
                        anc_queue = [int(a.get("parent_art_msg_id") or 0) for a in art_rows if int(a.get("parent_art_msg_id") or 0) > 0]
                        anc_seen: set[int] = set(ag_by_mid.keys())
                        anc_hops = 0
                        while anc_queue and anc_hops < 8:
                            p_aid = anc_queue.pop(0)
                            if p_aid <= 0 or p_aid in anc_seen:
                                continue
                            anc_seen.add(p_aid)
                            anc_hops += 1
                            try:
                                ag_anc = await c.db.get_art_generation(c.chat_id, p_aid)
                            except Exception:
                                ag_anc = None
                            if ag_anc:
                                am_anc = int(ag_anc.get("msg_id") or 0)
                                if am_anc > 0:
                                    ag_by_mid[am_anc] = ag_anc
                                    next_p = int(ag_anc.get("parent_art_msg_id") or 0)
                                    if next_p > 0 and next_p not in anc_seen:
                                        anc_queue.append(next_p)

                    reply_parent_cache: dict[int, int] = {}
                    for mid_k in ag_by_mid:
                        try:
                            mr_k = await c.db.get_message_by_id(c.chat_id, mid_k)
                            reply_parent_cache[mid_k] = int((mr_k or {}).get("reply_to_msg_id") or 0)
                        except Exception:
                            reply_parent_cache[mid_k] = 0

                    linked_ids: set[int] = {int(a["msg_id"]) for a in art_rows if int(a.get("msg_id") or 0) > 0}
                    changed = True
                    while changed:
                        changed = False
                        cur_nodes = [ag_by_mid[m] for m in list(linked_ids) if m in ag_by_mid]
                        cur_jobs = {str(a.get("job_id") or "").strip() for a in cur_nodes if str(a.get("job_id") or "").strip()}
                        cur_edit_src_mids: set[int] = set()
                        cur_edit_src_vids: set[int] = set()
                        for a in cur_nodes:
                            rm, rv = _extract_ref_keys(a)
                            if a.get("edit_mode"):
                                cur_edit_src_mids |= rm
                                cur_edit_src_vids |= rv
                        for cand_mid, cand_ag in ag_by_mid.items():
                            if cand_mid in linked_ids:
                                continue
                            c_mids, c_vids = _extract_ref_keys(cand_ag)
                            c_job = str(cand_ag.get("job_id") or "").strip()
                            c_parent = int(cand_ag.get("parent_art_msg_id") or 0)
                            cites_us = bool(c_mids & linked_ids)
                            we_cite_it = any(cand_mid in _extract_ref_keys(a)[0] for a in cur_nodes)
                            same_job = bool(c_job and c_job in cur_jobs)
                            reply_linked = (
                                reply_parent_cache.get(cand_mid, 0) in linked_ids
                                or any(reply_parent_cache.get(m, 0) == cand_mid for m in linked_ids)
                            )
                            shared_edit_src = bool(
                                cand_ag.get("edit_mode")
                                and ((c_mids & cur_edit_src_mids) or (c_vids & cur_edit_src_vids))
                            )
                            parent_linked = (
                                (c_parent > 0 and c_parent in linked_ids)
                                or any(int(a.get("parent_art_msg_id") or 0) == cand_mid for a in cur_nodes)
                            )
                            if cites_us or we_cite_it or same_job or reply_linked or shared_edit_src or parent_linked:
                                linked_ids.add(cand_mid)
                                art_rows.append(cand_ag)
                                changed = True
                else:
                    gaps.append(
                        f"артефакт #{target_mid} не найден в журнале art_generations и не связан с недавними правками — "
                        "посторонние генерации чата намеренно НЕ подставлены"
                    )
            elif q_m:
                q_tks = re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", q_m.lower())[:6]
                for ag in recent_ags:
                    hay_a = f"{ag.get('raw_request','')} {ag.get('scene_prompt','')} {ag.get('ref_notes','')}".lower()
                    if q_tks and any(tk in hay_a for tk in q_tks):
                        art_rows.append(ag)
                if not art_rows:
                    gaps.append(f"по запросу «{q_m}» в журнале art_generations совпадений не найдено (посторонние арты не подставлены)")
            else:
                art_rows = recent_ags[-5:]

            art_rows.sort(key=lambda x: int(x.get("msg_id") or 0))
            lineage_mids = {int(ag.get("msg_id") or 0) for ag in art_rows if int(ag.get("msg_id") or 0) > 0}
            parent_map: dict[int, int] = {}
            parent_inferred_map: dict[int, bool] = {}
            children_map: dict[int, list[int]] = {}
            lineage_cast_union: list[str] = []
            seen_cast_union: set[str] = set()

            def _extract_cast_loaded(ag_row: dict[str, Any]) -> list[str]:
                out_c: list[str] = []
                seen_c: set[str] = set()
                for rr in ag_row.get("refs") or []:
                    if isinstance(rr, dict) and str(rr.get("kind") or "") == "avatar":
                        nm_c = str(rr.get("name") or "").strip()
                        if nm_c and nm_c.lower() not in seen_c:
                            seen_c.add(nm_c.lower())
                            out_c.append(nm_c)
                return out_c

            for ag in art_rows:
                amid = int(ag.get("msg_id") or 0)
                p_mid = int(ag.get("parent_art_msg_id") or 0)
                p_inferred = False
                if p_mid <= 0:
                    # Prefer explicit slot #1 ref first when inferring legacy parent (mark as inferred!)
                    refs_cur = ag.get("refs") if isinstance(ag.get("refs"), list) else []
                    slot1_mids = [
                        int(rr["msg_id"])
                        for rr in refs_cur
                        if isinstance(rr, dict)
                        and int(rr.get("slot") or 0) == 1
                        and rr.get("msg_id")
                        and str(rr.get("msg_id")).isdigit()
                    ]
                    r_mids_i, _ = _extract_ref_keys(ag)
                    ordered_cands = slot1_mids + [m for m in sorted(r_mids_i) if m not in slot1_mids]
                    cand_ps = [m for m in ordered_cands if m != amid and (m in lineage_mids or m in ag_by_mid) and m < amid]
                    if cand_ps:
                        p_mid = cand_ps[0]
                        p_inferred = True
                if amid > 0:
                    parent_map[amid] = p_mid
                    parent_inferred_map[amid] = p_inferred
                    if p_mid > 0:
                        children_map.setdefault(p_mid, []).append(amid)
                if mode_ah == "targeted":
                    for nm_u in (*_extract_cast_loaded(ag), *(str(p).strip() for p in (ag.get("participants") or []) if str(p).strip())):
                        if nm_u.lower() not in seen_cast_union:
                            seen_cast_union.add(nm_u.lower())
                            lineage_cast_union.append(nm_u)

            # Select up to 12 versions while guaranteeing `target_mid` stays in window and keeping JSON compact (<32k)
            max_window = 12
            if len(art_rows) <= max_window:
                window_rows = art_rows
            else:
                window_rows = art_rows[-max_window:]
                if target_mid > 0 and not any(int(r.get("msg_id") or 0) == target_mid for r in window_rows):
                    t_row = next((r for r in art_rows if int(r.get("msg_id") or 0) == target_mid), None)
                    if t_row is not None:
                        window_rows = [t_row] + art_rows[-(max_window - 1) :]
            truncated_versions_count = max(0, len(art_rows) - len(window_rows))
            prompt_cap = 1200 if len(window_rows) > 6 else 2600

            delivered_mids: list[int] = []
            for ag in window_rows:
                amid = int(ag.get("msg_id") or 0)
                if amid > 0:
                    delivered_mids.append(amid)
                dt_a = datetime.fromtimestamp(float(ag.get("created_at") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if ag.get("created_at") else ""
                cast_loaded_v = _extract_cast_loaded(ag)
                v_entry: dict[str, Any] = {
                    "msg_id": amid,
                    "parent_art_msg_id": parent_map.get(amid, 0),
                    "child_art_msg_ids": children_map.get(amid, []),
                    "date": dt_a,
                    "kind": ag.get("kind") or "photo",
                    "model": ag.get("model") or "",
                    "edit_mode": bool(ag.get("edit_mode")),
                    "raw_request": str(ag.get("raw_request") or "")[:600],
                    "scene_prompt": str(ag.get("scene_prompt") or "")[:prompt_cap],
                    "ref_notes": str(ag.get("ref_notes") or "")[:320],
                    "refs": ag.get("refs") or [],
                    "participants": ag.get("participants") or [],
                    "cast_loaded": cast_loaded_v,
                    "qa_verdict": str(ag.get("qa_verdict") or "")[:200],
                }
                if parent_inferred_map.get(amid):
                    v_entry["parent_inferred"] = True
                versions.append(v_entry)

            # Check target message itself in messages + media_vault (covers non-art files/voices/originals too)
            target_msg_info: Optional[dict[str, Any]] = None
            if target_mid > 0:
                m_row = await c.db.get_message_by_id(c.chat_id, target_mid)
                if m_row:
                    target_msg_info = {
                        "msg_id": target_mid,
                        "sender": str(m_row.get("sender_name") or ""),
                        "is_bot": bool(m_row.get("is_bot")),
                        "reply_to_msg_id": m_row.get("reply_to_msg_id"),
                        "media_type": str(m_row.get("media_type") or ""),
                        "text": str(m_row.get("text") or "")[:300],
                        "media_desc": str(m_row.get("media_desc") or "")[:300],
                    }
                    if target_mid not in delivered_mids:
                        delivered_mids.append(target_mid)
                else:
                    gaps.append(f"сообщение #{target_mid} отсутствует в локальной таблице messages")

            # Gather human critiques / follow-up replies targeting any version in the chain
            critiques: list[dict[str, Any]] = []
            if delivered_mids and getattr(c.db, "ro_conn", None) is not None:
                try:
                    ph = ",".join("?" for _ in delivered_mids)
                    cur_cr = await c.db.ro_conn.execute(
                        f"""SELECT msg_id, reply_to_msg_id, sender_name, text, ts
                            FROM messages WHERE chat_id=? AND is_bot=0 AND reply_to_msg_id IN ({ph})
                            ORDER BY msg_id ASC LIMIT 20""",
                        [int(c.chat_id), *delivered_mids],
                    )
                    for cr in await cur_cr.fetchall():
                        critiques.append({
                            "msg_id": int(cr["msg_id"]),
                            "reply_to": int(cr["reply_to_msg_id"] or 0),
                            "sender": str(cr["sender_name"] or ""),
                            "text": str(cr["text"] or "")[:260],
                            "date": datetime.fromtimestamp(float(cr["ts"] or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if cr["ts"] else "",
                        })
                except Exception:
                    pass

            # Match vault items linked to target_mid or query
            vault_links: list[dict[str, Any]] = []
            try:
                v_items = await c.db.list_chat_media_only(c.chat_id, limit=40)
                for vi in v_items:
                    smid_v = int(vi.get("source_msg_id") or 0)
                    if (target_mid > 0 and smid_v == target_mid) or (smid_v in delivered_mids) or (q_m and str(vi.get("id")) == q_m.lstrip("V-v#")):
                        vault_links.append({
                            "media_id": int(vi["id"]),
                            "source_msg_id": smid_v,
                            "source_kind": str(vi.get("source_kind") or "manual"),
                            "is_bot_generated": is_bot_generated_media_item(vi, bot_name=c.settings.bot_name),
                            "sender_name": str(vi.get("sender_name") or ""),
                            "title": str(vi.get("title") or "")[:120],
                            "vision_desc": str(vi.get("vision_desc") or "")[:200],
                        })
            except Exception:
                pass

            # Match non-art artifact_versions (audio/voice/python_repl files + voices_used provenance)
            artifact_versions: list[dict[str, Any]] = []
            if getattr(c, "memory_engine", None) is not None and hasattr(c.memory_engine, "list_artifact_versions"):
                try:
                    av_rows = await c.memory_engine.list_artifact_versions(
                        c.chat_id, limit=40, include_owner_only=bool(c.is_owner)
                    )
                    for av in av_rows:
                        av_mid = int(av.get("msg_id") or 0)
                        av_meta = av.get("meta") if isinstance(av.get("meta"), dict) else {}
                        match_mid = (target_mid > 0 and av_mid == target_mid) or (av_mid > 0 and av_mid in delivered_mids)
                        match_q = bool(
                            q_m
                            and target_mid <= 0
                            and (
                                q_m.lower() in str(av.get("artifact_key") or "").lower()
                                or q_m.lower() in str(av_meta.get("filename") or "").lower()
                            )
                        )
                        if match_mid or match_q or (mode_ah == "recent_index" and len(artifact_versions) < 6):
                            artifact_versions.append({
                                "id": int(av.get("id") or 0),
                                "msg_id": av_mid,
                                "artifact_key": str(av.get("artifact_key") or ""),
                                "version_num": int(av.get("version_num") or 1),
                                "file_path": str(av.get("file_path") or ""),
                                "media_type": str(av_meta.get("media_type") or ""),
                                "filename": str(av_meta.get("filename") or ""),
                                **({"voices_used": av_meta["voices_used"]} if av_meta.get("voices_used") else {}),
                            })
                except Exception:
                    pass

            if not versions and not artifact_versions:
                gaps.append("записей в art_generations и artifact_versions для этого артефакта не найдено")
            if not critiques:
                gaps.append("прямых реплаев-замечаний на доставленные версии в локальной БД пока нет")

            payload_ah: dict[str, Any] = {
                "ok": True,
                "lane": "artifact_history",
                "mode": mode_ah,
                "target_msg_id": target_mid,
                "target_message": target_msg_info,
                "versions_count": len(versions),
                "versions": versions,
                "artifact_versions": artifact_versions,
                "vault_links": vault_links,
                "human_critiques": critiques,
                "provenance_gaps": gaps,
            }
            if mode_ah == "targeted":
                payload_ah["lineage_cast_union"] = lineage_cast_union
            if truncated_versions_count > 0:
                payload_ah["truncated_versions_count"] = truncated_versions_count
            return wrap_untrusted("история артефакта и правок", json.dumps(payload_ah, ensure_ascii=False, default=str))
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
        if lane == "visual":
            from ..memory_engine.visual_memory import list_personal_visual_memories
            vis_items = await list_personal_visual_memories(
                c.memory_engine, c.chat_id, query=q_m, user_id=0, limit=15
            )
            return wrap_untrusted(
                "личные визуальные и стикерные закладки",
                json.dumps({"ok": True, "lane": "visual", "count": len(vis_items), "items": vis_items}, ensure_ascii=False, default=str),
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
        _shared_groups = list(getattr(c, "shared_groups", None) or ()) if getattr(c, "is_dm", False) else []
        s1 = await c.memory_engine.recall_system1(
            chat_id=c.chat_id, query=q_m, sender_id=c.sender_id, thread_id=c.thread_id,
            mode_override=mode_ov, focused_user_ids=focused_rec, owner_id=int(c.settings.owner_id or 0),
            extra_peer_chats=_shared_groups,
        )
        d_s1 = s1.to_dict()
        try:
            from ..memory_engine.visual_memory import get_media_links_for_items
            fs_ids = [int(x.get("id") or 0) for x in (d_s1.get("facts_situations") or []) if int(x.get("id") or 0) > 0]
            if fs_ids:
                _allowed_ml_cids = [0, int(c.chat_id)] + [
                    int(g["chat_id"]) for g in _shared_groups if int(g.get("chat_id") or 0) < 0
                ]
                ml_s1 = await get_media_links_for_items(c.memory_engine, fs_ids, allowed_chat_ids=_allowed_ml_cids)
                for x in (d_s1.get("facts_situations") or []):
                    m_ls = ml_s1.get(int(x.get("id") or 0))
                    if m_ls:
                        x["media_links"] = [
                            {"source": ml["media_source"], "key": ml["media_key"], "role": ml["role_in_memory"]}
                            for ml in m_ls
                        ]
        except Exception:
            pass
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

        _open_peer_ids = (
            [int(g["chat_id"]) for g in (getattr(c, "shared_groups", None) or ()) if int(g.get("chat_id") or 0) < 0]
            if getattr(c, "is_dm", False)
            else []
        )

        async def _open_one(rf_one: str) -> dict[str, Any]:
            r_clean = str(rf_one or "").strip()
            if re.fullmatch(r"(?:F-|find[_-]?|#?F)\d+", r_clean, flags=re.I):
                from ..search_notebook import open_search_finding
                return await open_search_finding(c.db, c.chat_id, r_clean)
            if re.fullmatch(r"E-?\d+", r_clean, flags=re.I):
                from ..memory_engine.evolution import open_evolution_entry
                res_e = await open_evolution_entry(c.db, c.chat_id, r_clean)
                if res_e.get("ok"):
                    return res_e
                # 11.12: remember gave id 12434, Slavik opened «E-12434»: the record lives under #12434
                res_m = await c.memory_engine.memory_open(
                    chat_id=c.chat_id, ref=r_clean, view=view_s, extra_peer_chat_ids=_open_peer_ids, user_id=c.sender_id
                )
                if res_m.get("ok"):
                    res_m["note"] = f"{r_clean} нет среди записей опыта; открыта запись памяти #{res_m.get('id')}"
                    return res_m
                return res_e
            return await c.memory_engine.memory_open(
                chat_id=c.chat_id, ref=r_clean, view=view_s, extra_peer_chat_ids=_open_peer_ids, user_id=c.sender_id
            )

        if len(refs_in) >= 2:
            import asyncio as _asyncio
            results_o = list(
                await _asyncio.gather(*(_open_one(rf) for rf in refs_in[:6]))
            )
            read_r: list[str] = []
            for rf, res_o in zip(refs_in[:6], results_o):
                if isinstance(res_o, dict) and res_o.get("ok"):
                    read_r.extend([rf, str(res_o.get("id") or res_o.get("ref") or "")])
            if read_r:
                record_call_effect("read_refs", read_r)
            return wrap_untrusted("детали записей памяти (batch)", json.dumps({"ok": True, "items": results_o}, ensure_ascii=False))
        ref_s = refs_in[0] if refs_in else ""
        res_o = await _open_one(ref_s)
        if res_o.get("ok"):
            record_call_effect("read_refs", [ref_s, str(res_o.get("id") or res_o.get("ref") or "")])
        return wrap_untrusted("детали записи памяти", json.dumps(res_o, ensure_ascii=False))

    if name == "remember":
        if c.memory_engine is None:
            return json.dumps({"ok": False, "error": "MemoryEngine не инициализирован"}, ensure_ascii=False)
        from ..memory_engine import AuthorityTier
        stmt = normalize_owner_name(str(args.get("statement") or "").strip())
        if not stmt:
            return "Ошибка: нужен непустой statement."
        fam = str(args.get("family") or "atomic").strip().lower()
        if fam in ("domain", "lore"):
            from ..knowledge_base import upsert_learned_domain_lore
            dom_topic = str(args.get("title") or args.get("slot_key") or "").strip() or stmt[:48]
            dom_cues = [str(x) for x in (args.get("cues") if isinstance(args.get("cues"), list) else [])]
            dom_mid = int(args.get("source_msg_id") or 0) or int(c.msg_id or 0)
            dom_scope = "global" if (str(args.get("scope") or "").strip().lower() == "global" and c.is_owner) else f"chat_{int(c.chat_id)}"
            res_dom = await upsert_learned_domain_lore(
                c.db,
                chat_id=int(c.chat_id),
                topic=dom_topic,
                content=stmt,
                aliases=dom_cues,
                src_msg_ids=([dom_mid] if dom_mid > 0 else ()),
                source_tag="agent_remember",
                scope_override=dom_scope,
                vec_mem=getattr(c, "vec_mem", None),
            )
            if res_dom.get("ok") and res_dom.get("slug"):
                record_call_effect("written_refs", [str(res_dom["slug"])])
            return json.dumps(res_dom, ensure_ascii=False)
        if fam not in ("atomic", "situation", "culture", "experience", "portrait", "self_evolution"):
            fam = "atomic"
        kind = str(args.get("kind") or ("self_evolution" if fam == "self_evolution" else ("portrait_note" if fam == "portrait" else ("situation" if fam == "situation" else ("lesson" if fam == "experience" else "fact"))))).strip().lower()
        scope_raw = str(args.get("scope") or "chat").strip().lower()
        raw_media_refs = args.get("refs") if isinstance(args.get("refs"), list) else (
            args.get("media_refs") if isinstance(args.get("media_refs"), list) else []
        )
        raw_media_refs = [str(r).strip() for r in raw_media_refs if str(r or "").strip()][:10]
        parsed_media_refs: list[dict[str, str]] = []
        force_local_by_media = False
        if raw_media_refs:
            from ..memory_engine.visual_memory import parse_media_ref, refs_require_local_scope
            for rr in raw_media_refs:
                pr_m = parse_media_ref(rr, default_chat_id=int(c.chat_id))
                if pr_m is not None:
                    parsed_media_refs.append(pr_m)
            force_local_by_media = refs_require_local_scope(parsed_media_refs)
        target_cid = 0 if (scope_raw == "global" and c.is_owner and not force_local_by_media) else int(c.chat_id)
        sub_uid = c.sender_id if fam in ("atomic", "portrait") else 0
        cues = [str(x) for x in (args.get("cues") if isinstance(args.get("cues"), list) else [])]
        src_mid_arg = int(args.get("source_msg_id") or 0)
        # Controlled Self-Evolution: Slavik's voluntary sparse shift of views/habits/discoveries (never overwrites core!)
        if fam in ("self_evolution", "self") or kind in ("self_evolution", "evolution", "view_shift", "habit", "community_note", "pet_peeve", "curiosity"):
            from ..memory_engine.evolution import VALID_EVOLUTION_CATEGORIES, upsert_evolution_entry
            cat_evo = kind if kind in VALID_EVOLUTION_CATEGORIES else (
                "view" if kind in ("self_evolution", "evolution", "view_shift", "self") else "community_note"
            )
            ev_ref = f"#{src_mid_arg}" if src_mid_arg > 0 else (f"#{c.msg_id}" if int(c.msg_id or 0) > 0 else "")
            for cue_x in cues:
                if re.fullmatch(r"F-\d+", str(cue_x or "").strip(), flags=re.I):
                    ev_ref = f"{ev_ref},{cue_x}".strip(",")
            res_evo = await upsert_evolution_entry(
                c.db,
                scope_chat_id=target_cid,
                topic=str(args.get("title") or args.get("slot_key") or "").strip(),
                statement=stmt,
                category=cat_evo,
                evidence_ref=ev_ref,
                origin="finding" if (src_mid_arg > 0 and src_mid_arg != int(c.msg_id or 0)) else "self",
                salience=7,
            )
            if res_evo.get("ok") and res_evo.get("ref"):
                record_call_effect("written_refs", [str(res_evo["ref"])])
                if raw_media_refs and res_evo.get("id"):
                    try:
                        from ..memory_engine.visual_memory import link_memory_media
                        linked_e = await link_memory_media(
                            c.memory_engine,
                            item_version_id=int(res_evo["id"]),
                            scope_chat_id=target_cid,
                            refs=raw_media_refs,
                            default_chat_id=int(c.chat_id),
                        )
                        if linked_e:
                            res_evo["media_links"] = linked_e
                    except Exception:
                        pass
                try:
                    from ..search_notebook import mark_finding_promoted
                    await mark_finding_promoted(c.db, c.chat_id, msg_id=src_mid_arg)
                except Exception:
                    pass
            return json.dumps(res_evo, ensure_ascii=False)
        target_u = str(args.get("target_user") or "").strip()
        t_name_res = c.sender_name or ""
        t_uname_res = ""
        if target_u:
            try:
                t_uid, t_name, t_uname = await executor._resolve_user(target_u)
                if not t_uid or int(t_uid) <= 0:
                    raise ValueError(f"user_not_found:{target_u}")
                sub_uid = int(t_uid)
                t_name_res = t_name or target_u
                t_uname_res = t_uname or ""
                for x in (t_name, t_uname):
                    if x and x not in cues:
                        cues.append(x)
                # Keep ChatPeopleDirectory synced with nicknames/aliases Slavik learns!
                try:
                    from ..search_notebook import upsert_person
                    al_extra = [target_u] + [str(cx) for cx in cues if 2 <= len(str(cx or "").strip()) <= 36]
                    await upsert_person(c.db, c.chat_id, sub_uid, t_name_res, t_uname_res, aliases=al_extra)
                except Exception:
                    pass
            except Exception:
                # v13 safety: NEVER silently overwrite c.sender_id when explicit target_user failed to resolve!
                cands_u = list(getattr(executor, "_last_resolve_candidates", None) or [])[:5]
                return json.dumps(
                    {
                        "ok": False,
                        "error": "target_user_not_found",
                        "detail": (
                            f"Участник «{target_u}» не найден однозначно — запись не сохранена (0 точных совпадений)."
                        ),
                        "candidates": cands_u,
                    },
                    ensure_ascii=False,
                )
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
                if raw_media_refs:
                    try:
                        from ..memory_engine.visual_memory import link_memory_media
                        linked_p = await link_memory_media(
                            c.memory_engine,
                            item_version_id=int(res_p["id"]),
                            scope_chat_id=int(c.chat_id),
                            refs=raw_media_refs,
                            default_chat_id=int(c.chat_id),
                        )
                        if linked_p:
                            res_p["media_links"] = linked_p
                    except Exception:
                        pass
            return json.dumps(res_p, ensure_ascii=False)
        eff_prov = (
            "admin_policy"
            if (c.is_owner and sub_uid != c.sender_id)
            else ("self_asserted" if (c.is_owner or sub_uid == c.sender_id) else "peer_report")
        )
        default_share = (
            "local"
            if (force_local_by_media or kind == "open_loop" or sub_uid > 0 or fam in ("portrait", "experience") or bool(target_u))
            else "federated"
        )
        eff_share = "local" if force_local_by_media else str(args.get("share_scope") or default_share).strip().lower()
        source_author = c.sender_id
        if src_mid_arg and src_mid_arg != c.msg_id:
            source = await c.db.get_message_by_id(c.chat_id, src_mid_arg)
            # Older messages come from Telegram search and are absent here: keep the link, author unknown.
            source_author = int((source or {}).get("sender_id") or 0)
            if source_author != c.sender_id:
                eff_prov = "peer_report"
        reported = source_author != c.sender_id or kind in ("joke", "opinion", "hypothesis")
        if reported:
            eff_share = "local"
        res_r = await c.memory_engine.upsert_memory_item(
            chat_id=target_cid,
            family=fam,
            kind=kind,
            subject_user_id=sub_uid,
            speaker_user_id=source_author,
            slot_key=str(args.get("slot_key") or "").strip(),
            statement=stmt,
            title=str(args.get("title") or "").strip(),
            associative_cues=cues,
            provenance=eff_prov,
            authority_tier=int(AuthorityTier.PEER_ASSERTION if reported else
                               AuthorityTier.ADMIN_POLICY if c.is_owner else
                               AuthorityTier.EXPLICIT_SELF_CONFIRMATION if sub_uid == c.sender_id else AuthorityTier.PEER_ASSERTION),
            source_msg_id=int(args.get("source_msg_id") or c.msg_id or 0),
            share_scope=eff_share,
        )
        if res_r.get("ok") and res_r.get("id"):
            res_r.setdefault("ref", f"#{res_r['id']}")  # the form memory_open takes
            record_call_effect("written_refs", [f"M-{res_r['id']}"])
            if raw_media_refs:
                try:
                    from ..memory_engine.visual_memory import link_memory_media
                    linked_m = await link_memory_media(
                        c.memory_engine,
                        item_version_id=int(res_r["id"]),
                        scope_chat_id=target_cid,
                        refs=raw_media_refs,
                        default_chat_id=int(c.chat_id),
                    )
                    if linked_m:
                        res_r["media_links"] = linked_m
                except Exception:
                    pass
            try:
                from ..search_notebook import mark_finding_promoted
                f_explicit = 0
                for cx in cues:
                    m_f = re.fullmatch(r"F-(\d+)", str(cx or "").strip(), flags=re.I)
                    if m_f:
                        f_explicit = int(m_f.group(1))
                        break
                if f_explicit or src_mid_arg > 0:
                    await mark_finding_promoted(c.db, c.chat_id, finding_id=f_explicit, msg_id=src_mid_arg)
            except Exception:
                pass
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
        # Controlled Self-Evolution: edit or roll back `E-<id>` entries directly via memory_change
        if re.fullmatch(r"E-?\d+", ref_s, flags=re.I):
            from ..memory_engine.evolution import change_evolution_entry
            res_ec = await change_evolution_entry(
                c.db,
                chat_id=c.chat_id,
                ref=ref_s,
                op=op_s,
                statement=normalize_owner_name(str(args.get("statement") or "")),
                is_owner=bool(c.is_owner),
            )
            if res_ec.get("ok"):
                record_call_effect("written_refs", [str(res_ec.get("ref") or ref_s)])
                if isinstance(args.get("refs"), list):
                    try:
                        from ..memory_engine.visual_memory import link_memory_media
                        eid_num = int(re.sub(r"[^0-9]", "", str(res_ec.get("ref") or ref_s)) or 0)
                        if eid_num > 0:
                            res_ec["media_links"] = await link_memory_media(
                                c.memory_engine,
                                item_version_id=eid_num,
                                scope_chat_id=int(c.chat_id),
                                refs=[str(x) for x in args["refs"]],
                                default_chat_id=int(c.chat_id),
                                replace_existing=True,
                            )
                    except Exception:
                        pass
            return json.dumps(res_ec, ensure_ascii=False)
        # Constitution Art. 9: allow editing/deleting Slavik's self_note_* lore entries directly via memory_change
        if ref_s.lower().startswith("self_"):
            slug = ref_s.strip()
            all_l = await c.db.list_lore()
            hit = next((r for r in all_l if str(r.get("slug") or "") == slug), None)
            if not hit:
                return json.dumps({"ok": False, "error": f"Запись лора `{slug}` не найдена"}, ensure_ascii=False)
            if not slug.startswith("self_note_") and not c.is_owner:
                return json.dumps({"ok": False, "error": "forbidden", "detail": "Базовый канон self_* может менять только Embro"}, ensure_ascii=False)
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
                new_item_id = int(res_c.get("new_id") or res_c.get("id") or iid)
                wrefs = [f"M-{new_item_id}"]
                record_call_effect("written_refs", wrefs)
                if isinstance(args.get("refs"), list) and new_item_id > 0:
                    try:
                        from ..memory_engine.visual_memory import link_memory_media
                        res_c["media_links"] = await link_memory_media(
                            c.memory_engine,
                            item_version_id=new_item_id,
                            scope_chat_id=int(c.chat_id),
                            refs=[str(x) for x in args["refs"]],
                            default_chat_id=int(c.chat_id),
                            replace_existing=True,
                        )
                    except Exception:
                        pass
            return json.dumps(res_c, ensure_ascii=False)
        except PermissionError as pe:
            return json.dumps({"ok": False, "error": "forbidden", "detail": str(pe)}, ensure_ascii=False)
        except VersionConflictError as vce:
            return json.dumps({"ok": False, "error": "stale_ref", "detail": str(vce), "current": vce.current_item}, ensure_ascii=False)
        except Exception as exc:
            return f"Ошибка memory_change: {exc}"

    if name == "dossier":
        if c.memory_engine is None:
            return json.dumps({"ok": False, "error": "MemoryEngine не инициализирован"}, ensure_ascii=False)
        from ..memory_engine.dossiers import (
            get_dossier_360,
            list_chat_dossiers,
            make_entity_key,
            remove_dossier_field,
            upsert_dossier_fields,
            upsert_relation,
        )

        act = str(args.get("action") or "read").strip().lower()
        extra_cids = list(getattr(c, "shared_group_ids", None) or ()) if getattr(c, "is_dm", False) else []

        async def _resolve_endpoint(raw_target: str, kind_hint: str = "", *, require_member_for_uid: bool = False) -> tuple[str, int, str, str, str]:
            """Resolve target string to (entity_key, user_id, entity_kind, display_name, username)."""
            t_str = str(raw_target or "").strip()
            kh = str(kind_hint or "").strip().lower()
            if not t_str:
                return f"u:{int(c.sender_id)}", int(c.sender_id), "person", str(c.sender_name or ""), ""
            if re.fullmatch(r"(?:u:\d+|(?:oc|canon|bot):[a-zа-яё0-9_:]+)", t_str.lower()):
                ek_r = t_str.lower()
                if ek_r.startswith("u:"):
                    uid_ex = int(ek_r.split(":", 1)[1])
                    if require_member_for_uid and uid_ex != int(c.sender_id) and hasattr(executor, "_is_user_in_current_chat"):
                        in_cur = await executor._is_user_in_current_chat(uid_ex)
                        if not in_cur and not c.is_owner:
                            raise PermissionError(f"Участник u:{uid_ex} не найден в текущем чате")
                    return ek_r, uid_ex, "person", "", ""
                return ek_r, 0, ek_r.split(":", 1)[0], t_str.split(":", 1)[1], ""
            if kh in ("oc", "canon", "bot"):
                return make_entity_key(kh, name_or_slug=t_str), 0, kh, t_str[:64], ""
            # Try resolving as a chat member first (for person or unspecified kind)
            try:
                t_uid, t_name, t_uname = await executor._resolve_user(t_str)
                if t_uid and int(t_uid) > 0:
                    return f"u:{int(t_uid)}", int(t_uid), "person", str(t_name or t_str)[:64], str(t_uname or "")[:64]
            except ValueError as ve:
                if "неоднознач" in str(ve).lower() or "ambiguous" in str(ve).lower():
                    raise
            except Exception:
                pass
            # Fallback: existing OC/canon/bot dossier match
            existing_d = await get_dossier_360(
                c.memory_engine, c.chat_id, query=t_str, extra_chat_ids=extra_cids, include_slavik_private=False
            )
            if existing_d:
                return (
                    str(existing_d["entity_key"]),
                    int(existing_d.get("user_id") or 0),
                    str(existing_d.get("entity_kind") or "oc"),
                    str(existing_d.get("display_name") or t_str)[:64],
                    str(existing_d.get("username") or "")[:64],
                )
            fallback_kind = kh if kh in ("oc", "canon", "bot") else ("bot" if any(b in t_str.lower() for b in ("астра", "нявка", "гемини", "дипсик", "квен", "кодекс", "gpt", "бот")) else "oc")
            return make_entity_key(fallback_kind, name_or_slug=t_str), 0, fallback_kind, t_str[:64], ""

        if act == "list":
            pub_v = bool(args.get("public_view", False))
            res_l = await list_chat_dossiers(
                c.memory_engine,
                c.chat_id,
                entity_kind=str(args.get("entity_kind") or ""),
                include_relations=bool(args.get("include_relations", True)),
                extra_chat_ids=extra_cids,
                limit=40,
                public_view=pub_v,
            )
            if not bool(c.chat.get("allow_nsfw", 0)) and c.db is not None:
                from ..llm import escalate_ihkdev_nsfw
                for scid in (res_l.get("source_chat_ids") or ()):
                    if int(scid) != int(c.chat_id):
                        sc_row = await c.db.get_chat(int(scid))
                        if sc_row and sc_row.get("allow_nsfw"):
                            escalate_ihkdev_nsfw()
                            break
            return json.dumps(res_l, ensure_ascii=False)

        if act == "read":
            target_s = str(args.get("target") or "").strip()
            kh = str(args.get("entity_kind") or "").strip().lower()
            pub_v = bool(args.get("public_view", False))
            if not target_s:
                res_d = await get_dossier_360(
                    c.memory_engine,
                    c.chat_id,
                    user_id=int(c.sender_id),
                    extra_chat_ids=extra_cids,
                    include_slavik_private=(not pub_v),
                )
            else:
                ek, uid_r, _ekind, _dn, _un = await _resolve_endpoint(target_s, kh)
                res_d = await get_dossier_360(
                    c.memory_engine,
                    c.chat_id,
                    entity_key=ek,
                    user_id=uid_r,
                    query=target_s,
                    extra_chat_ids=extra_cids,
                    include_slavik_private=(not pub_v),
                )
            if not res_d:
                return json.dumps({"ok": False, "found": False, "target": target_s or str(c.sender_id)}, ensure_ascii=False)
            return json.dumps({"ok": True, "found": True, "dossier": res_d}, ensure_ascii=False)

        if act == "update":
            target_s = str(args.get("target") or "").strip()
            kh = str(args.get("entity_kind") or "").strip().lower()
            try:
                ek, uid_r, ekind, dn_r, un_r = await _resolve_endpoint(target_s, kh, require_member_for_uid=True)
            except (ValueError, PermissionError) as re_err:
                cands_u = list(getattr(executor, "_last_resolve_candidates", None) or [])[:5]
                return json.dumps(
                    {"ok": False, "error": str(re_err), "target": target_s, "candidates": cands_u},
                    ensure_ascii=False,
                )
            if kh == "person" and uid_r <= 0:
                cands_u = list(getattr(executor, "_last_resolve_candidates", None) or [])[:5]
                return json.dumps(
                    {"ok": False, "error": "target_user_not_found", "target": target_s, "candidates": cands_u},
                    ensure_ascii=False,
                )
            own_uid = 0
            if ekind == "oc":
                owner_s = str(args.get("owner_user") or "").strip()
                if owner_s:
                    try:
                        ou, _, _ = await executor._resolve_user(owner_s)
                        own_uid = int(ou or 0)
                    except Exception:
                        own_uid = 0
                elif not target_s:
                    own_uid = int(c.sender_id)
            sec_arg = str(args.get("section") or "identity").strip().lower()
            fields_arg = args.get("fields") if isinstance(args.get("fields"), dict) else None
            secs_arg = args.get("sections") if isinstance(args.get("sections"), dict) else None
            if not fields_arg and not secs_arg:
                return json.dumps({"ok": False, "error": "нужен непустой fields={...} или sections={...}"}, ensure_ascii=False)
            if uid_r > 0 and uid_r == int(c.sender_id) and (not dn_r or dn_r.isdigit()):
                dn_r = str(c.sender_name or dn_r)[:64]
            if uid_r > 0 and uid_r == int(c.sender_id) and not un_r:
                un_r = str(getattr(c, "sender_username", "") or "")[:64]
            _raw_stance = str(args.get("stance") or "").strip().lower()
            if not _raw_stance:
                _raw_stance = "self_confirmed" if (uid_r > 0 and uid_r == int(c.sender_id)) else "peer_report"
            res_u = await upsert_dossier_fields(
                c.memory_engine,
                chat_id=int(c.chat_id),
                entity_kind=ekind,
                entity_key=ek,
                user_id=uid_r,
                owner_user_id=own_uid,
                display_name=dn_r,
                raw_display_name=(str(c.sender_name or "") if (uid_r == int(c.sender_id)) else dn_r),
                username=un_r,
                visual_entity_slug=str(args.get("visual_entity_slug") or ""),
                section=sec_arg,
                fields=fields_arg,
                sections_patch=secs_arg,
                stance=_raw_stance,
                actor_uid=int(c.sender_id),
                is_admin=bool(c.is_owner),
                source_msg_id=int(args.get("source_msg_id") or c.msg_id or 0),
            )
            if res_u.get("ok") and res_u.get("entity_key"):
                record_call_effect("written_refs", [f"D-{res_u['entity_key']}"])
            return json.dumps(res_u, ensure_ascii=False)

        if act == "remove_field":
            target_s = str(args.get("target") or "").strip()
            ek, _uid_r, _ekind, _dn, _un = await _resolve_endpoint(target_s, str(args.get("entity_kind") or ""))
            res_rm = await remove_dossier_field(
                c.memory_engine,
                chat_id=int(c.chat_id),
                entity_key=ek,
                section=str(args.get("section") or ""),
                field_name=str(args.get("field_name") or ""),
                actor_uid=int(c.sender_id),
                is_admin=bool(c.is_owner),
            )
            return json.dumps(res_rm, ensure_ascii=False)

        if act == "link":
            src_s = str(args.get("src") or "").strip()
            dst_s = str(args.get("dst") or "").strip()
            if not src_s or not dst_s:
                return json.dumps({"ok": False, "error": "для link нужны src и dst"}, ensure_ascii=False)
            sk, _suid, _skind, slbl, _ = await _resolve_endpoint(src_s)
            dk, _duid, _dkind, dlbl, _ = await _resolve_endpoint(dst_s)
            res_lk = await upsert_relation(
                c.memory_engine,
                chat_id=int(c.chat_id),
                src_key=sk,
                dst_key=dk,
                src_label=slbl or src_s,
                dst_label=dlbl or dst_s,
                rel_type=str(args.get("rel_type") or "relation"),
                status=str(args.get("status") or "active"),
                ship_name=str(args.get("ship_name") or ""),
                note=str(args.get("note") or ""),
                actor_uid=int(c.sender_id),
                is_admin=bool(c.is_owner),
                source_msg_id=int(args.get("source_msg_id") or c.msg_id or 0),
            )
            if res_lk.get("ok") and res_lk.get("id"):
                record_call_effect("written_refs", [f"REL-{res_lk['id']}"])
            return json.dumps(res_lk, ensure_ascii=False)

        return json.dumps({"ok": False, "error": f"неизвестный action={act}"}, ensure_ascii=False)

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


async def manage_operational_skill(c, args):
    """Identity and authority come exclusively from the live context."""
    import hashlib
    from ..memory_engine.operational_skills import encode

    engine = c.memory_engine
    if engine is None:
        return {"ok": False, "error": "Память недоступна"}
    await engine.skills.ensure_schema()
    action = args.get("action")
    if action == "list":
        rows = await engine.skills.routes(c.chat_id)
        return {"ok": True, "skills": [
            dict(skill_id=r["id"], version=r["version_num"], capability=r["capability"],
                 task_family=r["task_family"], routing=json.loads(r["routing_json"]),
                 execution=json.loads(r["execution_json"]), subject_user_id=r["subject_user_id"],
                 scope_chat_id=r["scope_chat_id"])
            for r in rows if r["subject_user_id"] in (0, c.sender_id)
        ]}
    if not c.msg_id or c.trigger_kind in ("context_ai", "spontaneous", "proactive"):
        return {"ok": False, "error": "Нет прямого запроса"}
    allowed = ("scope", "subject_user_id", "skill_id", "capability", "task_family", "routing", "execution")
    values = {k: args[k] for k in allowed if k in args}
    authorized = False
    if not c.is_owner and (values.get("scope") == "chat" or action in ("revoke", "supersede")):
        if action == "upsert" or any(r["id"] == values.get("skill_id") and r["scope_chat_id"] and not r["subject_user_id"]
                                     for r in await engine.skills.routes(c.chat_id)):
            try:
                perms = await c.client.get_permissions(c.chat_id, c.sender_id)
                authorized = bool(perms.is_admin or perms.is_creator)
            except Exception:
                return {"ok": False, "error": "Права администратора не подтверждены"}
    message = await c.db.get_message_by_id(c.chat_id, c.msg_id)
    if not message:
        return {"ok": False, "error": "Нет источника"}
    rev = message["content_rev"]
    key = hashlib.sha256(encode([c.chat_id, c.sender_id, c.msg_id, rev, action, values]).encode()).hexdigest()
    try:
        result = await engine.skills.mutate(action, chat_id=c.chat_id, actor_uid=c.sender_id, is_owner=c.is_owner,
            chat_authorized=authorized, mutation_key="tool:" + key, source_msg_id=c.msg_id, source_content_rev=rev,
            source_turn_id=c.turn_id, **values)
    except (PermissionError, ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}
    record_call_effect("skill_version_ids", [result["id"]])
    record_call_effect("applied_parameters", {"action": action, "version": result["version"]})
    return result
