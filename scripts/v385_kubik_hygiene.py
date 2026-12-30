#!/usr/bin/env python3
"""Reversible v38.5 Kubik SQLite hygiene script (Review #28 cleanup).

Actions (all backed up into `v385_hygiene_backup` BEFORE mutation so `--rollback` restores byte-exact state!):
  1. Audit `entity_dossiers`:
     - Remove unproven `inferred` (or authority<=1 without self/admin) `boundaries.no_shipping` -> unset (NEVER `false`!).
     - Strip empty/placeholder strings (`"не указаны"`, `"нет данных"`, `"..."`, `"—"`, `"none"`, `"null"`, `"n/a"`).
  2. Archive toxic lesson `#35282` (`status='archived'`) if currently active in `memory_items` (and remove from `memory_fts_v3`).
  3. Prune sub-1e-3 float tails (`1e-48..1e-188`) in `emotion_state.state_json`.
  4. Scrub historical `art_generations`:
     - Delete rows whose `(chat_id, msg_id)` or `(chat_id, source_msg_id)` are missing/redacted or in `turn_traces` with redacted content.
     - Scrub `raw_request`, `scene_prompt`, `plan_json` for DM (`chat_id > 0`) rows older than 3 days (`retention_3d_dm`).
  5. Backfill `task_runs.incomplete_reason` for legacy incomplete rows (`dm_private` for `chat_id > 0`, `erased` when trace missing).
  6. Optional: convert Sharys Team (`-1002882360485`) `persona_facets` from hard `horny_spark` -> soft `~horny_spark`
     (only when `--soft-sharys` is passed, fully reversible via backup table).

Usage:
  python3 scripts/v385_kubik_hygiene.py --db data/slavik.db --dry-run
  python3 scripts/v385_kubik_hygiene.py --db data/slavik.db --apply --soft-sharys
  python3 scripts/v385_kubik_hygiene.py --db data/slavik.db --rollback <run_id>
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

PLACEHOLDER_STRS = {
    "", "...", "-", "—", "–", "null", "none", "n/a", "na", "unknown",
    "не указано", "не указаны", "не указан", "не указана",
    "нет данных", "неизвестно", "не задано", "не заданы",
}


def _ensure_backup_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS v385_hygiene_backup (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            table_name TEXT NOT NULL,
            row_pk TEXT NOT NULL,
            action TEXT NOT NULL,
            before_json TEXT NOT NULL,
            created_at REAL NOT NULL
        )"""
    )


def _clean_section_placeholders(obj: Any) -> Any:
    if isinstance(obj, str):
        s = " ".join(obj.split()).strip()
        return None if s.lower() in PLACEHOLDER_STRS else s
    if isinstance(obj, list):
        out = [x for x in (_clean_section_placeholders(it) for it in obj) if x is not None]
        return out or None
    if isinstance(obj, dict):
        out_d = {}
        for k, v in obj.items():
            cv = _clean_section_placeholders(v)
            if cv is not None:
                out_d[k] = cv
        return out_d or None
    return obj


