"""Full Action, Decision & Memory Telemetry Logger for Slavik Userbot (v8.7).

Records EVERY incoming event, trigger/Decision-1 evaluation (with full input state),
MemoryEngine System 1/2 recall & graph traversal, memory/portrait/edge mutations,
vector & RefEngine searches, LLM reasoning/fallbacks, tool executions, outbound
send/suppression/link verification, and post-reply chat feedback into:
1. Gzip-rotating JSONL log: `data/logs/slavik_events.jsonl` (25 MB x 10 .gz backups)
   for deep offline correlation & replay.
2. Compact structured `[STATE]` / `[ACTION]` lines on logger `slavik.telemetry` (live `journalctl`).
3. In-memory ring buffer (last 1,500 events) + on-disk JSONL query API via Web Panel.

Supports `telemetry_scope(turn_id=..., chat_id=..., ...)` via `contextvars` so every
nested subsystem automatically correlates its events with the active `turn_id`.
Automatically redacts API keys, bearer tokens, and secret query strings before persisting.
"""
from __future__ import annotations

import contextlib
import contextvars
import gzip
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterator, Optional

TZ_LOCAL = timezone(timedelta(hours=5))
log = logging.getLogger("slavik.telemetry")

_CV_SUBSYSTEM = contextvars.ContextVar("slavik_subsystem", default="")
_CV_TURN_ID: contextvars.ContextVar[str] = contextvars.ContextVar("slavik_turn_id", default="")
_CV_CHAT_ID: contextvars.ContextVar[int] = contextvars.ContextVar("slavik_chat_id", default=0)
_CV_USER_ID: contextvars.ContextVar[int] = contextvars.ContextVar("slavik_user_id", default=0)
_CV_MSG_ID: contextvars.ContextVar[int] = contextvars.ContextVar("slavik_msg_id", default=0)

_REDACT_PATTERNS = (
    (re.compile(r"([?&]key=)[^&\s\"']+", re.I), r"\1<REDACTED>"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{12,}", re.I), r"\1<REDACTED>"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{25,}\b"), "<REDACTED_GOOGLE_KEY>"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), "<REDACTED_SK_KEY>"),
    (re.compile(r"\btvly-[A-Za-z0-9_\-]{16,}\b"), "<REDACTED_TAVILY_KEY>"),
)


@contextlib.contextmanager
def telemetry_scope(
    *,
    subsystem: Optional[str] = None,
    turn_id: Optional[str] = None,
    chat_id: Optional[int] = None,
    user_id: Optional[int] = None,
    msg_id: Optional[int] = None,
) -> Iterator[None]:
    """Bind active turn/chat/user/msg context so deep subsystem emit_event() calls auto-correlate."""
    tokens: list[tuple[contextvars.ContextVar, contextvars.Token]] = []
    if subsystem is not None:
        tokens.append((_CV_SUBSYSTEM, _CV_SUBSYSTEM.set(subsystem)))
    if turn_id is not None:
        tokens.append((_CV_TURN_ID, _CV_TURN_ID.set(str(turn_id))))
    if chat_id is not None:
        tokens.append((_CV_CHAT_ID, _CV_CHAT_ID.set(int(chat_id or 0))))
    if user_id is not None:
        tokens.append((_CV_USER_ID, _CV_USER_ID.set(int(user_id or 0))))
    if msg_id is not None:
        tokens.append((_CV_MSG_ID, _CV_MSG_ID.set(int(msg_id or 0))))
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            try:
                var.reset(tok)
            except ValueError:  # Generator finalized in another Context
                pass


def current_turn_id() -> str:
    return _CV_TURN_ID.get()


def current_scope() -> dict[str, Any]:
    """Return active turn/chat/user/msg contextvar bindings for nested instrumentation."""
    return {
        "subsystem": _CV_SUBSYSTEM.get(),
        "turn_id": _CV_TURN_ID.get(),
        "chat_id": int(_CV_CHAT_ID.get() or 0),
        "user_id": int(_CV_USER_ID.get() or 0),
        "msg_id": int(_CV_MSG_ID.get() or 0),
    }


_CACHED_BOT_VERSION: Optional[str] = None


