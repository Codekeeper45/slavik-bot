"""Full Action & State Telemetry Logger for Slavik Userbot.

Records EVERY incoming event, trigger decision, state snapshot, LLM call, tool execution,
outbound send/suppression, delete/edit/reaction, background job, and access/network error into:
1. Rotating JSONL file: `data/logs/slavik_events.jsonl` (25 MB x 5 backups) for offline analysis & E2E verification.
2. Structured `[STATE]` / `[ACTION]` lines on logger `slavik.telemetry` (visible live in `journalctl`).
3. In-memory ring buffer (last 500 events) exposed via Web Panel `GET /api/events`.

Automatically redacts any API keys, bearer tokens, or secret query strings before persisting.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

TZ_LOCAL = timezone(timedelta(hours=5))
log = logging.getLogger("slavik.telemetry")

_REDACT_PATTERNS = (
    (re.compile(r"([?&]key=)[^&\s\"']+", re.I), r"\1<REDACTED>"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{12,}", re.I), r"\1<REDACTED>"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{25,}\b"), "<REDACTED_GOOGLE_KEY>"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), "<REDACTED_SK_KEY>"),
    (re.compile(r"\btvly-[A-Za-z0-9_\-]{16,}\b"), "<REDACTED_TAVILY_KEY>"),
)


def _redact_str(s: str, max_len: int = 1200) -> str:
    out = str(s or "")
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    if len(out) > max_len:
        out = out[:max_len] + f"…[+{len(out) - max_len}ch]"
    return out


def _sanitize_obj(obj: Any, *, depth: int = 0, max_str: int = 800) -> Any:
    if depth > 4:
        return "<max_depth>"
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return _redact_str(obj, max_len=max_str)
    if isinstance(obj, (list, tuple, set)):
        items = list(obj)[:30]
        return [_sanitize_obj(x, depth=depth + 1, max_str=max_str) for x in items]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for i, (k, v) in enumerate(obj.items()):
            if i >= 40:
                out["_truncated"] = f"+{len(obj) - 40} keys"
                break
            ks = str(k)
            kl = ks.lower()
            is_secret_key = (
                any(sec in kl for sec in ("api_key", "secret", "password", "authorization", "access_token", "auth_token", "bearer_token", "panel_token"))
                or kl == "token"
            )
            if is_secret_key:
                out[ks] = "<REDACTED>"
            else:
                out[ks] = _sanitize_obj(v, depth=depth + 1, max_str=max_str)
        return out
    return _redact_str(str(obj), max_len=max_str)


class SlavikTelemetry:
    """Thread-safe full-lifecycle structured telemetry sink (rotating JSONL + journald + memory ring)."""

    def __init__(self, log_dir: Path, *, enabled: bool = True, ring_size: int = 500):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.log_dir / "slavik_events.jsonl"
        self.enabled = bool(enabled)
        self._ring: deque[dict[str, Any]] = deque(maxlen=max(50, int(ring_size)))
        self._lock = threading.Lock()
        self._file_logger = logging.getLogger(f"slavik.telemetry.jsonl.{id(self)}")
        self._file_logger.setLevel(logging.INFO)
        self._file_logger.propagate = False
        for h in list(self._file_logger.handlers):
            self._file_logger.removeHandler(h)
        try:
            fh = RotatingFileHandler(
                str(self.log_path),
                maxBytes=25 * 1024 * 1024,
                backupCount=5,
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
    ) -> dict[str, Any]:
        now = time.time()
        dt_str = datetime.fromtimestamp(now, TZ_LOCAL).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        rec: dict[str, Any] = {
            "ts": round(now, 3),
            "dt": dt_str,
            "event": str(event_type),
            "chat_id": int(chat_id or 0),
            "user_id": int(user_id or 0),
            "msg_id": int(msg_id or 0),
            "turn_id": str(turn_id or ""),
            "ok": bool(ok),
            "ms": int(ms or 0),
        }
        if state:
            rec["state"] = _sanitize_obj(state, max_str=300)
        if data:
            rec["data"] = _sanitize_obj(data, max_str=800)
        if error:
            rec["error"] = _redact_str(error, max_len=500)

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
            tag = "[STATE]" if event_type in ("state_change", "turn_start", "turn_end", "trigger_eval", "quota_check") else "[ACTION]"
            log.info("%s %s", tag, " ".join(compact_parts))
        return rec

    def recent(
        self,
        *,
        limit: int = 100,
        chat_id: Optional[int] = None,
        event_type: str = "",
        turn_id: str = "",
    ) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit or 100)))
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


# Global default singleton (re-bound to settings.db_path.parent / "logs" on startup)
_DEFAULT_TELEMETRY: Optional[SlavikTelemetry] = None


def init_telemetry(data_dir: Path, *, enabled: bool = True) -> SlavikTelemetry:
    global _DEFAULT_TELEMETRY
    _DEFAULT_TELEMETRY = SlavikTelemetry(Path(data_dir) / "logs", enabled=enabled)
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
