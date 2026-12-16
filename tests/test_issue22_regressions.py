"""Regression tests for Issue #22 handler UX edge cases and alert history."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import DummyContext, DummyMessage, DummyUpdate

from tele_home_supervisor import alerting
from tele_home_supervisor.handlers import alerts as alerts_handler
from tele_home_supervisor.handlers import cb_docker, notifications
from tele_home_supervisor.models.bot_state import BOT_STATE_KEY, BotState
from tele_home_supervisor.models.cache import CacheEntry


@pytest.mark.asyncio
async def test_cb_docker_handles_long_container_names(monkeypatch) -> None:
    long_name = "my-very-long-home-assistant-supervisor-container-name-v2"
    assert len(long_name) > 30

    kb = cb_docker.build_docker_keyboard([long_name], page=0)
    dlogs_cb = kb.inline_keyboard[0][0].callback_data
    dhealth_cb = kb.inline_keyboard[0][1].callback_data
    dstats_cb = kb.inline_keyboard[0][2].callback_data
    assert dlogs_cb is not None and len(dlogs_cb.encode("utf-8")) <= 64
    assert dhealth_cb is not None and len(dhealth_cb.encode("utf-8")) <= 64
    assert dstats_cb is not None and len(dstats_cb.encode("utf-8")) <= 64

    sel_kb = cb_docker.build_dlogs_selection_keyboard([long_name], page=0)
    assert sel_kb.inline_keyboard[0][0].callback_data == dlogs_cb

    state = BotState()
    state._state_loaded = True
    state.caches["containers"] = CacheEntry(
        updated_at=time.monotonic(), items={long_name}
    )
    context = DummyContext()
    context.application.bot_data[BOT_STATE_KEY] = state

    monkeypatch.setattr(
        cb_docker.services,
        "get_container_logs_full",
        AsyncMock(return_value="line1\nline2"),
    )
    monkeypatch.setattr(
        cb_docker.services,
        "healthcheck_container",
        AsyncMock(return_value="Health: healthy"),
    )

    token = dlogs_cb.split(":", 1)[1]
    query = SimpleNamespace(message=DummyMessage())
    await cb_docker.handle_dlogs_callback(query, context, token)
    assert long_name in query.message.replies[-1]
    assert "Unknown container" not in query.message.replies[-1]

    health_query = SimpleNamespace(message=DummyMessage())
    await cb_docker.handle_dhealth_callback(health_query, context, token)
    assert "Health: healthy" in health_query.message.replies[-1]


@pytest.mark.asyncio
async def test_alert_history_recorded_and_passed_to_chart(
    monkeypatch, tmp_path
) -> None:
    state = BotState(_database_file=tmp_path / "state.sqlite3")
    state._state_loaded = True
    state.set_alerts_enabled(42, True)
    state.add_alert_rule(42, "cpu", ">", 80, duration_s=0)

    metrics_high = {
        "cpu": alerting.AlertMetricValue(value=95.0, display="95%", is_event=False)
    }
    notifs, changed = alerting.evaluate_alert_rules(state, metrics_high)
    assert changed is True
    assert len(notifs) == 1

    metrics_low = {
        "cpu": alerting.AlertMetricValue(value=20.0, display="20%", is_event=False)
    }
    notifs_clear, changed_clear = alerting.evaluate_alert_rules(state, metrics_low)
    assert changed_clear is True
    assert len(notifs_clear) == 1

    history = state.get_alert_history(42)
    assert len(history) == 2
    assert history[0]["status"] == "resolved"
    assert history[1]["status"] == "triggered"

    captured_history: list = []

    def fake_render(alert_history, rules):
        captured_history.extend(alert_history)
        return None

    monkeypatch.setattr(alerts_handler, "guard_sensitive", AsyncMock(return_value=True))
    monkeypatch.setattr(alerts_handler.view, "render_alerts_chart", fake_render)

    context = DummyContext(args=["status"])
    context.application.bot_data[BOT_STATE_KEY] = state
    update = DummyUpdate(chat_id=42, user_id=42)
    await alerts_handler.cmd_alerts(update, context)

    assert len(captured_history) == 2


@pytest.mark.asyncio
async def test_gogfree_and_humblefree_fallback_after_deleting_status_msg(
    monkeypatch,
) -> None:
    monkeypatch.setattr(notifications, "guard", AsyncMock(return_value=True))
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_gog_free_games",
        AsyncMock(return_value=("<b>GOG Free</b>", ["https://img.test/gog.jpg"])),
    )
    monkeypatch.setattr(
        notifications.scheduled_fetchers,
        "fetch_humble_free_games",
        AsyncMock(return_value=("<b>Giveaways</b>", ["https://img.test/humble.jpg"])),
    )
    monkeypatch.setattr(
        notifications,
        "tracked_reply_photo",
        AsyncMock(side_effect=RuntimeError("photo upload failed")),
    )

    for handler, expected in (
        (notifications.cmd_gogfree_now, "GOG Free"),
        (notifications.cmd_humblefree_now, "Giveaways"),
    ):
        update = DummyUpdate(chat_id=1, user_id=1)
        deleted_flag = [False]

        async def _delete(flag=deleted_flag):
            flag[0] = True

        async def _edit_text(text, flag=deleted_flag, **kwargs):
            if flag[0]:
                raise RuntimeError("message to edit not found")

        update.message.delete = _delete  # type: ignore[method-assign]
        update.message.edit_text = _edit_text  # type: ignore[method-assign]

        context = DummyContext()
        state = BotState()
        state._state_loaded = True
        context.application.bot_data[BOT_STATE_KEY] = state

        await handler(update, context)
        assert expected in update.message.replies[-1]
