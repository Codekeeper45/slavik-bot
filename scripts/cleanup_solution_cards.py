"""Merge reviewed web-card IDs within a single scope, or find conservative near duplicates."""
import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from slavik_bot.solution_kb import same_solution


def cleanup(path, apply=False, ids=()):
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=" + mode, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        rows = list(db.execute("SELECT * FROM solution_cards WHERE status='active' AND source_kind='web_deep' ORDER BY id"))
        if ids:
            rows = [r for r in rows if r["id"] in ids and r["scope"] == "global"]
            if not rows or rows[0]["id"] != ids[0]:
                raise ValueError("Missing active global web keeper")
            if len(rows) > 1 and len(rows) != len(ids):
                raise ValueError("Incomplete group, review IDs again")
        keep, removed = [], []
        for row in rows:
            target = next((k for k in keep if ids or same_solution(dict(k), dict(row))), None)
            print(row["id"], row["problem_signature"], "=>", target["id"] if target else "keep")
            if target is None:
                keep.append(row)
            else:
                removed.append(row["id"])
        if apply and removed:
            backup = Path(str(path) + ".before-cards-" + str(removed[0]) + ".db")
            with backup.open("xb"):
                backup.chmod(0o600)
            with closing(sqlite3.connect(backup)) as dst, closing(sqlite3.connect(
                    Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as src:
                src.backup(dst)
            db.executemany("DELETE FROM solution_cards WHERE id=?", [(i,) for i in removed])
        print("Removed" if apply else "Would remove", len(removed))
        return removed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/slavik.db"))
    parser.add_argument("--merge-range", help="Reviewed duplicate IDs FIRST:LAST inclusive. Keep FIRST.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    group = ()
    if args.merge_range:
        first, last = map(int, args.merge_range.split(":"))
        if first < 1 or last <= first:
            parser.error("Expected FIRST:LAST")
        group = range(first, last + 1)
    cleanup(args.db, args.apply, group)
