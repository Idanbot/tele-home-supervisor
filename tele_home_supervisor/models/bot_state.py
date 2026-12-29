"""Bot runtime state (caches, subscriptions, background tasks)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from . import persistence
from .alerts import AlertRule, AlertState
from .audit import AuditEntry
from .auth import AuthGrantRecord
from .cache import CacheEntry, LogCacheEntry
from .debug import DebugEntry, DebugRecorder
from .magnet import MagnetEntry
from .metrics import CommandMetrics
from .network_inventory import NetworkDeviceScan, NetworkInventoryScanSummary
from .reddit_settings import RedditBriefingSettings
from .release_watch import ReleaseWatch
from .runtime_state import RuntimeState, set_runtime_state
from .stores import (
    AlertStoreMixin,
    AuthStoreMixin,
    CacheStoreMixin,
    FeatureStoreMixin,
)
from .stores.alert_store import _AUDIT_MAX_PER_CHAT
from .stores.cache_store import (
    _MAGNET_CACHE_MAX,
    _MAGNET_CACHE_TTL_S,
    MAX_LATENCY_SAMPLES,
)
from .stores.feature_store import CFRunRecord
from .tmdb_cache import TmdbCacheEntry

logger = logging.getLogger(__name__)

BOT_STATE_KEY = "state"

__all__ = [
    "BOT_STATE_KEY",
    "BotState",
    "CFRunRecord",
    "MAX_LATENCY_SAMPLES",
]


@dataclass
class BotState(
    CacheStoreMixin,
    AlertStoreMixin,
    AuthStoreMixin,
    FeatureStoreMixin,
):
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
    alert_history: dict[int, deque[dict[str, Any]]] = field(default_factory=dict)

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
    # Recently used TOTP codes per user (in memory only, see
    # AuthStoreMixin.claim_totp_code) so an accepted code cannot be replayed.
    auth_used_codes: dict[int, list[tuple[float, str]]] = field(default_factory=dict)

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

    def bind_runtime(self) -> None:
        """Bind this BotState's RuntimeState as the active application container."""
        set_runtime_state(self.runtime)

    def update_heartbeat(self) -> None:
        self.last_heartbeat = time.time()
