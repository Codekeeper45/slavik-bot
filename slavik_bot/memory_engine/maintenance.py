"""Maintenance, erasure (`forget_user`), deduplication, jobs, export & online backup helpers for MemoryEngine.

Extracted from `engine.py` to keep `MemoryEngine` well under monolith budgets while preserving
100% API compatibility via thin delegate methods.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from .local_dense import LocalStaticDenseIndex
from .schema import LEGACY_MEMORY_TABLES
from ..telemetry import emit_event

log = logging.getLogger("slavik.memory3")


async def forget_user(
    engine: Any,
    *,
    chat_id: int,
    user_id: int,
    all_chats: bool = False,
    norm_alias_fn: Any,
    scope_token_fn: Any,
) -> dict[str, Any]:
    """Full Unified Memory `forget_me` cascade (100% self-contained, zero legacy dependencies)."""
    await engine.ensure_schema()
    now = time.time()
    uid = int(user_id)
    cid = 0 if all_chats else int(chat_id)
    affected_ids: list[int] = []
    user_msg_ids_by_chat: dict[int, list[int]] = {}
    user_vault_ids: list[int] = []

    async with engine.db._write_lock:
        g_ep, c_ep = await engine._bump_memory_epoch_locked(chat_id, uid, all_chats=all_chats, now=now)

        # Purge derived analysis too. A summary cannot be safely split back into individual authors.
        from ..analysis_jobs import erase_user_locked
        await erase_user_locked(engine.conn, cid, uid, now)
        await engine.db.flight.erase_locked(cid)

        # Collect known user aliases/usernames BEFORE deleting aliases so we can quarantine unlinked text mentions too!
        alias_terms: set[str] = set()
        if all_chats:
            cur_ua = await engine.conn.execute("SELECT alias_norm, display FROM entity_aliases WHERE user_id = ?", (uid,))
            cur_up = await engine.conn.execute(
                "SELECT p.display_name, p.username FROM portrait_details p JOIN memory_items m ON m.id = p.item_version_id WHERE m.subject_user_id = ?",
                (uid,),
            )
        else:
            cur_ua = await engine.conn.execute("SELECT alias_norm, display FROM entity_aliases WHERE chat_id = ? AND user_id = ?", (cid, uid))
            cur_up = await engine.conn.execute(
                "SELECT p.display_name, p.username FROM portrait_details p JOIN memory_items m ON m.id = p.item_version_id WHERE m.scope_chat_id = ? AND m.subject_user_id = ?",
                (cid, uid),
            )
        for ar in await cur_ua.fetchall():
            for val in (ar["alias_norm"], ar["display"]):
                nv = norm_alias_fn(str(val or ""))
                if len(nv) >= 4:
                    alias_terms.add(nv)
        for pr in await cur_up.fetchall():
            for val in (pr["display_name"], pr["username"]):
                nv = norm_alias_fn(str(val or ""))
                if len(nv) >= 4:
                    alias_terms.add(nv)

        scope_sql = "" if all_chats else "AND m.scope_chat_id = ?"
        params = (uid,) if all_chats else (uid, cid)
        cur_aff = await engine.conn.execute(
            f"""SELECT DISTINCT m.id, m.scope_chat_id, m.family, m.subject_user_id
                FROM memory_items m
                LEFT JOIN memory_item_people p ON p.item_version_id = m.id
                WHERE (m.subject_user_id = ? OR p.user_id = ?) {scope_sql}""",
            (uid, *params),
        )
        affected = [dict(r) for r in await cur_aff.fetchall()]
        affected_id_set = {int(r["id"]) for r in affected}

        if alias_terms:
            if all_chats:
                cur_ul = await engine.conn.execute(
                    "SELECT id, scope_chat_id, family, subject_user_id, statement FROM memory_items WHERE subject_user_id = 0 AND status IN ('active', 'cooling')"
                )
            else:
                cur_ul = await engine.conn.execute(
                    "SELECT id, scope_chat_id, family, subject_user_id, statement FROM memory_items WHERE scope_chat_id = ? AND subject_user_id = 0 AND status IN ('active', 'cooling')",
                    (cid,),
                )
            for ur in await cur_ul.fetchall():
                uiid = int(ur["id"])
                if uiid in affected_id_set:
                    continue
                st_norm = norm_alias_fn(str(ur["statement"] or ""))
                if any(re.search(rf"(?<!\w){re.escape(at)}(?!\w)", st_norm) for at in alias_terms):
                    affected.append({
                        "id": uiid,
                        "scope_chat_id": int(ur["scope_chat_id"]),
                        "family": str(ur["family"]),
                        "subject_user_id": 0,
                    })
                    affected_id_set.add(uiid)

        erased_cnt = 0
        quarantined_cnt = 0
        touched_chats: set[int] = set()
        for r in affected:
            iid = int(r["id"])
            affected_ids.append(iid)
            rcid = int(r["scope_chat_id"])
            touched_chats.add(rcid)
            if r["family"] in ("situation", "culture") and int(r["subject_user_id"]) != uid:
                await engine.conn.execute(
                    "UPDATE memory_items SET status = 'quarantined', modified_at = ? WHERE id = ?",
                    (now, iid),
                )
                quarantined_cnt += 1
            else:
                await engine.conn.execute(
                    "UPDATE memory_items SET status = 'erased', statement = '[удалено по запросу приватности]', associative_cues = '', modified_at = ? WHERE id = ?",
                    (now, iid),
                )
                await engine.conn.execute(
                    "UPDATE portrait_details SET display_name = '', username = '', debate_style = '', dynamic_note = '' WHERE item_version_id = ?",
                    (iid,),
                )
                erased_cnt += 1
            await engine.conn.execute("UPDATE memory_evidence SET snippet = '' WHERE item_version_id = ?", (iid,))
            await engine.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (iid,))
            await engine.conn.execute("UPDATE memory_edges SET active = 0 WHERE src_version = ? OR dst_version = ?", (iid, iid))
            try:
                await engine.conn.execute("DELETE FROM memory_media_links WHERE item_version_id = ?", (iid,))
            except Exception:
                pass

        await engine.conn.execute(
            "DELETE FROM visual_sightings WHERE (subject_id=? OR source_user=?) AND (? OR chat_id=?)",
            (uid, uid, int(all_chats), cid),
        )
        await engine.conn.execute("DELETE FROM emotion_state WHERE user_id=? AND (? OR chat_id=?)",
                                  (uid, int(all_chats), cid))
        for pair in list(engine.db.scene_heat):
            if pair[1] == uid and (all_chats or pair[0] == cid):
                del engine.db.scene_heat[pair]
        for pair in list(getattr(engine.db, "scene_personas", ())):
            if pair[1] == uid and (all_chats or pair[0] == cid):
                del engine.db.scene_personas[pair]
        if all_chats:
            await engine.conn.execute("DELETE FROM entity_aliases WHERE user_id = ?", (uid,))
            await engine.conn.execute("DELETE FROM relationship_events WHERE user_id = ?", (uid,))
            try:
                await engine.conn.execute("DELETE FROM chat_people_directory WHERE user_id = ?", (uid,))
            except Exception:
                pass
        else:
            await engine.conn.execute("DELETE FROM entity_aliases WHERE chat_id = ? AND user_id = ?", (cid, uid))
            await engine.conn.execute("DELETE FROM relationship_events WHERE chat_id = ? AND user_id = ?", (cid, uid))
            try:
                await engine.conn.execute("DELETE FROM chat_people_directory WHERE chat_id = ? AND user_id = ?", (cid, uid))
            except Exception:
                pass
        from .dossiers import erase_user_dossiers
        erased_dossiers = await erase_user_dossiers(engine, cid, uid, all_chats=all_chats)
        if alias_terms:
            cur_re = await engine.conn.execute(
                "SELECT id, summary FROM relationship_events" if all_chats else "SELECT id, summary FROM relationship_events WHERE chat_id = ?",
                () if all_chats else (cid,),
            )
            del_re_ids = [
                int(r["id"]) for r in await cur_re.fetchall()
                if any(re.search(rf"(?<!\w){re.escape(at)}(?!\w)", norm_alias_fn(str(r["summary"] or ""))) for at in alias_terms)
            ]
            for rid_e in del_re_ids:
                await engine.conn.execute("DELETE FROM relationship_events WHERE id = ?", (rid_e,))

        try:
            if all_chats:
                cur_um = await engine.conn.execute("SELECT chat_id, msg_id FROM messages WHERE sender_id = ?", (uid,))
                cur_uv = await engine.conn.execute("SELECT id, file_path FROM media_vault WHERE added_by = ?", (uid,))
                await engine.conn.execute("DELETE FROM media_vault WHERE added_by = ?", (uid,))
                await engine.conn.execute("DELETE FROM turn_traces WHERE user_id = ?", (uid,))
                await engine.conn.execute("DELETE FROM agenda_items WHERE created_by = ?", (uid,))
                for tbl_p, col_p in (("decision_log", "user_id"), ("chat_feedback", "actor_user_id"), ("model_usage_log", "user_id")):
                    try:
                        await engine.conn.execute(f"DELETE FROM {tbl_p} WHERE {col_p} = ?", (uid,))
                    except Exception:
                        pass
            else:
                cur_um = await engine.conn.execute("SELECT chat_id, msg_id FROM messages WHERE chat_id = ? AND sender_id = ?", (cid, uid))
                cur_uv = await engine.conn.execute("SELECT id, file_path FROM media_vault WHERE chat_id = ? AND added_by = ?", (cid, uid))
                await engine.conn.execute("DELETE FROM media_vault WHERE chat_id = ? AND added_by = ?", (cid, uid))
                await engine.conn.execute("DELETE FROM turn_traces WHERE chat_id = ? AND user_id = ?", (cid, uid))
                await engine.conn.execute("DELETE FROM agenda_items WHERE chat_id = ? AND created_by = ?", (cid, uid))
                for tbl_p, col_p in (("decision_log", "user_id"), ("chat_feedback", "actor_user_id"), ("model_usage_log", "user_id")):
                    try:
                        await engine.conn.execute(f"DELETE FROM {tbl_p} WHERE chat_id = ? AND {col_p} = ?", (cid, uid))
                    except Exception:
                        pass
            for mr in await cur_um.fetchall():
                user_msg_ids_by_chat.setdefault(int(mr["chat_id"]), []).append(int(mr["msg_id"]))
            for vr in await cur_uv.fetchall():
                user_vault_ids.append(int(vr["id"]))
                fp = str(vr["file_path"] or "").strip()
                if fp:
                    try:
                        Path(fp).unlink(missing_ok=True)
                    except Exception:
                        pass
            for mc_id, mids in user_msg_ids_by_chat.items():
                if mids:
                    sc_tok = scope_token_fn(mc_id)
                    for i in range(0, len(mids), 400):
                        chunk = [str(x) for x in mids[i : i + 400]]
                        ph_m = ",".join("?" for _ in chunk)
                        await engine.conn.execute(
                            f"DELETE FROM media_ocr_fts WHERE scope = ? AND source_kind = 'msg' AND source_ref IN ({ph_m})",
                            (sc_tok, *chunk),
                        )
                        await engine.conn.execute(
                            f"DELETE FROM media_ocr_index WHERE chat_id = ? AND source_kind = 'msg' AND source_ref IN ({ph_m})",
                            (mc_id, *chunk),
                        )
                        msg_mkeys = [f"msg:{mc_id}:{x}" for x in chunk]
                        try:
                            await engine.conn.execute(
                                f"DELETE FROM memory_media_links WHERE media_source = 'chat_msg' AND media_key IN ({ph_m})",
                                msg_mkeys,
                            )
                        except Exception:
                            pass
            if user_vault_ids:
                for i in range(0, len(user_vault_ids), 400):
                    chunk = [str(x) for x in user_vault_ids[i : i + 400]]
                    ph_v = ",".join("?" for _ in chunk)
                    await engine.conn.execute(f"DELETE FROM media_ocr_fts WHERE source_kind = 'vault' AND source_ref IN ({ph_v})", chunk)
                    await engine.conn.execute(f"DELETE FROM media_ocr_index WHERE source_kind = 'vault' AND source_ref IN ({ph_v})", chunk)
                    v_mkeys = [f"vault:{x}" for x in chunk]
                    try:
                        await engine.conn.execute(
                            f"DELETE FROM memory_media_links WHERE media_source = 'vault' AND media_key IN ({ph_v})",
                            v_mkeys,
                        )
                        await engine.conn.execute(
                            f"DELETE FROM sent_media_log WHERE media_source = 'vault' AND media_key IN ({ph_v})",
                            v_mkeys,
                        )
                    except Exception:
                        pass
            # Multi-participant generated arts: preserve the group art file, scrub only the erased user's attribution
            if alias_terms:
                try:
                    cur_ag = await engine.conn.execute(
                        "SELECT chat_id, msg_id, participants_json, ref_notes FROM art_generations"
                        if all_chats
                        else "SELECT chat_id, msg_id, participants_json, ref_notes FROM art_generations WHERE chat_id = ?",
                        () if all_chats else (cid,),
                    )
                    for ag in await cur_ag.fetchall():
                        ag_cid = int(ag["chat_id"])
                        ag_mid = int(ag["msg_id"])
                        raw_p = str(ag["participants_json"] or "[]")
                        raw_rn = str(ag["ref_notes"] or "")
                        changed_ag = False
                        try:
                            plist = json.loads(raw_p)
                            if isinstance(plist, list):
                                new_pl = [
                                    p for p in plist
                                    if not any(
                                        re.search(rf"(?<!\w){re.escape(at)}(?!\w)", norm_alias_fn(str(p or "")))
                                        for at in alias_terms
                                    )
                                ]
                                if len(new_pl) != len(plist):
                                    raw_p = json.dumps(new_pl, ensure_ascii=False)
                                    changed_ag = True
                        except Exception:
                            pass
                        if raw_rn and any(
                            re.search(rf"(?<!\w){re.escape(at)}(?!\w)", norm_alias_fn(raw_rn))
                            for at in alias_terms
                        ):
                            raw_rn = "[участник скрыт по запросу приватности]"
                            changed_ag = True
                        if changed_ag:
                            await engine.conn.execute(
                                "UPDATE art_generations SET participants_json = ?, ref_notes = ? WHERE chat_id = ? AND msg_id = ?",
                                (raw_p, raw_rn, ag_cid, ag_mid),
                            )
                except Exception:
                    pass
        except Exception as e_aux:
            log.debug("forget_user auxiliary cleanup note: %s", e_aux)

        receipt = {
            "user_id": uid,
            "scope_chat_id": cid,
            "all_chats": all_chats,
            "cutoff_ts": now,
            "epochs": {"global": g_ep, "chat": c_ep},
            "erased_items": erased_cnt,
            "quarantined_shared_items": quarantined_cnt,
        }
        await engine.conn.execute(
            """INSERT INTO memory_erasure_fences(chat_id, user_id, global_epoch, chat_epoch, cutoff_ts, receipt_json, created_at)
               VALUES(?, ?, ?, ?, ?, ?, ?)""",
            (cid, uid, g_ep, c_ep, now, json.dumps(receipt, ensure_ascii=False), now),
        )
        global_invalidated = bool(all_chats or (0 in touched_chats))
        inv_chats: list[int] = []
        if global_invalidated:
            cur_sn_all = await engine.conn.execute("SELECT chat_id FROM memory_snapshots")
            inv_chats = sorted({int(r["chat_id"]) for r in await cur_sn_all.fetchall()} | touched_chats | set(user_msg_ids_by_chat.keys()))
            await engine.conn.execute("DELETE FROM memory_snapshots")
            await _drop_chat_arcs(engine.conn)
            try:
                await engine.conn.execute("UPDATE chat_summaries SET rolling_summary = '', daily_pulse = ''")
            except Exception:
                pass
        else:
            inv_chats = sorted(touched_chats | {int(chat_id)})
            if inv_chats:
                await _drop_chat_arcs(engine.conn, inv_chats)
                ph_inv = ",".join("?" for _ in inv_chats)
                await engine.conn.execute(f"DELETE FROM memory_snapshots WHERE chat_id IN ({ph_inv})", inv_chats)
                try:
                    await engine.conn.execute(
                        f"UPDATE chat_summaries SET rolling_summary = '', daily_pulse = '' WHERE chat_id IN ({ph_inv})",
                        inv_chats,
                    )
                except Exception:
                    pass
        await engine.conn.commit()

    if affected_ids:
        await engine._delete_vec_items(affected_ids)
    if hasattr(engine.db, "_delete_vec_by_query"):
        try:
            for mc_id, mids in user_msg_ids_by_chat.items():
                for i in range(0, len(mids), 400):
                    chunk = mids[i : i + 400]
                    ph_m = ",".join("?" for _ in chunk)
                    await engine.db._delete_vec_by_query(
                        f"chat_id = ? AND kind = 'msg' AND ref_id IN ({ph_m})",
                        [mc_id, *chunk],
                        commit=True,
                    )
            if user_vault_ids:
                for i in range(0, len(user_vault_ids), 400):
                    chunk = user_vault_ids[i : i + 400]
                    ph_v = ",".join("?" for _ in chunk)
                    await engine.db._delete_vec_by_query(
                        f"kind = 'vault' AND ref_id IN ({ph_v})",
                        chunk,
                        commit=True,
                    )
        except Exception as e_vdel:
            log.debug("forget_user vec_index msg/vault purge note: %s", e_vdel)
    engine._fence_rev += 1
    engine._eligible_cache.clear()
    engine._null_cache.clear()
    for tc in inv_chats:
        engine._bump_corpus_rev(tc)
        await engine.publish_world_snapshot(tc, force=True)
    emit_event(
        "memory_forget",
        chat_id=cid,
        user_id=uid,
        ok=True,
        echo_info=True,
        data={
            **receipt,
            "invalidated_chats": inv_chats[:12],
            "purged_vault_count": len(user_vault_ids),
            "purged_msg_chats": len(user_msg_ids_by_chat),
        },
    )
    return receipt


async def _drop_chat_arcs(conn: Any, chat_ids: Any = None) -> None:
    """Day/week arcs retell what people said and promised, so they are forgotten together with the summaries.
    The nightly pass rebuilds the last days without anything behind an erasure fence."""
    prefixes = ("chat_day_arcs_", "chat_week_arcs_", "day_week_done_")
    if chat_ids is None:
        for pre in prefixes:
            await conn.execute("DELETE FROM settings WHERE substr(key, 1, ?) = ?", (len(pre), pre))
        return
    for cid in chat_ids:
        await conn.execute("DELETE FROM settings WHERE key IN (?, ?, ?)", tuple(f"{pre}{int(cid)}" for pre in prefixes))


async def purge_legacy_and_reset_chatter_memory(engine: Any, *, wipe_memory_items: bool = False) -> dict[str, Any]:
    await engine.ensure_schema()
    dropped: list[str] = []
    async with engine.db._write_lock:
        for tbl in LEGACY_MEMORY_TABLES:
            cur_t = await engine.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
            if await cur_t.fetchone():
                await engine.conn.execute(f"DROP TABLE IF EXISTS {tbl}")
                dropped.append(tbl)
        if wipe_memory_items:
            for t_clear in (
                "memory_items", "memory_evidence", "memory_derivations", "memory_item_people",
                "entity_aliases", "situation_details", "portrait_details", "memory_edges",
                "memory_snapshots", "memory_verified_uses", "memory_null_calibrations",
                "relationship_events", "dream_logs", "chat_people_directory", "search_findings", "self_evolution",
                "memory_media_links", "sent_media_log",
            ):
                await engine.conn.execute(f"DELETE FROM {t_clear}")
            await engine.conn.execute("DELETE FROM memory_fts_v3")
            await _drop_chat_arcs(engine.conn)
        await engine.conn.commit()
    stale_vec_deleted = 0
    if hasattr(engine.db, "_delete_vec_by_query"):
        if wipe_memory_items:
            stale_vec_deleted = await engine.db._delete_vec_by_query(
                "kind IN ('palace', 'experience', 'lore', 'memory_item')", [], commit=True
            )
        else:
            stale_vec_deleted = await engine.db._delete_vec_by_query(
                "kind IN ('palace', 'experience', 'lore')", [], commit=True
            )
    engine._corpus_revs.clear()
    engine._null_cache.clear()
    engine._eligible_cache.clear()
    engine._fence_rev += 1
    engine.local_dense = LocalStaticDenseIndex()
    return {"ok": True, "dropped_legacy_tables": dropped, "wiped_memory_items": wipe_memory_items, "stale_vec_deleted": stale_vec_deleted}


async def deduplicate_active_items(engine: Any, chat_id: Optional[int], *, near_dup_fn: Any) -> dict[str, Any]:
    await engine.ensure_schema()
    now = time.time()
    archived_ids: list[int] = []
    touched_chats: set[int] = set()
    async with engine.db._write_lock:
        if chat_id is not None:
            cur = await engine.conn.execute(
                """SELECT id, scope_chat_id, family, kind, subject_user_id, statement, pinned, authority_tier, salience, verified_use_count
                   FROM memory_items
                   WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
                     AND family IN ('atomic', 'situation', 'experience', 'culture')
                   ORDER BY pinned DESC, authority_tier DESC, salience DESC, verified_use_count DESC, id DESC""",
                (int(chat_id),),
            )
        else:
            cur = await engine.conn.execute(
                """SELECT id, scope_chat_id, family, kind, subject_user_id, statement, pinned, authority_tier, salience, verified_use_count
                   FROM memory_items
                   WHERE status IN ('active', 'cooling') AND superseded_by_id IS NULL
                     AND family IN ('atomic', 'situation', 'experience', 'culture')
                   ORDER BY scope_chat_id ASC, pinned DESC, authority_tier DESC, salience DESC, verified_use_count DESC, id DESC"""
            )
        rows = [dict(r) for r in await cur.fetchall()]
        kept_by_bucket: dict[tuple[int, str, str, int], list[dict[str, Any]]] = {}
        for r in rows:
            cid_r = int(r["scope_chat_id"])
            bkey = (cid_r, str(r["family"]), str(r.get("kind") or ""), int(r["subject_user_id"] or 0))
            prev_list = kept_by_bucket.setdefault(bkey, [])
            if not int(r.get("pinned") or 0) and any(near_dup_fn(pr["statement"], r["statement"]) for pr in prev_list):
                dup_id = int(r["id"])
                await engine.conn.execute(
                    "UPDATE memory_items SET status = 'archived', valid_to = COALESCE(valid_to, ?), modified_at = ? WHERE id = ?",
                    (now, now, dup_id),
                )
                await engine.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (dup_id,))
                archived_ids.append(dup_id)
                touched_chats.add(cid_r)
            else:
                prev_list.append(r)
        if archived_ids:
            await engine.conn.commit()
    if archived_ids:
        await engine._delete_vec_items(archived_ids)
        for tc in touched_chats:
            engine._bump_corpus_rev(tc)
            if tc != 0:
                try:
                    await engine.publish_world_snapshot(tc, force=True)
                except Exception:
                    pass
    return {"ok": True, "archived_count": len(archived_ids), "chats_touched": sorted(touched_chats), "archived_ids": archived_ids[:100]}


async def build_defrag_plan(engine: Any, chat_id: int) -> dict[str, Any]:
    await engine.ensure_schema()
    cid = int(chat_id)
    cur = await engine.ro_conn.execute(
        """SELECT id, family, subject_user_id, statement, status, authored_at
           FROM memory_items
           WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
           ORDER BY id ASC""",
        (cid,),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    seen_norm: dict[tuple[str, int, str], int] = {}
    duplicates: list[dict[str, Any]] = []
    for r in rows:
        norm = re.sub(r"\W+", " ", str(r["statement"] or "").lower()).strip()
        k_dup = (str(r["family"]), int(r["subject_user_id"] or 0), norm)
        if norm and k_dup in seen_norm:
            duplicates.append({"keep_id": seen_norm[k_dup], "duplicate_id": r["id"], "statement": r["statement"][:100]})
        elif norm:
            seen_norm[k_dup] = int(r["id"])
    return {"chat_id": cid, "total_active": len(rows), "duplicates": duplicates[:30]}


async def create_and_run_job(engine: Any, *, chat_id: int, job_type: str) -> dict[str, Any]:
    await engine.ensure_schema()
    jid = f"job_{uuid.uuid4().hex[:10]}"
    now = time.time()
    async with engine.db._write_lock:
        await engine.conn.execute(
            "INSERT INTO memory_jobs(id, chat_id, job_type, status, progress_pct, detail, result_json, created_at, updated_at) VALUES(?, ?, ?, 'running', 10, ?, '{}', ?, ?)",
            (jid, int(chat_id), str(job_type), f"Started {job_type}", now, now),
        )
        await engine.conn.commit()
    try:
        res: dict[str, Any] = {}
        if job_type == "publish_snapshot":
            res = await engine.publish_world_snapshot(int(chat_id), force=True)
        elif job_type == "defrag_plan":
            res = await engine.build_defrag_plan(int(chat_id))
        elif job_type == "recompute_federation":
            res = await engine.recompute_chat_federation()
        elif job_type in ("consolidate_system2", "migrate_chat"):
            res = await engine.consolidate_chat_system2(int(chat_id))
        elif job_type == "reindex_fts":
            cur = await engine.ro_conn.execute("SELECT id FROM memory_items WHERE scope_chat_id = ?", (int(chat_id),))
            ids = [int(r["id"]) for r in await cur.fetchall()]
            async with engine.db._write_lock:
                for iid in ids:
                    await engine._sync_fts_row(iid)
                await engine.conn.commit()
            engine._bump_corpus_rev(int(chat_id))
            res = {"reindexed": len(ids)}
        else:
            res = {"note": f"No-op job type: {job_type}"}
        async with engine.db._write_lock:
            await engine.conn.execute(
                "UPDATE memory_jobs SET status='completed', progress_pct=100, detail='Done', result_json=?, updated_at=? WHERE id=?",
                (json.dumps(res, ensure_ascii=False), time.time(), jid),
            )
            await engine.conn.commit()
        return {"ok": True, "id": jid, "status": "completed", "result": res}
    except Exception as e:
        async with engine.db._write_lock:
            await engine.conn.execute(
                "UPDATE memory_jobs SET status='failed', detail=?, updated_at=? WHERE id=?",
                (str(e)[:300], time.time(), jid),
            )
            await engine.conn.commit()
        return {"ok": False, "id": jid, "status": "failed", "error": str(e)}


async def export_chat_memory(engine: Any, chat_id: int, *, fmt: str = "json") -> dict[str, Any]:
    await engine.ensure_schema()
    cid = int(chat_id)
    cur_i = await engine.ro_conn.execute(
        "SELECT * FROM memory_items WHERE scope_chat_id = ? AND status NOT IN ('erased', 'quarantined') ORDER BY family, id ASC",
        (cid,),
    )
    items = [dict(r) for r in await cur_i.fetchall()]
    cur_e = await engine.ro_conn.execute(
        "SELECT * FROM memory_edges WHERE chat_id = ? AND active = 1 ORDER BY id ASC",
        (cid,),
    )
    edges = [dict(r) for r in await cur_e.fetchall()]
    if fmt == "markdown":
        lines = [f"# Slavik Memory Export — chat `{cid}`", f"Items: {len(items)} · Edges: {len(edges)}", ""]
        for it in items:
            lines.append(f"- **[#{it['id']} {it['family']}/{it['status']} tier={it['authority_tier']}]** {it['statement']}")
        return {"format": "markdown", "content": "\n".join(lines)}
    return {"format": "json", "chat_id": cid, "items": items, "edges": edges}


def verified_online_backup(engine: Any, dest_dir: Path) -> dict[str, Any]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    bak_path = dest_dir / f"slavik_backup_{int(time.time())}.db"
    src = sqlite3.connect(f"file:{engine.db.path}?mode=ro", uri=True)
    dst = sqlite3.connect(str(bak_path))
    try:
        src.backup(dst)
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    return {
        "ok": integrity == "ok",
        "path": str(bak_path),
        "size_bytes": bak_path.stat().st_size,
        "integrity_check": integrity,
    }
