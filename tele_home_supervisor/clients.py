"""Centralized lifecycle management for shared HTTP and Docker clients."""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_HTTP_CLIENTS: dict[str, httpx.AsyncClient] = {}


def get_http_client(
    name: str = "default",
    *,
    timeout: httpx.Timeout | float | None = None,
    follow_redirects: bool = False,
    headers: dict[str, str] | None = None,
    retries: int = 2,
) -> httpx.AsyncClient:
    """Return a shared, lazily-created ``httpx.AsyncClient`` for *name*.

    Recreates the client transparently if a previously registered client was
    closed (for example after shutdown or between tests).
    """
    client = _HTTP_CLIENTS.get(name)
    if client is None or client.is_closed:
        kwargs: dict[str, Any] = {
            "timeout": _DEFAULT_TIMEOUT if timeout is None else timeout,
            "follow_redirects": follow_redirects,
            "transport": httpx.AsyncHTTPTransport(retries=retries),
        }
        if headers:
            kwargs["headers"] = headers
        client = httpx.AsyncClient(**kwargs)
        _HTTP_CLIENTS[name] = client
    return client


async def close_http_clients() -> None:
    """Close all managed ``httpx.AsyncClient`` instances and clear the registry."""
    clients_to_close = list(_HTTP_CLIENTS.items())
    _HTTP_CLIENTS.clear()
    for name, client in clients_to_close:
        if client.is_closed:
            continue
        try:
            await client.aclose()
        except Exception:
            logger.warning("Failed to close HTTP client %r", name, exc_info=True)


def close_docker_client() -> None:
    """Close the shared Docker SDK client if initialized."""
    from . import utils

    utils.close_docker_client()


async def close_all() -> None:
    """Close all managed HTTP clients and the shared Docker SDK client."""
    await close_http_clients()
    close_docker_client()
