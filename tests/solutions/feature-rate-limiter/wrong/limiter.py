"""Simple per-tenant rate limiter stub (invented code)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: float
    remaining: int


class TenantRateLimiter:
    """Allows up to `max_requests` per tenant inside `window_seconds`."""

    def __init__(
        self,
        max_requests: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_requests <= 0:
            raise ValueError("max_requests must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.max_requests = max_requests
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._events: dict[str, list[float]] = {}

    def check(self, tenant_id: str, now: float | None = None) -> Decision:
        """Check and record one request for `tenant_id`."""
        ts = self._clock() if now is None else float(now)
        seen = [t for t in self._events.get(tenant_id, []) if ts - t <= self.window_seconds]
        self._events[tenant_id] = seen
        if len(seen) >= self.max_requests:
            return Decision(False, max(0.0, min(seen) + self.window_seconds - ts), 0)
        seen.append(ts)
        return Decision(True, 0.0, self.max_requests - len(seen))
