"""
Host-side Unharnessed Persistent IPython Sandbox Manager.
Spawns per-chat locked-down Docker containers (--network=none, --read-only,
--cap-drop=ALL, --memory=1024m, --cpus=2.0, --pids-limit=96, ulimits) and bridges
capability-based JSON-RPC calls back to Slavik's trusted APIs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional

from .project_store import safe_id
from .project_artifacts import ProjectTarget, project_path
from .resource_governor import ResourceGovernor

log = logging.getLogger("slavik.sandbox")

SANDBOX_IMAGE = "slavik-sandbox:v5"
CONTAINER_PREFIX = "slavik-repl-"
SANDBOX_MEMORY_MB = 1024
SANDBOX_CPUS = 2.0
SANDBOX_PIDS_LIMIT = 96
SANDBOX_TMPFS_MB = 256
DEFAULT_EXEC_TIMEOUT_SEC = 150.0
RPC_EXTRA_BUDGET_SEC = 540.0  # RPC time (art/video/TTS/web/TG history) is not "CPU time", capped at 9 min
IDLE_TTL_SEC = 1200.0  # 20 min warm persistence (releases idle RAM on 12 GiB Kubik)
REAP_INTERVAL_SEC = 300.0
MAX_RPC_PER_EXEC = 80
MAX_RPC_PER_EXEC_OWNER = 160
BATCH_PARALLEL_MAX = 10
WORKSPACE_MAX_BYTES = 250 * 1024 * 1024
WORKSPACE_MAX_FILES = 500
MAX_FILE_BYTES = 100 * 1024 * 1024  # RLIMIT_FSIZE inside the container
PROTOCOL_LINE_LIMIT = 8 * 1024 * 1024


def _rpc_failure(status: str, error: str) -> dict[str, Any]:
    return dict(ok=False, transport_ok=False, operation_ok=False, status=status, error=error)


@dataclass
class _ExecRPC:
    """One admission budget and ordered log for single and batched RPC frames."""
    handler: Callable[[str, dict[str, Any]], Awaitable[Any]]
    hard_deadline: float
    rpc_limit: int = MAX_RPC_PER_EXEC
    ledger: list[dict[str, Any]] = field(default_factory=list)

    async def invoke(self, method: str, args: dict, index: int | None = None) -> dict:
        started = time.monotonic()
        label = f"calls[{index}]" if index is not None else "RPC"
        if len(self.ledger) >= self.rpc_limit:
            return _rpc_failure("not_started", f"{label}: исчерпан лимит RPC ({self.rpc_limit})")
        if started >= self.hard_deadline:
            return _rpc_failure("not_started", f"{label}: истёк hard_deadline")
        # Reserve only after acquiring a read slot. Completion order cannot reorder the ledger.
        entry = dict(seq=len(self.ledger) + 1, method=method, batch=index is not None)
        if index is not None:
            entry["index"] = index
        self.ledger.append(entry)
        try:
            val = await asyncio.wait_for(self.handler(method, args), timeout=self.hard_deadline - started)
            ok = not isinstance(val, dict) or "ok" not in val or bool(val["ok"])
            row = dict(ok=ok, transport_ok=True, operation_ok=ok, result=val,
                       status="completed" if ok else "failed")
            if not ok:
                row["error"] = str(val.get("error") or val.get("message") or "ok=false")
            try:
                json.dumps(row, ensure_ascii=False, default=str).encode()
            except (ValueError, TypeError, RecursionError):
                row = _rpc_failure("failed", f"{label}: результат RPC не сериализуется")
        except asyncio.TimeoutError:
            from .capabilities import is_parallel_safe_rpc
            status = "failed" if is_parallel_safe_rpc(method, args) else "uncertain"
            row = _rpc_failure(status, f"{label} {method}: превышено время")
        except Exception as exc:
            row = _rpc_failure("failed", str(exc)[:500] or type(exc).__name__)
        entry.update({k: v for k, v in row.items() if k != "result"})
        entry["ms"] = int((time.monotonic() - started) * 1000)
        return row

    async def batch(self, calls: list, max_concurrency: int, offset: int = 0) -> list[dict]:
        from .capabilities import is_parallel_safe_rpc

        sem = asyncio.Semaphore(max(1, min(BATCH_PARALLEL_MAX, max_concurrency)))
        results: list[dict] = [{} for _ in calls]
        reads = []

        async def run(index: int, method: str, args: dict):
            async with sem:
                results[index] = await self.invoke(method, args, offset + index)

        async def flush():
            if reads:
                await asyncio.gather(*(run(*item) for item in reads))
                reads.clear()

        for index, item in enumerate(calls):
            if not isinstance(item, dict) or not item.get("method") or not isinstance(item.get("args", {}), dict):
                results[index] = _rpc_failure("not_started", f"calls[{offset + index}]: некорректный элемент батча")
                continue
            method, args = str(item["method"]), item.get("args", {})
            if len(self.ledger) < self.rpc_limit and is_parallel_safe_rpc(method, args):
                reads.append((index, method, args))
                if len(self.ledger) + len(reads) == self.rpc_limit:
                    await flush()
            else:
                await flush()
                results[index] = await self.invoke(method, args, offset + index)
        await flush()
        return results


@dataclass(frozen=True, slots=True)
class SandboxScope:
    chat_id: int
    principal_id: int = 0
    owner_scope: bool = False
    mode: Literal["interactive", "project"] = "interactive"
    project_id: str = ""

    def __post_init__(self):
        if self.mode == "project":
            safe_id(self.project_id)
        elif self.mode != "interactive" or self.project_id:
            raise ValueError("Invalid sandbox scope")


def scope_for(ctx):
    return (getattr(getattr(ctx, "output_target", None), "scope", None)
            or getattr(ctx, "sandbox_scope", None) or ctx.chat_id)


@dataclass
class ReplSession:
    chat_id: int
    container_name: str
    workspace_dir: Path
    proc: asyncio.subprocess.Process
    is_owner: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    exec_count: int = 0
    last_vars: list[str] = field(default_factory=list)
    last_files: list[str] = field(default_factory=list)
    last_resources: dict[str, Any] = field(default_factory=dict)
    stderr_tail: deque = field(default_factory=lambda: deque(maxlen=200))
    stderr_seq: int = 0
    stderr_task: Optional[asyncio.Task] = None
    dead: bool = False
    attempt: int = 0
    active_attempt: int = 0
    stopping: bool = False

    @property
    def alive(self) -> bool:
        return not self.dead and self.proc.returncode is None


class SandboxManager:
    def __init__(
        self,
        base_data_dir: Path,
        worker_script: Path,
        *,
        container_prefix: str = CONTAINER_PREFIX,
        warm_pool_size: int = 0,
        max_concurrent_spawns: int = 2,
    ):
        self.root_dir = Path(base_data_dir) / "sandbox"
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.worker_script = Path(worker_script).resolve()
        self.container_prefix = str(container_prefix or CONTAINER_PREFIX)
        self.governor = ResourceGovernor()
        self._sessions: dict[tuple[int, bool] | SandboxScope, ReplSession] = {}
        self._spawn_locks: dict[tuple[int, bool] | SandboxScope, asyncio.Lock] = {}
        self._spawn_sem = asyncio.Semaphore(max(1, int(max_concurrent_spawns or 2)))
        self._reaper_task: Optional[asyncio.Task] = None
        # Warm standby container pool (v9.6 Speed Engine): pre-booted, pre-imported containers
        self._warm_target: int = max(0, min(4, int(warm_pool_size or 0)))
        self._warm_pool: list[tuple[ReplSession, Optional[Path]]] = []
        self._warm_lock = asyncio.Lock()
        self._warm_task: Optional[asyncio.Task] = None
        self._warm_hits: int = 0
        self._warm_misses: int = 0
        self._boot_ms_samples: deque[int] = deque(maxlen=40)
        from .video_studio import MediaLifecycleManager
        self.lifecycle = MediaLifecycleManager(
            sandbox_root=self.root_dir,
            cache_dir=Path(base_data_dir) / "cache",
            media_cache_dir=Path(base_data_dir) / "media_cache",
        )
        self._last_boot_ms: int = 0

    @staticmethod
    def _skey(chat_id: int | SandboxScope, is_owner: bool = False):
        if isinstance(chat_id, SandboxScope):
            if chat_id.mode == "project":
                return chat_id
            return (chat_id.chat_id, chat_id.owner_scope)
        return (int(chat_id), bool(is_owner))

    def project_root(self, scope: SandboxScope, *, create=True):
        if scope.mode != "project":
            raise ValueError("Expected project scope")
        root = self.root_dir / "projects" / safe_id(scope.project_id)
        for d in (root.parent, root, root / "workspace", root / "staging", root / "artifacts"):
            if d.is_symlink():
                raise ValueError("Symlink in project root")
            if create:
                d.mkdir(exist_ok=True)
        return root

    def staging_for(self, scope, step_id):
        path = self.project_root(scope) / "staging" / safe_id(step_id)
        path.mkdir(exist_ok=True)
        return path

    def workspace_location(self, chat_id: int | SandboxScope, is_owner: bool = False) -> Path:
        key = self._skey(chat_id, is_owner)
        if isinstance(key, SandboxScope):
            return self.project_root(key, create=False) / "workspace"
        cid, owner = key
        suffix = "_owner" if owner else ""
        return self.root_dir / f"chat_{cid}{suffix}"

    def workspace_for(self, chat_id: int | SandboxScope, is_owner: bool = False) -> Path:
        key = self._skey(chat_id, is_owner)
        d = self.project_root(key) / "workspace" if isinstance(key, SandboxScope) else self.workspace_location(chat_id, is_owner)
        d.mkdir(parents=True, exist_ok=True)
        # Ensure container uid 10001 can read/write its isolated workspace
        try:
            d.chmod(0o777)
        except Exception:
            pass
        return d

    def resolve_workspace_read(self, chat_id: int | SandboxScope, sandbox_path: str, is_owner: bool = False) -> tuple[Path, Path]:
        """Safely resolve a read path inside workspace, returning (resolved_path, allowed_root).
        Allows owner read-only access to '/chat_workspace/...' and owner fallback to chat's shared workspace."""
        key = self._skey(chat_id, is_owner)
        if isinstance(key, SandboxScope):
            root = self.project_root(key)
            return project_path(root / "workspace", root / "artifacts", sandbox_path)
        else:
            chat_id, is_owner = key
        ws = self.workspace_for(chat_id, is_owner=is_owner).resolve()
        raw = (sandbox_path or "").strip()
        if "\x00" in raw:
            raise ValueError("Недопустимый путь")
        if is_owner and (raw.startswith("/chat_workspace/") or raw == "/chat_workspace"):
            chat_ws = self.workspace_for(chat_id, is_owner=False).resolve()
            rel_c = raw[len("/chat_workspace/"):] if raw.startswith("/chat_workspace/") else ""
            cand_c = (chat_ws / rel_c).resolve()
            if cand_c != chat_ws and chat_ws not in cand_c.parents:
                raise ValueError(f"Path escapes chat workspace: {sandbox_path}")
            return cand_c, chat_ws
        if raw.startswith("/workspace/"):
            rel = raw[len("/workspace/"):]
        elif raw == "/workspace":
            rel = ""
        else:
            rel = raw.lstrip("/")
        candidate = (ws / rel).resolve()
        if candidate != ws and ws not in candidate.parents:
            raise ValueError(f"Path escapes sandbox workspace: {sandbox_path}")
        # Owner fallback: if file wasn't in _owner workspace yet, check chat's shared non-owner workspace (read-only)
        if is_owner and rel and not candidate.exists():
            chat_ws = self.workspace_for(chat_id, is_owner=False).resolve()
            alt = (chat_ws / rel).resolve()
            if (alt == chat_ws or chat_ws in alt.parents) and alt.exists():
                return alt, chat_ws
        return candidate, ws

    def resolve_workspace_path(
        self, chat_id: int | SandboxScope, sandbox_path: str, is_owner: bool = False, *, for_write: bool = False
    ) -> Path:
        """Safely map '/workspace/foo.png' or 'foo.png' inside workspace.
        When for_write=True, ALWAYS stays inside the caller's own writable workspace (never falls back to /chat_workspace)."""
        if not for_write:
            fp, _ = self.resolve_workspace_read(chat_id, sandbox_path, is_owner=is_owner)
            return fp
        key = self._skey(chat_id, is_owner)
        if isinstance(key, SandboxScope):
            root = self.project_root(key)
            return project_path(root / "workspace", root / "artifacts", sandbox_path)[0]
        else:
            chat_id, is_owner = key
        ws = self.workspace_for(chat_id, is_owner=is_owner).resolve()
        raw = (sandbox_path or "").strip()
        if "\x00" in raw:
            raise ValueError("Недопустимый путь")
        if raw.startswith("/chat_workspace"):
            raise ValueError("Запись в /chat_workspace запрещена — пиши в /workspace")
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
        for key, s in self._sessions.items():
            out.append(
                {
                    "chat_id": s.chat_id,
                    "is_owner": s.is_owner,
                    "project_id": getattr(key, "project_id", ""),
                    "container": s.container_name,
                    "alive": s.alive,
                    "busy": s.lock.locked(),
                    "exec_count": s.exec_count,
                    "idle_sec": int(now - s.last_used_at),
                    "uptime_sec": int(now - s.created_at),
                    "vars": s.last_vars[:20],
                    "files": s.last_files[:20],
                }
            )
        return out

    def stats(self) -> dict[str, Any]:
        """Live telemetry snapshot of SandboxWarmPool and active REPL containers."""
        alive_warm = sum(1 for s, _ in self._warm_pool if s.alive)
        avg_boot = int(sum(self._boot_ms_samples) / len(self._boot_ms_samples)) if self._boot_ms_samples else 0
        return {
            "active_sessions": sum(1 for s in self._sessions.values() if s.alive),
            "warm_ready": alive_warm,
            "warm_target": self._warm_target,
            "warm_hits": self._warm_hits,
            "warm_misses": self._warm_misses,
            "avg_boot_ms": avg_boot,
            "last_boot_ms": self._last_boot_ms,
        }

    def start_warm_pool(self, target_size: Optional[int] = None) -> None:
        """Start background warm standby container replenishment (idempotent)."""
        if target_size is not None:
            self._warm_target = max(0, min(4, int(target_size)))
        if self._warm_target <= 0:
            return
        if self._warm_task and not self._warm_task.done():
            return

        async def _replenish() -> None:
            try:
                while len([1 for s, _ in self._warm_pool if s.alive]) < self._warm_target:
                    sess_pair = await self._spawn_warm_standby()
                    if sess_pair is None:
                        break
                    async with self._warm_lock:
                        self._warm_pool.append(sess_pair)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("Warm pool replenish stopped: %s", e)

        try:
            self._warm_task = asyncio.create_task(_replenish())
        except RuntimeError:
            pass

    async def _spawn_container_proc(
        self,
        *,
        cname: str,
        ws: Path,
        chat_ws_ro: Optional[Path] = None,
        chat_id: int = 0,
        is_owner: bool = False,
        scope: SandboxScope | None = None,
        attempt: int = 0,
    ) -> ReplSession:
        labels = []
        if scope:
            artifacts = self.project_root(scope) / "artifacts"
            artifacts.chmod(0o777)
            labels = ["--label", "slavik.scope_mode=project", "--label",
                      f"slavik.project_id={scope.project_id}", "--label", f"slavik.attempt={attempt}"]
        cmd = [
            "docker", "run",
            "--rm", "-i",
            "--name", cname, *labels,
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--memory={SANDBOX_MEMORY_MB}m",
            f"--memory-swap={SANDBOX_MEMORY_MB}m",
            f"--cpus={SANDBOX_CPUS}",
            f"--pids-limit={SANDBOX_PIDS_LIMIT}",
            "--ulimit", f"fsize={MAX_FILE_BYTES}:{MAX_FILE_BYTES}",
            "--ulimit", "nofile=512:512",
            "--ulimit", "core=0:0",
            "-e", "PYTHONIOENCODING=utf-8",
            "-e", "LANG=C.UTF-8",
            "-e", "LC_ALL=C.UTF-8",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,size={SANDBOX_TMPFS_MB}m",
            "-v", f"{ws}:/workspace:rw",
            *(["-v", f"{artifacts}:/artifacts:rw"] if scope else []),
            *(["-v", f"{chat_ws_ro}:/chat_workspace:ro"] if chat_ws_ro is not None else []),
            "-v", f"{self.worker_script}:/app/sandbox_worker.py:ro",
            "-v", f"{self.worker_script.parent / 'sandbox_project.py'}:/app/sandbox_project.py:ro",
            *(
                ["-v", f"{self.worker_script.parent / 'capabilities.py'}:/app/capabilities.py:ro"]
                if (self.worker_script.parent / "capabilities.py").is_file()
                else []
            ),
            *(
                ["-v", f"{self.worker_script.parent / 'sandbox_video_helpers.py'}:/app/sandbox_video_helpers.py:ro"]
                if (self.worker_script.parent / "sandbox_video_helpers.py").is_file()
                else []
            ),
            *(
                ["-v", f"{self.worker_script.parent / 'sandbox_audio_mashup.py'}:/app/sandbox_audio_mashup.py:ro"]
                if (self.worker_script.parent / "sandbox_audio_mashup.py").is_file()
                else []
            ),
            *(["-v", f"{self.worker_script.parent.parent / 'skills'}:/skills:ro"] if (self.worker_script.parent.parent / "skills").is_dir() else []),
            "-w", "/workspace",
            SANDBOX_IMAGE,
            "python3", "-u", "/app/sandbox_worker.py",
        ]
        async with self._spawn_sem:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=PROTOCOL_LINE_LIMIT,
            )
            sess = ReplSession(chat_id=chat_id, container_name=cname, workspace_dir=ws, proc=proc, is_owner=bool(is_owner))
            sess.attempt = attempt
            sess.stderr_task = asyncio.create_task(self._drain_stderr(sess))
            try:
                assert proc.stdout is not None
                deadline = time.monotonic() + 45.0
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise asyncio.TimeoutError("sandbox handshake timeout")
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=rem)
                    if not raw:
                        await asyncio.sleep(0.2)
                        err_txt = "\n".join(list(sess.stderr_tail)[-6:])[:400]
                        raise RuntimeError(f"Sandbox container exited early: {err_txt}")
                    try:
                        msg = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if msg.get("type") == "ready":
                        break
                    raise RuntimeError(f"Unexpected sandbox handshake: {str(msg)[:200]}")
            except BaseException:
                sess.dead = True
                await self._kill_session_proc(sess)
                raise
            return sess

    async def _spawn_warm_standby(self) -> Optional[tuple[ReplSession, Optional[Path]]]:
        tag = uuid.uuid4().hex[:8]
        warm_ws = self.root_dir / f"_warm_{tag}"
        warm_ws.mkdir(parents=True, exist_ok=True)
        try:
            warm_ws.chmod(0o777)
        except Exception:
            pass
        cname = f"{self.container_prefix}warm-{tag}"
        try:
            async with self.governor.reserve("interactive_repl", wait=False, evict=False) as token:
                if token is None:
                    warm_ws.rmdir()
                    return None
                sess = await self._spawn_container_proc(cname=cname, ws=warm_ws)
                await self.governor.materialize(token, cname, busy=lambda: not any(
                    s is sess for s, _ in self._warm_pool), unload=lambda: self._kill_session_proc(sess))
            log.info("Pre-warmed standby sandbox container %s", cname)
            return (sess, None)
        except Exception as e:
            log.debug("Failed to pre-warm sandbox container: %s", e)
            shutil.rmtree(warm_ws, ignore_errors=True)
            return None

    @staticmethod
    def _swap_workspace_into_warm(target_ws: Path, warm_ws: Path) -> None:
        """Atomically bind target_ws path onto warm_ws inode (which the warm container already mounted at /workspace),
        NON-DESTRUCTIVELY preserving all existing files in target_ws even if rename fails (P1-20)."""
        target_ws.mkdir(parents=True, exist_ok=True)

        def _link_or_copy(src: str, dst: str) -> str:
            try:
                os.link(src, dst)
                return dst
            except OSError:
                return shutil.copy2(src, dst)

        for item in list(target_ws.iterdir()):
            dst = warm_ws / item.name
            if dst.exists() or dst.is_symlink():
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst, ignore_errors=True)
                else:
                    try:
                        dst.unlink()
                    except OSError:
                        pass
            if item.is_symlink():
                os.symlink(os.readlink(item), dst)
            elif item.is_dir():
                shutil.copytree(item, dst, symlinks=True, copy_function=_link_or_copy)
            else:
                _link_or_copy(str(item), str(dst))
        # Atomic swap: target_ws keeps intact copies in backup until warm_ws is fully moved into place
        backup = target_ws.with_name(f"{target_ws.name}._swap_{uuid.uuid4().hex[:6]}")
        os.rename(target_ws, backup)
        swapped = False
        try:
            os.rename(warm_ws, target_ws)
            swapped = True
        except Exception:
            os.rename(backup, target_ws)
            raise
        finally:
            if swapped:
                shutil.rmtree(backup, ignore_errors=True)
        try:
            target_ws.chmod(0o777)
        except Exception:
            pass

    async def _claim_warm_session(self, chat_id: int, is_owner: bool) -> Optional[ReplSession]:
        """Claim a pre-warmed container in <15ms if compatible with role/mounts."""
        if is_owner:
            # Owner containers require secondary /chat_workspace:ro bind mount; skip generic warm slot if chat_workspace has files
            cws = self.workspace_for(chat_id, is_owner=False)
            if any(cws.iterdir()):
                return None
        async with self._warm_lock:
            while self._warm_pool:
                sess, _ = self._warm_pool.pop(0)
                if not sess.alive:
                    self.governor.drop_resident(sess.container_name)
                    shutil.rmtree(sess.workspace_dir, ignore_errors=True)
                    continue
                target_ws = self.workspace_for(chat_id, is_owner=is_owner)
                try:
                    await asyncio.to_thread(self._swap_workspace_into_warm, target_ws, sess.workspace_dir)
                except Exception as e:
                    log.debug("Warm workspace swap failed: %s", e)
                    await self._kill_session_proc(sess)
                    shutil.rmtree(sess.workspace_dir, ignore_errors=True)
                    continue
                resident = self.governor.residents.get(sess.container_name)
                if resident:
                    async def _unload_claimed(_cid=int(chat_id), _role=bool(is_owner), _s=sess):
                        await self.reset_session(_cid, wipe_files=False, only=_s, is_owner=_role)
                    resident.unload = _unload_claimed
                    resident.busy = sess.lock.locked
                sess.chat_id = int(chat_id)
                sess.is_owner = bool(is_owner)
                sess.workspace_dir = target_ws
                sess.last_used_at = time.time()
                self._warm_hits += 1
                self.start_warm_pool()  # replenish in background!
                return sess
        return None

    # ---------- docker helpers ----------
    async def _docker(self, *args: str, timeout: float = 10.0) -> tuple[int, str]:
        p = None
        try:
            p = await asyncio.create_subprocess_exec(
                "docker", *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(p.communicate(), timeout=timeout)
            return p.returncode or 0, (out or b"").decode("utf-8", errors="replace")
        except (asyncio.TimeoutError, asyncio.CancelledError) as e:
            if p is not None and p.returncode is None:
                try:
                    p.kill()
                    await p.wait()
                except Exception:
                    pass
            if isinstance(e, asyncio.CancelledError):
                raise
            log.debug("docker %s timed out after %.1fs", args[:2], timeout)
            return -1, ""
        except Exception as e:
            if p is not None and p.returncode is None:
                try:
                    p.kill()
                    await p.wait()
                except Exception:
                    pass
            log.debug("docker %s failed: %s", args[:2], e)
            return -1, ""

    async def _force_rm_container(self, name: str) -> None:
        await self._docker("rm", "-f", name, timeout=10.0)

    async def cleanup_orphans(self) -> int:
        """Remove sandbox containers left over from a previous process (crash / kill -9 / restart)."""
        rc, out = await self._docker("ps", "-aq", "--filter", f"name=^{self.container_prefix}", timeout=10.0)
        ids = [x.strip() for x in out.split() if x.strip()]
        known = {s.container_name for s in self._sessions.values()}
        removed = 0
        if rc == 0 and ids:
            _, names_out = await self._docker("inspect", "--format", "{{.Name}}", *ids, timeout=10.0)
            for cid, nm in zip(ids, names_out.split()):
                if nm.lstrip("/") in known:
                    continue
                await self._force_rm_container(cid)
                removed += 1
        if removed:
            log.info("Removed %d orphaned sandbox containers", removed)
        return removed

    def start_reaper(self) -> None:
        """Periodically stop idle/dead sandboxes (idempotent)."""
        if self._reaper_task and not self._reaper_task.done():
            return

        async def _loop() -> None:
            try:
                await asyncio.to_thread(self.lifecycle.sweep, active_chat_ids=set(), startup=True)
            except Exception as e:
                log.debug("Initial media lifecycle sweep skipped: %s", e)
            while True:
                await asyncio.sleep(REAP_INTERVAL_SEC)
                try:
                    n = await self.reap_idle()
                    if n:
                        log.info("Reaped %d idle sandbox sessions", n)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("Sandbox reaper error: %s", e)

        self._reaper_task = asyncio.create_task(_loop())

    async def _drain_stderr(self, sess: ReplSession) -> None:
        """Continuously read container stderr. Without this the 64 KB pipe fills up (ffmpeg logs,
        warnings, stray prints) and the container blocks forever on write."""
        stream = sess.proc.stderr
        if stream is None:
            return
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    break
                for ln in chunk.decode("utf-8", errors="replace").splitlines():
                    if ln.strip():
                        sess.stderr_tail.append(ln[:500])
                        sess.stderr_seq += 1
        except Exception:
            pass

    def _stderr_since(self, sess: ReplSession, seq0: int, limit_chars: int = 1500) -> str:
        new = sess.stderr_seq - seq0
        if new <= 0:
            return ""
        lines = list(sess.stderr_tail)[-min(new, len(sess.stderr_tail)):]
        txt = "\n".join(lines)
        return txt[-limit_chars:]

    async def _get_or_spawn(self, chat_id, *, is_owner=False, attempt=0, runtime_state_required=False, on_wait=None) -> tuple[ReplSession, int]:
        skey = self._skey(chat_id, is_owner)
        lock = self._spawn_locks.setdefault(skey, asyncio.Lock())  # per principal: spawns don't block others
        async with lock:
            existing = self._sessions.get(skey)
            if existing and existing.alive:
                return existing, 0
            if existing:
                await self.reset_session(chat_id, wipe_files=False, is_owner=is_owner)

            t_boot = time.monotonic()
            scope = skey if isinstance(skey, SandboxScope) else None
            cid = scope.chat_id if scope else skey[0]
            warm_sess = None if scope else await self._claim_warm_session(cid, is_owner)
            if warm_sess is not None:
                boot_ms = int((time.monotonic() - t_boot) * 1000)
                self._last_boot_ms = boot_ms
                self._boot_ms_samples.append(boot_ms)
                self._sessions[skey] = warm_sess
                self.start_reaper()
                log.info("Claimed warm IPython sandbox %s for chat=%s (owner=%s) in %dms", warm_sess.container_name, chat_id, is_owner, boot_ms)
                return warm_sess, boot_ms

            self._warm_misses += 1
            ws = self.workspace_for(chat_id, is_owner=is_owner)
            role_tag = "own" if is_owner else "usr"
            cname = f"{self.container_prefix}{abs(cid)}-{role_tag}-{uuid.uuid4().hex[:6]}"
            chat_ws_ro = self.workspace_for(cid, is_owner=False) if is_owner and not scope else None
            profile = "project_repl" if scope else "interactive_repl"
            async with self.governor.reserve(profile, on_wait=on_wait, timeout_sec=45.0) as token:
                if token is None:
                    snap = self.governor.status_snapshot()
                    raise RuntimeError(
                        f"Свободный слот песочницы ({profile}) не освободился за 45с "
                        f"(mem_available_mb={snap['mem_available_mb']}, "
                        f"docker_slots={snap['docker_slots_used']}/{snap['docker_slots_max']}, "
                        f"residents={snap['residents_count']})."
                    )
                sess = await self._spawn_container_proc(
                    cname=cname, ws=ws, chat_ws_ro=chat_ws_ro, chat_id=cid, is_owner=is_owner,
                    scope=scope, attempt=attempt)
                async def unload():
                    if scope is not None:
                        await self.reset_session(scope, wipe_files=False, only=sess)
                    else:
                        await self.reset_session(cid, wipe_files=False, only=sess, is_owner=is_owner)
                await self.governor.materialize(
                    token, cname, unload=unload, busy=sess.lock.locked,
                    runtime_state_required=runtime_state_required)
            boot_ms = int((time.monotonic() - t_boot) * 1000)
            self._last_boot_ms = boot_ms
            self._boot_ms_samples.append(boot_ms)
            self._sessions[skey] = sess
            self.start_reaper()
            if self._warm_target > 0:
                self.start_warm_pool()
            log.info("Spawned persistent IPython sandbox %s for chat=%s (owner=%s) in %dms", cname, chat_id, is_owner, boot_ms)
            return sess, boot_ms

    async def _write_line(self, sess: ReplSession, obj: dict[str, Any], *, timeout: float = 15.0) -> None:
        assert sess.proc.stdin is not None
        sess.proc.stdin.write((json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
        await asyncio.wait_for(sess.proc.stdin.drain(), timeout=float(timeout))

    async def execute(
        self,
        *,
        chat_id: int | SandboxScope,
        code: str,
        context: dict[str, Any],
        rpc_handler: Callable[[str, dict[str, Any]], Awaitable[Any]],
        timeout_sec: float = DEFAULT_EXEC_TIMEOUT_SEC,
        is_owner: bool = False,
        attempt: int = 0,
        runtime_state_required: bool = False,
        on_wait=None,
        on_admitted=None,
    ) -> dict[str, Any]:
        if isinstance(chat_id, SandboxScope):
            is_owner = chat_id.owner_scope
        skey = self._skey(chat_id, is_owner)
        t_acq0 = time.monotonic()
        boot_ms = 0
        # Acquire the CURRENT session's lock; if it was replaced/killed meanwhile, retry on the new one
        for _ in range(3):
            options = dict(attempt=attempt, runtime_state_required=runtime_state_required,
                           on_wait=on_wait) if isinstance(skey, SandboxScope) else {}
            sess, boot_ms = await self._get_or_spawn(chat_id, is_owner=is_owner, **options)
            await sess.lock.acquire()
            if sess.alive and self._sessions.get(skey) is sess:
                break
            sess.lock.release()
        else:
            return {"ok": False, "stdout": "", "stderr": "Песочница не смогла стартовать", "repr": "", "files": [], "vars": []}

        sess.active_attempt = attempt
        resident = self.governor.residents.get(sess.container_name)
        if resident:
            resident.runtime_state_required = runtime_state_required
        acquire_ms = int((time.monotonic() - t_acq0) * 1000)
        warm_reused = (boot_ms == 0)
        exec_ctx = dict(context or {})
        exec_ctx["is_owner"] = bool(is_owner)
        t_exec0 = time.monotonic()
        try:
            if on_admitted:
                await on_admitted()
            async with self.governor.use_resident(sess.container_name):
                res = await self._execute_locked(sess, chat_id, code, exec_ctx, rpc_handler, timeout_sec)
            execution_ms = int((time.monotonic() - t_exec0) * 1000)
            if isinstance(res, dict):
                rsrc = res.get("resources")
                if not isinstance(rsrc, dict):
                    rsrc = {}
                    res["resources"] = rsrc
                rsrc["boot_ms"] = int(boot_ms)
                rsrc["acquire_ms"] = int(acquire_ms)
                rsrc["execution_ms"] = int(execution_ms)
                rsrc["warm_reused"] = bool(warm_reused)
            return res
        finally:
            sess.lock.release()
            self.governor.changed.set()

    async def _execute_locked(
        self,
        sess: ReplSession,
        chat_id: int | SandboxScope,
        code: str,
        context: dict[str, Any],
        rpc_handler: Callable[[str, dict[str, Any]], Awaitable[Any]],
        timeout_sec: float,
    ) -> dict[str, Any]:
        exec_id = uuid.uuid4().hex[:8]
        assert sess.proc.stdout is not None
        t_start = time.monotonic()
        deadline = t_start + timeout_sec  # "CPU" deadline, extended by time spent inside host RPCs
        hard_deadline = t_start + timeout_sec + RPC_EXTRA_BUDGET_SEC
        eff_rpc_limit = MAX_RPC_PER_EXEC_OWNER if sess.is_owner else MAX_RPC_PER_EXEC
        rpc = _ExecRPC(rpc_handler, hard_deadline, rpc_limit=eff_rpc_limit)
        rpc_wall_sec = 0.0
        pending_batch = None
        noise: list[str] = []
        stderr_seq0 = sess.stderr_seq

        try:
            await self._write_line(
                sess,
                {"type": "exec", "id": exec_id, "code": code, "context": context},
                timeout=max(2.0, min(15.0, hard_deadline - time.monotonic())),
            )
            while True:
                now = time.monotonic()
                rem = min(deadline, hard_deadline) - now
                if rem <= 0:
                    raise asyncio.TimeoutError("Sandbox execution timed out")

                raw = await asyncio.wait_for(sess.proc.stdout.readline(), timeout=rem)
                if not raw:
                    raise RuntimeError("Sandbox container crashed or exceeded memory/CPU limit")
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                    if not isinstance(msg, dict):
                        raise ValueError("not an object")
                except ValueError:
                    # Garbage on the protocol channel (user code wrote to the raw fd): keep a little as output
                    if len(noise) < 20:
                        noise.append(raw.decode("utf-8", errors="replace").rstrip()[:300])
                    continue
                mtype = msg.get("type")

                if mtype == "rpc":
                    # Bind every RPC strictly to the active exec_id (reject stale / background-thread frames!)
                    rpc_eid = str(msg.get("exec_id") or "")
                    req_id = msg.get("req_id", "")
                    if rpc_eid != exec_id:
                        log.warning("Rejected stale/unbound sandbox RPC exec_id=%r (expected %r) chat=%s", rpc_eid, exec_id, chat_id)
                        await self._write_line(
                            sess,
                            {"type": "rpc_res", "req_id": req_id, "ok": False, "error": "RPC отклонён: неверный exec_id"},
                            timeout=max(1.0, min(10.0, hard_deadline - time.monotonic())),
                        )
                        continue
                    method = str(msg.get("method", ""))
                    args = msg.get("args") if isinstance(msg.get("args"), dict) else {}
                    t_rpc = time.monotonic()
                    row = await rpc.invoke(method, args)
                    # Single-call SDK returns application failures as values, as before.
                    rpc_reply = {**row, "type": "rpc_res", "req_id": req_id, "ok": row["transport_ok"]}
                    _rpc_dt = time.monotonic() - t_rpc
                    rpc_wall_sec += _rpc_dt
                    deadline += _rpc_dt
                    write_rem = hard_deadline - time.monotonic()
                    if write_rem <= 0:
                        raise asyncio.TimeoutError("Sandbox execution timed out before RPC reply")
                    await self._write_line(sess, rpc_reply, timeout=min(15.0, write_rem))
                    continue

                if mtype == "rpc_batch":
                    rpc_eid = str(msg.get("exec_id") or "")
                    req_id = msg.get("req_id", "")
                    if rpc_eid != exec_id:
                        log.warning("Rejected stale/unbound sandbox RPC batch exec_id=%r (expected %r) chat=%s", rpc_eid, exec_id, chat_id)
                        await self._write_line(
                            sess,
                            {"type": "rpc_batch_res", "req_id": req_id, "ok": False, "error": "RPC batch отклонён: неверный exec_id"},
                            timeout=max(1.0, min(10.0, hard_deadline - time.monotonic())),
                        )
                        continue
                    raw_calls = msg.get("calls")
                    if not isinstance(raw_calls, list):
                        await self._write_line(
                            sess,
                            {"type": "rpc_batch_res", "req_id": req_id, "ok": False, "error": "calls должен быть списком"},
                            timeout=max(1.0, min(10.0, hard_deadline - time.monotonic())),
                        )
                        continue
                    t_batch0 = time.monotonic()
                    max_conc = msg.get("max_concurrency", 6)
                    offset = msg.get("offset", 0)
                    pending_batch = await rpc.batch(raw_calls, max_conc if isinstance(max_conc, int) else 6,
                                                    offset if isinstance(offset, int) and offset >= 0 else 0)
                    _batch_dt = time.monotonic() - t_batch0
                    rpc_wall_sec += _batch_dt
                    deadline += _batch_dt
                    batch_reply = {"type": "rpc_batch_res", "req_id": req_id, "ok": True,
                                   "results": pending_batch}
                    write_rem = hard_deadline - time.monotonic()
                    if write_rem <= 0:
                        # No more execution or drain budget. Preserve the complete terminal frame
                        # both on the pipe (best effort) and in the host reset report.
                        if sess.proc.stdin:
                            sess.proc.stdin.write((json.dumps(batch_reply, default=str) + "\n").encode())
                        raise asyncio.TimeoutError("Sandbox execution timed out before RPC batch reply")
                    await self._write_line(sess, batch_reply, timeout=min(15.0, write_rem))
                    pending_batch = None
                    continue

                if mtype == "result" and msg.get("id") == exec_id:
                    sess.last_used_at = time.time()
                    sess.exec_count += 1
                    sess.last_vars = [str(v) for v in (msg.get("vars") or [])][:30]
                    sess.last_files = [str(v) for v in (msg.get("files") or [])][:40]
                    extra = []
                    if noise:
                        extra.append("[сырой вывод]\n" + "\n".join(noise))
                    fd_out = self._stderr_since(sess, stderr_seq0)
                    if fd_out:
                        extra.append("[вывод подпроцессов/stderr контейнера]\n" + fd_out)
                    quota_note, ws_used_mb, ws_files = await asyncio.to_thread(
                        self._enforce_workspace_quota_with_stats, sess.workspace_dir
                    )
                    if quota_note:
                        extra.append(quota_note)
                    if extra:
                        msg["stderr"] = ((msg.get("stderr") or "") + "\n" + "\n".join(extra)).strip()
                    total_spent = max(0.0, time.monotonic() - t_start)
                    cpu_spent = max(0.0, total_spent - rpc_wall_sec)
                    res_meta = dict(msg.get("resources") or {})
                    res_meta.setdefault("mem_limit_mb", float(SANDBOX_MEMORY_MB))
                    res_meta.setdefault("pids_limit", SANDBOX_PIDS_LIMIT)
                    res_meta.setdefault("tmp_limit_mb", float(SANDBOX_TMPFS_MB))
                    res_meta.update({
                        "cpus": SANDBOX_CPUS,
                        "ws_used_mb": ws_used_mb,
                        "ws_limit_mb": WORKSPACE_MAX_BYTES // 1_048_576,
                        "ws_files": ws_files,
                        "ws_files_limit": WORKSPACE_MAX_FILES,
                        "rpc_used": len(rpc.ledger),
                        "rpc_limit": eff_rpc_limit,
                        "exec_sec": round(total_spent, 2),
                        "cpu_sec": round(cpu_spent, 2),
                        "cpu_limit_sec": int(timeout_sec),
                        "rpc_wall_sec": round(rpc_wall_sec, 2),
                        "rpc_budget_sec": int(RPC_EXTRA_BUDGET_SEC),
                        "exec_count": sess.exec_count,
                        "vars_cnt": len(sess.last_vars),
                        "reset": False,
                    })
                    sess.last_resources = res_meta
                    msg["resources"] = res_meta
                    if rpc.ledger:
                        msg["sub_rpc_ledger"] = rpc.ledger
                    return msg
        except asyncio.CancelledError:
            if isinstance(chat_id, SandboxScope) and chat_id.mode == "project":
                # Closing stdin asks an idle worker to exit. An executing worker may
                # still need a labelled TERM or forced removal by the step handle.
                if sess.proc.stdin:
                    sess.proc.stdin.close()
                if asyncio.current_task().cancelling():
                    try:
                        await asyncio.wait_for(sess.proc.wait(), 3)
                    except TimeoutError:
                        await self.stop_attempt(chat_id, sess.active_attempt)
                        try:
                            await asyncio.wait_for(sess.proc.wait(), 5)
                        except TimeoutError:
                            await self.stop_attempt(chat_id, sess.active_attempt, force=True)
            log.warning("Sandbox execution cancelled chat=%s (owner=%s) -> resetting container", chat_id, sess.is_owner)
            await self.reset_session(chat_id, wipe_files=False, only=sess, is_owner=sess.is_owner)
            raise
        except (asyncio.TimeoutError, RuntimeError, OSError, ValueError, asyncio.LimitOverrunError) as e:
            spent = max(0.0, time.monotonic() - t_start)
            if isinstance(e, asyncio.TimeoutError):
                err_msg = f"Sandbox execution timed out after {min(spent, timeout_sec + RPC_EXTRA_BUDGET_SEC):.1f}s (container reset)"
            elif isinstance(e, (BrokenPipeError, ConnectionResetError)):
                err_msg = "Sandbox container died (pipe closed) — container reset"
            elif isinstance(e, (ValueError, asyncio.LimitOverrunError)):
                err_msg = "Sandbox produced an oversized protocol line — container reset"
            else:
                err_msg = str(e) or repr(e)
            tail = self._stderr_since(sess, stderr_seq0, limit_chars=600)
            if tail:
                err_msg += f"\n{tail}"
            prev_res = dict(sess.last_resources or {})
            log.warning("Resetting sandbox chat=%s after error: %s", chat_id, err_msg[:200])
            await self.reset_session(chat_id, wipe_files=False, only=sess, is_owner=sess.is_owner)
            ws_used_mb, ws_files = 0.0, 0
            try:
                _, ws_used_mb, ws_files = await asyncio.to_thread(
                    self._enforce_workspace_quota_with_stats, sess.workspace_dir
                )
            except Exception:
                pass
            return {
                "ok": False,
                "stdout": "",
                "stderr": err_msg,
                "sub_rpc_ledger": rpc.ledger,
                **({"results": pending_batch} if pending_batch is not None else {}),
                "repr": "",
                "files": [],
                "vars": [],
                "resources": {
                    "reset": True,
                    "mem_used_mb": prev_res.get("mem_used_mb"),
                    "mem_limit_mb": float(SANDBOX_MEMORY_MB),
                    "cpus": SANDBOX_CPUS,
                    "pids_limit": SANDBOX_PIDS_LIMIT,
                    "tmp_limit_mb": float(SANDBOX_TMPFS_MB),
                    "ws_used_mb": ws_used_mb,
                    "ws_limit_mb": WORKSPACE_MAX_BYTES // 1_048_576,
                    "ws_files": ws_files,
                    "ws_files_limit": WORKSPACE_MAX_FILES,
                    "rpc_used": len(rpc.ledger),
                    "rpc_limit": eff_rpc_limit,
                    "exec_sec": round(spent, 2),
                    "cpu_sec": round(max(0.0, spent - rpc_wall_sec), 2),
                    "cpu_limit_sec": int(timeout_sec),
                    "rpc_wall_sec": round(rpc_wall_sec, 2),
                    "rpc_budget_sec": int(RPC_EXTRA_BUDGET_SEC),
                },
            }
        finally:
            try:
                await asyncio.to_thread(self._enforce_workspace_quota, sess.workspace_dir)
            except Exception:
                pass

    @classmethod
    def _enforce_workspace_quota_with_stats(cls, ws: Path) -> tuple[str, float, int]:
        """Enforce /workspace disk & file-count quota and return (quota_note, used_mb, file_count).
        P1-20: Evicts ephemeral `_tmp/` / `tmp/` / `.tmp_` files FIRST before touching saved user artifacts."""
        entries: list[tuple[int, float, int, str]] = []
        total = 0
        ws_root = Path(ws)
        for root, dirs, files in os.walk(ws_root, followlinks=False):
            for name in files + [d for d in dirs if os.path.islink(os.path.join(root, d))]:
                fp = os.path.join(root, name)
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                try:
                    rel = os.path.relpath(fp, ws_root).replace("\\", "/")
                except Exception:
                    rel = name
                is_tmp = (
                    rel.startswith(("_tmp/", "tmp/", ".tmp_", "_sheet_"))
                    or name.startswith((".tmp_", "_sheet_", ".last_chart.py.tmp"))
                )
                prio = 0 if is_tmp else 1
                entries.append((prio, st.st_mtime, st.st_size, fp))
                total += st.st_size
        if total <= WORKSPACE_MAX_BYTES and len(entries) <= WORKSPACE_MAX_FILES:
            return "", round(total / 1_048_576.0, 1), len(entries)
        entries.sort()
        removed = 0
        while entries and (total > WORKSPACE_MAX_BYTES or len(entries) > WORKSPACE_MAX_FILES):
            _, _, size, fp = entries.pop(0)
            try:
                os.unlink(fp)
                total -= size
                removed += 1
            except OSError:
                continue
        note = (
            f"[квота /workspace: удалено {removed} самых старых файлов, лимит "
            f"{WORKSPACE_MAX_BYTES // 1_048_576} МБ / {WORKSPACE_MAX_FILES} файлов]"
        )
        return note, round(max(0, total) / 1_048_576.0, 1), len(entries)

    @classmethod
    def _enforce_workspace_quota(cls, ws: Path) -> str:
        """Disk quota for the bind-mounted /workspace (Docker can't quota bind mounts): drop the oldest
        files until total size / count are within limits. Never follows symlinks."""
        note, _, _ = cls._enforce_workspace_quota_with_stats(ws)
        return note

    @staticmethod
    def _workspace_usage(ws: Path) -> tuple[float, int]:
        total = 0
        cnt = 0
        if not ws.is_dir():
            return 0.0, 0
        for root, _, files in os.walk(ws, followlinks=False):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                    cnt += 1
                except OSError:
                    continue
        return round(total / 1_048_576.0, 1), cnt

    @staticmethod
    def format_resource_line(
        res: dict[str, Any],
        *,
        remaining_turn_sec: Optional[float] = None,
        max_turn_sec: Optional[float] = None,
    ) -> str:
        """Format live per-step container resource telemetry for tool output."""
        if not res:
            return ""
        ws_used = float(res.get("ws_used_mb") or 0.0)
        ws_lim = int(res.get("ws_limit_mb") or (WORKSPACE_MAX_BYTES // 1_048_576))
        ws_files = int(res.get("ws_files") or 0)
        ws_flim = int(res.get("ws_files_limit") or WORKSPACE_MAX_FILES)
        rpc_u = int(res.get("rpc_used") or 0)
        rpc_l = int(res.get("rpc_limit") or MAX_RPC_PER_EXEC)
        exec_s = float(res.get("exec_sec") or 0.0)
        cpu_s = float(res.get("cpu_sec") or 0.0)
        cpu_l = int(res.get("cpu_limit_sec") or int(DEFAULT_EXEC_TIMEOUT_SEC))
        rpc_ws = float(res.get("rpc_wall_sec") or 0.0)
        rpc_bl = int(res.get("rpc_budget_sec") or int(RPC_EXTRA_BUDGET_SEC))
        mem_lim = int(round(float(res.get("mem_limit_mb") or SANDBOX_MEMORY_MB)))
        cpus = float(res.get("cpus") or SANDBOX_CPUS)

        bits: list[str] = []
        warns: list[str] = []
        if res.get("reset"):
            prev_m = res.get("mem_used_mb")
            prev_s = f" (до ресета RAM: {prev_m}/{mem_lim} МБ)" if prev_m is not None else ""
            bits.append(f"⚠️ КОНТЕЙНЕР ПЕРЕЗАПУЩЕН{prev_s} — переменные в RAM сброшены, файлы в /workspace сохранены")
        else:
            mem_u = float(res.get("mem_used_mb") or 0.0)
            mem_pct = float(res.get("mem_pct") or (round(mem_u / mem_lim * 100.0, 1) if mem_lim else 0.0))
            pids_c = int(res.get("pids_cur") or 1)
            pids_l = int(res.get("pids_limit") or SANDBOX_PIDS_LIMIT)
            tmp_u = float(res.get("tmp_used_mb") or 0.0)
            tmp_l = int(round(float(res.get("tmp_limit_mb") or SANDBOX_TMPFS_MB)))
            bits.append(f"RAM {mem_u:.0f}/{mem_lim} МБ ({mem_pct:.0f}%)")
            if res.get("cgroup_mem_peak_mb") is not None:
                bits.append(f"пик RAM {float(res['cgroup_mem_peak_mb']):.0f} МБ")
            bits.append(f"CPU {cpus:.1f} vCPU")
            if res.get("cgroup_cpu_sec") is not None:
                bits.append(f"cgCPU {float(res['cgroup_cpu_sec']):.1f}с")
            bits.append(f"PIDs {pids_c}/{pids_l}")
            bits.append(f"/tmp {tmp_u:.0f}/{tmp_l} МБ")
            pressure = "high" if mem_pct >= 90 else "elevated" if mem_pct >= 75 else "normal"
            bits.append(f"ram_used_mb={mem_u} ram_limit_mb={mem_lim} ram_pct={mem_pct} ram_pressure={pressure}")
            if mem_pct > 75:
                warns.append("RAM >75%")
            if tmp_l > 0 and (tmp_u / tmp_l) >= 0.75:
                warns.append("/tmp ≥75%")

        bits.append(f"/workspace {ws_used:.1f}/{ws_lim} МБ ({ws_files}/{ws_flim} файлов)")
        bits.append(f"шаг {exec_s:.1f}с (CPU {cpu_s:.1f}/{cpu_l}с, RPC {rpc_u}/{rpc_l} за {rpc_ws:.1f}/{rpc_bl}с)")
        if remaining_turn_sec is not None and max_turn_sec is not None:
            bits.append(f"ход осталось ~{max(0, int(remaining_turn_sec))}/{int(max_turn_sec)}с")
        heavy = res.get("heavy_vars") or []
        if heavy and not res.get("reset"):
            bits.append("крупные var: " + ", ".join(str(x) for x in heavy[:4]))
        if (ws_lim > 0 and (ws_used / ws_lim) >= 0.75) or ws_files >= int(ws_flim * 0.8):
            warns.append("workspace_pressure=elevated")

        out = "[СРЕДА КОНТЕЙНЕРА: " + " | ".join(bits) + "]"
        if warns:
            out += "\n⚠️ " + "; ".join(warns)
        return out

    def get_env_status_text(
        self,
        chat_id: int | SandboxScope,
        *,
        is_owner: bool = False,
        max_turn_sec: float = 600.0,
        chat: Optional[dict[str, Any]] = None,
        settings: Any = None,
        extra_archive_chats: str = "",
        output_target: Any = None,
    ) -> str:
        """Turn-start snapshot of this chat's sandbox container limits, resource usage & live Python SDK catalog."""
        from .capabilities import render_python_sdk_catalog, sdk_availability

        skey = self._skey(chat_id, is_owner)
        sess = self._sessions.get(skey)
        if sess and sess.workspace_dir:
            ws_dir = sess.workspace_dir
        elif isinstance(skey, SandboxScope):
            ws_dir = self.workspace_location(skey)
        else:
            ws_dir = self.workspace_location(chat_id, is_owner=is_owner)
        ws_used, ws_files = self._workspace_usage(ws_dir)
        ws_lim = WORKSPACE_MAX_BYTES // 1_048_576
        eff_cid = int(chat_id.chat_id) if isinstance(chat_id, SandboxScope) else int(chat_id)
        is_project = (
            (isinstance(chat_id, SandboxScope) and chat_id.mode == "project")
            or isinstance(output_target, ProjectTarget)
            or bool(getattr(output_target, "project_id", ""))
        )
        avail = sdk_availability(
            chat=chat,
            chat_id=eff_cid,
            settings=settings,
            is_owner=is_owner,
            extra_archive_chats=extra_archive_chats,
        )
        eff_rpc_limit = MAX_RPC_PER_EXEC_OWNER if is_owner else MAX_RPC_PER_EXEC
        sdk_block = render_python_sdk_catalog(
            availability=avail,
            scope="project" if is_project else "interactive",
            detail="compact",
            rpc_limit=eff_rpc_limit,
            batch_parallel=BATCH_PARALLEL_MAX,
        )
        budgets = (
            f"лимиты шага: CPU {int(DEFAULT_EXEC_TIMEOUT_SEC)}с + RPC {int(RPC_EXTRA_BUDGET_SEC)}с "
            f"(до 420с/вызов, {eff_rpc_limit} RPC), ход {int(max_turn_sec)}с; прямой сети в контейнере нет, "
            f"но интернет и скачивание работают через SDK-RPC: download_audio(запрос/URL), fetch_file(url), download_media(url), web_search/fetch_url → send_file(path)"
        )
        if sess and sess.alive:
            lr = sess.last_resources or {}
            if lr and not lr.get("reset"):
                mem_u = float(lr.get("mem_used_mb") or 0.0)
                mem_l = int(round(float(lr.get("mem_limit_mb") or SANDBOX_MEMORY_MB)))
                mem_pct = float(lr.get("mem_pct") or 0.0)
                pids_c = int(lr.get("pids_cur") or 1)
                pids_l = int(lr.get("pids_limit") or SANDBOX_PIDS_LIMIT)
                tmp_u = float(lr.get("tmp_used_mb") or 0.0)
                tmp_l = int(round(float(lr.get("tmp_limit_mb") or SANDBOX_TMPFS_MB)))
                vars_part = f" | живые var ({len(sess.last_vars)}): {', '.join(sess.last_vars[:10])}" if sess.last_vars else ""
                header = (
                    f"Контейнер активен (запусков: {sess.exec_count}) | "
                    f"RAM {mem_u:.0f}/{mem_l} МБ ({mem_pct:.0f}%) | CPU {SANDBOX_CPUS:.1f} vCPU | "
                    f"PIDs {pids_c}/{pids_l} | /tmp {tmp_u:.0f}/{tmp_l} МБ | "
                    f"/workspace {ws_used:.1f}/{ws_lim} МБ ({ws_files}/{WORKSPACE_MAX_FILES} файлов){vars_part} | {budgets}"
                )
                return f"{header}\n{sdk_block}"
            header = (
                f"Контейнер активен (запусков: {sess.exec_count}) | "
                f"RAM {SANDBOX_MEMORY_MB} МБ | CPU {SANDBOX_CPUS:.1f} vCPU | PIDs {SANDBOX_PIDS_LIMIT} | "
                f"/tmp {SANDBOX_TMPFS_MB} МБ | /workspace {ws_used:.1f}/{ws_lim} МБ ({ws_files}/{WORKSPACE_MAX_FILES} файлов) | {budgets}"
            )
            return f"{header}\n{sdk_block}"
        header = (
            f"Контейнер холодный (стартанёт при вызове python_repl) | "
            f"квоты: RAM {SANDBOX_MEMORY_MB} МБ (без swap), CPU {SANDBOX_CPUS:.1f} vCPU, PIDs {SANDBOX_PIDS_LIMIT}, "
            f"/tmp {SANDBOX_TMPFS_MB} МБ, /workspace {ws_used:.1f}/{ws_lim} МБ ({ws_files}/{WORKSPACE_MAX_FILES} файлов, макс файл {MAX_FILE_BYTES // 1_048_576} МБ) | {budgets}"
        )
        return f"{header}\n{sdk_block}"

    async def _kill_session_proc(self, sess: ReplSession) -> None:
        sess.dead = True
        try:
            if sess.proc.stdin and not sess.proc.stdin.is_closing():
                sess.proc.stdin.close()
        except Exception:
            pass
        try:
            if sess.proc.returncode is None:
                sess.proc.kill()
        except Exception:
            pass
        # Killing the docker CLI does not necessarily stop the container -> force remove it
        await self._force_rm_container(sess.container_name)
        try:
            await asyncio.wait_for(sess.proc.wait(), timeout=5.0)
        except Exception:
            pass
        self.governor.drop_resident(sess.container_name)
        if sess.stderr_task and not sess.stderr_task.done():
            sess.stderr_task.cancel()

    async def stop_attempt(self, scope, attempt, *, force=False):
        # A persistent session retains its Docker creation label across REPL calls.
        sess = self._sessions.get(scope)
        if not sess or sess.active_attempt != attempt or (sess.stopping and not force):
            return
        sess.stopping = True
        rc, ids = await self._docker("ps", "-q", "--filter", "label=slavik.scope_mode=project",
                                     "--filter", f"label=slavik.project_id={scope.project_id}",
                                     "--filter", f"label=slavik.attempt={sess.attempt}",
                                     "--filter", f"name=^{sess.container_name}$")
        if not rc and ids.strip():
            if force:
                await self._docker("rm", "-f", *ids.split())
            else:
                await self._docker("kill", "--signal=TERM", *ids.split())
        if force:
            await self.reset_session(scope, only=sess)

    async def reset_project(self, project_id):
        for key in list(self._spawn_locks):
            if isinstance(key, SandboxScope) and key.project_id == project_id:
                await self.reset_session(key)
                self._spawn_locks.pop(key, None)

    async def reset_session(
        self,
        chat_id: int,
        wipe_files: bool = False,
        only: Optional[ReplSession] = None,
        is_owner: Optional[bool] = None,
    ) -> None:
        if isinstance(chat_id, SandboxScope):
            is_owner = chat_id.owner_scope
        roles = [bool(is_owner)] if is_owner is not None else [False, True]
        for role in roles:
            skey = self._skey(chat_id, role)
            sess = self._sessions.get(skey)
            if only is not None and sess is not only:
                if role == only.is_owner:
                    await self._kill_session_proc(only)
                sess = None
            else:
                self._sessions.pop(skey, None)
            if sess:
                await self._kill_session_proc(sess)
            if wipe_files:
                ws = self.workspace_for(chat_id, is_owner=role)
                for item in ws.iterdir():
                    try:
                        if item.is_dir() and not item.is_symlink():
                            shutil.rmtree(item)
                        else:
                            item.unlink()
                    except Exception:
                        pass

    def prune_stale_chart_scripts(self, max_age_sec: float = 5400.0) -> int:
        """Remove auto-saved .last_chart.py snapshots older than max_age_sec (default 1.5h)."""
        now = time.time()
        removed = 0
        try:
            for pat in ("chat_*/.last_chart.py", "chat_*/_last_chart.py"):
                for fp in self.root_dir.glob(pat):
                    try:
                        if fp.is_file() and (now - fp.stat().st_mtime) > max_age_sec:
                            fp.unlink()
                            removed += 1
                    except OSError:
                        continue
        except Exception:
            pass
        return removed

    async def reap_idle(self) -> int:
        now = time.time()
        reaped = 0
        for skey in list(self._sessions.keys()):
            s = self._sessions.get(skey)
            if not s or s.lock.locked():
                continue  # never kill a session that is executing right now
            resident = self.governor.residents.get(s.container_name)
            if s.alive and resident and resident.runtime_state_required:
                continue
            if not s.alive or (now - s.last_used_at) > IDLE_TTL_SEC:
                cid, role = (skey, s.is_owner) if isinstance(skey, SandboxScope) else skey
                await self.reset_session(cid, wipe_files=False, only=s, is_owner=role)
                reaped += 1
        self.prune_stale_chart_scripts()
        try:
            active_cids = {s.chat_id for s in self._sessions.values() if s.lock.locked()}
            await asyncio.to_thread(self.lifecycle.sweep, active_chat_ids=active_cids)
        except Exception as e:
            log.debug("Media lifecycle sweep error: %s", e)
        try:
            from .kimo_mcp import get_kimo_manager
            await get_kimo_manager().reap_idle()
        except Exception:
            pass
        return reaped

    async def run_media_lifecycle_sweep(self) -> dict[str, Any]:
        """Run a non-destructive 4-tier media cleanup pass protecting currently executing chats."""
        active_cids = {s.chat_id for s in self._sessions.values() if s.lock.locked()}
        return await asyncio.to_thread(self.lifecycle.sweep, active_chat_ids=active_cids)

    async def stop_all(self) -> None:
        if self._reaper_task and not self._reaper_task.done():
            self._reaper_task.cancel()
        if self._warm_task and not self._warm_task.done():
            self._warm_task.cancel()
        async with self._warm_lock:
            for wsess, _ in list(self._warm_pool):
                wdir = wsess.workspace_dir
                await self._kill_session_proc(wsess)
                shutil.rmtree(wdir, ignore_errors=True)
            self._warm_pool.clear()
        for key in list(self._sessions):
            cid, role = (key, key.owner_scope) if isinstance(key, SandboxScope) else key
            await self.reset_session(cid, wipe_files=False, is_owner=role)
        try:
            from .kimo_mcp import get_kimo_manager
            await get_kimo_manager().stop_all()
        except Exception:
            pass