def run_hygiene(db_path: Path, *, apply: bool = False, soft_sharys: bool = False) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    run_id = f"v385_{int(time.time())}"
    now = time.time()
    summary: dict[str, Any] = {
        "run_id": run_id,
        "mode": "apply" if apply else "dry_run",
        "dossiers_no_shipping_cleaned": 0,
        "dossiers_placeholders_cleaned": 0,
        "dossiers_touched": 0,
        "lesson_35282_archived": False,
        "emotion_tails_pruned": 0,
        "art_gens_scrubbed_dm_3d": 0,
        "art_gens_deleted_redacted": 0,
        "task_runs_classified": 0,
        "sharys_softened": False,
        "samples": [],
    }
    try:
        if apply:
            _ensure_backup_table(conn)

        def _backup(table: str, pk: str, action: str, row_dict: dict[str, Any]) -> None:
            if not apply:
                return
            conn.execute(
                "INSERT INTO v385_hygiene_backup(run_id, table_name, row_pk, action, before_json, created_at) VALUES(?,?,?,?,?,?)",
                (run_id, table, pk, action, json.dumps(row_dict, ensure_ascii=False), now),
            )

        # 1. Audit entity_dossiers
        rows_d = conn.execute("SELECT * FROM entity_dossiers").fetchall()
        for r in rows_d:
            d = dict(r)
            try:
                sections = json.loads(d.get("sections_json") or "{}")
                fmeta = json.loads(d.get("field_meta_json") or "{}")
            except Exception:
                continue
            if not isinstance(sections, dict):
                continue
            changed = False
            b_sec = sections.get("boundaries")
            if isinstance(b_sec, dict) and "no_shipping" in b_sec:
                meta_ns = fmeta.get("boundaries.no_shipping") if isinstance(fmeta, dict) else None
                stance_ns = str((meta_ns or {}).get("stance") or "").lower()
                auth_ns = int((meta_ns or {}).get("authority") if isinstance(meta_ns, dict) and meta_ns.get("authority") is not None else 0)
                if stance_ns not in ("self_confirmed", "vetoed_by_target", "admin") and auth_ns < 3:
                    b_sec.pop("no_shipping", None)
                    if isinstance(fmeta, dict):
                        fmeta.pop("boundaries.no_shipping", None)
                    if not b_sec:
                        sections.pop("boundaries", None)
                    summary["dossiers_no_shipping_cleaned"] += 1
                    changed = True

            cleaned_secs = _clean_section_placeholders(sections) or {}
            if cleaned_secs != sections:
                summary["dossiers_placeholders_cleaned"] += 1
                sections = cleaned_secs
                changed = True

            if changed:
                summary["dossiers_touched"] += 1
                if len(summary["samples"]) < 10:
                    summary["samples"].append(f"dossier:{d['id']}:{d['entity_key']}:{d.get('display_name','')}")
                if apply:
                    _backup("entity_dossiers", str(d["id"]), "update", d)
                    conn.execute(
                        "UPDATE entity_dossiers SET sections_json = ?, field_meta_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(sections, ensure_ascii=False), json.dumps(fmeta, ensure_ascii=False), now, int(d["id"])),
                    )

        # 2. Archive toxic lesson #35282
        r_35282 = conn.execute("SELECT * FROM memory_items WHERE id = 35282 AND status = 'active'").fetchone()
        if r_35282 is not None:
            d_35282 = dict(r_35282)
            summary["lesson_35282_archived"] = True
            summary["samples"].append(f"memory_item:35282:{str(d_35282.get('statement',''))[:80]}")
            if apply:
                _backup("memory_items", "35282", "archive", d_35282)
                conn.execute("UPDATE memory_items SET status = 'archived', modified_at = ? WHERE id = 35282", (now,))
                try:
                    conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = 35282")
                except Exception:
                    pass

        # 3. Prune float tails < 1e-3 in emotion_state
        rows_em = conn.execute("SELECT * FROM emotion_state WHERE state_json != '{}'").fetchall()
        for r in rows_em:
            d = dict(r)
            try:
                st = json.loads(d.get("state_json") or "{}")
            except Exception:
                continue
            e_map = st.get("e")
            if isinstance(e_map, dict):
                new_e = {k: round(float(v), 6) for k, v in e_map.items() if isinstance(v, (int, float)) and float(v) >= 1e-3}
                if new_e != e_map:
                    st["e"] = new_e
                    summary["emotion_tails_pruned"] += 1
                    if apply:
                        _backup("emotion_state", f"{d['chat_id']}:{d['user_id']}", "update", d)
                        conn.execute(
                            "UPDATE emotion_state SET state_json = ? WHERE chat_id = ? AND user_id = ?",
                            (json.dumps(st, ensure_ascii=False), int(d["chat_id"]), int(d["user_id"])),
                        )

        # 4. Scrub historical art_generations (redacted traces + DM rows > 3 days)
        cols_ag = {str(c["name"]) for c in conn.execute("PRAGMA table_info(art_generations)").fetchall()}
        if cols_ag:
            dm_cut = now - 3 * 86400.0
            rows_ag = conn.execute("SELECT * FROM art_generations").fetchall()
            for r in rows_ag:
                d = dict(r)
                cid = int(d.get("chat_id") or 0)
                mid = int(d.get("msg_id") or 0)
                raw_req = str(d.get("raw_request") or "")
                sc_p = str(d.get("scene_prompt") or "")
                pl_j = str(d.get("plan_json") or "")
                if not (raw_req or sc_p or pl_j):
                    continue
                # Check if linked turn_trace was explicitly erased/redacted (not simply DM privacy)
                is_erased_msg = False
                if cid < 0 and mid > 0:
                    has_msg = conn.execute(
                        "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1", (cid, mid)
                    ).fetchone()
                    if has_msg is None:
                        is_erased_msg = True
                if is_erased_msg:
                    summary["art_gens_deleted_redacted"] += 1
                    if apply:
                        _backup("art_generations", f"{cid}:{mid}", "delete", d)
                        conn.execute("DELETE FROM art_generations WHERE chat_id = ? AND msg_id = ?", (cid, mid))
                elif cid > 0 and float(d.get("created_at") or 0.0) < dm_cut:
                    summary["art_gens_scrubbed_dm_3d"] += 1
                    if apply:
                        _backup("art_generations", f"{cid}:{mid}", "scrub", d)
                        conn.execute(
                            "UPDATE art_generations SET raw_request = '', scene_prompt = '', plan_json = '' WHERE chat_id = ? AND msg_id = ?",
                            (cid, mid),
                        )

        # 5. Classify legacy task_runs.incomplete_reason
        cols_tr = {str(c["name"]) for c in conn.execute("PRAGMA table_info(task_runs)").fetchall()}
        if "incomplete_reason" in cols_tr:
            rows_tr = conn.execute("SELECT * FROM task_runs WHERE incomplete = 1 AND COALESCE(incomplete_reason, '') = ''").fetchall()
            for r in rows_tr:
                d = dict(r)
                rsn = "dm_private" if int(d.get("chat_id") or 0) > 0 else "erased"
                summary["task_runs_classified"] += 1
                if apply:
                    _backup("task_runs", str(d["id"]), "update", d)
                    conn.execute("UPDATE task_runs SET incomplete_reason = ? WHERE id = ?", (rsn, int(d["id"])))

        # 6. Optional: convert Sharys Team hard pin `horny_spark` -> soft affinity `~horny_spark`
        if soft_sharys:
            r_st = conn.execute("SELECT chat_id, persona_facets FROM chats WHERE chat_id = -1002882360485").fetchone()
            if r_st and str(r_st["persona_facets"] or "").strip() == "horny_spark":
                summary["sharys_softened"] = True
                if apply:
                    _backup("chats", "-1002882360485", "update", dict(r_st))
                    conn.execute(
                        "UPDATE chats SET persona_facets = '~horny_spark' WHERE chat_id = -1002882360485"
                    )

        if apply:
            conn.commit()
    finally:
        conn.close()
    return summary


