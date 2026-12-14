"""Business logic services.

These functions are now async. They await async `utils` functions or run
synchronous logic (like qBittorrent) in threads.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any

from . import piratebay, protondb, tmdb, utils
from . import torrent as torrent_mod

# Simple in-memory cache for Steam search results
_STEAM_SEARCH_CACHE: OrderedDict[str, tuple[float, list[protondb.SteamGame]]] = (
    OrderedDict()
)
_STEAM_SEARCH_CACHE_TTL = 300  # 5 minutes
_STEAM_SEARCH_CACHE_MAX = 50


def _get_cached_steam_search(query: str) -> list[protondb.SteamGame] | None:
    """Get cached Steam search result if still valid."""
    query_lower = query.lower().strip()
    entry = _STEAM_SEARCH_CACHE.get(query_lower)
    if not entry:
        return None
    ts, results = entry
    if time.monotonic() - ts > _STEAM_SEARCH_CACHE_TTL:
        _STEAM_SEARCH_CACHE.pop(query_lower, None)
        return None
    return results


def _cache_steam_search(query: str, results: list[protondb.SteamGame]) -> None:
    """Cache Steam search result."""
    query_lower = query.lower().strip()
    _STEAM_SEARCH_CACHE[query_lower] = (time.monotonic(), results)
    # Prune old entries
    while len(_STEAM_SEARCH_CACHE) > _STEAM_SEARCH_CACHE_MAX:
        _STEAM_SEARCH_CACHE.popitem(last=False)


async def host_health(
    show_wan: bool = False, watch_paths: list[str] | None = None
) -> utils.HostHealth:
    return await utils.host_health(watch_paths=watch_paths, show_wan=show_wan)


async def get_disk_usage_stats(watch_paths: list[str]) -> list[dict]:
    return await utils.get_disk_usage_stats(watch_paths)


async def ping_host(host: str, count: int = 3) -> str:
    return await utils.ping_host(host, count)


async def list_containers() -> list[dict[str, Any]]:
    return await utils.list_containers_basic()


async def container_stats_rich() -> list[dict[str, str]]:
    return await utils.container_stats_rich()


async def get_container_logs(container_name: str, lines: int = 50) -> str:
    return await utils.get_container_logs(container_name, lines)


async def get_container_logs_full(
    container_name: str,
    since: int | None = None,
    *,
    max_lines: int | None = None,
    max_bytes: int | None = None,
) -> str:
    return await utils.get_container_logs_full(
        container_name, since=since, max_lines=max_lines, max_bytes=max_bytes
    )


async def healthcheck_container(container_name: str) -> str:
    return await utils.healthcheck_container(container_name)


async def get_container_inspect(container_name: str) -> dict:
    return await utils.get_container_inspect(container_name)


async def get_uptime_info() -> str:
    return await utils.get_uptime_info()


async def get_version_info() -> dict[str, str]:
    return await utils.get_version_info()


async def container_names() -> set[str]:
    return await utils.list_container_names()


async def get_listening_ports() -> str:
    return await utils.get_listening_ports()


async def get_cpu_temp() -> str:
    return await utils.get_cpu_temp()


async def get_top_processes() -> str:
    return await utils.get_top_processes()


async def dns_lookup(name: str) -> str:
    return await utils.dns_lookup(name)


async def traceroute_host(host: str, max_hops: int = 20) -> str:
    return await utils.traceroute_host(host, max_hops)


async def speedtest_download(mb: int = 100) -> str:
    return await utils.speedtest_download(mb)


async def piratebay_top(
    category: str | None = None, debug_sink=None
) -> list[dict[str, Any]]:
    return await piratebay.top(category, debug_sink)


async def piratebay_search(query: str, debug_sink=None) -> list[dict[str, Any]]:
    return await piratebay.search(query, debug_sink)


async def piratebay_site_search(query: str, debug_sink=None) -> list[dict[str, Any]]:
    return await piratebay.search_site(query, debug_sink)


async def tmdb_trending_movies(page: int = 1) -> dict[str, Any]:
    return await tmdb.trending_movies(page)


async def tmdb_trending_shows(page: int = 1) -> dict[str, Any]:
    return await tmdb.trending_shows(page)


async def tmdb_in_cinema(page: int = 1) -> dict[str, Any]:
    return await tmdb.in_cinema(page)


async def tmdb_search_multi(query: str, page: int = 1) -> dict[str, Any]:
    return await tmdb.search_multi(query, page)


async def tmdb_movie_details(movie_id: int) -> dict[str, Any]:
    return await tmdb.movie_details(movie_id)


async def tmdb_tv_details(tv_id: int) -> dict[str, Any]:
    return await tmdb.tv_details(tv_id)


async def protondb_search(query: str) -> list[protondb.SteamGame]:
    """Search Steam games with caching."""
    cached = _get_cached_steam_search(query)
    if cached:
        return cached
    # Now async
    games = await protondb.search_steam_games(query)
    _cache_steam_search(query, games)
    return games


async def protondb_summary(appid: int | str) -> protondb.ProtonDBSummary | None:
    return await protondb.get_protondb_summary(appid)


async def steam_app_details(appid: int | str) -> protondb.SteamAppDetails | None:
    return await protondb.get_steam_app_details(appid)


async def steam_player_count(appid: int | str) -> int | None:
    return await protondb.get_steam_player_count(appid)


# Torrent helpers (Sync wrappers)


async def torrent_add(magnet: str, save_path: str = "/downloads") -> str:
    return await asyncio.to_thread(_call_with_mgr, "add_magnet", magnet, save_path)


async def torrent_status() -> str:
    return await asyncio.to_thread(_call_with_mgr, "get_status")


async def torrent_stop(name_substr: str) -> str:
    return await asyncio.to_thread(_call_with_mgr, "stop_by_name", name_substr)


async def torrent_start(name_substr: str) -> str:
    return await asyncio.to_thread(_call_with_mgr, "start_by_name", name_substr)


async def torrent_names() -> set[str]:
    def _get():
        mgr = torrent_mod.get_manager()
        if mgr is None or mgr.qbt_client is None:
            return set()
        try:
            torrents = mgr.qbt_client.torrents_info() or []
            return {
                str(getattr(t, "name", "") or "")
                for t in torrents
                if getattr(t, "name", None)
            }
        except Exception:
            torrent_mod.reset_manager()
            return set()

    return await asyncio.to_thread(_get)


async def torrent_preview(name_substr: str) -> str:
    return await asyncio.to_thread(_call_with_mgr, "preview_by_name", name_substr)


async def torrent_delete(name_substr: str, delete_files: bool = True) -> str:
    return await asyncio.to_thread(
        _call_with_mgr, "delete_by_name", name_substr, delete_files=delete_files
    )


async def torrent_stop_by_hash(torrent_hash: str) -> str:
    return await asyncio.to_thread(_call_with_mgr, "stop_by_hash", torrent_hash)


async def torrent_start_by_hash(torrent_hash: str) -> str:
    return await asyncio.to_thread(_call_with_mgr, "start_by_hash", torrent_hash)


async def torrent_info_by_hash(torrent_hash: str) -> str:
    return await asyncio.to_thread(_call_with_mgr, "info_by_hash", torrent_hash)


async def torrent_delete_by_hash(torrent_hash: str, delete_files: bool = True) -> str:
    return await asyncio.to_thread(
        _call_with_mgr, "delete_by_hash", torrent_hash, delete_files=delete_files
    )


async def get_torrent_list() -> list[dict]:
    """Get list of torrents for inline keyboard."""

    def _get():
        mgr = torrent_mod.get_manager()
        if mgr is None:
            return []
        return mgr.get_torrent_list()

    return await asyncio.to_thread(_get)


async def torrent_preview_missing() -> str:
    """Preview torrents with missingFiles state."""
    return await asyncio.to_thread(_call_with_mgr, "preview_missing_files")


async def torrent_clean_missing(delete_files: bool = True) -> str:
    """Delete all torrents with missingFiles state."""
    return await asyncio.to_thread(
        _call_with_mgr, "clean_missing_files", delete_files=delete_files
    )


def _call_with_mgr(method_name: str, *args, **kwargs) -> str:
    """Call *method_name* on the shared TorrentManager.

    Uses the cached connection and retries once on failure (the session
    may have expired).
    """
    for attempt in range(2):
        mgr = torrent_mod.get_manager()
        if mgr is None:
            return "Failed to connect to qBittorrent."
        method = getattr(mgr, method_name, None)
        if not callable(method):
            return "Internal error: invalid torrent operation"
        try:
            return str(method(*args, **kwargs))
        except Exception:
            if attempt == 0:
                torrent_mod.reset_manager()
                continue
            raise
    return "Failed to connect to qBittorrent."  # unreachable; satisfies type checker
