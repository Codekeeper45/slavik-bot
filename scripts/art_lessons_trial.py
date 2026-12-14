"""Art lessons trial (v15.2): what the nightly art review would keep, written to a file for Owner first.

  run     — on the server, read-only base + network: pictures of a period, the model's verdicts and lessons → JSON.
  import  — ONLY with the bot stopped: put the kept lessons of a trial file into art_lessons (status live).

  python scripts/art_lessons_trial.py run --since 2026-12-04 --until 2026-12-14 --out /tmp/art_trial.json
  python scripts/art_lessons_trial.py import --trial /tmp/art_trial.json

The trial file holds people's words from the chats: keep it private (mode 600), never publish it.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TZ = dt.timezone(dt.timedelta(hours=5))


def _ts(day: str) -> float:
    return dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ).timestamp()


async def run(args: argparse.Namespace) -> None:
    from slavik_bot.art_lessons import REVIEW_MODEL_FALLBACK, collect_art_batch, keepable, review_arts, sqlite_fetch
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    st = Settings()
    con = sqlite3.connect(f"file:{args.db or st.db_path}?mode=ro", uri=True)
    model = (con.execute("SELECT value FROM settings WHERE key = 'aux_model'").fetchone() or [""])[0] or REVIEW_MODEL_FALLBACK
    batch = await collect_art_batch(sqlite_fetch(con), since_ts=_ts(args.since), until_ts=_ts(args.until), limit=args.limit)
    con.close()
    llm = LLMClient(st)
    try:
        reviewed = await review_arts(llm, batch, model=model)
    finally:
        close = getattr(llm, "close", None) or getattr(llm, "aclose", None)
        if close:
            res = close()
            if asyncio.iscoroutine(res):
                await res
    kept = keepable(reviewed)
    out = {
        "period": [args.since, args.until], "model": model, "arts": len(batch), "reviewed": len(reviewed),
        "verdicts": {v: sum(1 for r in reviewed if r.get("verdict") == v) for v in ("зашло", "мимо", "неясно")},
        "kept": [{k: r.get(k) for k in ("src", "chat_id", "nsfw", "verdict", "strength", "scope", "situation", "lesson")} for r in kept],
        "all": reviewed,
    }
    path = Path(args.out)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    os.chmod(path, 0o600)
    print(json.dumps({k: out[k] for k in ("arts", "reviewed", "verdicts")}, ensure_ascii=False), "kept:", len(kept))


async def do_import(args: argparse.Namespace) -> None:
    from slavik_bot.art_lessons import store_lessons
    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.llm import LLMClient

    trial = json.loads(Path(args.trial).read_text())
    st = Settings()
    db = Database(st.db_path)
    await db.connect()
    llm = LLMClient(st)
    try:
        n = await store_lessons(db, llm, trial.get("all") or [], status="live")
        print("imported lessons:", n)
    finally:
        await db.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--since", required=True)
    r.add_argument("--until", required=True)
    r.add_argument("--limit", type=int, default=400)
    r.add_argument("--out", required=True)
    r.add_argument("--db", default="", help="the bot's base, opened read-only (default: the one Settings points at)")
    i = sub.add_parser("import")
    i.add_argument("--trial", required=True)
    args = ap.parse_args()
    asyncio.run(run(args) if args.cmd == "run" else do_import(args))


if __name__ == "__main__":
    main()
