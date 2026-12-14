#!/usr/bin/env python3
"""Antigravity AI Reviewer CLI for Slavik Bot (v8.8).

Usage:
  python3 scripts/ai_review_cli.py status [--chat-id ID]
  python3 scripts/ai_review_cli.py pack [--chat-id ID] [--format md|json] [--all-recent]
  python3 scripts/ai_review_cli.py submit --file review.json   # or --file - for stdin
  python3 scripts/ai_review_cli.py snapshot [--note TEXT]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from slavik_bot.db import Database
from slavik_bot.telemetry import get_bot_version, init_telemetry
from slavik_bot.telemetry_analytics import (
    build_review_pack,
    compute_benchmark_payload,
    format_review_pack_markdown,
    take_benchmark_snapshot,
)


async def _main() -> int:
    ap = argparse.ArgumentParser(description="Slavik Antigravity AI Reviewer CLI")
    ap.add_argument("--db", default=str(ROOT / "data" / "slavik.db"), help="Path to slavik.db")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Show unreviewed turn/anomaly counts & reviewer trigger state")
    p_st.add_argument("--chat-id", type=int, default=None)

    p_pk = sub.add_parser("pack", help="Export Forensic Review Pack for Antigravity")
    p_pk.add_argument("--chat-id", type=int, default=None)
    p_pk.add_argument("--format", choices=("md", "json"), default="md")
    p_pk.add_argument("--limit-anomalies", type=int, default=20)
    p_pk.add_argument("--limit-sample", type=int, default=10)
    p_pk.add_argument("--all-recent", action="store_true")

    exp = sub.add_parser("export",help="Все выбранные ходы по одному JSON на строку, без запуска ИИ")
    exp.add_argument("--chat-id",type=int,default=0)
    exp.add_argument("--after",type=int,default=0)
    exp.add_argument("--through",type=int)
    exp.add_argument("--version",default="")
    exp.add_argument("--category",default="")
    exp.add_argument("--since",type=float,default=0)
    exp.add_argument("--until",type=float,default=0)
    exp.add_argument("--all",action="store_true")
    exp.add_argument("--scenes",action="store_true")

    p_sub = sub.add_parser("submit", help="Persist structured Antigravity AI review back into slavik.db")
    p_sub.add_argument("--file", required=True, help="Path to JSON payload, or '-' to read from stdin")

    p_sn = sub.add_parser("snapshot", help="Take a manual Slavik Index benchmark snapshot")
    p_sn.add_argument("--chat-id", type=int, default=None)
    p_sn.add_argument("--hours", type=float, default=24.0)
    p_sn.add_argument("--note", default="cli")

    args = ap.parse_args()
    db_path = Path(args.db)
    init_telemetry(db_path.parent, enabled=False)
    db = Database(db_path)
    await db.connect()
    try:
        if args.cmd == "export":
            from slavik_bot.scenes import page,scene
            cursor,through=args.after,args.through
            while True:
                batch=await page(db,chat_id=args.chat_id,after=cursor,through=through,version=args.version,
                                 category=args.category,since=args.since,until=args.until,pending=not args.all)
                for turn in batch["turns"]:
                    item=await scene(db,"#"+str(turn["id"])) if args.scenes else turn
                    print(json.dumps(item,ensure_ascii=False))
                cursor,through=batch["next_after"],batch["through"]
                if cursor is None:
                    return 0

        if args.cmd == "status":
            st = await db.get_ai_reviewer_status(chat_id=args.chat_id)
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "pack":
            pack = await build_review_pack(
                db,
                chat_id=args.chat_id,
                limit_anomalies=args.limit_anomalies,
                limit_sample=args.limit_sample,
                include_all_recent=bool(args.all_recent),
            )
            if args.format == "md":
                print(format_review_pack_markdown(pack))
            else:
                print(json.dumps(pack, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "submit":
            raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            payload = json.loads(raw)
            cid = int(payload.get("chat_id") or 0)
            st = await db.get_ai_reviewer_status(chat_id=cid or None)
            bench = await compute_benchmark_payload(db, chat_id=cid or None, hours=24.0)
            rev_id = await db.save_ai_review(
                chat_id=cid,
                reviewer=str(payload.get("reviewer") or "antigravity"),
                bot_version=str(payload.get("bot_version") or get_bot_version()),
                reviewed_ids=payload.get("reviewed_ids") or [],
                from_trace_id=int(payload.get("from_trace_id") or 0),
                to_trace_id=int(payload.get("to_trace_id") or 0),
                turns_reviewed=int(payload.get("turns_reviewed") or 0),
                anomalies_reviewed=int(payload.get("anomalies_reviewed") or 0),
                overall_score=float(payload["overall_score"]),
                auto_index_at_review=(
                    float(payload["auto_index_at_review"])
                    if payload.get("auto_index_at_review") is not None
                    else bench.get("overall_index")
                ),
                scores=dict(payload.get("scores") or {}),
                summary=str(payload.get("summary") or ""),
                findings=list(payload.get("findings") or []),
                action_items=list(payload.get("action_items") or []),
            )
            await take_benchmark_snapshot(
                db,
                chat_id=cid or None,
                window_hours=24.0,
                note=f"ai_review#{rev_id}",
                ai_review_score=float(payload["overall_score"]),
            )
            out = {"ok": True, "review_id": rev_id, "status": await db.get_ai_reviewer_status(chat_id=cid or None)}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "snapshot":
            res = await take_benchmark_snapshot(db, chat_id=args.chat_id, window_hours=args.hours, note=args.note)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    finally:
        await db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
