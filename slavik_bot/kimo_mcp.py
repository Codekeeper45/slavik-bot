"""External headless Kimo Video Editor MCP bridge (slavik_bot/kimo_mcp.py).

Runs the standalone Rust `kimo-mcp` binary on the host (outside the Docker sandbox,
keeping slavik-sandbox:v5 lightweight) over standard newline-delimited MCP JSON-RPC 2.0
stdio, with strict per-chat `/workspace` path confinement, bounded memory/CPU guards
(`KIMO_MEM_MB=1024`, `KIMO_SPECTATOR=off`), automatic inline PNG preview saving into
`/workspace`, and LRU session eviction.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("slavik.kimo_mcp")

KIMO_IDLE_TTL_SEC = 20 * 60.0
KIMO_MAX_SESSIONS = 2
KIMO_DEFAULT_MEM_MB = 1024
KIMO_CALL_TIMEOUT_SEC = 240.0
KIMO_LINE_LIMIT = 32 * 1024 * 1024  # 32 MB for inline rendered PNG frames

_PATH_KEY_HINTS = (
    "path", "file", "src", "dst", "out", "output", "input", "media", "source",
    "image", "audio", "video", "project", "target", "save", "export", "overlay",
    "mask", "lut", "subtitle", "srt", "ass", "font", "svg", "csv",
)

_SAFE_FONT_PREFIXES = (
    "/usr/share/fonts/",
    "/usr/local/share/kimo/fonts/",
)


def find_kimo_binary(explicit_path: str = "") -> Optional[Path]:
    """Locate external headless `kimo-mcp` binary on the host."""
    cands: list[str] = []
    if explicit_path:
        cands.append(explicit_path)
    env_bin = os.environ.get("KIMO_MCP_BIN", "").strip()
    if env_bin:
        cands.append(env_bin)
    found = shutil.which("kimo-mcp")
    if found:
        cands.append(found)
    home = Path.home()
    cands.extend([
        str(home / ".local" / "bin" / "kimo-mcp"),
        "/usr/local/bin/kimo-mcp",
        "/usr/bin/kimo-mcp",
    ])
    for c in cands:
        if c:
            p = Path(c)
            if p.is_file() and os.access(p, os.X_OK):
                return p
    return None


def _resolve_confined_path(raw: str, ws_root: Path) -> str:
    """Resolve a sandbox path (`/workspace/...` or relative path) strictly inside `ws_root`.
    Rejects any traversal or host path outside `ws_root` (except read-only system font dirs)."""
    s = str(raw or "").strip()
    if not s:
        return s
    if "\x00" in s:
        raise ValueError("Недопустимый путь (null byte)")
    home_fonts = str((Path.home() / ".local" / "share" / "kimo" / "fonts").resolve()) + "/"
    if s.startswith(_SAFE_FONT_PREFIXES) or s.startswith(home_fonts):
        rp = Path(s).resolve()
        if any(str(rp).startswith(pref) for pref in (*_SAFE_FONT_PREFIXES, home_fonts)):
            return str(rp)
        raise ValueError(f"Путь к шрифту выходит за разрешённые каталоги: {s}")

    ws_res = ws_root.resolve()
    if s == "/workspace":
        return str(ws_res)
    if s.startswith("/workspace/"):
        rel = s[len("/workspace/"):]
        cand = (ws_res / rel).resolve()
    elif s.startswith("/"):
        # Allow if it already resolves strictly inside ws_res (e.g. re-passed from previous result)
        cand = Path(s).resolve()
    else:
        cand = (ws_res / s).resolve()

    if cand != ws_res and ws_res not in cand.parents:
        raise ValueError(f"Путь '{s}' выходит за пределы /workspace песочницы и заблокирован.")
    return str(cand)


def sanitize_kimo_args(val: Any, ws_root: Path, *, parent_key: str = "") -> Any:
    """Recursively rewrite `/workspace/...` & path-like args strictly into `ws_root` and block escapes."""
    if isinstance(val, dict):
        return {k: sanitize_kimo_args(v, ws_root, parent_key=str(k).lower()) for k, v in val.items()}
    if isinstance(val, list):
        return [sanitize_kimo_args(item, ws_root, parent_key=parent_key) for item in val]
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return val
        is_path_key = any(h in parent_key for h in _PATH_KEY_HINTS)
        looks_like_path = (
            s == "/workspace"
            or s.startswith("/workspace/")
            or s.startswith(("/", "./", "../"))
            or "/../" in s
            or s.endswith("/..")
        )
        # Never treat URLs or plain text captions/titles without path hints as paths
        if s.startswith(("http://", "https://", "data:")):
            return val
        if is_path_key and not s.startswith("#"):
            # Font family names like "DejaVu Sans" without '/' or '.' are font names, not file paths
            if "font" in parent_key and "/" not in s and not s.lower().endswith((".ttf", ".otf", ".ttc")):
                return val
            return _resolve_confined_path(s, ws_root)
        if looks_like_path:
            # Guard against arbitrary host paths smuggled in non-path keys (e.g. expressions/extra args)
            if s.startswith(("/workspace", "/etc/", "/home/", "/root/", "/proc/", "/sys/", "/var/", "/tmp/", "../", "./")) or "/../" in s:
                return _resolve_confined_path(s, ws_root)
    return val


def _mask_host_paths(text: str, ws_root: Path) -> str:
    ws_s = str(ws_root.resolve())
    return text.replace(ws_s, "/workspace")


@dataclass
class _KimoSession:
    key: tuple[int, bool]
    ws_root: Path
    proc: asyncio.subprocess.Process
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    req_seq: int = 1
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    server_info: dict[str, Any] = field(default_factory=dict)
    stderr_task: Optional[asyncio.Task[None]] = None

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


class KimoMCPManager:
    """Manages external host-side headless `kimo-mcp` sessions per (chat_id, is_owner)."""

    def __init__(self, binary_path: str = "") -> None:
        self._explicit_bin = binary_path
        self._sessions: dict[tuple[int, bool], _KimoSession] = {}
        self._mgr_lock = asyncio.Lock()

    def binary_path(self) -> Optional[Path]:
        return find_kimo_binary(self._explicit_bin)

    @property
    def available(self) -> bool:
        return self.binary_path() is not None

    async def _drain_stderr(self, sess: _KimoSession) -> None:
        if sess.proc.stderr is None:
            return
        try:
            while True:
                line = await sess.proc.stderr.readline()
                if not line:
                    break
                log.debug("kimo-mcp[%s]: %s", sess.key, line.decode("utf-8", "ignore").strip()[:200])
        except Exception:
            pass

    async def _kill_session(self, sess: _KimoSession) -> None:
        if sess.stderr_task and not sess.stderr_task.done():
            sess.stderr_task.cancel()
        if sess.proc.returncode is None:
            try:
                sess.proc.terminate()
                await asyncio.wait_for(sess.proc.wait(), timeout=3.0)
            except Exception:
                try:
                    sess.proc.kill()
                    await asyncio.wait_for(sess.proc.wait(), timeout=2.0)
                except Exception:
                    pass

    async def _rpc_raw(self, sess: _KimoSession, method: str, params: Optional[dict[str, Any]] = None, *, timeout: float = 30.0) -> Any:
        if not sess.alive or sess.proc.stdin is None or sess.proc.stdout is None:
            raise RuntimeError("Kimo MCP процесс не запущен")
        req_id = sess.req_seq
        sess.req_seq += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        sess.proc.stdin.write(line)
        await sess.proc.stdin.drain()

        deadline = time.monotonic() + max(5.0, float(timeout))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError(f"Kimo MCP таймаут ({int(timeout)}с) на {method}")
            raw = await asyncio.wait_for(sess.proc.stdout.readline(), timeout=rem)
            if not raw:
                raise RuntimeError("Kimo MCP процесс неожиданно завершился")
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            # Ignore notifications (e.g. notifications/tools/list_changed)
            if "id" not in msg or msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                raise RuntimeError(f"Kimo MCP error {err.get('code', '')}: {err.get('message', err)}")
            return msg.get("result")

    async def _spawn_session(self, key: tuple[int, bool], ws_root: Path) -> _KimoSession:
        bin_p = self.binary_path()
        if bin_p is None:
            raise RuntimeError("Внешний бинарник kimo-mcp не найден на хосте (установи в ~/.local/bin/kimo-mcp или задай KIMO_MCP_BIN).")
        ws_res = ws_root.resolve()
        ws_res.mkdir(parents=True, exist_ok=True)
        kimo_tmp = ws_res / ".kimo_tmp"
        kimo_tmp.mkdir(parents=True, exist_ok=True)
        try:
            kimo_tmp.chmod(0o777)
        except OSError:
            pass

        env = dict(os.environ)
        env.update({
            "KIMO_SPECTATOR": "off",
            "KIMO_MEM_MB": str(KIMO_DEFAULT_MEM_MB),
            "KIMO_TIMEOUT_S": "120",
            "KIMO_EXPORT_TIMEOUT_S": "240",
            "KIMO_MAX_DURATION_S": "600",
            "KIMO_MAX_CLIPS": "500",
            "TMPDIR": str(kimo_tmp),
        })
        proc = await asyncio.create_subprocess_exec(
            str(bin_p),
            cwd=str(ws_res),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=KIMO_LINE_LIMIT,
        )
        sess = _KimoSession(key=key, ws_root=ws_res, proc=proc)
        sess.stderr_task = asyncio.create_task(self._drain_stderr(sess))
        try:
            init_res = await self._rpc_raw(
                sess,
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "slavik-bot", "version": "11.5"},
                },
                timeout=20.0,
            )
            sess.server_info = dict((init_res or {}).get("serverInfo") or {})
            # Send notifications/initialized (no id)
            if proc.stdin is not None:
                proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                await proc.stdin.drain()
        except Exception:
            await self._kill_session(sess)
            raise
        log.info("Spawned headless Kimo MCP session %s (%s)", key, sess.server_info.get("version", "?"))
        return sess

    async def _get_session(self, chat_id: int, is_owner: bool, ws_root: Path) -> _KimoSession:
        key = (int(chat_id), bool(is_owner))
        async with self._mgr_lock:
            existing = self._sessions.get(key)
            if existing is not None and existing.alive and existing.ws_root == ws_root.resolve():
                existing.last_used_at = time.time()
                return existing
            if existing is not None:
                await self._kill_session(existing)
                self._sessions.pop(key, None)

            # Evict LRU idle session if at capacity
            while len(self._sessions) >= KIMO_MAX_SESSIONS:
                idle_cands = [s for s in self._sessions.values() if not s.lock.locked()]
                if not idle_cands:
                    break
                victim = min(idle_cands, key=lambda s: s.last_used_at)
                await self._kill_session(victim)
                self._sessions.pop(victim.key, None)

            sess = await self._spawn_session(key, ws_root)
            self._sessions[key] = sess
            return sess

    async def reset_session(self, chat_id: int, is_owner: bool) -> dict[str, Any]:
        key = (int(chat_id), bool(is_owner))
        async with self._mgr_lock:
            sess = self._sessions.pop(key, None)
            if sess is not None:
                await self._kill_session(sess)
                return {"ok": True, "reset": True}
        return {"ok": True, "reset": False}

    async def status(self, chat_id: int, is_owner: bool, ws_root: Path) -> dict[str, Any]:
        bp = self.binary_path()
        if bp is None:
            return {"ok": False, "available": False, "error": "kimo-mcp binary not found"}
        sess = await self._get_session(chat_id, is_owner, ws_root)
        async with sess.lock:
            t_res = await self._rpc_raw(sess, "tools/list", {}, timeout=15.0)
        tools = (t_res or {}).get("tools") or []
        return {
            "ok": True,
            "available": True,
            "binary": str(bp),
            "server_info": sess.server_info,
            "entry_points_count": len(tools),
            "entry_points": [t.get("name") for t in tools[:25]],
        }

    async def list_or_search_tools(
        self, chat_id: int, is_owner: bool, ws_root: Path, *, query: str = "", limit: int = 15
    ) -> dict[str, Any]:
        q = str(query or "").strip()
        if q:
            return await self.call_tool(chat_id, is_owner, ws_root, "search_tools", {"query": q, "limit": max(1, min(30, int(limit or 15)))})
        sess = await self._get_session(chat_id, is_owner, ws_root)
        async with sess.lock:
            res = await self._rpc_raw(sess, "tools/list", {}, timeout=15.0)
        tools = (res or {}).get("tools") or []
        compact = [
            {"name": t.get("name"), "description": str(t.get("description") or "")[:220]}
            for t in tools
        ]
        return {"ok": True, "count": len(compact), "tools": compact}

    async def call_tool(
        self,
        chat_id: int,
        is_owner: bool,
        ws_root: Path,
        tool_name: str,
        arguments: Optional[dict[str, Any]] = None,
        *,
        timeout: float = KIMO_CALL_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        name = str(tool_name or "").strip()
        if not name:
            return {"ok": False, "error": "Укажи имя инструмента Kimo (например 'create_project' или проверь через kimo_tools())."}
        safe_args = sanitize_kimo_args(dict(arguments or {}), ws_root)
        sess = await self._get_session(chat_id, is_owner, ws_root)

        async with sess.lock:
            sess.last_used_at = time.time()
            try:
                res = await self._rpc_raw(
                    sess,
                    "tools/call",
                    {"name": name, "arguments": safe_args},
                    timeout=timeout,
                )
            except Exception as e:
                # If Kimo hung/exited, evict the dead process cleanly
                if not sess.alive:
                    async with self._mgr_lock:
                        self._sessions.pop(sess.key, None)
                return {"ok": False, "tool": name, "error": _mask_host_paths(str(e), ws_root)[:500]}

        is_err = bool((res or {}).get("isError", False))
        texts: list[str] = []
        saved_images: list[str] = []
        ws_res = ws_root.resolve()
        for blk in ((res or {}).get("content") or []):
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text":
                t = _mask_host_paths(str(blk.get("text") or ""), ws_res)
                texts.append(t)
            elif btype == "image" and blk.get("data"):
                try:
                    raw_img = base64.b64decode(str(blk["data"]))
                    ext = ".jpg" if "jpeg" in str(blk.get("mimeType") or "").lower() else ".png"
                    fn = f"tmp_kimo_frame_{uuid.uuid4().hex[:8]}{ext}"
                    out_p = ws_res / fn
                    out_p.write_bytes(raw_img)
                    try:
                        out_p.chmod(0o666)
                    except OSError:
                        pass
                    saved_images.append(f"/workspace/{fn}")
                except Exception:
                    pass

        parsed: Any = None
        joined_text = "\n".join(texts).strip()
        if texts:
            try:
                parsed = json.loads(texts[0])
                if isinstance(parsed, (dict, list)):
                    parsed = json.loads(_mask_host_paths(json.dumps(parsed, ensure_ascii=False), ws_res))
            except Exception:
                parsed = None

        out: dict[str, Any] = {
            "ok": not is_err,
            "tool": name,
        }
        if parsed is not None:
            out["data"] = parsed
        if joined_text and (parsed is None or len(texts) > 1 or is_err):
            out["text"] = joined_text[:6000]
        if saved_images:
            out["saved_frames"] = saved_images
        if (res or {}).get("structuredContent"):
            out["structured"] = json.loads(
                _mask_host_paths(json.dumps(res["structuredContent"], ensure_ascii=False), ws_res)
            )
        return out

    async def reap_idle(self) -> int:
        now = time.time()
        reaped = 0
        async with self._mgr_lock:
            for key, sess in list(self._sessions.items()):
                if sess.lock.locked():
                    continue
                if not sess.alive or (now - sess.last_used_at) > KIMO_IDLE_TTL_SEC:
                    await self._kill_session(sess)
                    self._sessions.pop(key, None)
                    reaped += 1
        return reaped

    async def stop_all(self) -> None:
        async with self._mgr_lock:
            for sess in list(self._sessions.values()):
                await self._kill_session(sess)
            self._sessions.clear()


_GLOBAL_KIMO_MGR: Optional[KimoMCPManager] = None


def get_kimo_manager() -> KimoMCPManager:
    global _GLOBAL_KIMO_MGR
    if _GLOBAL_KIMO_MGR is None:
        _GLOBAL_KIMO_MGR = KimoMCPManager()
    return _GLOBAL_KIMO_MGR
