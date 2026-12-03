#!/usr/bin/env python3
"""CLI for Slavik Shadow Branch Benchmark Engine (Silent Multi-Chat Replay & Regression Matrix).

Usage:
  python3 scripts/run_shadow_bench.py list [--suite smoke|regressions|implicit|frontier|full] [--group ...] [--json]
  python3 scripts/run_shadow_bench.py run --suite smoke [--media-mode mock|real] [--replay-mode case|both|at_msg_id|at_tip] [--save] [--json]
  python3 scripts/run_shadow_bench.py diff --run <id> [--baseline <id>] [--json]
  python3 scripts/run_shadow_bench.py branches [--json]
  python3 scripts/run_shadow_bench.py cleanup [--run-id <branch_id> | --expired | --all]
  python3 scripts/run_shadow_bench.py promote-trace --trace-id <id> --case-id <slug> --title "..." --pass-rubric "..." [--group ...]
  python3 scripts/run_shadow_bench.py overlay-examiner --run-id <id> --file verdict.json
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
from slavik_bot.shadow_bench import (
    DEFAULT_BRANCH_TTL_HOURS,
    catalog_summary,
    compute_regression_matrix,
    delete_shadow_branch,
    gc_expired_shadow_branches,
    list_shadow_branches,
    load_benchmark_cases,
    promote_trace_to_case,
    run_shadow_benchmark,
)


def cmd_list(args: argparse.Namespace) -> int:
    if args.json and not (args.suite or args.group or args.tier or args.chat):
        print(json.dumps(catalog_summary(), ensure_ascii=False, indent=2))
        return 0
    cases = load_benchmark_cases(
        suite=args.suite,
        tier=args.tier,
        tool_group=args.group,
        chat_id=args.chat,
    )
    if args.json:
        print(json.dumps({"count": len(cases), "cases": cases}, ensure_ascii=False, indent=2))
        return 0
    print(f"Shadow Benchmark Catalog — найдено кейсов: {len(cases)}")
    for c in cases:
        hist = f" [msg#{c['origin_msg_id']}]" if c.get("origin_msg_id") else ""
        print(f"  [{c['tier']}:{c['tool_group']:18s}] {c['case_id']:38s} | {c.get('chat_title') or c.get('chat_id')}{hist} — {c['title']}")
    return 0


async def _cmd_run(args: argparse.Namespace) -> int:
    s = Settings()
    case_ids = [x.strip() for x in (args.case_id or "").split(",") if x.strip()] or None
    report = await run_shadow_benchmark(
        s,
        suite=args.suite,
        tier=args.tier,
        tool_group=args.group,
        chat_id=args.chat,
        case_ids=case_ids,
        max_cases=args.max_cases,
        media_mode=args.media_mode,
        replay_mode=args.replay_mode,
        persist=bool(args.save),
        ttl_hours=float(args.ttl_hours or DEFAULT_BRANCH_TTL_HOURS),
        run_id=args.run_id or None,
        case_timeout_sec=float(args.timeout or 150.0),
        concurrency=int(args.concurrency or 1),
    )
    if args.json:
        compact = {
            "ok": True,
            "run_id": report["run_id"],
            "eval_run_id": report.get("eval_run_id"),
            "branch_dir": report["branch_dir"],
            "bot_version": report["bot_version"],
            "suite": report["suite"],
            "media_mode": report["media_mode"],
            "replay_mode": report["replay_mode"],
            "passed_cases": report["passed_cases"],
            "total_cases": report["total_cases"],
            "overall_score": report["overall_score"],
            "total_ms": report["total_ms"],
            "total_tokens": report["total_tokens"],
            "total_cost_rub": report["total_cost_rub"],
            "total_tools": report["total_tools"],
            "summary": report.get("summary") or "",
            "regression_matrix": report.get("regression_matrix"),
        }
        print(json.dumps(compact, ensure_ascii=False, indent=2))
        return 0

    print(report.get("summary") or f"Done: {report['passed_cases']}/{report['total_cases']} ({report['overall_score']}/100)")
    print(f"Branch (TTL 24h): {report['branch_dir']}")
    mat = report.get("regression_matrix") or {}
    if mat.get("has_baseline"):
        c = mat["counts"]
        print(f"Matrix vs #{mat['baseline_id']}: regressions={c['regressions']} fixed={c['fixed']} broken={c['still_broken']} stable={c['stable']}")
    for r in report.get("cases") or []:
        st = "PASS" if r["passed"] else "FAIL"
        print(f"  [{st} {r['score']:5.1f}] {r['case_id']} ({r['chat_title']}, {r['context_mode']}) | {r['latency_ms']}ms · tools={r['tools']} · diff={r['state_diff']['total_mutations']}")
        if not r["passed"] and r.get("error"):
            print(f"           ERR: {r['error']}")
    return 0


async def _cmd_diff(args: argparse.Namespace) -> int:
    s = Settings()
    db = Database(s.db_path)
    await db.connect()
    try:
        cur = await db.get_eval_run(int(args.run))
        if not cur:
            print(f"Eval run #{args.run} not found", file=sys.stderr)
            return 2
        base = None
        if args.baseline:
            base = await db.get_eval_run(int(args.baseline))
        else:
            runs = await db.list_eval_runs(limit=40)
            cur_suite = str((cur.get("meta") or {}).get("suite") or "")
            cand = next(
                (r for r in runs if int(r["id"]) < int(cur["id"]) and r.get("mode") == cur.get("mode") and (not cur_suite or str((r.get("meta") or {}).get("suite") or "") == cur_suite)),
                None,
            ) or next((r for r in runs if int(r["id"]) < int(cur["id"]) and r.get("mode") == cur.get("mode")), None)
            if cand:
                base = await db.get_eval_run(int(cand["id"]))
        mat = compute_regression_matrix(cur, base)
        if args.json:
            print(json.dumps(mat, ensure_ascii=False, indent=2))
            return 0
        c = mat["counts"]
        print(f"Regression Matrix: #{mat['current_id']} ({mat['current_version']}) vs #{mat['baseline_id']} ({mat['baseline_version']})")
        print(f"  Regressions: {c['regressions']} | Fixed: {c['fixed']} | Still Broken: {c['still_broken']} | Stable: {c['stable']} | New: {c['new']}")
        print(f"  Deltas: {mat['deltas']}")
        for item in mat["regressions"]:
            print(f"  [REGRESSION] {item['case_id']}: {item['prev_score']} -> {item['score']} ({item.get('error')})")
        for item in mat["fixed"]:
            print(f"  [FIXED]      {item['case_id']}: {item['prev_score']} -> {item['score']}")
        return 0
    finally:
        await db.close()


def cmd_branches(args: argparse.Namespace) -> int:
    s = Settings()
    items = list_shadow_branches(s.db_path.parent)
    if args.json:
        print(json.dumps({"count": len(items), "branches": items}, ensure_ascii=False, indent=2))
        return 0
    print(f"Shadow branches ({len(items)}):")
    for b in items:
        rem_h = round(b["remaining_sec"] / 3600.0, 1)
        mb = round(b["size_bytes"] / 1048576.0, 2)
        print(f"  {b['run_id']} | status={b['status']} | suite={b['suite']} | {mb} MB | TTL left: {rem_h}h | artifacts={b['artifacts_count']}")
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    s = Settings()
    if args.run_id:
        res = delete_shadow_branch(s.db_path.parent, args.run_id)
    else:
        res = gc_expired_shadow_branches(s.db_path.parent, force_all=bool(args.all))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_promote_trace(args: argparse.Namespace) -> int:
    s = Settings()
    exp = [x.strip() for x in (args.expected_tools or "").split(",") if x.strip()] or None
    forb = [x.strip() for x in (args.forbidden_tools or "").split(",") if x.strip()] or None
    added = promote_trace_to_case(
        s.db_path,
        trace_id=int(args.trace_id),
        case_id=args.case_id,
        title=args.title,
        pass_rubric=args.pass_rubric,
        tool_group=args.group or "web_factcheck",
        expected_tools_any=exp,
        forbidden_tools=forb,
    )
    print(json.dumps({"ok": True, "added": added}, ensure_ascii=False, indent=2))
    return 0


async def _cmd_overlay_examiner(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
    s = Settings()
    db = Database(s.db_path)
    await db.connect()
    try:
        updated = await db.update_eval_run_examiner_overlay(
            int(args.run_id),
            case_overrides=list(payload.get("cases") or []),
            summary=str(payload.get("summary") or ""),
            examiner=str(payload.get("examiner") or "antigravity"),
        )
        if not updated:
            print(f"Eval run #{args.run_id} not found", file=sys.stderr)
            return 2
        print(json.dumps({
            "ok": True,
            "id": updated["id"],
            "passed_cases": updated["passed_cases"],
            "total_cases": updated["total_cases"],
            "overall_score": updated["overall_score"],
            "summary": updated["summary"],
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        await db.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Slavik Shadow Branch Benchmark CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("list", help="Список задач shadow-бенчмарка")
    p_ls.add_argument("--suite", default=None)
    p_ls.add_argument("--tier", default=None)
    p_ls.add_argument("--group", default=None)
    p_ls.add_argument("--chat", type=int, default=None)
    p_ls.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Запустить изолированный shadow-прогон в ветке")
    p_run.add_argument("--suite", default="smoke", choices=["smoke", "regressions", "field", "gauntlet", "implicit", "frontier", "full"])
    p_run.add_argument("--tier", default=None)
    p_run.add_argument("--group", default=None)
    p_run.add_argument("--chat", type=int, default=None)
    p_run.add_argument("--case-id", default=None)
    p_run.add_argument("--max-cases", type=int, default=None)
    p_run.add_argument("--media-mode", default="mock", choices=["mock", "real"])
    p_run.add_argument("--replay-mode", default="case", choices=["case", "both", "at_msg_id", "at_tip"])
    p_run.add_argument("--ttl-hours", type=float, default=DEFAULT_BRANCH_TTL_HOURS)
    p_run.add_argument("--timeout", type=float, default=150.0)
    p_run.add_argument("--concurrency", type=int, default=1)
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--save", action="store_true")
    p_run.add_argument("--json", action="store_true")

    p_diff = sub.add_parser("diff", help="Показать Матрицу регрессий между прогонами")
    p_diff.add_argument("--run", type=int, required=True)
    p_diff.add_argument("--baseline", type=int, default=None)
    p_diff.add_argument("--json", action="store_true")

    p_br = sub.add_parser("branches", help="Список активных 24ч shadow-веток")
    p_br.add_argument("--json", action="store_true")

    p_cl = sub.add_parser("cleanup", help="Удалить просроченные (>24ч) или указанную shadow-ветку")
    p_cl.add_argument("--run-id", default=None)
    p_cl.add_argument("--expired", action="store_true")
    p_cl.add_argument("--all", action="store_true")

    p_pr = sub.add_parser("promote-trace", help="Превратить реальный трейс ошибки в постоянный регресс-кейс")
    p_pr.add_argument("--trace-id", type=int, required=True)
    p_pr.add_argument("--case-id", required=True)
    p_pr.add_argument("--title", required=True)
    p_pr.add_argument("--pass-rubric", required=True)
    p_pr.add_argument("--group", default="web_factcheck")
    p_pr.add_argument("--expected-tools", default="")
    p_pr.add_argument("--forbidden-tools", default="")

    p_ov = sub.add_parser("overlay-examiner", help="Наложить оценки ИИ-Экзаменатора поверх прогона")
    p_ov.add_argument("--run-id", type=int, required=True)
    p_ov.add_argument("--file", required=True)

    args = ap.parse_args()
    if args.cmd == "list":
        return cmd_list(args)
    if args.cmd == "run":
        return asyncio.run(_cmd_run(args))
    if args.cmd == "diff":
        return asyncio.run(_cmd_diff(args))
    if args.cmd == "branches":
        return cmd_branches(args)
    if args.cmd == "cleanup":
        return cmd_cleanup(args)
    if args.cmd == "promote-trace":
        return cmd_promote_trace(args)
    if args.cmd == "overlay-examiner":
        return asyncio.run(_cmd_overlay_examiner(args))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
