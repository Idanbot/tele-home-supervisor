"""Authentication grants, failure backoff, and blocklist store mixin."""

from __future__ import annotations

import hashlib
import time
from typing import TYPE_CHECKING

from ..auth import AuthGrantRecord

# A TOTP code is accepted for at most three 30-second steps (the current step
# plus one on each side), so remembering accepted codes for 90 seconds makes
# each one single-use.
TOTP_REPLAY_WINDOW_S = 90.0


class AuthStoreMixin:
    """Auth grants, failed attempt cooldowns, and persistent blocklist."""

    auth_grants: dict[int, float]
    auth_records: dict[int, AuthGrantRecord]
    blocked_ids: set[int]
    auth_failures: dict[int, int]
    auth_backoff_level: dict[int, int]
    auth_cooldowns: dict[int, float]
    auth_used_codes: dict[int, list[tuple[float, str]]]

    if TYPE_CHECKING:

        def save(self, force: bool = False) -> bool: ...

    def claim_totp_code(
        self, user_id: int, code: str, *, now: float | None = None
    ) -> bool:
        """Record an accepted TOTP code for *user_id*.

        Returns ``False`` when the same user already used this code inside the
        replay window. Only a digest of the code is kept, in memory, because the
        record is meaningless once the code has expired.
        """
        current = now if now is not None else time.time()
        digest = hashlib.sha256(code.encode()).hexdigest()
        for uid, history in list(self.auth_used_codes.items()):
            fresh = [
                entry for entry in history if current - entry[0] < TOTP_REPLAY_WINDOW_S
            ]
            if fresh:
                self.auth_used_codes[uid] = fresh
            else:
                self.auth_used_codes.pop(uid, None)
        history = self.auth_used_codes.get(user_id, [])
        if any(used_digest == digest for _, used_digest in history):
            return False
        history.append((current, digest))
        self.auth_used_codes[user_id] = history
        return True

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
        self.auth_used_codes.pop(user_id, None)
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
            self.auth_cooldowns.pop(user_id, None)
            cooldown_until = None
        if cooldown_until and cooldown_until > current:
            return self.auth_failures.get(user_id, 0), cooldown_until

        attempts = self.auth_failures.get(user_id, 0) + 1
        if attempts >= max_failures:
            level = self.auth_backoff_level.get(user_id, 0)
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
