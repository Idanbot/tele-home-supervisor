"""In-memory caches, magnet cache, debug recorder, and command metrics store."""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from typing import Any

from ... import services
from ..cache import CacheEntry, LogCacheEntry
from ..debug import DebugEntry, DebugRecorder
from ..magnet import MagnetEntry
from ..metrics import CommandMetrics
from ..tmdb_cache import TmdbCacheEntry

MAX_LATENCY_SAMPLES = 200
_MAGNET_CACHE_TTL_S = 30 * 60
_MAGNET_CACHE_MAX = 200
_LOG_CACHE_TTL_S = 5 * 60
_DEBUG_TTL_S = 60 * 60
_DEBUG_MAX_PER_CMD = 50
_TMDB_CACHE_TTL_S = 15 * 60
_TMDB_CACHE_MAX = 200
_PROTONDB_CACHE_TTL_S = 15 * 60
_PROTONDB_CACHE_MAX = 100


def _normalize(items: set[str]) -> set[str]:
    """Normalize a set of strings by trimming whitespace and removing empty values."""
    return {i.strip() for i in items if i and i.strip()}


class CacheStoreMixin:
    """Container/torrent/log/debug/TMDB/ProtonDB/magnet caches and command metrics."""

    cache_ttl_s: float
    caches: dict[str, CacheEntry]
    command_metrics: dict[str, CommandMetrics]
    magnet_cache: OrderedDict[str, tuple[float, MagnetEntry]]
    log_cache: dict[str, LogCacheEntry]
    debug_cache: dict[str, list[DebugEntry]]
    tmdb_cache: OrderedDict[str, TmdbCacheEntry]
    protondb_cache: OrderedDict[str, tuple[float, Sequence[Mapping[str, Any]]]]
    _debug_recorder: DebugRecorder | None
    _dirty_magnet_keys: set[str]
    _removed_magnet_keys: set[str]

    def save_magnets(self, force: bool = False) -> None: ...  # pragma: no cover

    async def refresh_containers(self) -> set[str]:
        """Refresh the cache of Docker container names."""
        names = _normalize(await services.container_names())
        self.caches["containers"] = CacheEntry(updated_at=time.monotonic(), items=names)
        return set(names)

    async def refresh_torrents(self) -> set[str]:
        """Refresh the cache of torrent names."""
        names = _normalize(await services.torrent_names())
        self.caches["torrents"] = CacheEntry(updated_at=time.monotonic(), items=names)
        return set(names)

    async def maybe_refresh(self, key: str) -> set[str]:
        entry = self.caches.get(key)
        if entry and (time.monotonic() - entry.updated_at) < self.cache_ttl_s:
            return set(entry.items)
        if key == "containers":
            return await self.refresh_containers()
        if key == "torrents":
            return await self.refresh_torrents()
        return set()

    def get_cached(self, key: str) -> set[str]:
        entry = self.caches.get(key)
        return set(entry.items) if entry else set()

    def suggest(self, key: str, query: str | None = None, limit: int = 5) -> list[str]:
        """Get suggestions from cached items based on a query string."""
        items = list(self.get_cached(key))
        if not items:
            return []
        q = (query or "").strip().lower()
        if q:
            starts = [x for x in items if x.lower().startswith(q)]
            contains = [x for x in items if q in x.lower() and x not in starts]
            ranked = starts + contains
        else:
            ranked = sorted(items)
        return ranked[: max(0, limit)]

    def get_log_cache(self, container: str) -> list[str] | None:
        entry = self.log_cache.get(container)
        if not entry:
            return None
        if (time.monotonic() - entry.updated_at) > _LOG_CACHE_TTL_S:
            self.log_cache.pop(container, None)
            return None
        return entry.lines

    def set_log_cache(self, container: str, lines: list[str]) -> None:
        self.log_cache[container] = LogCacheEntry(
            updated_at=time.monotonic(), lines=lines
        )

    def _prune_debug(self, command: str) -> None:
        entries = self.debug_cache.get(command, [])
        if not entries:
            return
        cutoff = time.time() - _DEBUG_TTL_S
        kept = [entry for entry in entries if entry.timestamp >= cutoff]
        if kept:
            self.debug_cache[command] = kept[-_DEBUG_MAX_PER_CMD:]
        else:
            self.debug_cache.pop(command, None)

    def add_debug(self, command: str, message: str, details: str | None = None) -> None:
        if not command:
            return
        self._prune_debug(command)
        entry = DebugEntry(timestamp=time.time(), message=message, details=details)
        self.debug_cache.setdefault(command, []).append(entry)
        self.debug_cache[command] = self.debug_cache[command][-_DEBUG_MAX_PER_CMD:]

    def get_debug(self, command: str | None = None) -> dict[str, list[DebugEntry]]:
        if command:
            self._prune_debug(command)
            entries = list(self.debug_cache.get(command, []))
            return {command: entries} if entries else {}
        for key in list(self.debug_cache.keys()):
            self._prune_debug(key)
        return {
            key: list(entries) for key, entries in self.debug_cache.items() if entries
        }

    def debug_recorder(self) -> DebugRecorder:
        if self._debug_recorder is None:
            self._debug_recorder = DebugRecorder(self)  # type: ignore[arg-type]
        return self._debug_recorder

    def store_tmdb_results(
        self,
        key: str,
        kind: str,
        query: str | None,
        page: int,
        total_pages: int,
        items: list[dict[str, object]],
    ) -> None:
        entry = TmdbCacheEntry(
            updated_at=time.monotonic(),
            kind=kind,
            query=query,
            page=page,
            total_pages=total_pages,
            items=items,
        )
        self.tmdb_cache[key] = entry
        self._prune_tmdb_cache()

    def get_tmdb_results(self, key: str) -> TmdbCacheEntry | None:
        entry = self.tmdb_cache.get(key)
        if not entry:
            return None
        if (time.monotonic() - entry.updated_at) > _TMDB_CACHE_TTL_S:
            self.tmdb_cache.pop(key, None)
            return None
        return entry

    def new_tmdb_key(self) -> str:
        return secrets.token_urlsafe(8)

    def _prune_tmdb_cache(self) -> None:
        if not self.tmdb_cache:
            return
        now = time.monotonic()
        stale_keys = [
            key
            for key, entry in self.tmdb_cache.items()
            if (now - entry.updated_at) > _TMDB_CACHE_TTL_S
        ]
        for key in stale_keys:
            self.tmdb_cache.pop(key, None)
        while len(self.tmdb_cache) > _TMDB_CACHE_MAX:
            self.tmdb_cache.popitem(last=False)

    def new_protondb_key(self) -> str:
        return secrets.token_urlsafe(8)

    def store_protondb_results(
        self, key: str, games: Sequence[Mapping[str, Any]]
    ) -> None:
        self.protondb_cache[key] = (time.monotonic(), games)
        self._prune_protondb_cache()

    def get_protondb_results(self, key: str) -> Sequence[Mapping[str, Any]] | None:
        entry = self.protondb_cache.get(key)
        if not entry:
            return None
        ts, games = entry
        if (time.monotonic() - ts) > _PROTONDB_CACHE_TTL_S:
            self.protondb_cache.pop(key, None)
            return None
        return games

    def _prune_protondb_cache(self) -> None:
        if not self.protondb_cache:
            return
        now = time.monotonic()
        stale_keys = [
            key
            for key, (ts, _) in self.protondb_cache.items()
            if (now - ts) > _PROTONDB_CACHE_TTL_S
        ]
        for key in stale_keys:
            self.protondb_cache.pop(key, None)
        while len(self.protondb_cache) > _PROTONDB_CACHE_MAX:
            self.protondb_cache.popitem(last=False)

    def metrics_for(self, name: str) -> CommandMetrics:
        return self.command_metrics.setdefault(name, CommandMetrics())

    def record_command(
        self, name: str, latency_s: float, ok: bool, error_msg: str | None
    ) -> None:
        metrics = self.metrics_for(name)
        metrics.count += 1
        metrics.last_run_ts = time.time()
        if ok:
            metrics.success += 1
        else:
            metrics.error += 1
            metrics.last_error = error_msg
        metrics.total_latency_s += latency_s
        metrics.max_latency_s = max(metrics.max_latency_s, latency_s)
        metrics.latencies_s.append(latency_s)
        if len(metrics.latencies_s) > MAX_LATENCY_SAMPLES:
            metrics.latencies_s.pop(0)

    def record_rate_limited(self, name: str) -> None:
        metrics = self.metrics_for(name)
        metrics.rate_limited += 1

    def store_magnet(
        self, name: str, magnet: str, seeders: int = 0, leechers: int = 0
    ) -> str:
        key = secrets.token_urlsafe(8)
        entry = MagnetEntry(
            name=name, magnet=magnet, seeders=seeders, leechers=leechers
        )
        self.magnet_cache[key] = (time.time(), entry)
        self._dirty_magnet_keys.add(key)
        self._removed_magnet_keys.discard(key)
        self._prune_magnets()
        self.save_magnets()
        return key

    def get_magnet(self, key: str) -> MagnetEntry | None:
        self._prune_magnets()
        entry = self.magnet_cache.get(key)
        if not entry:
            return None
        ts, magnet_entry = entry
        if (time.time() - ts) > _MAGNET_CACHE_TTL_S:
            self.magnet_cache.pop(key, None)
            self._dirty_magnet_keys.discard(key)
            self._removed_magnet_keys.add(key)
            self.save_magnets()
            return None
        return magnet_entry

    def _prune_magnets(self) -> None:
        if not self.magnet_cache:
            return
        now = time.time()
        stale_keys = [
            key
            for key, val in self.magnet_cache.items()
            if (now - val[0]) > _MAGNET_CACHE_TTL_S
        ]
        for key in stale_keys:
            self.magnet_cache.pop(key, None)
            self._dirty_magnet_keys.discard(key)
            self._removed_magnet_keys.add(key)
        while len(self.magnet_cache) > _MAGNET_CACHE_MAX:
            evicted_key, _ = self.magnet_cache.popitem(last=False)
            self._dirty_magnet_keys.discard(evicted_key)
            self._removed_magnet_keys.add(evicted_key)
