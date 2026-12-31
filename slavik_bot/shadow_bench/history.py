"""Historical, single-turn replay. Never pass an online database to cut_history."""

import json
import sqlite3


def manifest(conn: sqlite3.Connection, start, end, owner):
    conn.row_factory = sqlite3.Row
    me = conn.execute(
        "SELECT sender_id FROM messages WHERE is_bot=1 AND sender_id>0 GROUP BY sender_id ORDER BY COUNT(*) DESC LIMIT 1"
    ).fetchone()[0]
    pairs = []
    for row in conn.execute(
        """SELECT t.*,c.title,c.chat_type,m.sender_name,m.sender_username,
        m.thread_id,m.reply_to_msg_id,m.text,m.media_type,m.media_desc,m.ts AS recorded,
        m.sender_id FROM turn_traces t JOIN chats c ON c.chat_id=t.chat_id
        LEFT JOIN messages m ON m.chat_id=t.chat_id AND m.msg_id=t.trigger_msg_id
        WHERE t.ts>=? AND t.ts<? ORDER BY t.id""",
        (start, end),
    ):
        t = dict(row)
        old = {
            k: t[k]
            for k in (
                "id",
                "chat_id",
                "ts",
                "trigger_kind",
                "trigger_msg_id",
                "bot_version",
                "trigger_text",
                "model",
                "final_text",
                "error",
                "suppressed_reason",
                "tool_errors_count",
                "duplicate_tool_calls",
                "llm_rounds",
                "total_ms",
                "prompt_tokens",
                "completion_tokens",
            )
        }
        try:
            old["steps"] = json.loads(t["steps_json"] or "[]")
        except ValueError:
            old["steps"] = []
            old["steps_incomplete"] = True
        old["sent"] = json.loads(t["sent_msg_ids_json"] or "[]")
        if t["trigger_kind"] == "art_bg":
            pairs.append({"old": old})
            continue
        uid = t["sender_id"] or t["user_id"]
        origin = min(t["ts"], t["recorded"] or t["ts"])
        preview = t["trigger_text"] or ""
        raw = t["text"] or ""
        matches = bool(raw) and raw.replace(chr(10), " ")[:600] == preview
        prompt = raw if matches else preview or raw
        case = {
            "tier": "history",
            "case_id": str(t["id"]),
            "historical_replay": True,
            "origin_ts": origin,
            "origin_msg_id": t["trigger_msg_id"],
            "chat_id": t["chat_id"],
            "chat_title": t["title"],
            "is_dm": t["chat_type"] in ("private","dm"),
            "sender_id": uid,
            "sender_name": t["sender_name"],
            "sender_username": t["sender_username"],
            "is_owner": uid == owner,
            "bot_user_id": me,
            "reply_to_msg_id": t["reply_to_msg_id"],
            "thread_id": t["thread_id"],
            "trigger_kind": t["trigger_kind"],
            "prompts": [prompt],
            "truncated": len(preview) == 600 and not matches,
            "trigger_media": {
                "media_type": t["media_type"],
                "media_desc": t["media_desc"],
            },
            "decision_gate": t["trigger_kind"] == "context_ai",
            "trace_only": t["recorded"] is None,
            "text_diff": t["recorded"] is not None and t["text"] != t["trigger_text"],
        }
        pairs.append({"old": old, "case": case})
    return pairs


