"""Per-provider automatic circuit breaker (process-local).

A provider trips OPEN after `failure_threshold` consecutive failures, or at once on a spread breach, and stays open
for `cooldown_seconds`; then one trial call is let through (half-open): success closes it, failure re-opens it.
"""

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic


@dataclass
class _State:
    failures: int = 0
    opened_at: float | None = None


class CircuitBreaker:
    def __init__(
        self, *, failure_threshold: int, cooldown_seconds: float, clock: Callable[[], float] | None = None
    ) -> None:
        if failure_threshold < 1 or cooldown_seconds <= 0:
            raise ValueError("failure_threshold must be >= 1 and cooldown_seconds > 0")
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock or monotonic
        self._states: dict[str, _State] = {}

    def _state(self, name: str) -> _State:
        return self._states.setdefault(name, _State())

    def is_open(self, name: str) -> bool:
        state = self._state(name)
        if state.opened_at is None:
            return False
        return self._clock() - state.opened_at < self.cooldown_seconds

    def record_success(self, name: str) -> None:
        self._states[name] = _State()

    def record_failure(self, name: str) -> None:
        state = self._state(name)
        state.failures += 1
        if state.failures >= self.failure_threshold or state.opened_at is not None:
            state.opened_at = self._clock()

    def trip(self, name: str) -> None:
        state = self._state(name)
        state.failures = max(state.failures, self.failure_threshold)
        state.opened_at = self._clock()

    def failures(self, name: str) -> int:
        return self._state(name).failures
