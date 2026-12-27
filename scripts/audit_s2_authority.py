"""Offline S2 maintenance. Stop writers before --apply/--rollback. No message text in reports."""
import argparse
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time

MARKER = "compress_situation_update"


def candidates(db):
    # Examine complete series in order so consecutive synthetic T4 versions inherit
    # the last legitimate confidence, never the compressor's hardcoded 0.9.
    records = db.execute("""
        SELECT m.id,m.series_id,m.version_num,m.provenance,m.authority_tier,m.pinned,
               m.confidence,m.status,m.family,m.scope_chat_id,m.modified_at,
               e.id evidence_id,e.authority_tier evidence_tier,e.source_event_key,
               EXISTS (SELECT 1 FROM memory_evidence a WHERE a.item_version_id=m.id
                       AND a.authority_tier=4 AND a.snippet<>:marker) AS other_policy
        FROM memory_items m LEFT JOIN memory_evidence e ON e.item_version_id=m.id
            AND e.snippet=:marker
        WHERE m.series_id IN (SELECT x.series_id FROM memory_items x JOIN memory_evidence y
            ON x.id=y.item_version_id WHERE x.provenance='admin_policy' AND y.snippet=:marker)
        ORDER BY m.series_id,m.version_num,m.id
    """, {"marker": MARKER}).fetchall()
    counts = Counter(r["id"] for r in records)
    eligible, disputed = [], {}
    series = previous = confidence = None
    protected = False
    for row in records:
        if row["series_id"] != series:
            series, previous, confidence, protected = row["series_id"], None, None, False
        target = row["provenance"] == "admin_policy" and row["evidence_id"] is not None
        if not target:
            protected |= bool(row["pinned"] or row["authority_tier"] >= 4
                              or row["provenance"] == "admin_policy" or row["other_policy"])
            confidence = row["confidence"]
        else:
            reason = ""
            if row["pinned"] or protected or row["other_policy"]:
                reason = "protected_series"
            elif row["family"] != "situation" or row["authority_tier"] != 4 or counts[row["id"]] != 1:
                reason = "ambiguous_origin"
            elif row["status"] not in ("active", "archived", "cooling", "superseded"):
                reason = "protected_status"
            elif (not previous or confidence is None or previous["scope_chat_id"] != row["scope_chat_id"]
                  or previous["family"] != row["family"]
                  or row["source_event_key"] != f"supersede:{previous['id']}->{row['id']}"):
                reason = "missing_lineage"
            if reason:
                disputed[row["id"]] = reason
                protected = True
            else:
                eligible.append(dict(row, restored=confidence))
        previous = row
    return eligible, disputed


def backup(path):
    dest = path.with_name(f"{path.name}.authority-{time.time_ns()}.bak")
    os.close(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src, closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Backup integrity check failed")
    return str(dest)


def apply(db, items):
    db.execute("""CREATE TABLE IF NOT EXISTS memory_authority_rollback(
        item_id INTEGER PRIMARY KEY, evidence_id INTEGER, old_tier INTEGER, old_conf REAL,
        old_evidence_tier INTEGER, restored REAL, version INTEGER, modified REAL)""")
    for r in items:
        db.execute("""INSERT INTO memory_authority_rollback VALUES(
            :id,:evidence_id,:authority_tier,:confidence,:evidence_tier,:restored,:version_num,:modified_at)""", r)
        db.execute("""UPDATE memory_items SET provenance='inferred',authority_tier=1,
                      confidence=:restored WHERE id=:id""", r)
        db.execute("UPDATE memory_evidence SET authority_tier=1 WHERE id=:evidence_id", r)


def rollback(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_authority_rollback'").fetchone():
        return 0
    rows = db.execute("SELECT * FROM memory_authority_rollback").fetchall()
    for row in rows:
        r = dict(row)
        item = db.execute("""UPDATE memory_items SET provenance='admin_policy',
            authority_tier=:old_tier,confidence=:old_conf WHERE id=:item_id AND pinned=0
            AND version_num=:version AND modified_at=:modified AND confidence=:restored
            AND provenance='inferred' AND authority_tier=1""", r)
        evidence = db.execute("""UPDATE memory_evidence SET authority_tier=:old_evidence_tier
            WHERE id=:evidence_id AND item_version_id=:item_id AND authority_tier=1
            AND snippet='compress_situation_update'""", r)
        if item.rowcount != 1 or evidence.rowcount != 1:
            raise RuntimeError(f"Changed item {r['item_id']}, rollback aborted")
    db.execute("DELETE FROM memory_authority_rollback")
    return len(rows)


def audit(path: Path, mode="dry-run"):
    path = path.resolve(strict=True)
    if mode not in ("dry-run", "apply", "rollback"):
        raise ValueError(mode)
    uri = path.as_uri() + ("?mode=ro" if mode == "dry-run" else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN" if mode == "dry-run" else "BEGIN IMMEDIATE")
        items, disputed = candidates(db)
        report = dict(mode=mode, eligible=len(items), disputed=disputed,
                      ids=[r["id"] for r in items], statuses=Counter(r["status"] for r in items))
        if mode == "apply" and items:
            report["backup"] = backup(path)
            apply(db, items)
        elif mode == "rollback":
            report["backup"] = backup(path)
            report["restored"] = rollback(db)
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    options = parser.add_mutually_exclusive_group()
    for mode in ("dry-run", "apply", "rollback"):
        options.add_argument("--" + mode, dest="mode", action="store_const", const=mode)
    args = parser.parse_args()
    print(json.dumps(audit(args.db, args.mode or "dry-run"), ensure_ascii=False, indent=2))