def clean_seed(conn: sqlite3.Connection, start):
    # Remove mutable state without a historical timestamp and prevent direct answer leakage.
    # A snapshot can contain jobs and source text from after the trigger.
    # Older snapshots predate background analysis and have none of these tables.
    for table in ("voice_turns","voice_wins","task_runs","trace_spans","trace_blobs","trace_sources","context_snapshots",
                  "scene_evaluations","review_coverage","delivery_receipts","recorder_stats","analysis_rows", "analysis_notes", "analysis_jobs", "analysis_erasure"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            conn.execute(f"DELETE FROM {table}")
    for table in [
        "turn_traces",
        "decision_log",
        "model_usage_log",
        "benchmark_snapshots",
        "eval_runs",
        "eval_case_results",
        "ai_reviews",
        "audit_log",
        "usage_daily",
        "chat_budget_daily",
        "memory_snapshots",
        "memory_jobs",
        "chat_window_state",
        "media_safety_cache",
        "agenda_items",
    ]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute(
        "UPDATE messages SET reactions_json='' WHERE reactions_json IS NOT NULL AND reactions_json!=''"
    )
    for table in (
        "media_vault",
        "stickers",
        "saved_gifs",
        "lore",
        "media_ocr_index",
        "artifact_versions",
    ):
        for _, col, *_ in conn.execute(f"PRAGMA table_info({table})"):
            if col.endswith("_path") or col == "path":
                conn.execute(f"UPDATE {table} SET {col}=''")
    conn.commit()


def rewind_skills(conn, cid, mid, ts):
    """Remove future versions first, then reopen the previous active slot (including before revoke)."""
    if not any(r[1] == "item_version_id" for r in conn.execute("PRAGMA table_info(operational_skills)")):
        return
    conn.execute("""DELETE FROM memory_items WHERE kind='operational_skill' AND
        (recorded_at>=? OR id IN (SELECT item_version_id FROM operational_skills WHERE created_at>=?)
         OR id IN (SELECT item_version_id FROM memory_evidence WHERE chat_id=? AND msg_id>=?))""",
        (ts,ts,cid,mid))
    conn.execute("""UPDATE memory_items SET status='active', valid_to=NULL,modified_at=recorded_at,
        superseded_by_id=NULL WHERE kind='operational_skill' AND status='superseded'
        AND superseded_by_id IS NOT NULL AND superseded_by_id NOT IN (SELECT id FROM memory_items)""")
    conn.execute("DELETE FROM operational_skills WHERE item_version_id NOT IN (SELECT id FROM memory_items)")


def rewind_continuity(conn, cid, mid, ts, *, all_chats=False):
    """Undo writes newest first, before cut_history tests modified_at or reads evidence."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='continuity_history'").fetchone():
        return
    from ..memory_engine.engine import _norm_fts_text, _scope_token

    args = (cid, mid, all_chats, cid, ts)
    future = "(chat_id=? AND msg_id>=?) OR ((? OR chat_id=?) AND changed_at>=?)"
    rows = conn.execute(f"""SELECT id,item_id,event_id,previous FROM continuity_history
        WHERE {future} ORDER BY id DESC""", args).fetchall()
    # Remove future replacements before restoring the unique active slot of an older version.
    conn.execute("""DELETE FROM memory_items WHERE kind IN ('open_loop','storyline') AND
        (((? OR scope_chat_id=?) AND recorded_at>=?) OR id IN (
          SELECT item_version_id FROM memory_evidence WHERE chat_id=? AND msg_id>=?
          AND item_version_id NOT IN (SELECT item_id FROM continuity_history WHERE item_id>0)))""",
        (all_chats,cid,ts,cid,mid))
    conn.execute("""DELETE FROM relationship_events WHERE (chat_id=? AND (msg_id>=? OR reaction_msg_id>=?))
        OR ((? OR chat_id=?) AND created_at>=?)""", (cid,mid,mid,all_chats,cid,ts))
    for hid, iid, eid, raw in rows:
        fields = json.loads(raw)
        table = "memory_items" if iid else "relationship_events"
        allowed = ({"story_state", "last_activity_at", "last_confirmed_at", "salience", "status",
                    "version_num", "modified_at", "superseded_by_id", "valid_to"} if iid else
                   {"unresolved_note", "resolved_at", "resolved_by_msg_id", "note_revision", "used_at", "recall_count"})
        keys = sorted(allowed.intersection(fields))
        if keys:
            assigns = ",".join(f"{k}=?" for k in keys)
            guard = " AND status NOT IN ('erased','quarantined')" if iid else ""
            conn.execute(f"UPDATE {table} SET {assigns} WHERE id=?{guard}", [fields[k] for k in keys]+[iid or eid])
        conn.execute("DELETE FROM continuity_history WHERE id=?", (hid,))
        if iid:
            conn.execute("""DELETE FROM memory_evidence WHERE item_version_id=? AND
                (created_at>=? OR (chat_id=? AND msg_id>=?))""", (iid,ts,cid,mid))
            conn.execute("""UPDATE situation_details SET stage='active' WHERE item_version_id=?
                AND EXISTS (SELECT 1 FROM memory_items WHERE id=? AND status='active')""", (iid,iid))
            item = conn.execute("""SELECT scope_chat_id, statement, associative_cues, COALESCE(s.title,'')
                FROM memory_items m LEFT JOIN situation_details s ON s.item_version_id=m.id
                WHERE m.id=? AND m.status='active'""", (iid,)).fetchone()
            if item:
                conn.execute("DELETE FROM memory_fts_v3 WHERE item_id=?", (iid,))
                conn.execute("INSERT INTO memory_fts_v3 VALUES(?,?,?,?,?)",
                             (_scope_token(item[0]),_norm_fts_text(item[3]),_norm_fts_text(item[1]),
                              _norm_fts_text(item[2]),iid))
    # Older snapshots may lack a before-image. Never manufacture the lost note or its text.
    conn.execute("""UPDATE relationship_events SET resolved_at=0,resolved_by_msg_id=0,
        note_revision=MAX(1,note_revision-1) WHERE (chat_id=? AND resolved_by_msg_id>=?)
        OR ((? OR chat_id=?) AND resolved_at>=?)""", args)
    conn.execute("""UPDATE memory_items SET last_activity_at=CASE WHEN last_confirmed_at<?
        AND last_confirmed_at>0 THEN last_confirmed_at ELSE authored_at END
        WHERE (? OR scope_chat_id=?) AND last_activity_at>=?""", (ts,all_chats,cid,ts))
    for table, col in (("memory_derivations","derived_version_id"), ("memory_item_people","item_version_id"),
                       ("memory_evidence","item_version_id"), ("memory_fts_v3","item_id"),
                       ("situation_details","item_version_id")):
        conn.execute(f"DELETE FROM {table} WHERE {col} NOT IN (SELECT id FROM memory_items)")


def rewind_sources(conn: sqlite3.Connection, cid: int, mid: int, ts: float | None, *, all_chats=False):
    """Run after cutting messages. Older shadow seeds can lack any of these tables."""
    for table in ("emotion_state", "entity_dossiers", "entity_relations", "delivery_receipts",
                  "memory_source_state", "operational_skills", "project_runs", "work_plans", "work_batches", "outcome_candidates", "work_sources",
                  "work_artifacts", "work_deliveries", "project_handoffs", "memory_snapshots"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not cols or (table == "operational_skills" and "item_version_id" in cols):
            continue
        scope = next((c for c in ("scope_chat_id", "chat_id", "source_chat_id") if c in cols), None)
        clauses, params = [], []
        if scope:
            for col in ("last_msg_id", "msg_id", "source_msg_id", "trigger_msg_id", "origin_msg_id"):
                if col in cols:
                    source = "COALESCE(NULLIF(source_chat_id,0),chat_id)" if (
                        col == "source_msg_id" and {"source_chat_id", "chat_id"} <= cols
                    ) else scope
                    clauses.append(f"({source}=? AND {col}>=?)")
                    params.extend((cid, mid))
        if table == "project_runs" and "privacy_scope_json" in cols:
            clauses.append("""EXISTS (SELECT 1 FROM json_each(privacy_scope_json,'$.origins')
                WHERE json_extract(value,'$[0]')=? AND json_extract(value,'$[1]')>=?)""")
            params.extend((cid, mid))
        if "field_meta_json" in cols:
            clauses.append(f"""({scope}=? AND EXISTS (SELECT 1 FROM json_tree(
                CASE WHEN json_valid(field_meta_json) THEN field_meta_json ELSE '{{}}' END)
                WHERE key='msg_id' AND CAST(value AS INTEGER)>=?))""")
            params.extend((cid, mid))
        if ts:
            for col in ("last_ts", "updated_at", "created_at", "ts", "started_at", "finished_at", "published_at"):
                if col in cols:
                    if not all_chats and scope:
                        clauses.append(f"({scope}=? AND {col}>=?)")
                        params.extend((cid, ts))
                    else:
                        clauses.append(f"{col}>=?")
                        params.append(ts)
        if not clauses:
            clauses = [f"{scope}=?" if scope and not all_chats else "1"]
            params = [cid] if scope and not all_chats else []
        conn.execute(f"DELETE FROM {table} WHERE " + " OR ".join(clauses), params)

    fields = {r[1] for r in conn.execute("PRAGMA table_info(chat_people_directory)")}
    if {"last_msg_id", "last_msg_ts", "msg_seq", "portrait_cursor"} <= fields:
        # A portrait observation cannot be proved from message count alone.
        conn.execute("""UPDATE chat_people_directory SET last_msg_id=0,last_msg_ts=0,msg_seq=0,portrait_cursor=0
                        WHERE ? OR chat_id=?""", (all_chats, cid))
        conn.execute("""INSERT INTO chat_people_directory(chat_id,user_id,last_msg_id,last_msg_ts,msg_seq)
                        SELECT chat_id,sender_id,max(msg_id),max(ts),count(*) FROM messages
                        WHERE (? OR chat_id=?) AND sender_id>0 AND is_bot=0 GROUP BY chat_id,sender_id
                        ON CONFLICT(chat_id,user_id) DO UPDATE SET last_msg_id=excluded.last_msg_id,
                            last_msg_ts=excluded.last_msg_ts,msg_seq=excluded.msg_seq""", (all_chats, cid))


def cut_history(conn: sqlite3.Connection, case):
    """Run on an expendable private copy. Trim every chat, including search surfaces."""
    cid, mid, ts = (case[k] for k in ("chat_id", "origin_msg_id", "origin_ts"))
    if not mid or not ts or not case["sender_id"]:
        raise ValueError("missing trigger identity")
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA synchronous=OFF")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='visual_sightings'").fetchone():
        conn.execute("DELETE FROM visual_sightings WHERE changed_at>=?", (ts,))
    conn.execute(
        "DELETE FROM messages WHERE ts>=? OR (chat_id=? AND msg_id>=?)", (ts, cid, mid)
    )
    rewind_skills(conn, cid, mid, ts)
    rewind_continuity(conn, cid, mid, ts, all_chats=True)
    conn.execute(
        """UPDATE messages SET text=(SELECT e.old_text FROM message_edits e WHERE
        e.chat_id=messages.chat_id AND e.msg_id=messages.msg_id AND e.edited_at>=? ORDER BY edited_at LIMIT 1)
        WHERE (chat_id,msg_id) IN (SELECT chat_id,msg_id FROM message_edits WHERE edited_at>=?)""",
        (ts, ts),
    )
    conn.execute(
        """DELETE FROM vec_index WHERE ts>=? OR (kind='msg' AND chat_id=? AND ref_id>=?)
        OR (kind='msg' AND (chat_id,ref_id) IN (SELECT chat_id,msg_id FROM message_edits WHERE edited_at>=?))""",
        (ts, cid, mid, ts),
    )
    for column, tables in {
        "ts": "usage_window chat_feedback message_reactions chat_group_calls owner_manual_msgs",
        "edited_at": "message_edits",
        "valid_from": "entity_aliases",
        "updated_at": "chat_summaries lore game_sessions game_scores visual_entities "
        "media_ocr_index chat_pins user_context_profiles chat_member_roles chat_polls "
        "chat_people_directory self_evolution skill_drafts",
        "created_at": "stickers media_vault memory_evidence memory_derivations memory_edges memory_verified_uses "
        "artifact_versions art_generations relationship_events dream_logs saved_gifs search_findings "
        "memory_media_links sent_media_log",
    }.items():
        for table in tables.split():
            if any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})")):
                conn.execute(f"DELETE FROM {table} WHERE {column}>=?", (ts,))
    conn.execute(
        """DELETE FROM memory_items WHERE authored_at>=? OR recorded_at>=? OR modified_at>=?
        OR id IN (SELECT item_version_id FROM memory_evidence WHERE chat_id=? AND msg_id>=?)""",
        (ts, ts, ts, cid, mid),
    )
    for table in [
        "memory_evidence",
        "memory_item_people",
        "situation_details",
        "portrait_details",
        "memory_media_links",
    ]:
        conn.execute(
            f"DELETE FROM {table} WHERE item_version_id NOT IN (SELECT id FROM memory_items)"
        )
    conn.execute(
        "DELETE FROM vec_index WHERE kind='memory_item' AND ref_id NOT IN (SELECT id FROM memory_items)"
    )
    conn.execute("DELETE FROM vec_fts WHERE vec_id NOT IN (SELECT id FROM vec_index)")
    conn.execute(
        "DELETE FROM memory_fts_v3 WHERE item_id NOT IN (SELECT id FROM memory_items)"
    )
    conn.execute(
        "DELETE FROM media_ocr_fts WHERE (source_kind,source_ref) NOT IN (SELECT source_kind,source_ref FROM media_ocr_index)"
    )
    rewind_sources(conn, cid, mid, ts, all_chats=True)
    # A topic id is known only through messages visible at this point. Do not invent titles.
    topics = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT thread_id FROM messages WHERE chat_id=? AND thread_id>1",
            (cid,),
        )
    }
    if case.get("thread_id"):
        topics.add(case["thread_id"])
    case["forum_topics"] = [{"id": i, "title": f"#{i}"} for i in sorted(topics)]
    conn.commit()
