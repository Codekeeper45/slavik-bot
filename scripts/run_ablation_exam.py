"""Run the perception exam in a separate process on a disposable snapshot. No Telegram session."""
import argparse
import asyncio
import dataclasses
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from scripts import replay_history
from slavik_bot.shadow_bench.branch import atomic_sqlite_backup
from slavik_bot.shadow_bench.history import clean_seed
from slavik_bot.shadow_bench.perception import MODES, freeze, materialize, report
from slavik_bot.shadow_bench.runner import run_single_shadow_case


PRESETS = {
    "v35_24": [],
    "v35_full": [],
    "golden15": [
        "01-13", "02-01", "03-01", "03-15", "04-01",
        "04-05", "05-04", "05-08", "06-08", "07-02",
        "07-13", "08-08", "09-07", "09-09", "10-04",
    ],
}


def _current_git_head() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(Path(__file__).resolve().parent.parent),
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return out.decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""


def clone(source, target):
    # Copy-on-write when supported. The target must always be an independent file.
    try:
        import fcntl
        with source.open("rb") as src, target.open("xb") as dst:
            fcntl.ioctl(dst, fcntl.FICLONE, src.fileno())
    except (ImportError, AttributeError, OSError):
        shutil.copyfile(source, target)


async def evaluate(settings, scratch, frozen, spec, case, mode):
    row = dict(spec, mode=mode, status="unavailable", observed={})
    if not case:
        row["error"] = "Нет разрешённого чата архива"
        return row
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        tmp = Path(directory)
        db = tmp / "case.db"
        clone(frozen, db)
        branch = SimpleNamespace(
            root_dir=tmp, prod_data_dir=None, artifacts_dir=tmp / "artifacts",
            media_vault_dir=tmp / "vault", container_prefix=f"exam-{os.getpid()}-",
            prepare_case_db=lambda **kw: dict(case_db_path=db, next_msg_id=case["origin_msg_id"] + 1,
                                               origin_ts=case["origin_ts"]))
        branch.artifacts_dir.mkdir()
        branch.media_vault_dir.mkdir()
        result = await run_single_shadow_case(
            branch, dict(case, ablation=mode, observed=row["observed"]), settings,
            effective_case_id=spec["key"], context_mode="at_msg_id", media_mode="mock", case_timeout_sec=300)
        for key in ("tools","gate_decisions","output_preview","error","latency_ms","prompt_tokens","cached_tokens",
                    "completion_tokens","tool_errors_count","recall_ms","auto_checks","records","voice_trace"):
            row[key] = result.get(key)
        row["status"] = "review" if not result["error"] else "check"
        if result.get("execution_error") or any(r["error"] for r in result.get("records",[])):
            row["status"] = "error"
        if row["status"] == "review" and not (row.get("auto_checks") or {}).get("passed"):
            row["status"] = "check"
        if row["status"] != "error" and mode == "with_vec_semantic" and not any(r["available"] for r in row["observed"].get("semantic", [])):
            row["status"] = "unavailable"
        if row["status"] != "error" and spec["archive"] and not Path(settings.toster_archive_db).is_file():
            row["status"] = "unavailable"
    return row


