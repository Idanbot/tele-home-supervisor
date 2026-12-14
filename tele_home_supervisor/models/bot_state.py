"""Bot runtime state (caches, subscriptions, background tasks)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .. import config, services
from . import persistence
from .alerts import AlertRule, AlertState
from .audit import AuditEntry
from .auth import AuthGrantRecord
from .cache import CacheEntry, LogCacheEntry
from .debug import DebugEntry, DebugRecorder
from .magnet import MagnetEntry
from .metrics import CommandMetrics
from .network_inventory import NetworkDeviceScan, NetworkInventoryScanSummary
from .reddit_settings import (
    REDDIT_GROUPS,
    REDDIT_MODES,
    RedditBriefingSettings,
    normalize_subreddit,
)
from .release_watch import VIDEO_QUALITIES, WATCH_KINDS, ReleaseWatch
from .runtime_state import RuntimeState, set_runtime_state
from .tmdb_cache import TmdbCacheEntry

logger = logging.getLogger(__name__)

BOT_STATE_KEY = "state"

MAX_LATENCY_SAMPLES = 200
_MAGNET_CACHE_TTL_S = 30 * 60
_MAGNET_CACHE_MAX = 200
_LOG_CACHE_TTL_S = 5 * 60
_DEBUG_TTL_S = 60 * 60


@dataclass
class CFRunRecord:
    action: str
    timestamp: str
    neurons_used: int
    total_used_after: int

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "timestamp": self.timestamp,
            "neurons_used": self.neurons_used,
            "total_used_after": self.total_used_after,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CFRunRecord:
        return cls(
            action=str(data.get("action", "Unknown")),
            timestamp=str(data.get("timestamp", "")),
            neurons_used=int(data.get("neurons_used", 0)),
            total_used_after=int(data.get("total_used_after", 0)),
        )


_DEBUG_MAX_PER_CMD = 50
_TMDB_CACHE_TTL_S = 15 * 60
_TMDB_CACHE_MAX = 200
_PROTONDB_CACHE_TTL_S = 15 * 60
_PROTONDB_CACHE_MAX = 100
_AUDIT_MAX_PER_CHAT = 200


def _normalize(items: set[str]) -> set[str]:
    """Normalize a set of strings by trimming whitespace and removing empty values."""
    return {i.strip() for i in items if i and i.strip()}


@dataclass
class BotState:
    """Runtime state for the bot including caches, subscriptions, and background tasks."""

    cache_ttl_s: float = 60.0
    caches: dict[str, CacheEntry] = field(default_factory=dict)

    torrent_completion_subscribers: set[int] = field(default_factory=set)
    tasks: dict[str, object] = field(default_factory=dict)

    # Scheduled notifications mute state (chat_id -> muted)
    gameoffers_muted: set[int] = field(default_factory=set)
    hackernews_muted: set[int] = field(default_factory=set)

    # Intel Briefing module settings (chat_id -> set of disabled module IDs)
    disabled_intel_modules: dict[int, set[str]] = field(default_factory=dict)
    intel_fire_time: dict[int, tuple[int, int]] = field(default_factory=dict)
    intel_tts_announcer: set[int] = field(default_factory=set)
    disabled_tts_sections: dict[int, set[str]] = field(default_factory=dict)
    cf_run_logs: list[CFRunRecord] = field(default_factory=list)
    cf_model_preferences: dict[int, dict[str, str]] = field(default_factory=dict)
    cf_voice_preferences: dict[int, str] = field(default_factory=dict)
    reddit_briefing_settings: dict[int, RedditBriefingSettings] = field(
        default_factory=dict
    )

    # Persisted one-shot release availability watches
    release_watches: list[ReleaseWatch] = field(default_factory=list)

    # Alerts (per-chat)
    alerts_enabled: set[int] = field(default_factory=set)
    alert_rules: dict[str, AlertRule] = field(default_factory=dict)
    alert_states: dict[str, AlertState] = field(default_factory=dict)
    alert_torrent_seen: dict[str, bool] = field(default_factory=dict)

    # Fast in-memory auth lookup (user_id -> wall-clock expiry timestamp via time.time())
    auth_grants: dict[int, float] = field(default_factory=dict)
    # Structured persisted auth records keyed by user ID.
    auth_records: dict[int, AuthGrantRecord] = field(default_factory=dict)
    # Persisted block list managed by the owner.
    blocked_ids: set[int] = field(default_factory=set)
    # Failed /auth counters and cooldowns.
    auth_failures: dict[int, int] = field(default_factory=dict)
    auth_backoff_level: dict[int, int] = field(default_factory=dict)
    auth_cooldowns: dict[int, float] = field(default_factory=dict)

    command_metrics: dict[str, CommandMetrics] = field(default_factory=dict)

    magnet_cache: OrderedDict[str, tuple[float, MagnetEntry]] = field(
        default_factory=OrderedDict
    )
    log_cache: dict[str, LogCacheEntry] = field(default_factory=dict)
    debug_cache: dict[str, list[DebugEntry]] = field(default_factory=dict)
    tmdb_cache: OrderedDict[str, TmdbCacheEntry] = field(default_factory=OrderedDict)
    protondb_cache: OrderedDict[str, tuple[float, Sequence[Mapping[str, Any]]]] = field(
        default_factory=OrderedDict
    )
    audit_log: dict[int, deque[AuditEntry]] = field(default_factory=dict)

    # Media message tracking for auto-delete [(chat_id, message_id, timestamp)]
    media_messages: list[list] = field(default_factory=list)

    # Persisted reminders [(id, chat_id, text, target_time)]
    reminders: list[dict] = field(default_factory=list)

    network_inventory: dict[str, list[NetworkDeviceScan]] = field(default_factory=dict)
    network_inventory_last_summary: NetworkInventoryScanSummary | None = None

    # In-memory rate limiting (chat_id, command_name) -> timestamp
    _last_command_ts: dict[tuple[int, str], float] = field(
        default_factory=dict, init=False, repr=False
    )
    _last_unauthorized_notice_ts: dict[tuple[int | None, int | None], float] = field(
        default_factory=dict, init=False, repr=False
    )

    # Persistence of last run times for scheduled tasks
    last_game_offers_run: float = 0.0
    last_intel_briefing_run: float = 0.0
    last_intel_briefing_runs: dict[int, float] = field(default_factory=dict)
    last_release_watch_run: float = 0.0

    # Heartbeat for container health checks
    last_heartbeat: float = field(default_factory=time.time)

    # Application-scoped runtime caches and provider overrides
    runtime: RuntimeState = field(default_factory=RuntimeState, repr=False)

    _state_file: Path = field(
        default_factory=lambda: config.get_data_dir() / "bot_state.json"
    )
    _audit_file: Path = field(
        default_factory=lambda: config.get_data_dir() / "audit_log.json"
    )
    _magnet_file: Path = field(
        default_factory=lambda: config.get_data_dir() / "magnet_cache.json"
    )
    _network_inventory_file: Path = field(
        default_factory=lambda: config.get_data_dir() / "network_inventory.json"
    )
    _database_file: Path = field(
        default_factory=lambda: config.get_data_dir() / "tele_home_supervisor.sqlite3"
    )
    _debug_recorder: DebugRecorder | None = field(default=None, init=False, repr=False)
    _state_loaded: bool = field(default=False, init=False, repr=False)
    _last_save: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _dirty_audit_entries: list[AuditEntry] = field(
        default_factory=list, init=False, repr=False
    )
    _cleared_audit_chats: set[int] = field(default_factory=set, init=False, repr=False)
    _dirty_magnet_keys: set[str] = field(default_factory=set, init=False, repr=False)
    _removed_magnet_keys: set[str] = field(default_factory=set, init=False, repr=False)
    _dirty_network_devices: list[NetworkDeviceScan] = field(
        default_factory=list, init=False, repr=False
    )
    _network_retention_params: tuple[float, int] | None = field(
        default=None, init=False, repr=False
    )
    _pending_io_futures: set[asyncio.Future[Any]] = field(
        default_factory=set, init=False, repr=False
    )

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
            self._debug_recorder = DebugRecorder(self)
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

    def set_torrent_completion_subscription(
        self, chat_id: int, enable: bool | None
    ) -> bool:
        if enable is None:
            enable = chat_id not in self.torrent_completion_subscribers
        if enable:
            self.torrent_completion_subscribers.add(chat_id)
        else:
            self.torrent_completion_subscribers.discard(chat_id)
        self.save()
        return enable

    def torrent_completion_enabled(self, chat_id: int) -> bool:
        return chat_id in self.torrent_completion_subscribers

    def alerts_enabled_for(self, chat_id: int) -> bool:
        return chat_id in self.alerts_enabled

    def set_alerts_enabled(self, chat_id: int, enable: bool | None) -> bool:
        if enable is None:
            enable = chat_id not in self.alerts_enabled
        if enable:
            self.alerts_enabled.add(chat_id)
            self.reset_alert_states(chat_id)
            self.alert_torrent_seen = {}
        else:
            self.alerts_enabled.discard(chat_id)
            self.reset_alert_states(chat_id, cleared_at=time.time())
        self.save()
        return enable

    def alert_rules_for_chat(self, chat_id: int) -> list[AlertRule]:
        return sorted(
            [rule for rule in self.alert_rules.values() if rule.chat_id == chat_id],
            key=lambda r: (r.metric, r.id),
        )

    def get_alert_rule(self, rule_id: str) -> AlertRule | None:
        return self.alert_rules.get(rule_id)

    def add_alert_rule(
        self,
        chat_id: int,
        metric: str,
        operator: str,
        threshold: object,
        duration_s: int,
        enabled: bool = True,
    ) -> AlertRule:
        rule_id = secrets.token_hex(3)
        while rule_id in self.alert_rules:
            rule_id = secrets.token_hex(3)
        rule = AlertRule(
            id=rule_id,
            chat_id=chat_id,
            metric=metric,
            operator=operator,
            threshold=threshold,
            duration_s=duration_s,
            enabled=enabled,
        )
        self.alert_rules[rule_id] = rule
        self.alert_states.setdefault(rule_id, AlertState())
        self.save()
        return rule

    def update_alert_rule(
        self,
        rule_id: str,
        metric: str,
        operator: str,
        threshold: object,
        duration_s: int,
        enabled: bool | None = None,
    ) -> AlertRule | None:
        rule = self.alert_rules.get(rule_id)
        if not rule:
            return None
        rule.metric = metric
        rule.operator = operator
        rule.threshold = threshold
        rule.duration_s = duration_s
        if enabled is not None:
            rule.enabled = enabled
        state = self.alert_states.setdefault(rule_id, AlertState())
        state.active_since = None
        self.save()
        return rule

    def remove_alert_rule(self, chat_id: int, rule_id: str) -> bool:
        rule = self.alert_rules.get(rule_id)
        if not rule or rule.chat_id != chat_id:
            return False
        self.alert_rules.pop(rule_id, None)
        self.alert_states.pop(rule_id, None)
        self.save()
        return True

    def toggle_alert_rule(self, chat_id: int, rule_id: str) -> bool | None:
        rule = self.alert_rules.get(rule_id)
        if not rule or rule.chat_id != chat_id:
            return None
        rule.enabled = not rule.enabled
        state = self.alert_states.setdefault(rule_id, AlertState())
        state.active_since = None
        if not rule.enabled:
            state.last_cleared_at = time.time()
        self.save()
        return rule.enabled

    def alert_state_for(self, rule_id: str) -> AlertState:
        return self.alert_states.setdefault(rule_id, AlertState())

    def reset_alert_states(self, chat_id: int, cleared_at: float | None = None) -> None:
        for rule in self.alert_rules_for_chat(chat_id):
            state = self.alert_states.setdefault(rule.id, AlertState())
            state.active_since = None
            if cleared_at is not None:
                state.last_cleared_at = cleared_at

    def record_audit_entry(self, entry: AuditEntry) -> None:
        queue = self.audit_log.setdefault(
            entry.chat_id, deque(maxlen=_AUDIT_MAX_PER_CHAT)
        )
        queue.append(entry)
        self._cleared_audit_chats.discard(entry.chat_id)
        self._dirty_audit_entries.append(entry)
        self.save_audit()

    def get_audit_entries(self, chat_id: int, limit: int) -> list[AuditEntry]:
        queue = self.audit_log.get(chat_id)
        if not queue:
            return []
        items = list(queue)
        return items[-limit:]

    def clear_audit_entries(self, chat_id: int) -> None:
        self.audit_log.pop(chat_id, None)
        self._dirty_audit_entries = [
            entry for entry in self._dirty_audit_entries if entry.chat_id != chat_id
        ]
        self._cleared_audit_chats.add(chat_id)
        self.save_audit(force=True)

    def toggle_gameoffers_mute(self, chat_id: int) -> bool:
        """Toggle combined Game Offers notifications. Returns True if now muted."""
        if chat_id in self.gameoffers_muted:
            self.gameoffers_muted.discard(chat_id)
            self.save()
            return False
        self.gameoffers_muted.add(chat_id)
        self.save()
        return True

    def is_gameoffers_muted(self, chat_id: int) -> bool:
        return chat_id in self.gameoffers_muted

    def toggle_hackernews_mute(self, chat_id: int) -> bool:
        """Toggle Hacker News notifications. Returns True if now muted."""
        if chat_id in self.hackernews_muted:
            self.hackernews_muted.discard(chat_id)
            self.save()
            return False
        self.hackernews_muted.add(chat_id)
        self.save()
        return True

    def is_hackernews_muted(self, chat_id: int) -> bool:
        return chat_id in self.hackernews_muted

    def get_intel_fire_time(self, chat_id: int) -> tuple[int, int]:
        """Get (hour, minute) fire time for chat, defaulting to (8, 0)."""
        return self.intel_fire_time.get(chat_id, (8, 0))

    def set_intel_fire_time(self, chat_id: int, hour: int, minute: int) -> None:
        """Set (hour, minute) fire time for chat."""
        self.intel_fire_time[chat_id] = (hour % 24, minute % 60)
        self.save()

    def get_last_intel_briefing_run(self, chat_id: int) -> float:
        """Get the last scheduled briefing time for a chat."""
        if chat_id in self.last_intel_briefing_runs:
            return self.last_intel_briefing_runs[chat_id]
        if self.last_intel_briefing_runs:
            return 0.0
        return self.last_intel_briefing_run

    def mark_intel_briefing_run(self, chat_id: int, timestamp: float) -> None:
        """Persist a successful scheduled briefing delivery for a chat."""
        self.last_intel_briefing_runs[chat_id] = timestamp
        self.last_intel_briefing_run = max(self.last_intel_briefing_run, timestamp)
        self.save()

    def is_tts_announcer_enabled(self, chat_id: int) -> bool:
        """Check if TTS announcer is enabled for chat."""
        return chat_id in self.intel_tts_announcer

    def toggle_tts_announcer(self, chat_id: int) -> bool:
        """Toggle TTS announcer for chat. Returns True if enabled."""
        if chat_id in self.intel_tts_announcer:
            self.intel_tts_announcer.discard(chat_id)
            self.save()
            return False
        self.intel_tts_announcer.add(chat_id)
        self.save()
        return True

    def get_disabled_tts_sections(self, chat_id: int) -> set[str]:
        """Get set of disabled TTS section IDs for chat."""
        return self.disabled_tts_sections.get(chat_id, set())

    def is_tts_section_enabled(self, chat_id: int, section_id: str) -> bool:
        """Check if a specific TTS section is enabled for chat."""
        return section_id not in self.disabled_tts_sections.get(chat_id, set())

    def toggle_tts_section(self, chat_id: int, section_id: str) -> bool:
        """Toggle a TTS section for chat. Returns True if enabled."""
        disabled = self.disabled_tts_sections.setdefault(chat_id, set())
        if section_id in disabled:
            disabled.remove(section_id)
            self.save()
            return True
        disabled.add(section_id)
        self.save()
        return False

    def add_cf_run_log(
        self, action: str, neurons_used: int, total_used_after: int
    ) -> None:
        """Log a Cloudflare Workers AI execution with date, time, action, and neurons used."""
        now_str = datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d %H:%M:%S")
        record = CFRunRecord(
            action=action,
            timestamp=now_str,
            neurons_used=neurons_used,
            total_used_after=total_used_after,
        )
        self.cf_run_logs.append(record)
        if len(self.cf_run_logs) > 50:
            self.cf_run_logs = self.cf_run_logs[-50:]
        self.save()

    def get_cf_model(self, chat_id: int, kind: str) -> str:
        defaults = {"speech": "premium", "image": "fast"}
        return self.cf_model_preferences.get(chat_id, {}).get(kind, defaults[kind])

    def set_cf_model(self, chat_id: int, kind: str, alias: str) -> None:
        if kind not in {"speech", "image"}:
            raise ValueError("Unknown Cloudflare model kind")
        self.cf_model_preferences.setdefault(chat_id, {})[kind] = alias
        self.save(force=True)

    def get_cf_voice(self, chat_id: int) -> str:
        return self.cf_voice_preferences.get(chat_id, "luna")

    def set_cf_voice(self, chat_id: int, alias: str) -> None:
        self.cf_voice_preferences[chat_id] = alias
        self.save(force=True)

    def set_cf_voice_preset(self, chat_id: int, alias: str, model_alias: str) -> None:
        self.cf_voice_preferences[chat_id] = alias
        self.cf_model_preferences.setdefault(chat_id, {})["speech"] = model_alias
        self.save(force=True)

    def get_recent_cf_run_logs(self, limit: int = 5) -> list[CFRunRecord]:
        """Get recent Cloudflare run records (default: last 5)."""
        return self.cf_run_logs[-limit:]

    def get_cf_command_averages(self, limit: int = 5) -> dict[str, tuple[float, int]]:
        """Calculate average neurons used over the last N runs per action command."""
        by_action: dict[str, list[int]] = {}
        for record in self.cf_run_logs:
            by_action.setdefault(record.action, []).append(record.neurons_used)

        results: dict[str, tuple[float, int]] = {}
        for action, neurons_list in by_action.items():
            recent_samples = neurons_list[-limit:]
            if recent_samples:
                avg = sum(recent_samples) / len(recent_samples)
                results[action] = (avg, len(recent_samples))
        return results

    def grant_auth(
        self,
        user_id: int,
        expiry: float,
        *,
        granted_at: float | None = None,
        username: str | None = None,
        user_name: str | None = None,
    ) -> bool:
        """Grant auth to a user until expiry time (wall-clock via time.time()).

        Returns ``True`` if the updated auth grant was persisted to disk.
        """
        start = granted_at if granted_at is not None else time.time()
        existing = self.auth_records.get(user_id)
        self.auth_grants[user_id] = expiry
        self.auth_records[user_id] = AuthGrantRecord(
            user_id=user_id,
            granted_at=start,
            expires_at=expiry,
            username=username
            if username is not None
            else getattr(existing, "username", None),
            user_name=user_name
            if user_name is not None
            else getattr(existing, "user_name", None),
        )
        self.clear_auth_failures(user_id, save=False)
        return self.save(force=True)

    def revoke_auth(self, user_id: int) -> None:
        """Revoke auth for a user."""
        removed_expiry = self.auth_grants.pop(user_id, None)
        removed_record = self.auth_records.pop(user_id, None)
        if removed_expiry is not None or removed_record is not None:
            self.save()

    def record_failed_auth(
        self,
        user_id: int,
        *,
        now: float | None = None,
        max_failures: int = 5,
        base_cooldown_s: float = 3600.0,
    ) -> tuple[int, float | None]:
        """Track a failed /auth attempt and return (attempts, cooldown_until)."""
        current = now if now is not None else time.time()
        cooldown_until = self.auth_cooldowns.get(user_id)
        if cooldown_until and cooldown_until <= current:
            # Cooldown expired, but we keep backoff_level until success
            self.auth_cooldowns.pop(user_id, None)
            cooldown_until = None
        if cooldown_until and cooldown_until > current:
            return self.auth_failures.get(user_id, 0), cooldown_until

        attempts = self.auth_failures.get(user_id, 0) + 1
        if attempts >= max_failures:
            level = self.auth_backoff_level.get(user_id, 0)
            # Exponential backoff: base * 2^level
            multiplier = 2**level
            cooldown_s = base_cooldown_s * multiplier
            cooldown_until = current + cooldown_s

            self.auth_failures[user_id] = 0
            self.auth_backoff_level[user_id] = level + 1
            self.auth_cooldowns[user_id] = cooldown_until
        else:
            self.auth_failures[user_id] = attempts
        self.save(force=True)
        return attempts, cooldown_until

    def clear_auth_failures(self, user_id: int, *, save: bool = True) -> None:
        """Clear failed auth counters and cooldown for a user."""
        removed_attempts = self.auth_failures.pop(user_id, None)
        removed_backoff = self.auth_backoff_level.pop(user_id, None)
        removed_cooldown = self.auth_cooldowns.pop(user_id, None)
        if save and (
            removed_attempts is not None
            or removed_backoff is not None
            or removed_cooldown is not None
        ):
            self.save()

    def auth_cooldown_until(
        self, user_id: int, *, now: float | None = None
    ) -> float | None:
        """Return active cooldown timestamp for a user, if present."""
        current = now if now is not None else time.time()
        cooldown_until = self.auth_cooldowns.get(user_id)
        if cooldown_until is None:
            return None
        if cooldown_until <= current:
            self.auth_cooldowns.pop(user_id, None)
            self.auth_failures.pop(user_id, None)
            self.save()
            return None
        return cooldown_until

    def block_user(self, user_id: int) -> bool:
        """Persistently block a user ID."""
        if user_id in self.blocked_ids:
            return False
        self.blocked_ids.add(user_id)
        self.revoke_auth(user_id)
        self.clear_auth_failures(user_id, save=False)
        self.save(force=True)
        return True

    def unblock_user(self, user_id: int) -> bool:
        """Remove a user ID from the persistent block list."""
        if user_id not in self.blocked_ids:
            return False
        self.blocked_ids.remove(user_id)
        self.save(force=True)
        return True

    def prune_expired_auth(self) -> list[int]:
        """Drop expired auth grants from memory and disk."""
        now = time.time()
        expired_ids = {
            uid for uid, expiry in self.auth_grants.items() if expiry <= now
        } | {
            uid
            for uid, record in self.auth_records.items()
            if not record.is_active(now)
        }
        if not expired_ids:
            return []
        for uid in expired_ids:
            self.auth_grants.pop(uid, None)
            self.auth_records.pop(uid, None)
        self.save()
        return sorted(expired_ids)

    def auth_record_for(self, user_id: int) -> AuthGrantRecord | None:
        """Return the structured auth record for a user when available."""
        record = self.auth_records.get(user_id)
        if record is not None:
            return record
        expiry = self.auth_grants.get(user_id)
        if expiry is None:
            return None
        return AuthGrantRecord(user_id=user_id, granted_at=expiry, expires_at=expiry)

    # ── Media tracking ───────────────────────────────────────────────

    def track_media_message(self, chat_id: int, message_id: int) -> None:
        """Record a media message for future auto-deletion."""
        self.media_messages.append([chat_id, message_id, time.time()])

    def pop_expired_media(self, max_age_s: float) -> list[tuple[int, int]]:
        """Remove and return media entries older than *max_age_s*.

        Returns:
            List of (chat_id, message_id) tuples that should be deleted.
        """
        cutoff = time.time() - max_age_s
        expired: list[tuple[int, int]] = []
        kept: list[list] = []
        for entry in self.media_messages:
            if entry[2] <= cutoff:
                expired.append((entry[0], entry[1]))
            else:
                kept.append(entry)
        if expired:
            self.media_messages = kept
        return expired

    def pop_all_media(self) -> list[tuple[int, int]]:
        """Remove and return all tracked media entries.

        Returns:
            List of (chat_id, message_id) tuples that should be deleted.
        """
        entries = [(e[0], e[1]) for e in self.media_messages]
        self.media_messages.clear()
        return entries

    # ── Network inventory ────────────────────────────────────────────

    def record_network_inventory_scan(
        self,
        summary: NetworkInventoryScanSummary,
        devices: list[NetworkDeviceScan],
        *,
        retention_days: float,
        max_scans_per_device: int,
    ) -> tuple[list[str], list[str]]:
        """Record one network inventory scan and return new/missing device IPs."""
        self.prune_network_inventory(
            retention_days=retention_days,
            max_scans_per_device=max_scans_per_device,
        )
        previous_ips = {ip for ip, records in self.network_inventory.items() if records}
        current_ips = {device.ip for device in devices}
        new_devices = sorted(current_ips - previous_ips)
        missing_devices = sorted(previous_ips - current_ips)

        for device in devices:
            self.network_inventory.setdefault(device.ip, []).append(device)

        summary.new_devices = new_devices
        summary.missing_devices = missing_devices
        self.network_inventory_last_summary = summary
        self.prune_network_inventory(
            retention_days=retention_days,
            max_scans_per_device=max_scans_per_device,
        )
        self._dirty_network_devices.extend(devices)
        self._network_retention_params = (retention_days, max_scans_per_device)
        self.save_network_inventory(force=True)
        return new_devices, missing_devices

    def prune_network_inventory(
        self, *, retention_days: float, max_scans_per_device: int
    ) -> None:
        cutoff = time.time() - max(0.0, retention_days) * 86400
        keep_count = max(1, max_scans_per_device)
        for ip in list(self.network_inventory.keys()):
            records = [
                record
                for record in self.network_inventory[ip]
                if record.scanned_at >= cutoff
            ]
            records.sort(key=lambda record: record.scanned_at)
            self.network_inventory[ip] = records[-keep_count:]
            if not self.network_inventory[ip]:
                self.network_inventory.pop(ip, None)

    def latest_network_inventory(self) -> list[NetworkDeviceScan]:
        latest: list[NetworkDeviceScan] = []
        for records in self.network_inventory.values():
            if records:
                latest.append(max(records, key=lambda record: record.scanned_at))
        return sorted(latest, key=lambda record: record.ip)

    def persistence_status(self) -> tuple[bool, str]:
        """Report whether the state directory is writable for this process."""
        state_dir = self._database_file.parent
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            stat_result = state_dir.stat()
        except OSError as exc:
            return False, f"State directory {state_dir} is unavailable: {exc}"

        if os.access(state_dir, os.W_OK):
            return True, f"State directory {state_dir} is writable."

        mode = oct(stat_result.st_mode & 0o777)
        return (
            False,
            "State directory "
            f"{state_dir} is not writable by uid={os.geteuid()} gid={os.getegid()} "
            f"(owner={stat_result.st_uid}:{stat_result.st_gid}, mode={mode}).",
        )

    # ── Persistence ──────────────────────────────────────────────────

    def load_state(self) -> None:
        """Load persisted state from disk. Only loads once per instance."""
        if self._state_loaded:
            return
        try:
            persistence.initialize_and_import_legacy(
                self,
                self._database_file,
                state_path=self._state_file,
                audit_path=self._audit_file,
                magnet_path=self._magnet_file,
                network_inventory_path=self._network_inventory_file,
            )
        except OSError as exc:
            logger.warning(
                "State database is unavailable at %s: %s", self._database_file, exc
            )
            self._state_loaded = True
            return
        persistence.load(self, self._database_file)
        persistence.load_audit(self, self._database_file)
        persistence.load_magnets(self, self._database_file)
        persistence.load_network_inventory(self, self._database_file)
        self._state_loaded = True

    def _on_persistence_done(self, future: asyncio.Future[Any]) -> None:
        self._pending_io_futures.discard(future)
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            logger.error("Background SQLite write failed", exc_info=exc)

    def _dispatch_persistence(self, fn: Callable[[], Any]) -> bool:
        """Run *fn* on the SQLite worker thread when inside an event loop.

        Returns ``True`` if scheduled asynchronously, ``False`` if run synchronously.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            fn()
            return False
        future = loop.run_in_executor(persistence.get_executor(), fn)
        self._pending_io_futures.add(future)
        future.add_done_callback(self._on_persistence_done)
        return True

    async def flush_persistence(self) -> None:
        """Flush any throttled dirty changes and wait for in-flight SQLite writes."""
        if self._dirty_audit_entries or self._cleared_audit_chats:
            self.save_audit(force=True)
        if self._dirty_magnet_keys or self._removed_magnet_keys:
            self.save_magnets(force=True)
        if self._dirty_network_devices:
            self.save_network_inventory(force=True)
        while self._pending_io_futures:
            pending = list(self._pending_io_futures)
            await asyncio.gather(*pending, return_exceptions=True)

    def save(self, force: bool = False) -> bool:
        """Save basic state to disk with throttling.

        Returns ``True`` if saved (or scheduled / skipped by throttle), ``False`` on write error.
        """
        if not force and (time.time() - self._last_save.get("state", 0) < 1.0):
            return True
        if force:
            saved = persistence.save(self, self._database_file)
            if saved:
                self._last_save["state"] = time.time()
            return saved

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            saved = persistence.save(self, self._database_file)
            if saved:
                self._last_save["state"] = time.time()
            return saved

        try:
            payload = persistence.serialize_payload(self)
        except Exception:
            logger.exception("Failed to save bot state")
            return False
        now = time.time()
        self._last_save["state"] = now
        db_path = self._database_file
        future = loop.run_in_executor(
            persistence.get_executor(),
            lambda: persistence.write_core(db_path, payload, now),
        )
        self._pending_io_futures.add(future)
        future.add_done_callback(self._on_persistence_done)
        return True

    def save_audit(self, force: bool = False) -> None:
        """Save audit log to disk with throttling and incremental upserts."""
        if not force and (time.time() - self._last_save.get("audit", 0) < 1.0):
            return
        db_path = self._database_file
        if self._dirty_audit_entries or self._cleared_audit_chats:
            entries = list(self._dirty_audit_entries)
            cleared = set(self._cleared_audit_chats)
            self._dirty_audit_entries.clear()
            self._cleared_audit_chats.clear()
            rows = persistence.build_audit_rows(entries)
            affected: set[int] = {entry.chat_id for entry in entries}
            active: set[int] | None = None
        else:
            rows = [
                (
                    entry.id,
                    chat_id,
                    entry.created_at,
                    json.dumps(entry.__dict__, separators=(",", ":"), sort_keys=True),
                )
                for chat_id, chat_entries in self.audit_log.items()
                for entry in chat_entries
            ]
            cleared = set()
            affected = set(self.audit_log.keys())
            active = set(self.audit_log.keys())
        self._last_save["audit"] = time.time()
        self._dispatch_persistence(
            lambda: persistence.write_audit(
                db_path,
                rows,
                affected_chat_ids=affected,
                cleared_chat_ids=cleared,
                active_chat_ids=active,
                max_per_chat=_AUDIT_MAX_PER_CHAT,
            )
        )

    def save_magnets(self, force: bool = False) -> None:
        """Save magnet cache to disk with throttling and incremental upserts."""
        if not force and (time.time() - self._last_save.get("magnets", 0) < 1.0):
            return
        db_path = self._database_file
        if self._dirty_magnet_keys or self._removed_magnet_keys:
            keys = set(self._dirty_magnet_keys)
            removed = set(self._removed_magnet_keys)
            self._dirty_magnet_keys.clear()
            self._removed_magnet_keys.clear()
            items = [
                (key, self.magnet_cache[key])
                for key in keys
                if key in self.magnet_cache
            ]
        else:
            removed = set()
            items = list(self.magnet_cache.items())
        rows = persistence.build_magnet_rows(items)
        now = time.time()
        self._last_save["magnets"] = now
        self._dispatch_persistence(
            lambda: persistence.write_magnets(
                db_path,
                rows,
                removed_keys=removed,
                ttl_s=_MAGNET_CACHE_TTL_S,
                max_entries=_MAGNET_CACHE_MAX,
                now=now,
            )
        )

    def save_network_inventory(self, force: bool = False) -> None:
        """Save network inventory to disk with throttling and incremental upserts."""
        key = "network_inventory"
        if not force and (time.time() - self._last_save.get(key, 0) < 1.0):
            return
        db_path = self._database_file
        if self._dirty_network_devices:
            devices = list(self._dirty_network_devices)
            self._dirty_network_devices.clear()
            device_pairs = [(record.ip, record) for record in devices]
            affected_ips = {record.ip for record in devices}
        else:
            device_pairs = [
                (ip, record)
                for ip, records in self.network_inventory.items()
                for record in records
            ]
            affected_ips = set(self.network_inventory.keys())
        retention_params = self._network_retention_params
        self._network_retention_params = None
        retention_days = retention_params[0] if retention_params is not None else None
        max_scans = retention_params[1] if retention_params is not None else None
        rows = persistence.build_network_inventory_rows(device_pairs)
        summary = self.network_inventory_last_summary
        summary_payload = (
            json.dumps(summary.__dict__, separators=(",", ":"), sort_keys=True)
            if summary is not None
            else None
        )
        now = time.time()
        self._last_save[key] = now
        self._dispatch_persistence(
            lambda: persistence.write_network_inventory(
                db_path,
                rows,
                summary_payload,
                affected_ips=affected_ips,
                retention_days=retention_days,
                max_scans_per_device=max_scans,
                now=now,
            )
        )

    # Keep the old private name for compatibility
    _save_state = save

    def get_last_command_ts(self, chat_id: int, command_name: str) -> float:
        return self._last_command_ts.get((chat_id, command_name), 0.0)

    def set_last_command_ts(self, chat_id: int, command_name: str, ts: float) -> None:
        self._last_command_ts[(chat_id, command_name)] = ts

    def add_reminder(self, chat_id: int, text: str, target_time: float) -> str:
        reminder_id = secrets.token_hex(4)
        self.reminders.append(
            {
                "id": reminder_id,
                "chat_id": chat_id,
                "text": text,
                "target_time": target_time,
            }
        )
        self.save()
        return reminder_id

    def get_reminders(self, chat_id: int) -> list[dict]:
        return [r for r in self.reminders if r["chat_id"] == chat_id]

    def remove_reminder(self, chat_id: int, reminder_id: str) -> bool:
        initial_len = len(self.reminders)
        self.reminders = [
            r
            for r in self.reminders
            if not (r["chat_id"] == chat_id and r["id"] == reminder_id)
        ]
        if len(self.reminders) != initial_len:
            self.save()
            return True
        return False

    def get_reddit_settings(self, chat_id: int) -> RedditBriefingSettings:
        return self.reddit_briefing_settings.setdefault(
            chat_id, RedditBriefingSettings()
        )

    def set_reddit_group(self, chat_id: int, group: str, enabled: bool) -> bool:
        group = group.lower()
        if group not in REDDIT_GROUPS:
            return False
        settings = self.get_reddit_settings(chat_id)
        if enabled:
            settings.enabled_groups.add(group)
        else:
            settings.enabled_groups.discard(group)
        self.save(force=True)
        return True

    def add_reddit_subreddit(self, chat_id: int, value: str) -> str | None:
        subreddit = normalize_subreddit(value)
        if subreddit is None:
            return None
        self.get_reddit_settings(chat_id).custom_subreddits.add(subreddit)
        self.save(force=True)
        return subreddit

    def remove_reddit_subreddit(self, chat_id: int, value: str) -> bool:
        subreddit = normalize_subreddit(value)
        if subreddit is None:
            return False
        settings = self.get_reddit_settings(chat_id)
        if subreddit not in settings.custom_subreddits:
            return False
        settings.custom_subreddits.remove(subreddit)
        self.save(force=True)
        return True

    def set_reddit_post_count(self, chat_id: int, count: int) -> bool:
        if count < 1 or count > 5:
            return False
        self.get_reddit_settings(chat_id).post_count = count
        self.save(force=True)
        return True

    def set_reddit_mode(self, chat_id: int, mode: str) -> bool:
        mode = mode.lower()
        if mode not in REDDIT_MODES:
            return False
        self.get_reddit_settings(chat_id).mode = mode
        self.save(force=True)
        return True

    def add_release_watch(
        self,
        chat_id: int,
        kind: str,
        query: str,
        min_quality: str | None = None,
    ) -> ReleaseWatch | None:
        kind = kind.lower()
        query = query.strip()
        quality = min_quality.lower() if min_quality else None
        if (
            kind not in WATCH_KINDS
            or not query
            or (kind != "game" and quality not in VIDEO_QUALITIES)
        ):
            return None
        watch = ReleaseWatch(
            id=secrets.token_hex(3),
            chat_id=chat_id,
            kind=kind,
            query=query,
            min_quality=quality if kind != "game" else None,
            enabled=True,
            created_at=time.time(),
        )
        self.release_watches.append(watch)
        self.save(force=True)
        return watch

    def get_release_watches(
        self, chat_id: int | None = None, *, enabled_only: bool = False
    ) -> list[ReleaseWatch]:
        return [
            watch
            for watch in self.release_watches
            if (chat_id is None or watch.chat_id == chat_id)
            and (not enabled_only or watch.enabled)
        ]

    def remove_release_watch(self, chat_id: int, watch_id: str) -> bool:
        initial_len = len(self.release_watches)
        self.release_watches = [
            watch
            for watch in self.release_watches
            if not (watch.chat_id == chat_id and watch.id == watch_id)
        ]
        if len(self.release_watches) == initial_len:
            return False
        self.save(force=True)
        return True

    def set_release_watch_enabled(
        self, chat_id: int, watch_id: str, enabled: bool
    ) -> bool:
        for watch in self.release_watches:
            if watch.chat_id == chat_id and watch.id == watch_id:
                watch.enabled = enabled
                if enabled:
                    watch.triggered_at = 0.0
                    watch.matched_name = None
                self.save(force=True)
                return True
        return False

    def mark_release_watch_checked(
        self,
        watch_id: str,
        checked_at: float,
        matched_name: str | None = None,
    ) -> None:
        for watch in self.release_watches:
            if watch.id != watch_id:
                continue
            watch.last_checked_at = checked_at
            if matched_name:
                watch.enabled = False
                watch.triggered_at = checked_at
                watch.matched_name = matched_name
            self.save(force=True)
            return

    def pop_due_reminders(self) -> list[dict]:
        now = time.time()
        due = [r for r in self.reminders if r["target_time"] <= now]
        if due:
            self.reminders = [r for r in self.reminders if r["target_time"] > now]
            self.save()
        return due

    def bind_runtime(self) -> None:
        """Bind this BotState's RuntimeState as the active application container."""
        set_runtime_state(self.runtime)

    def update_heartbeat(self) -> None:
        self.last_heartbeat = time.time()
