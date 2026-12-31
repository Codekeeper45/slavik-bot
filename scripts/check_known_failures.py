"""Enforce monotonic test health against tests/known_failures.txt.

Runs pytest across the test suite (sharded across parallel processes for speed)
and fails if ANY test fails that is NOT listed in `tests/known_failures.txt`.
Reports fixed tests so the known-failures list can only shrink across waves.

Usage:
  .venv/bin/python scripts/check_known_failures.py
  .venv/bin/python scripts/check_known_failures.py --update-baseline
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KNOWN_FILE = ROOT / "tests" / "known_failures.txt"
_FAIL_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)")
_PASSED_RE = re.compile(r"(\d+)\s+passed")
_FAILED_RE = re.compile(r"(\d+)\s+failed")
_SKIPPED_RE = re.compile(r"(\d+)\s+skipped")


def load_known(path: Path = KNOWN_FILE) -> set[str]:
    if not path.is_file():
        return set()
    return {
        ln.strip()
        for ln in path.read_text("utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }


def _run_chunk(python_bin: str, chunk: list[str]) -> tuple[int, set[str], int, int, int, str]:
    cmd = [python_bin, "-m", "pytest", "-q", "--tb=no", *chunk]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    failed: set[str] = set()
    for line in out.splitlines():
        m = _FAIL_RE.match(line.strip())
        if m:
            failed.add(m.group(1))
    summary = next((ln for ln in reversed(out.splitlines()) if "passed" in ln or "failed" in ln or "error" in ln), "")
    passed_n = int(m.group(1)) if (m := _PASSED_RE.search(summary)) else 0
    failed_n = int(m.group(1)) if (m := _FAILED_RE.search(summary)) else 0
    skipped_n = int(m.group(1)) if (m := _SKIPPED_RE.search(summary)) else 0
    return proc.returncode, failed, passed_n, failed_n, skipped_n, out


def run_pytest(python_bin: str, targets: list[str], workers: int = 1) -> tuple[int, set[str], str]:
    t0 = time.monotonic()
    if workers > 1 and targets == ["tests"]:
        files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_*.py"))
        shards: list[list[str]] = [[] for _ in range(min(workers, len(files)))]
        for i, f in enumerate(files):
            shards[i % len(shards)].append(f)
        all_failed: set[str] = set()
        tot_p = tot_f = tot_s = 0
        worst_rc = 0
        last_out = ""
        with ThreadPoolExecutor(max_workers=len(shards)) as ex:
            futs = [ex.submit(_run_chunk, python_bin, s) for s in shards]
            for fut in as_completed(futs):
                rc, fl, p, f, s, out = fut.result()
                all_failed |= fl
                tot_p += p
                tot_f += f
                tot_s += s
                if rc not in (0, 1):
                    worst_rc = rc
                    last_out = out
                elif rc == 1 and worst_rc == 0:
                    worst_rc = 1
        dt = time.monotonic() - t0
        summary = f"{tot_f} failed, {tot_p} passed, {tot_s} skipped in {dt:.1f}s ({len(shards)} workers)"
        return worst_rc, all_failed, summary + ("\n" + last_out[-1500:] if worst_rc not in (0, 1) else "")
    rc, failed, p, f, s, out = _run_chunk(python_bin, targets)
    dt = time.monotonic() - t0
    summary = f"{f} failed, {p} passed, {s} skipped in {dt:.1f}s"
    return rc, failed, summary + ("\n" + out[-1500:] if rc not in (0, 1) else "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--workers", type=int, default=min(6, os.cpu_count() or 1))
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("targets", nargs="*", default=["tests"])
    args = ap.parse_args(argv)

    rc, failed, out = run_pytest(args.python, list(args.targets), workers=max(1, args.workers))
    first_line = out.splitlines()[0] if out else ""
    print(f"[pytest] {first_line} (rc={rc}, failing_ids={len(failed)})")

    if args.update_baseline:
        header = "# Known pre-existing failing test node IDs. This list may ONLY shrink.\n"
        KNOWN_FILE.write_text(header + "\n".join(sorted(failed)) + ("\n" if failed else ""), "utf-8")
        print(f"[baseline] Wrote {len(failed)} known failure IDs to {KNOWN_FILE.relative_to(ROOT)}")
        return 0

    known = load_known()
    new_failures = sorted(failed - known)
    fixed = sorted(known - failed)
    if fixed:
        print(f"[improved] {len(fixed)} previously known failure(s) now PASS:")
        for nid in fixed[:20]:
            print(f"  + {nid}")
    if new_failures:
        print(f"[FAIL] {len(new_failures)} NEW failure(s) not in {KNOWN_FILE.name}:", file=sys.stderr)
        for nid in new_failures:
            print(f"  - {nid}", file=sys.stderr)
        return 1
    if rc not in (0, 1) and not failed:
        print(out[-2000:], file=sys.stderr)
        return rc
    print(f"[OK] Zero regressions ({len(failed)} known failures <= {len(known)} baseline).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
