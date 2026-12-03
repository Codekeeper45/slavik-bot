"""Async subprocess job manager for launching Shadow Benchmarks safely from Admin Panel.

Runs `scripts/run_shadow_bench.py` in an isolated child OS process so the live Telegram bot
(`SlavikUserbot`) event loop, global telemetry singleton, and MTProto heartbeat are NEVER blocked
or affected by heavy benchmark runs.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from .branch import shadow_branches_root

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CLI_SCRIPT = REPO_ROOT / "scripts" / "run_shadow_bench.py"


class ShadowJobManager:
    """Tracks live & recent subprocess shadow benchmark runs for Web Panel UI."""

    def __init__(self, base_data_dir: Path):
        self.base_data_dir = Path(base_data_dir).resolve()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def has_active_job(self) -> Optional[str]:
        for jid, j in self._jobs.items():
            if j.get("status") in ("starting", "running"):
                return jid
        return None

    async def start_job(
        self,
        *,
        suite: str = "smoke",
        media_mode: str = "mock",
        replay_mode: str = "case",
        tool_group: str = "",
        chat_id: Optional[int] = None,
        case_ids: Optional[list[str]] = None,
        max_cases: Optional[int] = None,
    ) -> dict[str, Any]:
        active = self.has_active_job()
        if active:
            raise RuntimeError(f"Уже выполняется Shadow-бенчмарк ({active}) — дождись завершения или отмени его")

        run_id = f"sb_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        cmd = [
            sys.executable,
            str(CLI_SCRIPT),
            "run",
            "--suite", str(suite or "smoke"),
            "--media-mode", "real" if str(media_mode).lower() == "real" else "mock",
            "--replay-mode", str(replay_mode or "case"),
            "--run-id", run_id,
            "--save",
            "--json",
        ]
        if tool_group:
            cmd.extend(["--group", str(tool_group)])
        if chat_id is not None and int(chat_id) != 0:
            cmd.extend(["--chat", str(int(chat_id))])
        if case_ids:
            cmd.extend(["--case-id", ",".join(str(x) for x in case_ids if x)])
        if max_cases is not None and int(max_cases) > 0:
            cmd.extend(["--max-cases", str(int(max_cases))])

        job_rec: dict[str, Any] = {
            "job_id": run_id,
            "run_id": run_id,
            "status": "starting",
            "suite": suite,
            "media_mode": "real" if str(media_mode).lower() == "real" else "mock",
            "replay_mode": replay_mode,
            "tool_group": tool_group,
            "chat_id": chat_id,
            "started_at": time.time(),
            "finished_at": None,
            "eval_run_id": None,
            "summary": "",
            "error": "",
            "progress": {"completed": 0, "total": 0, "current_case": ""},
        }
        self._jobs[run_id] = job_rec
        # Trim history to 20 most recent jobs
        if len(self._jobs) > 20:
            oldest = sorted(self._jobs.keys(), key=lambda k: self._jobs[k]["started_at"])[:-20]
            for k in oldest:
                if self._jobs[k].get("status") not in ("starting", "running"):
                    self._jobs.pop(k, None)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(REPO_ROOT),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._procs[run_id] = proc
        job_rec["status"] = "running"
        self._tasks[run_id] = asyncio.create_task(self._watch_proc(run_id, proc))
        return dict(job_rec)

    async def _watch_proc(self, run_id: str, proc: asyncio.subprocess.Process) -> None:
        job = self._jobs[run_id]
        try:
            stdout_b, stderr_b = await proc.communicate()
            rc = proc.returncode
            job["finished_at"] = time.time()
            if job.get("status") == "cancelled":
                return
            out_s = (stdout_b or b"").decode("utf-8", errors="replace").strip()
            err_s = (stderr_b or b"").decode("utf-8", errors="replace").strip()
            if rc == 0:
                job["status"] = "done"
                try:
                    parsed = json.loads(out_s[out_s.find("{"):]) if "{" in out_s else {}
                    job["eval_run_id"] = parsed.get("eval_run_id")
                    job["summary"] = parsed.get("summary") or ""
                    job["overall_score"] = parsed.get("overall_score")
                    job["passed_cases"] = parsed.get("passed_cases")
                    job["total_cases"] = parsed.get("total_cases")
                except Exception:
                    pass
            else:
                job["status"] = "error"
                job["error"] = (err_s or out_s or f"exit code {rc}")[-600:]
        except asyncio.CancelledError:
            raise
        except Exception as e:
            job["status"] = "error"
            job["error"] = str(e)[:400]
            job["finished_at"] = time.time()
        finally:
            self._procs.pop(run_id, None)
            self._tasks.pop(run_id, None)

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if not job:
            return {"ok": False, "error": "Job not found"}
        proc = self._procs.get(job_id)
        job["status"] = "cancelled"
        job["finished_at"] = time.time()
        if proc and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return {"ok": True, "job": self._hydrate_progress(job)}

    def _hydrate_progress(self, job: dict[str, Any]) -> dict[str, Any]:
        out = dict(job)
        prog_p = shadow_branches_root(self.base_data_dir) / str(job["run_id"]) / "progress.json"
        if prog_p.exists():
            try:
                out["progress"] = json.loads(prog_p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return out

    def list_jobs(self) -> list[dict[str, Any]]:
        return [
            self._hydrate_progress(j)
            for j in sorted(self._jobs.values(), key=lambda x: x["started_at"], reverse=True)
        ]