def get_bot_version() -> str:
    """Return short git SHA (cached) for stamping turn traces, snapshots, evals & AI reviews."""
    global _CACHED_BOT_VERSION
    if _CACHED_BOT_VERSION is not None:
        return _CACHED_BOT_VERSION
    env_ver = (os.environ.get("SLAVIK_VERSION") or "").strip()
    if env_ver:
        _CACHED_BOT_VERSION = env_ver[:24]
        return _CACHED_BOT_VERSION
    try:
        repo_root = Path(__file__).resolve().parent.parent
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        ).decode("utf-8", errors="ignore").strip()
        if out:
            _CACHED_BOT_VERSION = out[:24]
            return _CACHED_BOT_VERSION
    except Exception:
        pass
    _CACHED_BOT_VERSION = "v8.8"
    return _CACHED_BOT_VERSION


def _redact_str(s: str, max_len: int = 1200) -> str:
    out = str(s or "")
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    if len(out) > max_len:
        out = out[:max_len] + f"…[+{len(out) - max_len}ch]"
    return out


def _sanitize_obj(
    obj: Any,
    *,
    depth: int = 0,
    max_depth: int = 5,
    max_str: int = 1200,
    max_list: int = 40,
    max_keys: int = 50,
) -> Any:
    if depth > max_depth:
        return "<max_depth>"
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return _redact_str(obj, max_len=max_str)
    if isinstance(obj, (list, tuple, set)):
        items = list(obj)[:max_list]
        out_l = [
            _sanitize_obj(x, depth=depth + 1, max_depth=max_depth, max_str=max_str, max_list=max_list, max_keys=max_keys)
            for x in items
        ]
        if len(obj) > max_list:
            out_l.append(f"…[+{len(obj) - max_list} items]")
        return out_l
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for i, (k, v) in enumerate(obj.items()):
            if i >= max_keys:
                out["_truncated"] = f"+{len(obj) - max_keys} keys"
                break
            ks = str(k)
            kl = ks.lower()
            if kl in ("reasoning_preview","reasoning_content","reasoning_details","thinking","reasoning"):
                continue
            is_secret_key = (
                any(sec in kl for sec in ("api_key", "secret", "password", "authorization", "access_token", "auth_token", "bearer_token", "panel_token"))
                or kl == "token"
            )
            if is_secret_key:
                out[ks] = "<REDACTED>"
            else:
                out[ks] = _sanitize_obj(
                    v, depth=depth + 1, max_depth=max_depth, max_str=max_str, max_list=max_list, max_keys=max_keys
                )
        return out
    return _redact_str(str(obj), max_len=max_str)


