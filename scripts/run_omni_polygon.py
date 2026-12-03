#!/usr/bin/env python3
"""CLI for the Omni AI Test Polygon Benchmark Suite (24 Tier A/B/C tasks).

Usage:
  python3 scripts/run_omni_polygon.py list [--tier A|B|C] [--json]
  python3 scripts/run_omni_polygon.py export-prompts [--tier A|B|C]
  python3 scripts/run_omni_polygon.py record-verdict --file verdict.json [--no-snapshot]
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

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.omni_polygon import (
    OMNI_AI_CHAT_ID,
    TIER_LABELS,
    list_polygon_cases,
    polygon_summary_metadata,
    record_polygon_verdict,
)


def cmd_list(args: argparse.Namespace) -> int:
    cases = list_polygon_cases(args.tier)
    if args.json:
        print(json.dumps(polygon_summary_metadata() if not args.tier else {"tier": args.tier, "cases": cases}, ensure_ascii=False, indent=2))
        return 0
    print(f"Полигон Omni AI (chat_id={OMNI_AI_CHAT_ID}) — задач: {len(cases)}")
    cur_t = ""
    for c in cases:
        if c["tier"] != cur_t:
            cur_t = c["tier"]
            print(f"\n=== {TIER_LABELS.get(cur_t, cur_t)} ===")
        orig = f" (по {', '.join(c['origin_traces'])})" if c.get("origin_traces") else ""
        print(f"  [{c['case_id']}] {c['title']}{orig}")
        print(f"    Ожид. тулы: {', '.join(c['expected_tools']) or '—'} · макс шагов: {c['max_steps']}")
        print(f"    PASS: {c['pass_rubric']}")
    return 0


def cmd_export_prompts(args: argparse.Namespace) -> int:
    cases = list_polygon_cases(args.tier)
    lines = [f"# Промпты полигона Omni AI (chat_id={OMNI_AI_CHAT_ID}, задач: {len(cases)})\n"]
    for i, c in enumerate(cases, 1):
        lines.append(f"## {i}. [{c['tier']}] `{c['case_id']}` — {c['title']}")
        if c.get("setup"):
            lines.append(f"- **Подготовка:** {c['setup']}")
        for pi, pr in enumerate(c.get("prompts") or [], 1):
            lines.append(f"- **Ход {pi}:** {pr}")
        lines.append(f"- **Критерий PASS:** {c['pass_rubric']}")
        lines.append(f"- **Критерий FAIL:** {'; '.join(c.get('fail_triggers') or [])}\n")
    print("\n".join(lines))
    return 0


async def _cmd_record_verdict(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
    s = Settings()
    db = Database(s.db_path)
    await db.connect()
    try:
        res = await record_polygon_verdict(
            db,
            case_results=list(payload.get("cases") or []),
            summary=str(payload.get("summary") or ""),
            bot_version=str(payload.get("bot_version") or ""),
            examiner=str(payload.get("examiner") or "antigravity"),
            total_ms=int(payload.get("total_ms") or 0),
            total_tokens=int(payload.get("total_tokens") or 0),
            total_cost_rub=float(payload.get("total_cost_rub") or 0.0),
            drop_snapshot=(not args.no_snapshot),
        )
        print(json.dumps({
            "ok": True,
            "id": res.get("id"),
            "mode": res.get("mode"),
            "bot_version": res.get("bot_version"),
            "passed_cases": res.get("passed_cases"),
            "total_cases": res.get("total_cases"),
            "overall_score": res.get("overall_score"),
            "summary": res.get("summary"),
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        await db.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Omni AI Test Polygon Benchmark CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("list", help="Список задач полигона")
    p_ls.add_argument("--tier", choices=["A", "B", "C", "a", "b", "c"], default=None)
    p_ls.add_argument("--json", action="store_true")

    p_ex = sub.add_parser("export-prompts", help="Экспортировать готовые промпты для прогона в Omni AI")
    p_ex.add_argument("--tier", choices=["A", "B", "C", "a", "b", "c"], default=None)

    p_rec = sub.add_parser("record-verdict", help="Записать оценки ИИ-Экзаменатора по полигону в eval_runs")
    p_rec.add_argument("--file", required=True, help="JSON-файл с массивом cases и оценками")
    p_rec.add_argument("--no-snapshot", action="store_true")

    args = ap.parse_args()
    if args.cmd == "list":
        return cmd_list(args)
    if args.cmd == "export-prompts":
        return cmd_export_prompts(args)
    if args.cmd == "record-verdict":
        return asyncio.run(_cmd_record_verdict(args))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
