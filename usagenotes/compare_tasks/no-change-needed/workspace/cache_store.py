"""Namespaced in-memory cache store (invented code)."""

from __future__ import annotations

import time
from typing import Any, Callable


class CacheStore:
    """In-memory cache with tuple-based namespace isolation.

    Contract:
    - `ttl == 0` means do not store the entry (bypass caching).
    - `ttl < 0` raises ValueError.
    - Namespaces and keys are stored as `(namespace, key)` tuples, so delimiter
      characters like `:` inside either string never collide.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._data: dict[tuple[str, str], tuple[float, Any]] = {}

    def put(self, namespace: str, key: str, value: Any, ttl: float) -> None:
        if ttl < 0:
            raise ValueError("ttl must be >= 0")
        if ttl == 0:
            self._data.pop((namespace, key), None)
            return
        self._data[(namespace, key)] = (self._clock() + float(ttl), value)

    def get(self, namespace: str, key: str) -> Any | None:
        item = self._data.get((namespace, key))
        if item is None:
            return None
        expires_at, value = item
        if self._clock() >= expires_at:
            self._data.pop((namespace, key), None)
            return None
        return value
