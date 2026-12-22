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


def backfill_vault_titles(db_path: Path, *, apply: bool = False, sample: int = 8, reset_stale_vecs: bool = False) -> dict[str, int]:
    mode = "rw" if apply else "ro"
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode={mode}", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        if reset_stale_vecs:
            # No historical vector hash exists. Only consider exact products of the old backfill.
            rows = conn.execute("""
                SELECT m.*, v.id AS vid, v.text AS indexed, v.vec AS old_vec FROM media_vault m
                JOIN vec_index v ON v.chat_id=m.chat_id AND v.ref_id=m.id AND v.kind='vault'
                WHERE m.source_kind='auto_photo' AND m.note != '' AND m.vision_desc != ''
                  AND v.vec IS NOT NULL AND substr(m.note, 1, length(m.title)) != m.title
            """).fetchall()
            targets = []
            for row in rows:
                title = auto_photo_title_from_desc(row["vision_desc"], row["sender_name"] or "", limit=80)
                text = f"{title} {row['tags'] or ''} {row['vision_desc']}".strip()[:1200]
                if title == row["title"] and text == row["indexed"]:
                    targets.append((row["vid"], text, row["id"], title, row["old_vec"]))
            for vid, _, mid, _, _ in targets[:sample]:
                print(f"  vault #{mid}: vec_index #{vid}")
            changed = len(targets)
            if apply:
                with conn:
                    changed = conn.executemany("""
                        UPDATE vec_index SET vec=NULL, dim=0 WHERE id=? AND text=?
                        AND EXISTS (SELECT 1 FROM media_vault WHERE id=? AND title=?) AND vec=?
                    """, targets).rowcount
            return {"matched": len(rows), "updated": changed, "applied": int(apply and changed > 0)}
        rows = conn.execute(
            """
            SELECT id, chat_id, title, note, vision_desc, sender_name
            FROM media_vault
            WHERE source_kind = 'auto_photo'
              AND COALESCE(vision_desc, '') != ''
              AND COALESCE(note, '') != ''
              AND COALESCE(title, '') != ''
              AND substr(note, 1, length(title)) = title
            ORDER BY id ASC
            """
        ).fetchall()
        updates: list[tuple[str, int, int, str, str]] = []
        for r in rows:
            new_title = auto_photo_title_from_desc(str(r["vision_desc"] or ""), str(r["sender_name"] or ""), limit=80)
            old_title = str(r["title"] or "")
            if new_title and new_title != old_title:
                updates.append((new_title[:140], int(r["id"]), int(r["chat_id"]), old_title, str(r["vision_desc"] or "")[:90]))

        for new_t, mid, _cid, old_t, _vis in updates[:sample]:
            print(f"  #{mid}: {old_t!r} -> {new_t!r}")

        if apply and updates:
            with conn:
                updates = [(new_t, mid, cid, old_t, vis) for new_t, mid, cid, old_t, vis in updates
                           if conn.execute("UPDATE media_vault SET title=? WHERE id=? AND title=?",
                                           (new_t, mid, old_t)).rowcount]
                # Refresh vec_index & vec_fts via indexed (chat_id, kind, ref_id) and O(1) FTS5 rowid (= vec_index.id)
                has_vec = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vec_index'"
                ).fetchone()
                has_fts = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vec_fts'"
                ).fetchone()
                if has_vec:
                    for new_t, mid, cid, _, _ in updates:
                        row = conn.execute(
                            "SELECT tags, vision_desc FROM media_vault WHERE id = ?", (mid,)
                        ).fetchone()
                        if row:
                            txt = f"{new_t} {row['tags'] or ''} {row['vision_desc'] or ''}".strip()[:1200]
                            vr = conn.execute(
                                "SELECT id, chat_id, author FROM vec_index WHERE chat_id = ? AND kind = 'vault' AND ref_id = ?",
                                (cid, mid),
                            ).fetchone()
                            if vr:
                                vid_row = int(vr["id"])
                                conn.execute("UPDATE vec_index SET text = ?, vec = NULL, dim = 0 WHERE id = ?", (txt, vid_row))
                                if has_fts:
                                    # FTS5 rowid is synchronized with vec_index.id (O(1) lookup, never full-scan vec_id!)
                                    conn.execute("DELETE FROM vec_fts WHERE rowid = ?", (vid_row,))
                                    conn.execute(
                                        "INSERT INTO vec_fts(rowid, text, author, vec_id, chat_id, kind) VALUES(?, ?, ?, ?, ?, 'vault')",
                                        (vid_row, txt, str(vr["author"] or ""), vid_row, int(vr["chat_id"])),
                                    )
        return {"matched": len(rows), "updated": len(updates), "applied": int(bool(apply and updates))}
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(ROOT / "data" / "slavik.db"))
    ap.add_argument("--apply", action="store_true", help="Write changes (default is read-only dry-run)")
    ap.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    ap.add_argument("--reset-stale-vecs", action="store_true",
                    help="Only invalidate candidate embeddings for previously renamed photos. May include already refreshed vectors.")
    ap.add_argument("--sample", type=int, default=10)
    args = ap.parse_args()
    stats = backfill_vault_titles(Path(args.db), apply=(args.apply and not args.dry_run), sample=args.sample, reset_stale_vecs=args.reset_stale_vecs)
    mode = "APPLIED" if stats["applied"] else "DRY-RUN"
    print(f"[{mode}] matched={stats['matched']} to_update={stats['updated']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
