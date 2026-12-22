"""One-off idempotent backfill for auto_photo titles in media_vault (v33.9).

Replaces chat captions mistakenly stored as `title` on `source_kind='auto_photo'` items
with a concise visual title derived from `vision_desc` (keeping the original caption in `note`),
and updates matching `vec_fts` rows if present.

Usage:
  python scripts/backfill_vault_titles.py --dry-run
  python scripts/backfill_vault_titles.py --db data/slavik.db --apply
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from slavik_bot.persona import auto_photo_title_from_desc


def backfill_vault_titles(db_path: Path, *, apply: bool = False, sample: int = 8) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, title, note, vision_desc, sender_name
            FROM media_vault
            WHERE source_kind = 'auto_photo'
              AND COALESCE(vision_desc, '') != ''
              AND COALESCE(note, '') != ''
              AND COALESCE(title, '') != ''
              AND substr(note, 1, length(title)) = title
            ORDER BY id ASC
            """
        ).fetchall()
        updates: list[tuple[str, int, str, str]] = []
        for r in rows:
            new_title = auto_photo_title_from_desc(str(r["vision_desc"] or ""), str(r["sender_name"] or ""), limit=80)
            old_title = str(r["title"] or "")
            if new_title and new_title != old_title:
                updates.append((new_title[:140], int(r["id"]), old_title, str(r["vision_desc"] or "")[:90]))

        for new_t, mid, old_t, _vis in updates[:sample]:
            print(f"  #{mid}: {old_t!r} -> {new_t!r}")

        if apply and updates:
            with conn:
                conn.executemany(
                    "UPDATE media_vault SET title = ? WHERE id = ?",
                    [(new_t, mid) for new_t, mid, _, _ in updates],
                )
                # Refresh vec_index & vec_fts text for updated vault entries if tables exist
                has_vec = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vec_index'"
                ).fetchone()
                has_fts = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vec_fts'"
                ).fetchone()
                if has_vec:
                    for new_t, mid, _, _ in updates:
                        row = conn.execute(
                            "SELECT tags, vision_desc FROM media_vault WHERE id = ?", (mid,)
                        ).fetchone()
                        if row:
                            txt = f"{new_t} {row['tags'] or ''} {row['vision_desc'] or ''}".strip()[:1200]
                            vec_rows = conn.execute(
                                "SELECT id, chat_id, author FROM vec_index WHERE kind = 'vault' AND ref_id = ?",
                                (mid,),
                            ).fetchall()
                            conn.execute(
                                "UPDATE vec_index SET text = ? WHERE kind = 'vault' AND ref_id = ?",
                                (txt, mid),
                            )
                            if has_fts and vec_rows:
                                for vr in vec_rows:
                                    conn.execute("DELETE FROM vec_fts WHERE vec_id = ?", (int(vr["id"]),))
                                    conn.execute(
                                        "INSERT INTO vec_fts(text, author, vec_id, chat_id, kind) VALUES(?, ?, ?, ?, 'vault')",
                                        (txt, str(vr["author"] or ""), int(vr["id"]), int(vr["chat_id"])),
                                    )
        return {"matched": len(rows), "updated": len(updates), "applied": int(bool(apply and updates))}
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(ROOT / "data" / "slavik.db"))
    ap.add_argument("--apply", action="store_true", help="Write changes (default is read-only dry-run)")
    ap.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    ap.add_argument("--sample", type=int, default=10)
    args = ap.parse_args()
    stats = backfill_vault_titles(Path(args.db), apply=(args.apply and not args.dry_run), sample=args.sample)
    mode = "APPLIED" if stats["applied"] else "DRY-RUN"
    print(f"[{mode}] matched={stats['matched']} to_update={stats['updated']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
