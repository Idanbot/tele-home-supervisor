"""Alerts, bounded alert history, and audit log store mixin."""

from __future__ import annotations

import secrets
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from ..alerts import AlertRule, AlertState
from ..audit import AuditEntry

_AUDIT_MAX_PER_CHAT = 200
_ALERT_HISTORY_MAX_PER_CHAT = 50


class AlertStoreMixin:
    """Per-chat alerts, bounded alert event history, and audit log operations."""

    alerts_enabled: set[int]
    alert_rules: dict[str, AlertRule]
    alert_states: dict[str, AlertState]
    alert_torrent_seen: dict[str, bool]
    alert_history: dict[int, deque[dict[str, Any]]]
    audit_log: dict[int, deque[AuditEntry]]
    _dirty_audit_entries: list[AuditEntry]
    _cleared_audit_chats: set[int]

    if TYPE_CHECKING:

        def save(self, force: bool = False) -> bool: ...
        def save_audit(self, force: bool = False) -> None: ...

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

    def record_alert_event(
        self,
        chat_id: int,
        metric: str,
        value: str,
        status: str,
        *,
        timestamp: float | None = None,
    ) -> None:
        """Record a bounded alert trigger/resolution event for *chat_id*."""
        queue = self.alert_history.setdefault(
            chat_id, deque(maxlen=_ALERT_HISTORY_MAX_PER_CHAT)
        )
        queue.append(
            {
                "timestamp": time.time() if timestamp is None else timestamp,
                "metric": metric,
                "value": value,
                "status": status,
            }
        )

    def get_alert_history(self, chat_id: int, limit: int = 15) -> list[dict[str, Any]]:
        """Return recent alert events for *chat_id* (newest first)."""
        queue = self.alert_history.get(chat_id)
        if not queue:
            return []
        items = list(queue)
        if limit > 0:
            items = items[-limit:]
        items.reverse()
        return items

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
