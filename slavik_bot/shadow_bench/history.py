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


def clean_seed(conn: sqlite3.Connection, start, *, no_examples=False):
    # Imported examples are dated by review time. Check the original source turn instead.
    if no_examples:
        conn.execute("DELETE FROM voice_wins")
    else:
        conn.execute(
            """DELETE FROM voice_wins WHERE NOT EXISTS (
            SELECT 1 FROM turn_traces t WHERE t.turn_id=voice_wins.turn_id
            AND t.turn_id<>'' AND t.ts<?)""",
            (start,),
        )

    # Remove mutable state without a historical timestamp and prevent direct answer leakage.
    # A snapshot can contain jobs and source text from after the trigger.
    # Older snapshots predate background analysis and have none of these tables.
    for table in ("task_runs","trace_spans","trace_blobs","trace_sources","context_snapshots",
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
        "voice_turns",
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
        "updated_at": "chat_summaries lore game_sessions game_scores memory_source_state visual_entities "
        "media_ocr_index chat_pins user_context_profiles chat_member_roles chat_polls "
        "chat_people_directory self_evolution skill_drafts",
        "created_at": "stickers media_vault memory_evidence memory_derivations memory_edges memory_verified_uses "
        "artifact_versions art_generations relationship_events dream_logs saved_gifs search_findings "
        "memory_media_links sent_media_log",
    }.items():
        for table in tables.split():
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