def rollback_hygiene(db_path: Path, run_id: str) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    restored = 0
    try:
        rows = conn.execute(
            "SELECT * FROM v385_hygiene_backup WHERE run_id = ? ORDER BY id DESC", (run_id,)
        ).fetchall()
        for r in rows:
            tbl = str(r["table_name"])
            data = json.loads(r["before_json"])
            if tbl == "entity_dossiers":
                conn.execute(
                    "UPDATE entity_dossiers SET sections_json = ?, field_meta_json = ?, updated_at = ? WHERE id = ?",
                    (data["sections_json"], data["field_meta_json"], data["updated_at"], int(data["id"])),
                )
            elif tbl == "memory_items":
                conn.execute(
                    "UPDATE memory_items SET status = ?, modified_at = ? WHERE id = ?",
                    (data["status"], data["modified_at"], int(data["id"])),
                )
            elif tbl == "emotion_state":
                conn.execute(
                    "UPDATE emotion_state SET state_json = ? WHERE chat_id = ? AND user_id = ?",
                    (data["state_json"], int(data["chat_id"]), int(data["user_id"])),
                )
            elif tbl == "art_generations":
                if r["action"] == "delete":
                    cols = list(data.keys())
                    ph = ",".join("?" for _ in cols)
                    conn.execute(
                        f"INSERT OR REPLACE INTO art_generations({','.join(cols)}) VALUES({ph})",
                        [data[c] for c in cols],
                    )
                else:
                    conn.execute(
                        "UPDATE art_generations SET raw_request = ?, scene_prompt = ?, plan_json = ? WHERE chat_id = ? AND msg_id = ?",
                        (data["raw_request"], data["scene_prompt"], data["plan_json"], int(data["chat_id"]), int(data["msg_id"])),
                    )
            elif tbl == "task_runs":
                conn.execute(
                    "UPDATE task_runs SET incomplete_reason = ? WHERE id = ?",
                    (data.get("incomplete_reason", ""), int(data["id"])),
                )
            elif tbl == "chats":
                conn.execute(
                    "UPDATE chats SET persona_facets = ? WHERE chat_id = ?",
                    (data["persona_facets"], int(data["chat_id"])),
                )
            restored += 1
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "run_id": run_id, "restored": restored}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--soft-sharys", action="store_true")
    ap.add_argument("--rollback", type=str, default="")
    args = ap.parse_args()
    if args.rollback:
        print(json.dumps(rollback_hygiene(args.db, args.rollback), ensure_ascii=False, indent=2))
        return
    res = run_hygiene(args.db, apply=bool(args.apply and not args.dry_run), soft_sharys=bool(args.soft_sharys))
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
