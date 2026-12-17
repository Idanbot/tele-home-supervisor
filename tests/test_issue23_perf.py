"""Tests for Issue #23 chart font caching, off-loop rendering, and parallel fetches."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import DummyContext, DummyUpdate

from tele_home_supervisor import charts, scheduled, torrentsources
from tele_home_supervisor.handlers import alerts as alerts_handler
from tele_home_supervisor.models.bot_state import BOT_STATE_KEY, BotState


def test_get_fonts_is_lru_cached(monkeypatch) -> None:
    charts._get_fonts.cache_clear()
    calls = 0

    def fake_truetype(path: str, size: int):
        nonlocal calls
        calls += 1
        return (path, size)

    monkeypatch.setattr(charts.ImageFont, "truetype", fake_truetype)
    try:
        first = charts._get_fonts()
        second = charts._get_fonts()
        assert first is second
        assert calls == 4  # Loaded once (4 font variants), not 8
    finally:
        charts._get_fonts.cache_clear()


@pytest.mark.asyncio
async def test_handler_offloads_chart_rendering_off_event_loop(
    monkeypatch, tmp_path
) -> None:
    loop_tid = threading.get_ident()
    render_tids: list[int] = []

    def spy_render(alert_history, rules):
        render_tids.append(threading.get_ident())
        return None

    monkeypatch.setattr(alerts_handler, "guard_sensitive", AsyncMock(return_value=True))
    monkeypatch.setattr(alerts_handler.view, "render_alerts_chart", spy_render)

    state = BotState(_database_file=tmp_path / "state.sqlite3")
    state._state_loaded = True
    context = DummyContext(args=["status"])
    context.application.bot_data[BOT_STATE_KEY] = state
    update = DummyUpdate(chat_id=1, user_id=1)

    await alerts_handler.cmd_alerts(update, context)

    assert len(render_tids) == 1
    assert render_tids[0] != loop_tid


@pytest.mark.asyncio
async def test_fetch_hackernews_stories_runs_concurrently_and_preserves_order() -> None:
    in_flight = 0
    max_in_flight = 0

    top_resp = MagicMock()
    top_resp.json.return_value = [1, 2, 3, 4]
    top_resp.raise_for_status = MagicMock()

    async def fake_get(url: str, **kwargs):
        nonlocal in_flight, max_in_flight
        if "topstories" in url:
            return top_resp
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            story_id = int(url.rsplit("/", 1)[-1].split(".")[0])
            if story_id == 3:
                raise RuntimeError("boom")
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {
                "title": f"Story {story_id}",
                "score": story_id * 10,
                "descendants": story_id,
            }
            return resp
        finally:
            in_flight -= 1

    client = MagicMock()
    client.get = AsyncMock(side_effect=fake_get)
    with patch("tele_home_supervisor.scheduled._get_client", return_value=client):
        stories = await scheduled.fetch_hackernews_stories(limit=4)

    assert [s["title"] for s in stories] == ["Story 1", "Story 2", "Story 4"]
    assert max_in_flight >= 2


@pytest.mark.asyncio
async def test_build_combined_game_offers_runs_concurrently(monkeypatch) -> None:
    in_flight = 0
    max_in_flight = 0

    async def make_section(label: str, image: str | None = None, fail: bool = False):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            if fail:
                raise RuntimeError(f"{label} down")
            return (f"<b>{label}</b>", [image] if image else [])
        finally:
            in_flight -= 1

    monkeypatch.setattr(
        scheduled,
        "fetch_epic_free_games",
        lambda: make_section("Epic", image="https://img.test/epic.jpg"),
    )
    monkeypatch.setattr(
        scheduled,
        "fetch_steam_free_games",
        lambda limit=5: make_section("Steam", fail=True),
    )
    monkeypatch.setattr(scheduled, "fetch_gog_free_games", lambda: make_section("GOG"))
    monkeypatch.setattr(
        scheduled, "fetch_humble_free_games", lambda: make_section("Humble")
    )

    body, image = await scheduled.build_combined_game_offers()

    assert max_in_flight >= 2
    assert image == "https://img.test/epic.jpg"
    assert body == "<b>Epic</b>\n\n<b>GOG</b>\n\n<b>Humble</b>"


@pytest.mark.asyncio
async def test_x1337_detail_fetches_bounded_concurrency(monkeypatch) -> None:
    source = torrentsources.X1337Source()
    in_flight = 0
    max_in_flight = 0

    async def fake_detail(url: str) -> str | None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            return f"magnet:?xt=urn:btih:{url[-1]}"
        finally:
            in_flight -= 1

    monkeypatch.setattr(source, "_get_magnet_from_detail_page", fake_detail)
    partials = [
        {
            "name": f"Item {i}",
            "detail_url": f"https://1337x.test/{i}",
            "seeders": 10 - i,
            "leechers": 1,
        }
        for i in range(6)
    ]

    results = await source._resolve_detail_magnets(partials, max_concurrency=3)

    assert [r.name for r in results] == [f"Item {i}" for i in range(6)]
    assert 2 <= max_in_flight <= 3


def test_dockerfile_installs_dejavu_fonts() -> None:
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "fonts-dejavu-core" in dockerfile
