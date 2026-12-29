from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import DummyContext, DummyUpdate

from tele_home_supervisor import utils
from tele_home_supervisor.handlers import system
from tele_home_supervisor.handlers.common import get_state


async def allow_guard(update, context):
    return True


@pytest.mark.asyncio
async def test_system_info_commands(monkeypatch):
    monkeypatch.setattr(system, "guard_sensitive", allow_guard)
    monkeypatch.setattr(
        system.services.utils, "get_primary_ip", AsyncMock(return_value="192.168.1.5")
    )
    monkeypatch.setattr(
        system.services.utils, "get_wan_ip", AsyncMock(return_value="8.8.8.8")
    )
    monkeypatch.setattr(
        system.services, "host_health", AsyncMock(return_value={"host": "pi"})
    )
    monkeypatch.setattr(
        system.view, "render_host_health", lambda data, show_wan=False: "health"
    )
    monkeypatch.setattr(
        system.view, "render_command_metrics", lambda metrics: "metrics"
    )
    monkeypatch.setattr(system.view, "render_health_chart", lambda data: None)
    monkeypatch.setattr(
        system.services, "get_uptime_info", AsyncMock(return_value="1 day")
    )
    monkeypatch.setattr(system.services, "get_cpu_temp", AsyncMock(return_value="42C"))
    monkeypatch.setattr(
        system.services, "get_top_processes", AsyncMock(return_value="top")
    )
    monkeypatch.setattr(system.services, "ping_host", AsyncMock(return_value="pong"))

    update = DummyUpdate(chat_id=1, user_id=1)
    context = DummyContext(args=["example.com", "2"])

    await system.cmd_ip(update, context)
    await system.cmd_health(update, context)
    await system.cmd_uptime(update, context)
    await system.cmd_temp(update, context)
    await system.cmd_top(update, context)
    await system.cmd_ping(update, context)

    replies = "\n".join(update.message.replies)
    assert "192.168.1.5" in replies
    assert "health" in replies
    assert "1 day" in replies
    assert "42C" in replies
    assert "top" in replies
    assert "pong" in replies


@pytest.mark.asyncio
async def test_cmd_ping_rejects_option_like_host_without_running_ping(
    monkeypatch,
):
    monkeypatch.setattr(system, "guard_sensitive", allow_guard)
    ping = AsyncMock(return_value="pong")
    monkeypatch.setattr(system.services, "ping_host", ping)

    update = DummyUpdate(chat_id=1, user_id=1)
    await system.cmd_ping(update, DummyContext(args=["-f"]))

    assert update.message.replies == ["❌ Invalid host. Use an IP address or hostname."]
    ping.assert_not_called()


@pytest.mark.asyncio
async def test_remind_list_cancel_create_and_cleanup(monkeypatch):
    monkeypatch.setattr(system, "guard_sensitive", allow_guard)
    monkeypatch.setattr(system, "delete_media_messages", AsyncMock(return_value=2))

    update = DummyUpdate(chat_id=1, user_id=1)
    context = DummyContext(args=["0.01", "drink", "water"])
    state = get_state(context.application)

    await system.cmd_remind(update, context)
    context.args = ["list"]
    await system.cmd_remind(update, context)
    reminder_id = state.get_reminders(1)[0]["id"]
    context.args = ["cancel", reminder_id]
    await system.cmd_remind(update, context)
    context.args = ["cancel", "missing"]
    await system.cmd_remind(update, context)

    await system.cmd_cleanup(update, context)
    state.track_media_message(1, 10)
    state.track_media_message(1, 11)
    await system.cmd_cleanup(update, context)

    replies = "\n".join(update.message.replies)
    assert "Reminder set" in replies
    assert "Your Reminders" in replies
    assert "cancelled" in replies
    assert "not found" in replies
    assert "No tracked media" in replies
    assert "Deleted 2/2" in replies


def test_draw_bar_clamps():
    assert system._draw_bar(-10, length=4) == "░░░░"
    assert system._draw_bar(50, length=4) == "██░░"
    assert system._draw_bar(150, length=4) == "████"


@pytest.mark.asyncio
async def test_cmd_health_end_to_end_real_service_and_utils(monkeypatch):
    monkeypatch.setattr(system, "guard_sensitive", allow_guard)
    monkeypatch.setattr(system.view, "render_health_chart", lambda data: None)
    monkeypatch.setattr(utils, "get_primary_ip", AsyncMock(return_value="192.168.1.5"))
    wan_mock = AsyncMock(return_value="203.0.113.10")
    monkeypatch.setattr(utils, "get_wan_ip", wan_mock)
    monkeypatch.setattr(utils, "get_temp", AsyncMock(return_value="42.5°C"))
    monkeypatch.setattr(utils, "human_uptime", lambda: "2d 1h 0m")
    monkeypatch.setattr(utils.os, "getloadavg", lambda: (0.5, 0.4, 0.3))
    monkeypatch.setattr(utils.psutil, "cpu_percent", lambda interval=0.5: 15.0)
    monkeypatch.setattr(
        utils.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(used=1024, total=2048, percent=50.0),
    )
    monkeypatch.setattr(
        utils.psutil,
        "disk_usage",
        lambda path: SimpleNamespace(used=100, total=200, percent=50.0),
    )
    monkeypatch.setattr(system.config, "WATCH_PATHS", ["/"])

    monkeypatch.setattr(system.config, "SHOW_WAN", False)
    update_no_wan = DummyUpdate(chat_id=1, user_id=1)
    await system.cmd_health(update_no_wan, DummyContext())
    wan_mock.assert_not_awaited()
    assert "192.168.1.5" in update_no_wan.message.replies[-1]
    assert "203.0.113.10" not in update_no_wan.message.replies[-1]

    monkeypatch.setattr(system.config, "SHOW_WAN", True)
    update_with_wan = DummyUpdate(chat_id=1, user_id=1)
    await system.cmd_health(update_with_wan, DummyContext())
    wan_mock.assert_awaited_once()
    assert "203.0.113.10" in update_with_wan.message.replies[-1]
