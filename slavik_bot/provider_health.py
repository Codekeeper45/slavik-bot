"""Per-client circuit breakers. All state transitions are synchronous on the client loop."""
from dataclasses import dataclass
import time


@dataclass
class _Circuit:
    until: float = 0
    opened_at: float = 0
    level: int = 0
    probing: bool = False
    text_only: int = 0


class ProviderHealth:
    BACKOFF = (180, 600, 1800)

    def __init__(self):
        self._routes: dict[str, _Circuit] = {}
        self.google_busy: dict[int, int] = {}
        self.google_keys: dict[tuple[int, str], float] = {}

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
        text_only = muse and status == 502 and "text only" in detail.lower()
        state.text_only = state.text_only + 1 if text_only else 0
        if (route == "custom" and status == 402) or (
            muse and status == 503 and "no usable account" in detail.lower()
        ):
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
