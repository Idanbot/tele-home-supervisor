"""Feature settings, subscriptions, reminders, media, watches, and inventory store."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ... import config
from ..network_inventory import NetworkDeviceScan, NetworkInventoryScanSummary
from ..reddit_settings import (
    REDDIT_GROUPS,
    REDDIT_MODES,
    RedditBriefingSettings,
    normalize_subreddit,
)
from ..release_watch import VIDEO_QUALITIES, WATCH_KINDS, ReleaseWatch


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


class FeatureStoreMixin:
    """Notification mutes, Intel/CF/Reddit preferences, watches, reminders, media, inventory."""

    torrent_completion_subscribers: set[int]
    gameoffers_muted: set[int]
    hackernews_muted: set[int]
    disabled_intel_modules: dict[int, set[str]]
    intel_fire_time: dict[int, tuple[int, int]]
    intel_tts_announcer: set[int]
    disabled_tts_sections: dict[int, set[str]]
    cf_run_logs: list[CFRunRecord]
    cf_model_preferences: dict[int, dict[str, str]]
    cf_voice_preferences: dict[int, str]
    reddit_briefing_settings: dict[int, RedditBriefingSettings]
    release_watches: list[ReleaseWatch]
    media_messages: list[list]
    reminders: list[dict]
    network_inventory: dict[str, list[NetworkDeviceScan]]
    network_inventory_last_summary: NetworkInventoryScanSummary | None
    last_intel_briefing_run: float
    last_intel_briefing_runs: dict[int, float]
    _dirty_network_devices: list[NetworkDeviceScan]
    _network_retention_params: tuple[float, int] | None

    if TYPE_CHECKING:

        def save(self, force: bool = False) -> bool: ...
        def save_network_inventory(self, force: bool = False) -> None: ...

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
        now_str = datetime.now(config.get_timezone()).strftime("%Y-%m-%d %H:%M:%S")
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

    def track_media_message(self, chat_id: int, message_id: int) -> None:
        """Record a media message for future auto-deletion."""
        self.media_messages.append([chat_id, message_id, time.time()])

    def pop_expired_media(self, max_age_s: float) -> list[tuple[int, int]]:
        """Remove and return media entries older than *max_age_s*."""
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
        """Remove and return all tracked media entries."""
        entries = [(e[0], e[1]) for e in self.media_messages]
        self.media_messages.clear()
        return entries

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

    def pop_due_reminders(self) -> list[dict]:
        now = time.time()
        due = [r for r in self.reminders if r["target_time"] <= now]
        if due:
            self.reminders = [r for r in self.reminders if r["target_time"] > now]
            self.save()
        return due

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
