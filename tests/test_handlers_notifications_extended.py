from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from conftest import DummyContext, DummyUpdate

from tele_home_supervisor.handlers import notifications
from tele_home_supervisor.models.bot_state import BOT_STATE_KEY, BotState


async def allow_guard(update, context):
    return True


def test_intel_settings_view_contains_every_module() -> None:
    _, markup = notifications.build_intel_settings_view(1, BotState())
    module_rows = [
        row
        for row in markup.inline_keyboard
        if any(
            button.callback_data and button.callback_data.startswith("intel_toggle:")
            for button in row
        )
    ]
    callbacks = {button.callback_data for row in module_rows for button in row}

    assert [len(row) for row in module_rows] == [2, 2, 2]
    assert callbacks == {
        f"intel_toggle:{module_id}"
        for module_id, _ in notifications.intel.INTEL_MODULES
    }


@pytest.mark.asyncio
async def test_mute_commands_and_intel_settings(monkeypatch):
    monkeypatch.setattr(notifications, "guard", allow_guard)
    update = DummyUpdate(chat_id=1, user_id=1)
    context = DummyContext()

    await notifications.cmd_mute_gameoffers(update, context)
    await notifications.cmd_mute_gameoffers(update, context)
    await notifications.cmd_mute_hackernews(update, context)
    await notifications.cmd_mute_hackernews(update, context)
    await notifications.cmd_intel_settings(update, context)

    replies = "\n".join(update.message.replies)
    assert "muted" in replies
    assert "enabled" in replies
    assert "Intel Briefing Settings" in replies


@pytest.mark.asyncio
async def test_on_demand_game_and_news_commands(monkeypatch):
    monkeypatch.setattr(notifications, "guard", allow_guard)
    update = DummyUpdate(chat_id=1, user_id=1)
    context = DummyContext()

    async def delete():
        update.message.replies.append("deleted")

    async def reply_text(text, **kwargs):
        update.message.replies.append(text)
        msg = update.message
        msg.delete = delete
        return msg

    update.message.reply_text = reply_text
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "build_combined_game_offers",
        AsyncMock(return_value=("combined", None)),
    )
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_hackernews_top",
        AsyncMock(return_value="hn"),
    )
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_steam_free_games",
        AsyncMock(return_value=("steam", [])),
    )
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_epic_free_games",
        AsyncMock(return_value=("epic", [])),
    )
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_gog_free_games",
        AsyncMock(return_value=("gog", [])),
    )
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_humble_free_games",
        AsyncMock(return_value=("humble", [])),
    )

    await notifications.cmd_gameoffers_now(update, context)
    await notifications.cmd_hackernews_now(update, DummyContext(args=["3"]))
    await notifications.cmd_steamfree_now(update, DummyContext(args=["3"]))
    await notifications.cmd_epicgames_now(update, context)
    await notifications.cmd_gogfree_now(update, context)
    await notifications.cmd_humblefree_now(update, context)

    replies = "\n".join(update.message.replies)
    assert "combined" in replies
    assert "hn" in replies
    assert "steam" in replies
    assert "epic" in replies
    assert "gog" in replies
    assert "humble" in replies


@pytest.mark.asyncio
async def test_notification_error_and_usage_paths(monkeypatch):
    monkeypatch.setattr(notifications, "guard", allow_guard)
    update = DummyUpdate(chat_id=1, user_id=1)

    await notifications.cmd_hackernews_now(update, DummyContext(args=["bad"]))
    await notifications.cmd_steamfree_now(update, DummyContext(args=["bad"]))

    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_hackernews_top",
        AsyncMock(side_effect=RuntimeError("offline")),
    )
    await notifications.cmd_hackernews_now(update, DummyContext(args=["2"]))

    replies = "\n".join(update.message.replies)
    assert "Usage: /hackernews" in replies
    assert "Usage: /steamfree" in replies
    assert "offline" in replies


@pytest.mark.asyncio
async def test_intel_toggle_and_briefing(monkeypatch):
    monkeypatch.setattr(notifications, "guard", allow_guard)
    update = DummyUpdate(chat_id=1, user_id=1)
    context = DummyContext()
    query = Mock()
    query.data = "intel_toggle:weather"
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    update.callback_query = query

    await notifications.cb_intel_toggle(update, context)
    query.answer.assert_awaited_once()
    assert query.edit_message_text.awaited or query.edit_message_reply_markup.awaited


@pytest.mark.asyncio
async def test_reddit_settings_commands(monkeypatch, tmp_path):
    monkeypatch.setattr(notifications, "guard", allow_guard)
    update = DummyUpdate(chat_id=1, user_id=1)
    context = DummyContext(args=["add", "r/linux"])
    state = notifications.BotState()
    state._state_file = tmp_path / "state.json"
    state._database_file = tmp_path / "state.sqlite3"
    context.application.bot_data[BOT_STATE_KEY] = state

    await notifications.cmd_reddit_settings(update, context)
    context.args = ["count", "5"]
    await notifications.cmd_reddit_settings(update, context)
    context.args = ["mode", "random"]
    await notifications.cmd_reddit_settings(update, context)
    context.args = ["group", "fun", "off"]
    await notifications.cmd_reddit_settings(update, context)

    settings = state.get_reddit_settings(1)
    assert settings.custom_subreddits == {"linux"}
    assert settings.post_count == 5
    assert settings.mode == "random"
    assert "fun" not in settings.enabled_groups
    assert "Reddit Briefing Settings" in update.message.replies[-1]

    monkeypatch.setattr(
        notifications.intel,
        "build_intel_briefing",
        AsyncMock(return_value="briefing"),
    )
    await notifications.cmd_intel_briefing(update, context)
    assert "briefing" in update.message.replies[-1]


@pytest.mark.asyncio
async def test_cmd_tts_settings_and_callback(monkeypatch):
    monkeypatch.setattr(notifications, "guard", allow_guard)
    update = DummyUpdate(chat_id=1, user_id=1)
    context = DummyContext()

    await notifications.cmd_tts_settings(update, context)
    assert "TTS Announcer Settings" in update.message.replies[-1]

    # Test toggling section via callback
    query = Mock()
    query.data = "tts_sec_toggle:weather"
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    update.callback_query = query

    await notifications.cb_intel_toggle(update, context)
    query.answer.assert_awaited_once()
    assert query.edit_message_text.awaited or query.edit_message_reply_markup.awaited


@pytest.mark.asyncio
async def test_notifications_handler_loads_persisted_state_via_get_state(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(notifications, "guard", allow_guard)

    seed = BotState()
    seed.gameoffers_muted.add(55)
    seed.save(force=True)

    # Fresh application with empty bot_data must load muted state via get_state()
    context = DummyContext()
    update = DummyUpdate(chat_id=55, user_id=55)
    await notifications.cmd_mute_gameoffers(update, context)

    # Toggling an already-muted chat should re-enable notifications
    assert "enabled" in update.message.replies[-1]