async def run(settings, source, root, count, modes, calls, scratch=None, keys=None, style_model=""):
    from slavik_bot.tools import ToolExecutor
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if source.resolve().is_relative_to(root.resolve()) or any(p.is_symlink() for p in root.iterdir()):
        raise ValueError("Use a separate exam directory without symlinks")
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError("Use private output directory (0700)")
    work = Path(scratch).resolve() if scratch else root
    if work != root:
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        if source.resolve().is_relative_to(work) or work.is_symlink() or work.stat().st_mode & 0o077:
            raise ValueError("Use private scratch directory (0700) separate from source DB")
    seed = root / "seed.db"
    manifest = root / "scenes.json"
    if not manifest.exists():
        if any(root.iterdir()):
            raise ValueError("First run requires an empty directory")
        temp = root / "building.db"
        atomic_sqlite_backup(source, temp)
        with closing(sqlite3.connect(temp)) as db:
            scenes = materialize(db, settings.owner_id, settings, time.time())
            db.execute("PRAGMA synchronous=OFF")
            db.execute("PRAGMA journal_mode=OFF")
            clean_seed(db, 0)
            db.isolation_level = None
            db.execute("VACUUM")
            db.execute("PRAGMA journal_mode=DELETE")
        temp.replace(seed)
        manifest.write_text(json.dumps(scenes, ensure_ascii=False))
    scenes = json.loads(manifest.read_text())
    results = root / "results.json"
    rows = json.loads(results.read_text()) if results.exists() else []
    rows = [r for r in rows if not (r["status"] == "error" and r["mode"] in modes)]
    done = {(r["key"], r["mode"]) for r in rows}
    selected = scenes[:count]
    if keys:
        key_set = set(keys)
        selected = [(spec, case) for spec, case in selected if spec["key"] in key_set]
    git_head = _current_git_head()
    for spec, case in selected:
        wanted = [m for m in modes if (spec["key"],m) not in done]
        if not wanted:
            continue
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            frozen = Path(tmp) / "frozen.db"
            if case:
                clone(seed, frozen)
                freeze(frozen, case)
                if style_model:
                    with closing(sqlite3.connect(frozen)) as db:
                        db.execute(
                            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('style_coach_model', ?, 0)",
                            (style_model,),
                        )
                        db.commit()
            for mode in wanted:
                calls.clear()
                ToolExecutor._topics_cache.clear()
                if case:
                    replay_history.set_clock(case["origin_ts"])
                try:
                    row = await evaluate(settings, work, frozen, spec, case, mode)
                except Exception as exc:
                    row = dict(spec, mode=mode, status="error", error=f"{type(exc).__name__}: {exc}"[:280])
                if any(status == 429 for _, status in calls) or (
                    any(status == 503 for _, status in calls) and row["status"] == "error"
                ):
                    report(root, rows)
                    print("Route limited. Resume with the same command after cooldown.")
                    return 75
                row["calls"] = list(calls)
                row["git_head"] = git_head
                row["style_model"] = style_model or ""
                rows.append(row)
                print(spec["key"], mode, row["status"], flush=True)
            report(root, rows)
    return int(any(r["status"] == "error" for r in rows))


if __name__ == "__main__":
    from slavik_bot.config import settings
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--sample", type=int, choices=range(1,121), metavar="N")
    group.add_argument("--all", action="store_true")
    group.add_argument("--preset", choices=sorted(PRESETS.keys()), help="Fast regression preset (e.g. golden15)")
    parser.add_argument("--db", type=Path, default=settings.db_path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--scratch-dir", type=Path, default=None, help="Optional fast tmpfs dir for per-case copies")
    parser.add_argument("--modes", nargs="+", choices=MODES, default=None)
    parser.add_argument("--keys", nargs="+", default=None, help="Run only these scene keys (e.g. 06-08 09-07)")
    parser.add_argument("--style-model", default="", help="Override style_coach_model on frozen case DB")
    parser.add_argument("--dry-run", action="store_true", help="v35_24 only: offline real runner with mock LLMs")
    args = parser.parse_args()
    if args.dry_run and args.preset != "v35_24":
        parser.error("--dry-run requires --preset v35_24")
    eff_keys = list(args.keys) if args.keys else (list(PRESETS[args.preset]) if args.preset else None)
    eff_modes = list(args.modes) if args.modes else (["full"] if args.preset else list(MODES))
    root = args.out.resolve()
    if args.db.resolve().is_relative_to(root):
        parser.error("Keep --out separate from source DB")
    os.umask(0o077)
    calls = []
    replay_history.ROOT = root
    safe = dataclasses.replace(settings, telegram_api_id=0, telegram_api_hash="", telegram_phone="",
        openrouter_api_key="", tavily_api_key="", fish_audio_api_key="", google_genai_api_keys=(),
        web_panel_token="", cliproxy_management_password="", db_path=root/"seed.db", cache_dir=root/"cache")
    if args.preset in ("v35_24", "v35_full"):
        from slavik_bot.shadow_bench.v35 import run_exam
        if args.modes or args.keys or args.style_model:
            parser.error("v35 presets fix branches and coach routes")
        sys.exit(asyncio.run(run_exam(
            safe, args.db, root, calls, dry=args.dry_run, include_real=(args.preset == "v35_full")
        )))
    replay_history.network(safe, calls)
    sys.exit(asyncio.run(run(safe, args.db, root, args.sample or 120, eff_modes, calls,
                             scratch=args.scratch_dir, keys=eff_keys, style_model=args.style_model)))
