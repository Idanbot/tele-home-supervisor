"""Application-scoped container for mutable runtime caches and provider state."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .scheduled_cache import ScheduledCacheEntry


@dataclass
class RuntimeState:
    """Mutable in-memory runtime caches and provider overrides.

    Attached to ``BotState.runtime`` and bound to the active application so
    tests can reset or isolate runtime state without mutating module globals.
    """

    # Torrent provider runtime overrides & caches
    forced_provider: str | None = None
    disabled_providers: set[str] = field(default_factory=set)
    last_used_provider: str | None = None
    provider_failures: dict[str, str] = field(default_factory=dict)
    torrent_search_cache: OrderedDict[str, tuple[float, list[Any]]] = field(
        default_factory=OrderedDict
    )
    torrent_top_cache: OrderedDict[str, tuple[float, list[Any]]] = field(
        default_factory=OrderedDict
    )

    # Steam / ProtonDB search cache
    steam_search_cache: OrderedDict[str, tuple[float, list[Any]]] = field(
        default_factory=OrderedDict
    )

    # Reddit briefing candidate cache
    reddit_candidate_cache: dict[
        tuple[str, str], tuple[float, tuple[dict[str, Any], ...]]
    ] = field(default_factory=dict)

    # Scheduled feed cache & lock
    scheduled_cache: dict[str, ScheduledCacheEntry] = field(default_factory=dict)
    scheduled_cache_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def reset(self) -> None:
        """Clear all caches and reset runtime provider overrides."""
        self.forced_provider = None
        self.disabled_providers.clear()
        self.last_used_provider = None
        self.provider_failures.clear()
        self.torrent_search_cache.clear()
        self.torrent_top_cache.clear()
        self.steam_search_cache.clear()
        self.reddit_candidate_cache.clear()
        self.scheduled_cache.clear()
        self.scheduled_cache_lock = asyncio.Lock()


_ACTIVE_RUNTIME_STATE: RuntimeState = RuntimeState()


def get_runtime_state() -> RuntimeState:
    """Return the active application-scoped :class:`RuntimeState`."""
    return _ACTIVE_RUNTIME_STATE


def set_runtime_state(runtime_state: RuntimeState) -> None:
    """Bind *runtime_state* as the active :class:`RuntimeState`."""
    global _ACTIVE_RUNTIME_STATE
    _ACTIVE_RUNTIME_STATE = runtime_state


def reset_runtime_state() -> RuntimeState:
    """Replace the active runtime state with a fresh instance and return it."""
    global _ACTIVE_RUNTIME_STATE
    _ACTIVE_RUNTIME_STATE = RuntimeState()
    return _ACTIVE_RUNTIME_STATE
