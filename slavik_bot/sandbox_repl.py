"""
Host-side Unharnessed Persistent IPython Sandbox Manager.
Spawns per-chat locked-down Docker containers (--network=none, --read-only,
--cap-drop=ALL, --memory=512m, --cpus=1.0, --pids-limit=64) and bridges
capability-based JSON-RPC calls back to Slavik's trusted APIs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("slavik.sandbox")

SANDBOX_IMAGE = "slavik-sandbox:latest"
DEFAULT_EXEC_TIMEOUT_SEC = 55.0
IDLE_TTL_SEC = 1800.0  # 30 minutes


@dataclass
class ReplSession:
    chat_id: int
    container_name: str
    workspace_dir: Path
    proc: asyncio.subprocess.Process
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    exec_count: int = 0
    last_vars: list[str] = field(default_factory=list)
    last_files: list[str] = field(default_factory=list)

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


class SandboxManager:
    def __init__(self, base_data_dir: Path, worker_script: Path):
        self.root_dir = Path(base_data_dir) / "sandbox"
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.worker_script = Path(worker_script).resolve()
        self._sessions: dict[int, ReplSession] = {}
        self._start_lock = asyncio.Lock()

    def workspace_for(self, chat_id: int) -> Path:
        safe = re.sub(r"[^0-9-]", "", str(chat_id)) or "0"
        d = self.root_dir / f"chat_{safe}"
        d.mkdir(parents=True, exist_ok=True)
        # Ensure container uid 10001 can read/write its isolated workspace
        try:
            d.chmod(0o777)
        except Exception:
            pass
        return d

    def resolve_workspace_path(self, chat_id: int, sandbox_path: str) -> Path:
        """Safely map '/workspace/foo.png' or 'foo.png' strictly inside chat's workspace dir."""
        ws = self.workspace_for(chat_id).resolve()
        raw = (sandbox_path or "").strip()
        if raw.startswith("/workspace/"):
            rel = raw[len("/workspace/"):]
        elif raw == "/workspace":
            rel = ""
        else:
            rel = raw.lstrip("/")
        candidate = (ws / rel).resolve()
        if candidate != ws and ws not in candidate.parents:
            raise ValueError(f"Path escapes sandbox workspace: {sandbox_path}")
        return candidate

    def list_sessions(self) -> list[dict[str, Any]]:
        now = time.time()
        out = []
        for cid, s in self._sessions.items():
            out.append(
                {
                    "chat_id": cid,
                    "container": s.container_name,
                    "alive": s.alive,
                    "exec_count": s.exec_count,
                    "idle_sec": int(now - s.last_used_at),
                    "uptime_sec": int(now - s.created_at),
                    "vars": s.last_vars[:20],
                    "files": s.last_files[:20],
                }
            )
        return out

    async def _force_rm_container(self, name: str) -> None:
        try:
            p = await asyncio.create_subprocess_exec(
                "docker", "rm", "-f", name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p.wait(), timeout=8.0)
        except Exception:
            pass

    async def _get_or_spawn(self, chat_id: int) -> ReplSession:
        async with self._start_lock:
            existing = self._sessions.get(chat_id)
            if existing and existing.alive:
                return existing

            ws = self.workspace_for(chat_id)
            cname = f"slavik-repl-{abs(int(chat_id))}-{uuid.uuid4().hex[:6]}"
            cmd = [
                "docker", "run",
                "--rm", "-i",
                "--name", cname,
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--memory=512m",
                "--memory-swap=512m",
                "--cpus=1.0",
                "--pids-limit=64",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",
                "-v", f"{ws}:/workspace:rw",
                "-v", f"{self.worker_script}:/app/sandbox_worker.py:ro",
                "-w", "/workspace",
                SANDBOX_IMAGE,
                "python3", "-u", "/app/sandbox_worker.py",
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024,
            )
            # Wait for {"type": "ready"}
            try:
                assert proc.stdout is not None
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=15.0)
                if not raw:
                    err_txt = ""
                    if proc.stderr:
                        err_txt = (await proc.stderr.read()).decode("utf-8", errors="replace")[:400]
                    raise RuntimeError(f"Sandbox container exited early: {err_txt}")
                msg = json.loads(raw.decode("utf-8", errors="replace"))
                if msg.get("type") != "ready":
                    raise RuntimeError(f"Unexpected sandbox handshake: {msg}")
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                await self._force_rm_container(cname)
                raise

            sess = ReplSession(chat_id=chat_id, container_name=cname, workspace_dir=ws, proc=proc)
            self._sessions[chat_id] = sess
            log.info("Spawned persistent IPython sandbox %s for chat=%s", cname, chat_id)
            return sess

    async def execute(
        self,
        *,
        chat_id: int,
        code: str,
        context: dict[str, Any],
        rpc_handler: Callable[[str, dict[str, Any]], Awaitable[Any]],
        timeout_sec: float = DEFAULT_EXEC_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        sess = await self._get_or_spawn(chat_id)
        async with sess.lock:
            if not sess.alive:
                sess = await self._get_or_spawn(chat_id)

            exec_id = uuid.uuid4().hex[:8]
            req = {"type": "exec", "id": exec_id, "code": code, "context": context}
            assert sess.proc.stdin is not None and sess.proc.stdout is not None

            sess.proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            await sess.proc.stdin.drain()

            deadline = time.monotonic() + timeout_sec
            rpc_calls_used = 0
            MAX_RPC_PER_EXEC = 20

            try:
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise asyncio.TimeoutError("Sandbox execution timed out")

                    raw = await asyncio.wait_for(sess.proc.stdout.readline(), timeout=rem)
                    if not raw:
                        raise RuntimeError("Sandbox container crashed or exceeded memory/CPU limit")

                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                    mtype = msg.get("type")

                    if mtype == "rpc":
                        req_id = msg.get("req_id", "")
                        method = msg.get("method", "")
                        args = msg.get("args") or {}
                        rpc_calls_used += 1
                        if rpc_calls_used > MAX_RPC_PER_EXEC:
                            rpc_reply = {
                                "type": "rpc_res",
                                "req_id": req_id,
                                "ok": False,
                                "error": f"Превышен лимит вызовов API за один запуск ({MAX_RPC_PER_EXEC})",
                            }
                        else:
                            try:
                                res = await rpc_handler(method, args)
                                rpc_reply = {"type": "rpc_res", "req_id": req_id, "ok": True, "result": res}
                            except Exception as e:
                                rpc_reply = {"type": "rpc_res", "req_id": req_id, "ok": False, "error": str(e)}
                        sess.proc.stdin.write((json.dumps(rpc_reply, ensure_ascii=False) + "\n").encode("utf-8"))
                        await sess.proc.stdin.drain()
                        continue

                    if mtype == "result" and msg.get("id") == exec_id:
                        sess.last_used_at = time.time()
                        sess.exec_count += 1
                        sess.last_vars = msg.get("vars") or []
                        sess.last_files = msg.get("files") or []
                        return msg
            except (asyncio.TimeoutError, RuntimeError) as e:
                err_msg = (
                    f"Sandbox execution timed out after {timeout_sec:.1f}s (container reset)"
                    if isinstance(e, asyncio.TimeoutError)
                    else (str(e) or repr(e))
                )
                log.warning("Resetting sandbox chat=%s after error: %s", chat_id, err_msg)
                await self.reset_session(chat_id, wipe_files=False)
                return {
                    "ok": False,
                    "stdout": "",
                    "stderr": err_msg,
                    "repr": "",
                    "files": [],
                    "vars": [],
                }

    async def reset_session(self, chat_id: int, wipe_files: bool = False) -> None:
        sess = self._sessions.pop(chat_id, None)
        if sess:
            try:
                sess.proc.kill()
            except Exception:
                pass
            await self._force_rm_container(sess.container_name)
        if wipe_files:
            ws = self.workspace_for(chat_id)
            for item in ws.iterdir():
                try:
                    if item.is_dir():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                except Exception:
                    pass

    async def reap_idle(self) -> int:
        now = time.time()
        reaped = 0
        for cid in list(self._sessions.keys()):
            s = self._sessions.get(cid)
            if s and (not s.alive or (now - s.last_used_at) > IDLE_TTL_SEC):
                await self.reset_session(cid, wipe_files=False)
                reaped += 1
        return reaped

    async def stop_all(self) -> None:
        for cid in list(self._sessions.keys()):
            await self.reset_session(cid, wipe_files=False)
