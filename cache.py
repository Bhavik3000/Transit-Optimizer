"""A tiny in-process TTL cache for upstream API calls.

Many students share the same handful of stops, so caching departures for a few
seconds turns N user refreshes into one Transitland call. In a multi-instance
deployment this would move to Redis; the interface stays the same.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable


class TTLCache:
    def __init__(self, ttl_seconds: float, max_items: int = 2048):
        self.ttl = ttl_seconds
        self.max_items = max_items
        self._data: dict[Any, tuple[float, Any]] = {}
        self._locks: dict[Any, asyncio.Lock] = {}

    def get(self, key: Any) -> Any | None:
        hit = self._data.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        return None

    def set(self, key: Any, value: Any) -> None:
        if len(self._data) >= self.max_items:
            # Drop the entry closest to expiry; cheap and good enough.
            oldest = min(self._data, key=lambda k: self._data[k][0])
            self._data.pop(oldest, None)
        self._data[key] = (time.monotonic() + self.ttl, value)

    async def get_or_fetch(self, key: Any, fetch: Callable[[], Awaitable[Any]]) -> Any:
        cached = self.get(key)
        if cached is not None:
            return cached
        # One upstream request per key at a time (no thundering herd).
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self.get(key)
            if cached is not None:
                return cached
            value = await fetch()
            self.set(key, value)
            return value

    def clear(self) -> None:
        self._data.clear()
