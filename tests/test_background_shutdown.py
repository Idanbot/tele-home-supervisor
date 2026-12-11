"""Tests for the background graceful shutdown, heartbeat, and task lifecycle."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import DummyContext, DummyUpdate

from tele_home_supervisor import background
from tele_home_supervisor.handlers import ai, network, pc
from tele_home_supervisor.models.bot_state import BOT_STATE_KEY, BotState
from tele_home_supervisor.models.torrent_snapshot import TorrentSnapshot


@pytest.fixture(autouse=True)
def _reset_shutdown_flag():
    """Ensure the shutdown event is clean before/after each test."""
    background.reset_shutdown()
    yield
    background.reset_shutdown()


@pytest.mark.asyncio
async def test_interruptible_sleep_normal_timeout() -> None:
    """_interruptible_sleep returns False when timeout elapses normally."""
    result = await background._interruptible_sleep(0.05)
    assert result is False


@pytest.mark.asyncio
async def test_interruptible_sleep_zero_or_negative() -> None:
    """_interruptible_sleep handles zero/negative durations without blocking."""
    assert await background._interruptible_sleep(0.0) is False
    background.request_shutdown()
    assert await background._interruptible_sleep(0.0) is True


@pytest.mark.asyncio
async def test_interruptible_sleep_shutdown_requested() -> None:
    """_interruptible_sleep returns True immediately when shutdown is set."""
    background.request_shutdown()
    start = time.monotonic()
    result = await background._interruptible_sleep(10.0)
    assert result is True
    assert (time.monotonic() - start) < 0.5


@pytest.mark.asyncio
async def test_interruptible_sleep_wakes_immediately_mid_sleep() -> None:
    """Calling request_shutdown wakes an active long sleep without 1s polling lag."""
    sleeper = asyncio.create_task(background._interruptible_sleep(60.0))
    await asyncio.sleep(0.01)

    start = time.monotonic()
    background.request_shutdown()
    result = await sleeper
    elapsed = time.monotonic() - start

    assert result is True
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_request_shutdown_sets_flag() -> None:
    assert background.is_shutdown_requested() is False
    background.request_shutdown()
    assert background.is_shutdown_requested() is True


@pytest.mark.asyncio
async def test_cancel_tasks_clears_state() -> None:
    state = BotState()

    async def _dummy_loop():
        while True:
            await asyncio.sleep(0.01)

    task = asyncio.create_task(_dummy_loop())
    state.tasks["test_task"] = task

    await background.cancel_tasks(state)

    assert state.tasks == {}
    assert task.cancelled()
    assert background.is_shutdown_requested() is True


@pytest.mark.asyncio
async def test_cancel_tasks_handles_already_done() -> None:
    """cancel_tasks should not error on tasks that finished before cancel."""
    state = BotState()

    async def _instant():
        return

    task = asyncio.create_task(_instant())
    await task  # let it complete
    state.tasks["done_task"] = task

    await background.cancel_tasks(state)
    assert state.tasks == {}


@pytest.mark.asyncio
async def test_ensure_started_resets_shutdown_and_keeps_waiters_attached(
    tmp_path, monkeypatch
) -> None:
    """ensure_started clears prior shutdown and reuses the active loop's Event."""
    hb_file = tmp_path / "bot_heartbeat"
    monkeypatch.setattr(background, "_HEARTBEAT_FILE", hb_file)
    monkeypatch.setattr(background, "_snapshot_torrents", lambda: None)
    monkeypatch.setattr(background.settings, "ALLOWED_CHAT_IDS", set())
    monkeypatch.setattr(background.settings, "NETWORK_INVENTORY_TARGETS", [])

    state = BotState(_database_file=tmp_path / "state.sqlite3")
    state._state_loaded = True
    app = SimpleNamespace(bot_data={BOT_STATE_KEY: state}, bot=DummyContext().bot)

    background.request_shutdown()
    assert background.is_shutdown_requested() is True

    background.ensure_started(app)
    assert background.is_shutdown_requested() is False
    assert background._TASK_HEARTBEAT in state.tasks

    sleeper = asyncio.create_task(background._interruptible_sleep(60.0))
    await asyncio.sleep(0.02)

    event_before = background._get_shutdown_event()
    # Calling ensure_started again while running must not orphan active waiters.
    background.ensure_started(app)
    assert background._get_shutdown_event() is event_before

    start = time.monotonic()
    await background.cancel_tasks(state)
    assert await sleeper is True
    assert (time.monotonic() - start) < 0.5
    assert state.tasks == {}


@pytest.mark.asyncio
async def test_heartbeat_loop_runs_without_qbittorrent(tmp_path, monkeypatch) -> None:
    """Heartbeat writes timestamp file even when qBittorrent is unavailable."""
    hb_file = tmp_path / "bot_heartbeat"
    monkeypatch.setattr(background, "_HEARTBEAT_FILE", hb_file)
    monkeypatch.setattr(background, "_HEARTBEAT_INTERVAL_S", 60.0)
    monkeypatch.setattr(
        background,
        "get_manager",
        lambda: (_ for _ in ()).throw(RuntimeError("qbt unavailable")),
    )

    state = BotState(_database_file=tmp_path / "state.sqlite3")
    state._state_loaded = True
    state.last_heartbeat = 0.0
    app = SimpleNamespace(bot_data={BOT_STATE_KEY: state})

    task = asyncio.create_task(background._heartbeat_loop(app))
    await asyncio.sleep(0.02)

    assert hb_file.exists()
    written_ts = float(hb_file.read_text(encoding="utf-8"))
    assert abs(time.time() - written_ts) < 5.0
    assert state.last_heartbeat == written_ts
    assert not hb_file.with_name(f".{hb_file.name}.tmp").exists()

    background.request_shutdown()
    await task


