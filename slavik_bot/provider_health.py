"""Per-client circuit breakers. All state transitions are synchronous on the client loop."""
from collections import deque
from dataclasses import dataclass, field
import statistics
import time


@dataclass
class _Circuit:
    until: float = 0
    opened_at: float = 0
    level: int = 0
    probing: bool = False
    text_only: int = 0
    consec_errors: int = 0


@dataclass
class _ModelEwma:
    err_rate: float = 0.0
    latency_ms: float = 0.0
    samples: int = 0
    updated_at: float = 0.0
    recent_ms: deque = field(default_factory=lambda: deque(maxlen=7))


class ProviderHealth:
    BACKOFF = (180, 600, 1800)

    def __init__(self):
        self._routes: dict[str, _Circuit] = {}
        self._model_ewma: dict[str, _ModelEwma] = {}
        self.google_busy: dict[int, int] = {}
        self.google_keys: dict[tuple[int, str], float] = {}

    def record_model_call(self, model: str, *, ok: bool, latency_ms: float = 0.0) -> None:
        """Track lightweight EWMA error rate & latency per model for fast adaptive routing."""
        key = str(model or "").strip().lower()
        if not key:
            return
        st = self._model_ewma.get(key)
        now = time.monotonic()
        alpha = 0.30
        if st is None or (now - st.updated_at) > 900.0:
            st = self._model_ewma[key] = _ModelEwma(
                err_rate=(0.0 if ok else 1.0),
                latency_ms=max(0.0, float(latency_ms or 0.0)),
                samples=1,
                updated_at=now,
            )
        else:
            st.err_rate = (1.0 - alpha) * st.err_rate + alpha * (0.0 if ok else 1.0)
            if latency_ms > 0:
                st.latency_ms = (1.0 - alpha) * st.latency_ms + alpha * float(latency_ms)
            st.samples += 1
            st.updated_at = now
        if latency_ms > 0:
            st.recent_ms.append(float(latency_ms))

    def typical_ms(self, model: str) -> float | None:
        """Median time of the last few calls. None when the route is new or was quiet for 15 minutes."""
        st = self._model_ewma.get(str(model or "").strip().lower())
        if st is None or not st.recent_ms or (time.monotonic() - st.updated_at) > 900.0:
            return None
        return statistics.median(st.recent_ms)

    def is_model_slow_or_flapping(self, model: str, *, max_err_rate: float = 0.45, max_latency_ms: float = 11000.0) -> bool:
        key = str(model or "").strip().lower()
        st = self._model_ewma.get(key)
        if st is None or (time.monotonic() - st.updated_at) > 600.0 or st.samples < 2:
            return False
        return st.err_rate >= max_err_rate or (st.latency_ms >= max_latency_ms and st.samples >= 3)

    def reset(self, route: str):
        self._routes.pop(route, None)

    def remaining(self, route: str) -> float:
        state = self._routes.get(route)
        if state is None:
            return 0.0
        return max(float(state.probing), state.until - time.monotonic())

    def acquire(self, route: str) -> bool:
        """At expiry allow exactly one caller until finish() releases the probe."""
        if self.remaining(route):
            return False
        state = self._routes.setdefault(route, _Circuit())
        state.probing = bool(state.until)
        return True

    def finish(self, route: str, status: int, detail: str = "", *, started_at: float = 0.0):
        state = self._routes.setdefault(route, _Circuit())
        now = time.monotonic()
        if started_at and state.opened_at and started_at < state.opened_at:
            return  # late response from a request started before the circuit opened
        if state.until > now:
            return  # late response from a sibling, or a repeated report
        probe, state.probing = state.probing, False
        muse = route in ("muse-chat", "muse/image")
        fish = route.startswith("fish:")
        text_only = muse and status == 502 and "text only" in detail.lower()
        state.text_only = state.text_only + 1 if text_only else 0
        hard_fail = (
            (route == "custom" and status == 402)
            or (muse and status == 503 and "no usable account" in detail.lower())
            or (muse and status in (0, 408, 502, 503, 504))
            or (fish and status in (0, 408, 500, 502, 503, 504))
        )
        if hard_fail:
            state.consec_errors += 1
            # Open immediately on 402/no-account/connect-timeout (status 0/408/504), or on 2nd consecutive 5xx/4xx
            if (
                (route == "custom" and status == 402)
                or (muse and status == 503 and "no usable account" in detail.lower())
                or status in (0, 408, 504)
                or state.consec_errors >= 2
            ):
                state.opened_at = now
                state.until = now + self.BACKOFF[state.level]
                state.level = min(state.level + 1, len(self.BACKOFF) - 1)
        elif (muse or fish) and status >= 400:
            state.consec_errors += 1
            if state.consec_errors >= 2:
                state.opened_at = now
                state.until = now + self.BACKOFF[state.level]
                state.level = min(state.level + 1, len(self.BACKOFF) - 1)
        elif state.text_only >= 2:
            state.opened_at = now
            state.until = now + 120
            state.text_only = 0
        elif 200 <= status < 300 or (route == "custom" and status == 403):
            self.reset(route)
        elif probe:
            state.opened_at = now
            state.until = now + 30

    @staticmethod
    def model_pause(status: int, body: str) -> int:
        if status == 403:
            low = (body or "").lower()
            if any(code in low for code in ("group_denied", "model_access_frozen", "permission_denied", "frozen", "disabled")):
                return 21600
            return 3600
        return 0

    def google_map_capacity(self, model: str, count: int) -> tuple[int, float]:
        """Free slots and retry delay. Recheck on each physical request, including rotations."""
        if not count:
            return 0, 300.0
        now = time.monotonic()
        minimum = 3 if count >= 6 else (count + 1) // 2
        waits = sorted(max(30.0 if self.google_busy.get(i) else 0.0,
                           self.google_keys.get((i, model), 0) - now) for i in range(count))
        return waits.count(0.0), waits[minimum - 1]
