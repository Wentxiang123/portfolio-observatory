"""Thread-safe in-memory TTL cache for market chart & snapshot responses.

Guarantees:
- Good cached data is never overwritten by failed upstream fetches.
- Supports returning stale cached data with explicit `degraded=True` on upstream outages.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any


@dataclass
class _CacheEntry:
    value: dict[str, Any]
    stored_at: float
    ttl: float


class MarketCache:
    def __init__(self, max_entries: int = 256) -> None:
        self._lock = threading.Lock()
        self._store: dict[tuple[str, ...], _CacheEntry] = {}
        self._max_entries = max_entries

    def get_fresh(self, key: tuple[str, ...]) -> dict[str, Any] | None:
        now_ts = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            if now_ts - entry.stored_at <= entry.ttl:
                return entry.value
            return None

    def get_stale(self, key: tuple[str, ...]) -> dict[str, Any] | None:
        with self._lock:
            entry = self._store.get(key)
            return entry.value if entry is not None else None

    def put(self, key: tuple[str, ...], value: dict[str, Any], ttl: float) -> None:
        now_ts = time.monotonic()
        with self._lock:
            if len(self._store) >= self._max_entries and key not in self._store:
                oldest_key = min(self._store, key=lambda k: self._store[k].stored_at)
                self._store.pop(oldest_key, None)
            self._store[key] = _CacheEntry(value=value, stored_at=now_ts, ttl=ttl)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


chart_cache = MarketCache(max_entries=256)
snapshot_cache = MarketCache(max_entries=256)
