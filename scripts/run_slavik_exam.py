#!/usr/bin/env python3
"""Run «Экзамен Славика» post-update scenario benchmark from CLI (v8.8).

Usage:
  python3 scripts/run_slavik_exam.py [--live] [--save] [--db data/slavik.db]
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

from slavik_bot.benchmark_suite import run_slavik_exam
from slavik_bot.config import settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient


async def _main() -> int:
    ap = argparse.ArgumentParser(description="Run Slavik post-update scenario exam suite")
    ap.add_argument("--live", action="store_true", help="Include sandboxed live LLM + Decision-1 cases")
    ap.add_argument("--save", action="store_true", help="Persist results to eval_runs in slavik.db")
    ap.add_argument("--db", default=str(ROOT / "data" / "slavik.db"), help="Path to slavik.db")
    ap.add_argument("--json", action="store_true", help="Output raw JSON")
    args = ap.parse_args()

    db = None
    llm = None
    try:
        if args.save:
            db = Database(Path(args.db))
            await db.connect()
        if args.live:
            llm = LLMClient(settings)
        res = await run_slavik_exam(
            db=db,
            llm=llm,
            mode="live" if args.live else "deterministic",
            persist=bool(args.save),
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(res["summary"])
            for c in res["cases"]:
                mark = "PASS" if c["passed"] else "FAIL"
                tok = f" · {c['prompt_tokens'] + c['completion_tokens']} tok" if (c.get("prompt_tokens") or c.get("completion_tokens")) else ""
                print(f"  [{mark}] {c['case_id']} ({c['score']}/100, {c['latency_ms']}ms{tok}) — {c['title']}")
                if c.get("error"):
                    print(f"         ERR: {c['error']}")
        return 0 if res["passed_cases"] == res["total_cases"] else 1
    finally:
        if llm is not None:
            await llm.close()
        if db is not None:
            await db.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
