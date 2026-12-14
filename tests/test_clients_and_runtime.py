"""Tests for centralized HTTP/Docker client lifecycle and RuntimeState isolation."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

from tele_home_supervisor import (
    clients,
    intel,
    main,
    piratebay,
    protondb,
    scheduled,
    tmdb,
    torrentsources,
    utils,
)
from tele_home_supervisor.models.bot_state import BOT_STATE_KEY, BotState
from tele_home_supervisor.models.runtime_state import (
    RuntimeState,
    get_runtime_state,
    reset_runtime_state,
)


@pytest.mark.asyncio
async def test_shared_http_client_reused_and_closed_cleanly() -> None:
    await clients.close_http_clients()

    c_pb = piratebay._get_client()
    c_pdb = protondb._get_client()
    c_sched = scheduled._get_client()
    c_tmdb = tmdb._get_client()
    c_ts = torrentsources._get_client()
    c_intel = intel._get_client()

    assert c_pb is c_pdb is c_sched is c_tmdb is c_ts
    assert not c_pb.is_closed
    assert not c_intel.is_closed

    await clients.close_http_clients()

    assert c_pb.is_closed
    assert c_intel.is_closed

    # Subsequent call recreates a fresh open client
    recreated = piratebay._get_client()
    assert recreated is not c_pb
    assert not recreated.is_closed
    await clients.close_http_clients()


@pytest.mark.asyncio
async def test_close_all_closes_http_and_docker_clients(monkeypatch) -> None:
    await clients.close_http_clients()
    http_client = clients.get_http_client()
    fake_docker = Mock()
    monkeypatch.setattr(utils, "client", fake_docker)

    await clients.close_all()

    assert http_client.is_closed
    fake_docker.close.assert_called_once()
    assert utils.client is None


@pytest.mark.asyncio
async def test_post_shutdown_closes_managed_clients(monkeypatch) -> None:
    close_all_mock = AsyncMock()
    monkeypatch.setattr(main.clients, "close_all", close_all_mock)

    state = Mock()
    app = Mock()
    app.bot_data = {BOT_STATE_KEY: state}

    await main._post_shutdown(app)

    state.save.assert_called_once_with(force=True)
    close_all_mock.assert_awaited_once()


def test_runtime_state_isolation_and_bot_state_binding() -> None:
    reset_runtime_state()
    state_a = BotState()
    state_b = BotState()

    state_a.bind_runtime()
    assert get_runtime_state() is state_a.runtime
    assert torrentsources.set_forced_provider("BitSearch") is True
    assert torrentsources.get_forced_provider() == "BitSearch"

    # Binding a second BotState isolates provider overrides and caches
    state_b.bind_runtime()
    assert get_runtime_state() is state_b.runtime
    assert torrentsources.get_forced_provider() is None
    assert isinstance(state_b.runtime, RuntimeState)

    reset_runtime_state()