@pytest.mark.asyncio
async def test_torrent_completion_loop_does_not_write_heartbeat(
    tmp_path, monkeypatch
) -> None:
    """Torrent completion polling should no longer touch the container heartbeat file."""
    hb_file = tmp_path / "bot_heartbeat"
    monkeypatch.setattr(background, "_HEARTBEAT_FILE", hb_file)
    monkeypatch.setattr(background, "_POLL_INTERVAL_S", 0.01)

    calls = 0

    def fake_snapshot():
        nonlocal calls
        calls += 1
        snap = TorrentSnapshot(
            torrent_hash="abc",
            name="Ubuntu",
            is_complete=(calls >= 2),
            total_size=100,
            downloaded=100 if calls >= 2 else 50,
        )
        if calls >= 2:
            background.request_shutdown()
        return {"abc": snap}

    monkeypatch.setattr(background, "_snapshot_torrents", fake_snapshot)
    state = BotState(_database_file=tmp_path / "state.sqlite3")
    state._state_loaded = True
    app = SimpleNamespace(bot_data={BOT_STATE_KEY: state}, bot=DummyContext().bot)

    await background._torrent_completion_loop(app)

    assert calls >= 2
    assert not hb_file.exists()


@pytest.mark.asyncio
async def test_track_task_unique_keys_auto_cleanup() -> None:
    """Unique dynamic tasks get distinct keys and auto-clean on completion."""
    state = BotState()

    async def _quick():
        await asyncio.sleep(0)

    t1 = asyncio.create_task(_quick())
    t2 = asyncio.create_task(_quick())
    k1 = background.track_task(state, "power_watch:1:host", t1, unique=True)
    k2 = background.track_task(state, "power_watch:1:host", t2, unique=True)

    assert k1 != k2
    assert k1 in state.tasks
    assert k2 in state.tasks

    await asyncio.gather(t1, t2)
    await asyncio.sleep(0)
    assert state.tasks == {}


@pytest.mark.asyncio
async def test_cancel_tasks_cancels_all_dynamic_handler_tasks(
    tmp_path, monkeypatch
) -> None:
    """Shutdown cancels pc1, power-state watch, and Ollama pull dynamic tasks."""
    state = BotState(_database_file=tmp_path / "state.sqlite3")
    state._state_loaded = True

    context = DummyContext()
    context.user_data = {}
    context.application.bot_data[BOT_STATE_KEY] = state
    context.application.create_task = asyncio.create_task

    # 1. Start pc1:{chat_id} dynamic task
    monkeypatch.setattr(pc, "get_state", lambda _app: state)
    monkeypatch.setattr(pc, "guard_sensitive", AsyncMock(return_value=True))
    monkeypatch.setattr(
        pc,
        "_target",
        lambda: network._ResolvedWolRequest(
            ok=True, mac="aa:bb:cc:dd:ee:ff", ping_host="192.168.1.10"
        ),
    )
    monkeypatch.setattr(network, "_ping_once", AsyncMock(return_value=False))
    monkeypatch.setattr(network, "_send_wol_packet", AsyncMock())

    pc_update = DummyUpdate(chat_id=123, user_id=123)
    pc_update.callback_query = SimpleNamespace(
        message=pc_update.message, data="pc1:wake"
    )
    await pc.handle_pc_callback(pc_update, context)
    pc_task = state.tasks.get("pc1:123")
    assert isinstance(pc_task, asyncio.Task)

    # 2. Start _schedule_power_state_watch dynamic task
    monkeypatch.setattr(network.config, "WOL_VERIFY_TIMEOUT_S", 60.0)
    monkeypatch.setattr(network.config, "WOL_VERIFY_INTERVAL_S", 10.0)
    network._schedule_power_state_watch(
        context, chat_id=123, host="192.168.1.10", online=True
    )
    watch_tasks = [
        task
        for key, task in state.tasks.items()
        if key.startswith("power_watch:123:192.168.1.10:")
    ]
    assert len(watch_tasks) == 1
    watch_task = watch_tasks[0]
    assert isinstance(watch_task, asyncio.Task)

    # 3. Start cmd_ollamapull dynamic task
    monkeypatch.setattr(ai, "guard", AsyncMock(return_value=True))

    async def _slow_pull(*_args, **_kwargs):
        await asyncio.sleep(60.0)

    monkeypatch.setattr(ai, "_run_ollama_pull", _slow_pull)
    ai_update = DummyUpdate(chat_id=123, user_id=123)
    context.args = ["llama3.2"]
    await ai.cmd_ollamapull(ai_update, context)
    pull_task = state.tasks.get("ollama_pull")
    assert isinstance(pull_task, asyncio.Task)
    assert ai._OLLAMA_PULL_KEY in context.application.bot_data

    # Allow all dynamic tasks to start running before cancelling
    await asyncio.sleep(0.02)

    await background.cancel_tasks(state)

    assert pc_task.cancelled()
    assert watch_task.cancelled()
    assert pull_task.cancelled()
    assert state.tasks == {}
    assert ai._OLLAMA_PULL_KEY not in context.application.bot_data
