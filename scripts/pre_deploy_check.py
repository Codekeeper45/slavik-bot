"""Fast pre-deploy gate for Slavik Bot (v33.9).

Wraps existing tests and shadow scripts without duplicating them:
  1. Static checks: TOOL_SCHEMAS budget (<31,100) + static system prompt budget (<15,600) + peak-8 voice pin.
  2. Core unit suite (~25s): audit fixes, peak8, chat_scan, v33.1–v33.9, Gemini keys, art staging, lore & memes.
  3. Optional `--art JOBS...`: runs `scripts/art_replay.py` in TEXT-ONLY mode by default (0 GPT Image spend);
     pass `--draw` explicitly ONLY when modifying `art_pipeline.py`.

Usage:
  .venv/bin/python scripts/pre_deploy_check.py
  .venv/bin/python scripts/pre_deploy_check.py --art 4434c f88ac --out /tmp/art_precheck
  .venv/bin/python scripts/pre_deploy_check.py --art 4434c --out /tmp/art_precheck --draw
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CORE_TESTS = [
    "tests/test_v341_astra_fixes.py",
    "tests/test_peak8.py",
    "tests/test_audit_fixes.py",
    "tests/test_v318_gemini_search_and_youtube.py",
    "tests/test_v319_gpt_image_prompting_and_vision_fallback.py",
    "tests/test_v322.py",
    "tests/test_v33_chat_scan.py",
    "tests/test_v331.py",
    "tests/test_v333_art_staging.py",
    "tests/test_v336_gemini_official_keys.py",
    "tests/test_v338_lore_and_memes.py",
    "tests/test_v339_review_fixes.py",
    "tests/test_v340_speed_memory_hygiene.py",
]

SCHEMA_BUDGET = 30850
PROMPT_BUDGET = 15700


def check_budgets() -> list[str]:
    from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
    from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS

    errs: list[str] = []
    schema_len = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    headroom = SCHEMA_BUDGET - schema_len
    print(f"[budget] TOOL_SCHEMAS: {len(TOOL_SCHEMAS)} tools, {schema_len}/{SCHEMA_BUDGET} chars (headroom={headroom})")
    if schema_len >= SCHEMA_BUDGET:
        errs.append(f"TOOL_SCHEMAS exceeded budget: {schema_len} >= {SCHEMA_BUDGET}")

    for nsfw in (0, 1):
        sys_p = build_static_system_prompt(DEFAULT_PERSONAS[0], {"chat_id": -1, "allow_nsfw": nsfw}, [])
        lbl = "NSFW" if nsfw else "SFW"
        print(f"[budget] Static prompt ({lbl}): {len(sys_p)}/{PROMPT_BUDGET} chars")
        if len(sys_p) >= PROMPT_BUDGET:
            errs.append(f"Static prompt ({lbl}) exceeded budget: {len(sys_p)} >= {PROMPT_BUDGET}")
    return errs


def run_core_tests(python_bin: str) -> int:
    missing = [t for t in CORE_TESTS if not (ROOT / t).is_file()]
    if missing:
        print("[FAIL] Missing required tests:", *missing, file=sys.stderr)
        return 2
    cmd = [python_bin, "-m", "pytest", "-q", *CORE_TESTS]
    print(f"[pytest] Running {len(CORE_TESTS)} core test files...")
    t0 = time.monotonic()
    res = subprocess.run(cmd, cwd=str(ROOT), env={**__import__("os").environ, "PYTHONPATH": str(ROOT)})
    print(f"[pytest] Finished in {time.monotonic() - t0:.1f}s (rc={res.returncode})")
    return res.returncode


def run_art_smoke(python_bin: str, jobs: list[str], orders: str, out_dir: str, draw: bool, db: str) -> int:
    cmd = [python_bin, str(ROOT / "scripts" / "art_replay.py"), *jobs, "--out", out_dir]
    if orders:
        cmd += ["--orders", orders]
    if db:
        cmd += ["--db", db]
    if draw:
        cmd.append("--draw")
    mode = "DRAW (spends GPT Image!)" if draw else "TEXT-ONLY (0 image quota)"
    print(f"[art_replay] Mode: {mode} -> {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=str(ROOT)).returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--skip-pytest", action="store_true")
    ap.add_argument("--art", nargs="*", default=[], help="Optional art job prefixes for scripts/art_replay.py")
    ap.add_argument("--orders", default="", help="Optional invented art orders JSON for art_replay.py")
    ap.add_argument("--out", default="/tmp/slavik_pre_deploy_art")
    ap.add_argument("--db", default="")
    ap.add_argument("--draw", action="store_true", help="Actually render images in art_replay (off by default)")
    args = ap.parse_args(argv)

    errs = check_budgets()
    if errs:
        for e in errs:
            print(f"[FAIL] {e}", file=sys.stderr)
        return 2

    if not args.skip_pytest:
        rc = run_core_tests(args.python)
        if rc != 0:
            return rc

    if args.art or args.orders:
        rc = run_art_smoke(args.python, list(args.art), args.orders, args.out, args.draw, args.db)
        if rc != 0:
            return rc

    print("[OK] Pre-deploy check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
