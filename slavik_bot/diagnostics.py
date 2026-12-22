"""Self-Diagnostics, Turn Tracing, and Owner DM Health Alerts.

Natural Russian date/time & recurring reminder parsing lives in `slavik_bot.time_parser`
and is re-exported here for backwards compatibility.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from typing import Any, Optional

from .db import Database
from .time_parser import TZ_LOCAL, _WEEKDAY_MAP, compute_next_recurrence, parse_natural_when

log = logging.getLogger("slavik.diag")

# Helper layers whose silence is invisible in the chat: name -> (what it is, what Slavik loses without it).
HELPERS: dict[str, tuple[str, str]] = {
    "director": ("режиссёр речи", "отвечает одна Terra, без подсказок"),
    "initiative": ("инициатива", "сам в разговор не вступает"),
    "embeddings": ("память по смыслу", "ищет только по словам"),
    "art_director": ("арт-директор картинок", "промпты для артов пишет запасная модель"),
    "lore": ("лор чата", "отвечает без местных шуток и канона или только локальным поиском"),
    "memory": ("память чата", "отвечает без воспоминаний из прошлых разговоров"),
}
HELPER_FAILS_TO_ALERT = 3
# Only bundle a sibling helper that ALSO failed within this recent outage window (never a stale 1-off hiccup).
HELPER_BUNDLE_WINDOW_SEC = 180.0


class DiagnosticsMonitor:
    """Tracks runtime health, records step-by-step turn_traces, and sends throttled DM alerts to owner."""

    def __init__(self, db: Database, owner_id: int):
        self.db = db
        self.owner_id = int(owner_id)
        self._llm_errors_ts: deque[float] = deque(maxlen=500)
        self._sandbox_errors_ts: deque[float] = deque(maxlen=500)
        self._safety_blocks_ts: deque[float] = deque(maxlen=500)
        self._last_alert_ts: dict[str, float] = {}
        self._alert_locks: dict[str, asyncio.Lock] = {}
        self._consecutive_llm_errs = 0
        self._last_ok_ts = time.time()
        self._substitute_streak: dict[str, int] = {}
        self._substitute_lock = asyncio.Lock()
        self._helper_fails: dict[str, int] = {}
        self._helper_fail_ts: dict[str, float] = {}
        self._helper_down: dict[str, bool] = {}
        self._helper_pending: dict[str, str] = {}
        self._helper_lock = asyncio.Lock()

    def record_ok(self) -> None:
        self._consecutive_llm_errs = 0
        self._last_ok_ts = time.time()

    async def record_llm_error(self, detail: str, alert_fn=None) -> None:
        now = time.time()
        self._llm_errors_ts.append(now)
        self._consecutive_llm_errs += 1
        if self._consecutive_llm_errs >= 3 and callable(alert_fn):
            await self._maybe_alert("llm_down", f"Провайдер LLM упал {self._consecutive_llm_errs} раза подряд: {detail[:180]}", alert_fn)

    async def note_chat_model(self, *, wanted: str, used: str, alert_fn=None) -> str:
        """Tell the owner when another model writes Slavik's replies instead of `wanted`, and again when it is back.

        One alert per outage: a single failed request (one reply by a substitute) stays quiet, the second substituted
        reply in a row raises the alert. The state lives in settings, so a restart neither repeats nor loses it.
        Returns "substituted" / "restored" when an alert was sent, else "".
        """
        w, u = (wanted or "").strip(), (used or "").strip()
        if not w or not u or not callable(alert_fn):
            return ""
        key = f"model_substitute:{w}"
        async with self._substitute_lock:
            known = str(await self.db.get_setting(key, "") or "").strip()
            if u == w:
                self._substitute_streak.pop(w, None)
                if not known:
                    return ""
                await self.db.set_setting(key, "")
                await alert_fn(f"✅ {w} снова отвечает за Славика (вместо неё писала {known}).")
                return "restored"
            self._substitute_streak[w] = self._substitute_streak.get(w, 0) + 1
            if known == u or self._substitute_streak[w] < 2:
                return ""
            await self.db.set_setting(key, u)
            await alert_fn(f"⚠️ {w} сейчас недоступна, за Славика пишет {u}. Сообщу, когда вернётся.")
            return "substituted"

    def helper_healthy(self, name: str) -> bool:
        """Cheap check for the hot path: nothing failed lately and the stored state is already known to be fine."""
        return self._helper_down.get(name) is False and not self._helper_fails.get(name) and name not in self._helper_pending

    async def note_helper(self, name: str, ok: bool, detail: str = "", *, alert_fn=None) -> str:
        """Tell the owner once when a helper model of Slavik stops answering, and once when it is back.

        On 21.12 the monthly OpenCode Go limit silently took away the speech director, his own entries into talks and
        memory by meaning. Three failures in a row raise the alert; helpers that are failing at that moment share it.
        The state lives in settings, so a restart neither repeats nor loses it. Returns "down" / "restored" / ""."""
        if name not in HELPERS or not callable(alert_fn):
            return ""
        async with self._helper_lock:
            for h in HELPERS:
                if h not in self._helper_down:
                    state = str(await self.db.get_setting(f"helper_down:{h}", "") or "").strip()
                    self._helper_down[h] = bool(state and state != "pending:restored")
                    if state.startswith("pending:"):
                        self._helper_pending[h] = state.split(":")[1]
            now = time.monotonic()
            if ok:
                self._helper_fails.pop(name, None)
                self._helper_fail_ts.pop(name, None)
            else:
                self._helper_fails[name] = self._helper_fails.get(name, 0) + 1
                self._helper_fail_ts[name] = now
                if not self._helper_down[name] and self._helper_fails[name] < HELPER_FAILS_TO_ALERT:
                    return ""
            event = "restored" if ok else "down"
            if self._helper_down[name] == ok:
                # A transient outage recovered before its first notification.
                if self._helper_pending.get(name) == "down" and ok:
                    await self.db.set_setting(f"helper_down:{name}", "")
                    self._helper_pending.pop(name)
                    self._helper_down[name] = False
                    return ""
                await self.db.set_setting(f"helper_down:{name}", "pending:" + event)
                self._helper_down[name] = not ok
                self._helper_pending[name] = event
            if self._helper_pending.get(name) != event:
                return ""
            group = [name]
            message = f"✅ Снова работает: {HELPERS[name][0]}."
            if not ok:
                group += [h for h, pending in self._helper_pending.items()
                          if h != name and pending == "down" and
                          now - self._helper_fail_ts.get(h, float("-inf")) <= HELPER_BUNDLE_WINDOW_SEC]
                why = re.search(r'"message"\s*:\s*"([^"]{5,})', str(detail or ""))
                reason = (why.group(1) if why else str(detail or "")).strip()[:200]
                message = ("⚠️ У Славика перестало работать:\n"
                           + "\n".join(f"• {HELPERS[h][0]}: {HELPERS[h][1]}" for h in group)
                           + (f"\nПричина: {reason}" if reason else "")
                           + "\nСообщу, когда вернётся.")
            if await alert_fn(message) is False:
                return ""
            for h in group:
                await self.db.set_setting(f"helper_down:{h}", "" if ok else str(int(time.time())))
                self._helper_pending.pop(h, None)
            return event

    async def record_sandbox_error(self, detail: str, alert_fn=None) -> None:
        now = time.time()
        self._sandbox_errors_ts.append(now)
        recent = sum(1 for t in self._sandbox_errors_ts if now - t < 900)
        if recent >= 3 and callable(alert_fn):
            await self._maybe_alert("sandbox_err", f"Docker-песочница дала {recent} ошибок за 15 мин: {detail[:180]}", alert_fn)

    def record_safety_block(self) -> None:
        self._safety_blocks_ts.append(time.time())

    async def _maybe_alert(self, key: str, msg: str, alert_fn) -> None:
        lock = self._alert_locks.setdefault(key, asyncio.Lock())
        async with lock:
            now = time.time()
            if now - self._last_alert_ts.get(key, 0.0) < 1800.0:
                return
            try:
                await alert_fn(f"⚠️ Самодиагностика Славика:\n{msg}")
                self._last_alert_ts[key] = time.time()
            except Exception as e:
                log.debug("Owner DM health alert failed: %s", e)

    async def record_turn_trace(
        self,
        *,
        chat_id: int,
        user_id: int,
        trigger_msg_id: int,
        model: str,
        steps: list[dict[str, Any]],
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        total_ms: int,
        error: str = "",
        turn_id: str = "",
        trigger_kind: str = "direct",
        trigger_text: str = "",
        final_text: str = "",
        sent_msg_ids: Optional[list[int]] = None,
        recall_summary: Optional[dict[str, Any]] = None,
        decision_score: Optional[float] = None,
        reasoning_preview: str = "",
        suppressed_reason: str = "",
        llm_rounds: int = 0,
        tool_calls_count: int = 0,
        tool_errors_count: int = 0,
        duplicate_tool_calls: int = 0,
        reasoning_tokens: int = 0,
        recall_ms: int = 0,
        llm_ms: int = 0,
        tools_ms: int = 0,
        cost_usd: float = 0.0,
        cost_rub: float = 0.0,
        bot_version: str = "",
        flags: Optional[list[str]] = None,
        anomaly_score: int = 0,
        efficiency: Optional[dict[str, Any]] = None,
        phases: Optional[dict[str, Any]] = None,
    ) -> int:
        return await self.db.save_turn_trace(
            chat_id=chat_id,
            user_id=user_id,
            trigger_msg_id=trigger_msg_id,
            model=model,
            steps=steps,
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=completion_tokens,
            total_ms=total_ms,
            error=error,
            turn_id=turn_id,
            trigger_kind=trigger_kind,
            trigger_text=trigger_text,
            final_text=final_text,
            sent_msg_ids=sent_msg_ids,
            recall_summary=recall_summary,
            decision_score=decision_score,
            reasoning_preview=reasoning_preview,
            suppressed_reason=suppressed_reason,
            llm_rounds=llm_rounds,
            tool_calls_count=tool_calls_count,
            tool_errors_count=tool_errors_count,
            duplicate_tool_calls=duplicate_tool_calls,
            reasoning_tokens=reasoning_tokens,
            recall_ms=recall_ms,
            llm_ms=llm_ms,
            tools_ms=tools_ms,
            cost_usd=cost_usd,
            cost_rub=cost_rub,
            bot_version=bot_version,
            flags=flags,
            anomaly_score=anomaly_score,
            efficiency=efficiency,
            phases=phases,
        )

    def get_health_snapshot(self) -> dict[str, Any]:
        now = time.time()
        return {
            "status": "degraded" if self._consecutive_llm_errs >= 3 else "ok",
            "consecutive_llm_errors": self._consecutive_llm_errs,
            "llm_errors_1h": sum(1 for t in self._llm_errors_ts if now - t < 3600),
            "sandbox_errors_1h": sum(1 for t in self._sandbox_errors_ts if now - t < 3600),
            "safety_blocks_1h": sum(1 for t in self._safety_blocks_ts if now - t < 3600),
            "last_ok_ago_sec": int(now - self._last_ok_ts),
        }
