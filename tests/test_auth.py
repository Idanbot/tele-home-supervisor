import time

import pytest
from conftest import DummyContext, DummyUpdate

from tele_home_supervisor import config
from tele_home_supervisor.handlers import meta
from tele_home_supervisor.handlers.common import get_state
from tele_home_supervisor.models import persistence
from tele_home_supervisor.models.bot_state import BOT_STATE_KEY, BotState


@pytest.mark.asyncio
async def test_cmd_auth_requires_totp_secret(monkeypatch) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", None)
    update = DummyUpdate(chat_id=123, user_id=123)
    context = DummyContext(args=["123456"])

    await meta.cmd_auth(update, context)

    assert update.message.replies == ["⛔ BOT_AUTH_TOTP_SECRET is not configured."]


@pytest.mark.asyncio
async def test_cmd_auth_requires_args(monkeypatch) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", "BASE32")
    update = DummyUpdate(chat_id=123, user_id=123)
    context = DummyContext(args=[])

    await meta.cmd_auth(update, context)

    assert update.message.replies == ["Usage: /auth <code>"]


@pytest.mark.asyncio
async def test_cmd_auth_rejects_non_digit_codes(monkeypatch) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", "BASE32")
    update = DummyUpdate(chat_id=123, user_id=123)
    context = DummyContext(args=["12ab"])

    await meta.cmd_auth(update, context)

    assert update.message.replies == ["❌ Invalid auth code."]


@pytest.mark.asyncio
async def test_cmd_auth_rejects_invalid_code(monkeypatch) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", "BASE32")
    monkeypatch.setattr(config, "OWNER_ID", 999)
    monkeypatch.setattr(meta, "_FAILED_AUTH_LIMIT", 1)

    class DummyTotp:
        def __init__(self, secret: str) -> None:
            self.secret = secret

        def verify(self, otp: str, valid_window: int = 0) -> bool:
            return False

    monkeypatch.setattr(meta.pyotp, "TOTP", DummyTotp)
    update = DummyUpdate(chat_id=123, user_id=123)
    context = DummyContext(args=["123-456"])

    await meta.cmd_auth(update, context)

    assert update.message.replies == [
        "⏳ Too many failed auth attempts. Try again in 1h 0m."
    ]
    state = get_state(context.application)
    assert update.effective_user.id not in state.auth_grants
    assert context.application.bot.sent_messages
    assert context.application.bot.sent_messages[0][0] == 999


@pytest.mark.asyncio
async def test_cmd_auth_accepts_valid_code(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", "BASE32")

    class DummyTotp:
        def __init__(self, secret: str) -> None:
            self.secret = secret

        def verify(self, otp: str, valid_window: int = 0) -> bool:
            return otp == "123456" and self.secret == "BASE32"

    monkeypatch.setattr(meta.pyotp, "TOTP", DummyTotp)
    db_path = tmp_path / "state.sqlite3"
    update = DummyUpdate(chat_id=123, user_id=123)
    context = DummyContext(args=["123456"])
    state = BotState(_database_file=db_path)
    state._state_loaded = True
    context.application.bot_data[BOT_STATE_KEY] = state

    await meta.cmd_auth(update, context)

    assert update.message.replies == ["✅ Authorized for 7 days."]
    expiry = state.auth_grants.get(update.effective_user.id)
    assert expiry is not None
    assert expiry > time.time()
    record = state.auth_records.get(update.effective_user.id)
    assert record is not None
    assert record.expires_at == expiry

    # Verify auth survives a restart (fresh BotState loaded from the same SQLite DB)
    reloaded = BotState(_database_file=db_path)
    reloaded.load_state()
    assert reloaded.auth_grants.get(update.effective_user.id) == pytest.approx(expiry)
    assert reloaded.auth_records.get(update.effective_user.id) is not None


@pytest.mark.asyncio
async def test_cmd_auth_warns_when_persistence_fails(monkeypatch) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", "BASE32")
    monkeypatch.setattr(persistence, "save", lambda *_args, **_kwargs: False)

    class DummyTotp:
        def __init__(self, secret: str) -> None:
            self.secret = secret

        def verify(self, otp: str, valid_window: int = 0) -> bool:
            return otp == "123456"

    monkeypatch.setattr(meta.pyotp, "TOTP", DummyTotp)
    update = DummyUpdate(chat_id=123, user_id=123)
    context = DummyContext(args=["123456"])

    await meta.cmd_auth(update, context)

    assert len(update.message.replies) == 1
    assert "✅ Authorized for 7 days." in update.message.replies[0]
    assert "failed to persist auth" in update.message.replies[0]


@pytest.mark.asyncio
async def test_cmd_auth_cooldown_after_five_failures(monkeypatch) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", "BASE32")

    class DummyTotp:
        def __init__(self, secret: str) -> None:
            self.secret = secret

        def verify(self, otp: str, valid_window: int = 0) -> bool:
            return False

    monkeypatch.setattr(meta.pyotp, "TOTP", DummyTotp)
    context = DummyContext(args=["123456"])

    for _ in range(4):
        update = DummyUpdate(chat_id=123, user_id=123)
        await meta.cmd_auth(update, context)
        assert update.message.replies[-1] == "❌ Invalid auth code."

    update = DummyUpdate(chat_id=123, user_id=123)
    await meta.cmd_auth(update, context)

    assert "Too many failed auth attempts" in update.message.replies[-1]
    state = get_state(context.application)
    assert state.auth_cooldown_until(123) is not None


@pytest.mark.asyncio
async def test_cmd_auth_exponential_backoff_cooldown_message(monkeypatch) -> None:
    monkeypatch.setattr(config, "ALLOWED", {123})
    monkeypatch.setattr(config, "BOT_AUTH_TOTP_SECRET", "BASE32")
    monkeypatch.setattr(meta, "_FAILED_AUTH_LIMIT", 1)

    class DummyTotp:
        def __init__(self, secret: str) -> None:
            self.secret = secret

        def verify(self, otp: str, valid_window: int = 0) -> bool:
            return False

    monkeypatch.setattr(meta.pyotp, "TOTP", DummyTotp)

    context = DummyContext(args=["123456"])
    state = get_state(context.application)

    # First lockout via invalid TOTP: 1h 0m
    update_first = DummyUpdate(chat_id=123, user_id=123)
    await meta.cmd_auth(update_first, context)
    assert update_first.message.replies == [
        "⏳ Too many failed auth attempts. Try again in 1h 0m."
    ]
    assert state.auth_backoff_level[123] == 1

    # Clear active cooldown while keeping backoff_level=1 -> 2h 0m via non-digit code
    state.auth_cooldowns.pop(123, None)
    context.args = ["bad"]
    update_second = DummyUpdate(chat_id=123, user_id=123)
    await meta.cmd_auth(update_second, context)
    assert update_second.message.replies == [
        "⏳ Too many failed auth attempts. Try again in 2h 0m."
    ]
    assert state.auth_backoff_level[123] == 2

    # Active cooldown inquiry still formats remaining ~2h duration
    update_check = DummyUpdate(chat_id=123, user_id=123)
    await meta.cmd_auth(update_check, context)
    assert update_check.message.replies == [
        "⏳ Too many failed auth attempts. Try again in 2h 0m."
    ]

    # Clear active cooldown while keeping backoff_level=2 -> 4h 0m via invalid TOTP
    state.auth_cooldowns.pop(123, None)
    context.args = ["123456"]
    update_third = DummyUpdate(chat_id=123, user_id=123)
    await meta.cmd_auth(update_third, context)
    assert update_third.message.replies == [
        "⏳ Too many failed auth attempts. Try again in 4h 0m."
    ]