class _GzipRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that gzip-compresses rotated backups (`*.1.gz` .. `*.N.gz`) to save ~85-90% disk."""

    def namer(self, default_name: str) -> str:  # type: ignore[override]
        return default_name + ".gz"

    def rotator(self, source: str, dest: str) -> None:  # type: ignore[override]
        try:
            with open(source, "rb") as f_in, gzip.open(dest, "wb", compresslevel=5) as f_out:
                shutil.copyfileobj(f_in, f_out)
            os.remove(source)
        except Exception:
            try:
                os.replace(source, dest.removesuffix(".gz"))
            except OSError:
                pass


class SlavikTelemetry:
    """Thread-safe full-lifecycle structured telemetry sink (gzip-rotating JSONL + journald + memory ring)."""

    def __init__(
        self,
        log_dir: Path,
        *,
        enabled: bool = True,
        ring_size: int = 1500,
        max_bytes: int = 25 * 1024 * 1024,
        backup_count: int = 10,
    ):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.log_dir / "slavik_events.jsonl"
        self.enabled = bool(enabled)
        self._ring: deque[dict[str, Any]] = deque(maxlen=max(100, int(ring_size)))
        self._lock = threading.Lock()
        self._file_logger = logging.getLogger(f"slavik.telemetry.jsonl.{id(self)}")
        self._file_logger.setLevel(logging.INFO)
        self._file_logger.propagate = False
        for h in list(self._file_logger.handlers):
            self._file_logger.removeHandler(h)
        try:
            fh = _GzipRotatingFileHandler(
                str(self.log_path),
                maxBytes=max(256, int(max_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding="utf-8",
            )
            fh.setFormatter(logging.Formatter("%(message)s"))
            self._file_logger.addHandler(fh)
        except Exception as e:
            log.warning("Failed to open telemetry JSONL handler %s: %s", self.log_path, e)

    def emit(
        self,
        event_type: str,
        *,
        chat_id: int = 0,
        user_id: int = 0,
        msg_id: int = 0,
        turn_id: str = "",
        ok: bool = True,
        ms: int = 0,
        state: Optional[dict[str, Any]] = None,
        data: Optional[dict[str, Any]] = None,
        error: str = "",
        echo_info: bool = True,
        max_str: int = 1200,
    ) -> dict[str, Any]:
        now = time.time()
        dt_str = datetime.fromtimestamp(now, TZ_LOCAL).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        eff_turn_id = str(turn_id or _CV_TURN_ID.get() or "")
        eff_chat_id = int(chat_id or _CV_CHAT_ID.get() or 0)
        eff_user_id = int(user_id or _CV_USER_ID.get() or 0)
        eff_msg_id = int(msg_id or _CV_MSG_ID.get() or 0)
        if eff_chat_id > 0:
            state = None
            data = {"job_id":data["job_id"]} if event_type in ("art_job_started","art_job_finished") and data else None
            error = "error" if error else ""
        elif data and event_type in ("vector_search", "memory_recall") and "query" in data:
            # v38.5 privacy hygiene: never persist raw user message text as `query` in append-only JSONL logs!
            import hashlib as _hl
            _q_raw = str(data.get("query") or "")
            data = {k: v for k, v in data.items() if k != "query"}
            data["query_len"] = len(_q_raw)
            data["query_hash"] = _hl.sha256(_q_raw.encode("utf-8", errors="replace")).hexdigest()[:12] if _q_raw else ""
        eff_max_str = max(200, min(5000, int(max_str or 1200)))

        rec: dict[str, Any] = {
            "ts": round(now, 3),
            "dt": dt_str,
            "event": str(event_type),
            "chat_id": eff_chat_id,
            "user_id": eff_user_id,
            "msg_id": eff_msg_id,
            "turn_id": eff_turn_id,
            "ok": bool(ok),
            "ms": int(ms or 0),
        }
        if state:
            rec["state"] = _sanitize_obj(state, max_str=min(eff_max_str, 500))
        if data:
            rec["data"] = _sanitize_obj(data, max_str=eff_max_str)
        if error:
            rec["error"] = _redact_str(error, max_len=600)

        if not self.enabled:
            return rec

        line = json.dumps(rec, ensure_ascii=False, default=str)
        with self._lock:
            self._ring.append(rec)
            try:
                self._file_logger.info(line)
            except Exception:
                pass

        if echo_info:
            compact_parts = [f"event={rec['event']}"]
            if rec["chat_id"]:
                compact_parts.append(f"chat={rec['chat_id']}")
            if rec["msg_id"]:
                compact_parts.append(f"msg=#{rec['msg_id']}")
            if rec["user_id"]:
                compact_parts.append(f"uid={rec['user_id']}")
            if rec["turn_id"]:
                compact_parts.append(f"turn={rec['turn_id']}")
            if rec["ms"]:
                compact_parts.append(f"ms={rec['ms']}")
            if not rec["ok"]:
                compact_parts.append("ok=False")
            if rec.get("state"):
                compact_parts.append("state=" + json.dumps(rec["state"], ensure_ascii=False, default=str)[:260])
            if rec.get("data"):
                compact_parts.append("data=" + json.dumps(rec["data"], ensure_ascii=False, default=str)[:360])
            if rec.get("error"):
                compact_parts.append(f"err={rec['error'][:180]}")
            tag = (
                "[STATE]"
                if event_type in ("state_change", "turn_start", "turn_end", "trigger_eval", "quota_check", "turn_context_snapshot")
                else "[ACTION]"
            )
            log.info("%s %s", tag, " ".join(compact_parts))
        return rec

    def scrub_chat_msgs(self, chat_id: int, mids: Optional[list[int]] = None) -> int:
        """Remove matching messages/chat entries from in-memory telemetry ring buffer upon erase."""
        cid = int(chat_id or 0)
        gone = {int(m) for m in (mids or ()) if int(m or 0) > 0} if mids is not None else None
        removed = 0
        with self._lock:
            kept: deque[dict[str, Any]] = deque(maxlen=self._ring.maxlen)
            for rec in self._ring:
                rcid = int(rec.get("chat_id") or 0)
                rmid = int(rec.get("msg_id") or 0)
                if cid == 0 or (rcid == cid and (gone is None or rmid in gone)):
                    removed += 1
                    continue
                kept.append(rec)
            self._ring = kept
        return removed

    def recent(
        self,
        *,
        limit: int = 100,
        chat_id: Optional[int] = None,
        event_type: str = "",
        turn_id: str = "",
    ) -> list[dict[str, Any]]:
        lim = max(1, min(1500, int(limit or 100)))
        ev_f = (event_type or "").strip().lower()
        tid_f = (turn_id or "").strip()
        with self._lock:
            items = list(self._ring)
        out: list[dict[str, Any]] = []
        for rec in reversed(items):
            if chat_id is not None and int(rec.get("chat_id") or 0) != int(chat_id):
                continue
            if ev_f and ev_f not in str(rec.get("event") or "").lower():
                continue
            if tid_f and str(rec.get("turn_id") or "") != tid_f:
                continue
            out.append(rec)
            if len(out) >= lim:
                break
        return out

    def query_jsonl(
        self,
        *,
        limit: int = 200,
        chat_id: Optional[int] = None,
        event_type: str = "",
        turn_id: str = "",
        since_ts: float = 0.0,
        include_rotated: bool = False,
        chronological: bool = False,
    ) -> list[dict[str, Any]]:
        """Query persisted JSONL telemetry files (active + optionally rotated .gz archives)."""
        lim = max(1, min(2000, int(limit or 200)))
        ev_f = (event_type or "").strip().lower()
        tid_f = (turn_id or "").strip()
        files: list[Path] = []
        if self.log_path.is_file():
            files.append(self.log_path)
        if include_rotated:
            for idx in range(1, 11):
                for cand in (
                    self.log_dir / f"slavik_events.jsonl.{idx}.gz",
                    self.log_dir / f"slavik_events.jsonl.{idx}",
                ):
                    if cand.is_file():
                        files.append(cand)
                        break

        matched: list[dict[str, Any]] = []
        for fp in files:
            try:
                if fp.suffix == ".gz":
                    with gzip.open(fp, "rt", encoding="utf-8", errors="replace") as f:
                        raw_lines = f.readlines()
                else:
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        raw_lines = f.readlines()
            except OSError:
                continue
            for raw_ln in reversed(raw_lines):
                if tid_f and tid_f not in raw_ln:
                    continue
                if ev_f and ev_f not in raw_ln.lower():
                    continue
                try:
                    rec = json.loads(raw_ln)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                if since_ts > 0 and float(rec.get("ts") or 0.0) < since_ts:
                    if not tid_f:
                        break
                    continue
                if chat_id is not None and int(rec.get("chat_id") or 0) != int(chat_id):
                    continue
                if ev_f and ev_f not in str(rec.get("event") or "").lower():
                    continue
                if tid_f and str(rec.get("turn_id") or "") != tid_f:
                    continue
                matched.append(rec)
                if len(matched) >= lim:
                    break
            if len(matched) >= lim:
                break
        if chronological:
            matched.reverse()
        return matched


# Global default singleton (re-bound to settings.db_path.parent / "logs" on startup)
_DEFAULT_TELEMETRY: Optional[SlavikTelemetry] = None


def init_telemetry(
    data_dir: Path,
    *,
    enabled: bool = True,
    max_bytes: int = 25 * 1024 * 1024,
    backup_count: int = 10,
) -> SlavikTelemetry:
    global _DEFAULT_TELEMETRY
    _DEFAULT_TELEMETRY = SlavikTelemetry(
        Path(data_dir) / "logs",
        enabled=enabled,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )
    return _DEFAULT_TELEMETRY


def get_telemetry() -> Optional[SlavikTelemetry]:
    return _DEFAULT_TELEMETRY


def emit_event(event_type: str, **kwargs: Any) -> Optional[dict[str, Any]]:
    t = _DEFAULT_TELEMETRY
    if t is None:
        return None
    try:
        return t.emit(event_type, **kwargs)
    except Exception:
        return None
