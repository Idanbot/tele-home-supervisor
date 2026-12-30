"""Central configuration for tele_home_supervisor."""

from __future__ import annotations

import json
import logging
import os
import posixpath
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .models.managed_host import ManagedHost
from .models.settings import Settings

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Asia/Jerusalem"
DEFAULT_INTEL_WEATHER_LOCATIONS: list[dict[str, float | str]] = [
    {"name": "Haifa", "lat": 32.7940, "lon": 34.9896},
    {"name": "Omer", "lat": 31.2464, "lon": 34.7961},
    {"name": "Tel Aviv", "lat": 32.0853, "lon": 34.7818},
]


def _split_ints(s: str) -> set[int]:
    out: set[int] = set()
    for part in (s or "").split(","):
        p = part.strip()
        if not p:
            continue
        try:
            out.add(int(p))
        except ValueError:
            continue
    return out


def _read_optional_int(name: str) -> int | None:
    value = (os.environ.get(name) or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _split_paths(s: str) -> list[str]:
    return [p.strip() for p in (s or "/,/srv/media").split(",") if p.strip()]


def _split_csv(s: str) -> list[str]:
    return [p.strip() for p in (s or "").split(",") if p.strip()]


DEFAULT_TORRENT_SAVE_PATHS = ["/downloads"]


def _read_save_paths(raw: str, name: str) -> list[str]:
    """Parse a CSV of absolute directory roots, dropping invalid entries."""
    roots: list[str] = []
    for part in _split_csv(raw):
        if not part.startswith("/") or "\x00" in part or "\\" in part:
            logger.warning("%s entry %r is not an absolute path; ignoring.", name, part)
            continue
        normalized = posixpath.normpath(part)
        if normalized not in roots:
            roots.append(normalized)
    return roots


def _strip_outer_quotes(value: str) -> str:
    text = (value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1].strip()
    return text


def _read_optional_float(name: str, default: float) -> float:
    value = (os.environ.get(name) or "").strip()
    if not value:
        return default
    try:
        return float(value)
    except Exception:
        return default


def _normalize_aliases(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return tuple(_split_csv(raw))
    if isinstance(raw, list):
        return tuple(str(item).strip() for item in raw if str(item).strip())
    return ()


def _read_intel_weather_locations(raw: str) -> list[dict[str, float | str]]:
    payload = _strip_outer_quotes(raw)
    if not payload:
        return [dict(loc) for loc in DEFAULT_INTEL_WEATHER_LOCATIONS]
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        logger.warning("Invalid INTEL_WEATHER_LOCATIONS_JSON: %s", exc)
        return [dict(loc) for loc in DEFAULT_INTEL_WEATHER_LOCATIONS]
    if not isinstance(data, list):
        logger.warning("INTEL_WEATHER_LOCATIONS_JSON must be a JSON array.")
        return [dict(loc) for loc in DEFAULT_INTEL_WEATHER_LOCATIONS]

    locations: list[dict[str, float | str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            lat = float(item["lat"])
            lon = float(item["lon"])
        except KeyError, TypeError, ValueError:
            continue
        locations.append({"name": name, "lat": lat, "lon": lon})
    return locations or [dict(loc) for loc in DEFAULT_INTEL_WEATHER_LOCATIONS]


def _read_managed_hosts_json(raw: str) -> list[ManagedHost]:
    payload = _strip_outer_quotes(raw)
    if not payload:
        return []
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        logger.warning("Invalid MANAGED_HOSTS_JSON: %s", exc)
        return []
    if not isinstance(data, list):
        logger.warning("MANAGED_HOSTS_JSON must be a JSON array of host objects.")
        return []

    hosts: list[ManagedHost] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        ping_host = str(
            item.get("ping_host") or item.get("host") or item.get("ip") or ""
        ).strip()
        mac = str(item.get("mac") or "").strip()
        wol_broadcast_ip = str(
            item.get("wol_broadcast_ip") or item.get("broadcast_ip") or ""
        ).strip()
        try:
            wol_port = int(item.get("wol_port", item.get("port", 9)) or 9)
        except Exception:
            wol_port = 9
        ssh_target = str(
            item.get("ssh_target") or item.get("shutdown_ssh_target") or ""
        ).strip()
        try:
            ssh_port = int(
                item.get("ssh_port", item.get("shutdown_ssh_port", 22)) or 22
            )
        except Exception:
            ssh_port = 22
        shutdown_command = str(
            item.get("shutdown_command")
            or item.get("wol_shutdown_remote_cmd")
            or item.get("command")
            or ""
        ).strip()
        ssh_password = str(
            item.get("ssh_password") or item.get("password") or ""
        ).strip()
        ssh_password_env = str(
            item.get("ssh_password_env") or item.get("password_env") or ""
        ).strip()
        aliases = _normalize_aliases(item.get("aliases"))
        hosts.append(
            ManagedHost(
                name=name,
                ping_host=ping_host,
                mac=mac,
                wol_broadcast_ip=wol_broadcast_ip,
                wol_port=wol_port,
                ssh_target=ssh_target,
                ssh_port=ssh_port,
                shutdown_command=shutdown_command,
                ssh_password=ssh_password,
                ssh_password_env=ssh_password_env,
                aliases=aliases,
            )
        )
    return hosts


def _legacy_wol_host() -> ManagedHost | None:
    wol_target_ip = (os.environ.get("WOL_TARGET_IP") or "").strip()
    wol_target_mac = (os.environ.get("WOL_TARGET_MAC") or "").strip()
    wol_broadcast_ip = (os.environ.get("WOL_BROADCAST_IP") or "").strip()
    wol_ssh_target = (os.environ.get("WOL_SSH_TARGET") or "").strip()
    wol_ssh_password = (os.environ.get("WOL_SSH_PASSWORD") or "").strip()
    wol_shutdown_remote_cmd = (os.environ.get("WOL_SHUTDOWN_REMOTE_CMD") or "").strip()
    try:
        wol_port = int((os.environ.get("WOL_PORT") or "9").strip() or "9")
    except Exception:
        wol_port = 9
    try:
        wol_ssh_port = int((os.environ.get("WOL_SSH_PORT") or "22").strip() or "22")
    except Exception:
        wol_ssh_port = 22
    if not any(
        [
            wol_target_ip,
            wol_target_mac,
            wol_broadcast_ip,
            wol_ssh_target,
            wol_ssh_password,
            wol_shutdown_remote_cmd,
        ]
    ):
        return None
    return ManagedHost(
        name="default",
        ping_host=wol_target_ip,
        mac=wol_target_mac,
        wol_broadcast_ip=wol_broadcast_ip,
        wol_port=wol_port,
        ssh_target=wol_ssh_target,
        ssh_port=wol_ssh_port,
        shutdown_command=wol_shutdown_remote_cmd,
        ssh_password_env="WOL_SSH_PASSWORD" if wol_ssh_password else "",
    )


@lru_cache(maxsize=1)
def _cached_get_settings() -> Settings:
    """Read configuration from environment variables (memoized)."""
    token = os.environ.get("BOT_TOKEN") or None
    owner_id = _read_optional_int("OWNER_ID")
    allowed = _split_ints(os.environ.get("ALLOWED_CHAT_IDS", ""))
    blocked = _split_ints(os.environ.get("BLOCKED_IDS", ""))
    try:
        rate_limit = float(os.environ.get("RATE_LIMIT_S", "1.0") or "1.0")
    except Exception:
        rate_limit = 1.0
    show_wan = os.environ.get("SHOW_WAN", "false").lower() in {"1", "true", "yes"}
    watch_paths = _split_paths(os.environ.get("WATCH_PATHS", "/,/srv/media"))

    # qBittorrent
    qbt_host = os.environ.get("QBT_HOST") or "qbittorrent"
    qbt_port_raw = (os.environ.get("QBT_PORT") or "8080").strip()
    try:
        qbt_port = int(qbt_port_raw) if qbt_port_raw else 8080
    except Exception:
        qbt_port = 8080

    qbt_user = os.environ.get("QBT_USER")
    qbt_pass = os.environ.get("QBT_PASS")

    # Warn about default qBittorrent credentials if they are being used by omission
    if qbt_user is None:
        logger.debug("QBT_USER not set, using default 'admin'")
        qbt_user = "admin"
    if qbt_pass is None:
        logger.debug("QBT_PASS not set, using default 'adminadmin'")
        qbt_pass = "adminadmin"  # noqa: S105 # nosec B105

    try:
        qbt_timeout = float(os.environ.get("QBT_TIMEOUT_S", "8") or "8")
    except Exception:
        qbt_timeout = 8.0
    qbt_ban_duration = _read_optional_float("QBT_BAN_DURATION_S", 300.0)
    torrent_save_paths = _read_save_paths(
        os.environ.get("TORRENT_SAVE_PATHS", ""), "TORRENT_SAVE_PATHS"
    ) or list(DEFAULT_TORRENT_SAVE_PATHS)

    # Ollama
    ollama_host = os.environ.get("OLLAMA_HOST") or "http://localhost:11434"
    ollama_allowed_hosts = _split_csv(os.environ.get("OLLAMA_ALLOWED_HOSTS", ""))
    ollama_model = os.environ.get("OLLAMA_MODEL") or "llama2"
    bot_auth_totp_secret = os.environ.get("BOT_AUTH_TOTP_SECRET") or None
    try:
        bot_auth_ttl_hours = float(os.environ.get("BOT_AUTH_TTL_HOURS", "168") or "168")
    except Exception:
        bot_auth_ttl_hours = 168.0
    try:
        bot_auto_delete_media_hours = float(
            os.environ.get("BOT_AUTO_DELETE_MEDIA_HOURS", "24") or "24"
        )
    except Exception:
        bot_auto_delete_media_hours = 24.0
    alert_ping_lan = _split_csv(os.environ.get("ALERT_PING_LAN_TARGETS", ""))
    alert_ping_wan = _split_csv(os.environ.get("ALERT_PING_WAN_TARGETS", ""))
    managed_hosts = _read_managed_hosts_json(os.environ.get("MANAGED_HOSTS_JSON", ""))
    legacy_host = _legacy_wol_host()
    if legacy_host is not None and not any(
        host.name == legacy_host.name for host in managed_hosts
    ):
        managed_hosts.append(legacy_host)
    default_managed_host_name = (os.environ.get("DEFAULT_MANAGED_HOST") or "").strip()
    if not default_managed_host_name and len(managed_hosts) == 1:
        default_managed_host_name = managed_hosts[0].name
    wol_verify_timeout_s = _read_optional_float("WOL_VERIFY_TIMEOUT_S", 180.0)
    wol_verify_interval_s = _read_optional_float("WOL_VERIFY_INTERVAL_S", 5.0)
    network_inventory_targets = _split_csv(
        os.environ.get("NETWORK_INVENTORY_TARGETS", "")
    )
    network_inventory_interval_s = _read_optional_float(
        "NETWORK_INVENTORY_INTERVAL_S", 6 * 3600.0
    )
    network_inventory_retention_days = _read_optional_float(
        "NETWORK_INVENTORY_RETENTION_DAYS", 14.0
    )
    network_inventory_max_scans = _read_optional_int(
        "NETWORK_INVENTORY_MAX_SCANS_PER_DEVICE"
    )
    if network_inventory_max_scans is None or network_inventory_max_scans <= 0:
        network_inventory_max_scans = 20
    network_inventory_scan_timeout_s = _read_optional_int(
        "NETWORK_INVENTORY_SCAN_TIMEOUT_S"
    )
    if (
        network_inventory_scan_timeout_s is None
        or network_inventory_scan_timeout_s <= 0
    ):
        network_inventory_scan_timeout_s = 300
    network_inventory_nmap_args = _split_csv(
        os.environ.get("NETWORK_INVENTORY_NMAP_ARGS", "-T3,-F,--open")
    )

    # TMDB
    tmdb_api_key = os.environ.get("TMDB_API_KEY", "")
    tmdb_base_url = os.environ.get(
        "TMDB_BASE_URL", "https://api.themoviedb.org/3"
    ).rstrip("/")
    tmdb_user_agent = os.environ.get(
        "TMDB_USER_AGENT",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    )

    # PirateBay / TPB
    tpb_base_url = os.environ.get("TPB_BASE_URL", "https://thepiratebay.org").rstrip(
        "/"
    )
    tpb_api_base_url = os.environ.get("TPB_API_BASE_URL", "https://apibay.org").rstrip(
        "/"
    )
    tpb_api_base_urls = _split_csv(os.environ.get("TPB_API_BASE_URLS", ""))
    tpb_user_agent = os.environ.get(
        "TPB_USER_AGENT",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    )
    tpb_cookie = os.environ.get("TPB_COOKIE", "")
    tpb_referer = os.environ.get("TPB_REFERER", "")

    # Cloudflare / Orange Echo
    orange_echo_base_url = os.environ.get(
        "ORANGE_ECHO_BASE_URL", "https://orange-echo.botbolidan.workers.dev"
    ).rstrip("/")
    orange_echo_api_key = os.environ.get("ORANGE_ECHO_API_KEY", "")

    data_dir = (os.environ.get("DATA_DIR") or "/app/data").strip() or "/app/data"

    # Guest WiFi (used by /wifiqr so the password never has to be typed in chat)
    wifi_guest_ssid = (os.environ.get("WIFI_GUEST_SSID") or "").strip()
    wifi_guest_password = (os.environ.get("WIFI_GUEST_PASSWORD") or "").strip()

    docker_log_max_lines = _read_optional_int("DOCKER_LOG_MAX_LINES")
    if docker_log_max_lines is None or docker_log_max_lines <= 0:
        docker_log_max_lines = 5000
    docker_log_max_bytes = _read_optional_int("DOCKER_LOG_MAX_BYTES")
    if docker_log_max_bytes is None or docker_log_max_bytes <= 0:
        docker_log_max_bytes = 5 * 1024 * 1024

    tz_name = (os.environ.get("TZ") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    intel_recipient_name = (
        os.environ.get("INTEL_RECIPIENT_NAME") or "Idan"
    ).strip() or "Idan"
    intel_weather_locations = _read_intel_weather_locations(
        os.environ.get("INTEL_WEATHER_LOCATIONS_JSON", "")
    )

    return Settings(
        BOT_TOKEN=token,
        OWNER_ID=owner_id,
        ALLOWED_CHAT_IDS=allowed,
        BLOCKED_IDS=blocked,
        RATE_LIMIT_S=rate_limit,
        SHOW_WAN=show_wan,
        WATCH_PATHS=watch_paths,
        QBT_HOST=qbt_host,
        QBT_PORT=qbt_port,
        QBT_USER=qbt_user,
        QBT_PASS=qbt_pass,
        QBT_TIMEOUT_S=qbt_timeout,
        QBT_BAN_DURATION_S=qbt_ban_duration,
        TORRENT_SAVE_PATHS=torrent_save_paths,
        OLLAMA_HOST=ollama_host,
        OLLAMA_ALLOWED_HOSTS=ollama_allowed_hosts,
        OLLAMA_MODEL=ollama_model,
        BOT_AUTH_TOTP_SECRET=bot_auth_totp_secret,
        BOT_AUTH_TTL_HOURS=bot_auth_ttl_hours,
        BOT_AUTO_DELETE_MEDIA_HOURS=bot_auto_delete_media_hours,
        ALERT_PING_LAN_TARGETS=alert_ping_lan,
        ALERT_PING_WAN_TARGETS=alert_ping_wan,
        WOL_TARGET_IP=legacy_host.ping_host if legacy_host is not None else "",
        WOL_TARGET_MAC=legacy_host.mac if legacy_host is not None else "",
        WOL_BROADCAST_IP=legacy_host.wol_broadcast_ip
        if legacy_host is not None
        else "",
        WOL_PORT=legacy_host.wol_port if legacy_host is not None else 9,
        WOL_SSH_TARGET=legacy_host.ssh_target if legacy_host is not None else "",
        WOL_SSH_PORT=legacy_host.ssh_port if legacy_host is not None else 22,
        WOL_SSH_PASSWORD=(os.environ.get("WOL_SSH_PASSWORD") or "").strip(),
        WOL_SHUTDOWN_REMOTE_CMD=legacy_host.shutdown_command
        if legacy_host is not None
        else "",
        WOL_VERIFY_TIMEOUT_S=wol_verify_timeout_s,
        WOL_VERIFY_INTERVAL_S=wol_verify_interval_s,
        DEFAULT_MANAGED_HOST=default_managed_host_name,
        MANAGED_HOSTS=managed_hosts,
        NETWORK_INVENTORY_TARGETS=network_inventory_targets,
        NETWORK_INVENTORY_INTERVAL_S=network_inventory_interval_s,
        NETWORK_INVENTORY_RETENTION_DAYS=network_inventory_retention_days,
        NETWORK_INVENTORY_MAX_SCANS_PER_DEVICE=network_inventory_max_scans,
        NETWORK_INVENTORY_SCAN_TIMEOUT_S=network_inventory_scan_timeout_s,
        NETWORK_INVENTORY_NMAP_ARGS=network_inventory_nmap_args,
        TMDB_API_KEY=tmdb_api_key,
        TMDB_BASE_URL=tmdb_base_url,
        TMDB_USER_AGENT=tmdb_user_agent,
        TPB_BASE_URL=tpb_base_url,
        TPB_API_BASE_URL=tpb_api_base_url,
        TPB_API_BASE_URLS=tpb_api_base_urls,
        TPB_USER_AGENT=tpb_user_agent,
        TPB_COOKIE=tpb_cookie,
        TPB_REFERER=tpb_referer,
        ORANGE_ECHO_BASE_URL=orange_echo_base_url,
        ORANGE_ECHO_API_KEY=orange_echo_api_key,
        DATA_DIR=data_dir,
        WIFI_GUEST_SSID=wifi_guest_ssid,
        WIFI_GUEST_PASSWORD=wifi_guest_password,
        DOCKER_LOG_MAX_LINES=docker_log_max_lines,
        DOCKER_LOG_MAX_BYTES=docker_log_max_bytes,
        TZ=tz_name,
        INTEL_RECIPIENT_NAME=intel_recipient_name,
        INTEL_WEATHER_LOCATIONS=intel_weather_locations,
    )


def get_settings() -> Settings:
    """Read configuration from environment variables (memoized)."""
    return _cached_get_settings()


def _clear_settings_cache() -> None:
    _cached_get_settings.cache_clear()
    g = globals()
    for name in (*_LEGACY_EXPORTS, *Settings.__dataclass_fields__):
        g.pop(name, None)


get_settings.cache_clear = _clear_settings_cache  # type: ignore[attr-defined]
get_settings.cache_info = _cached_get_settings.cache_info  # type: ignore[attr-defined]
get_settings.__wrapped__ = _cached_get_settings.__wrapped__  # type: ignore[attr-defined]


def _read_settings() -> Settings:
    """Read settings without the memoized compatibility layer."""
    return _cached_get_settings.__wrapped__()


def validate_settings() -> None:
    """Validate critical configuration and log warnings for issues."""
    s = get_settings()
    if s.BOT_TOKEN is None:
        logger.error("BOT_TOKEN environment variable is not set")
    if not s.ALLOWED_CHAT_IDS:
        logger.warning(
            "ALLOWED_CHAT_IDS is empty; guarded commands will be unauthorized."
        )
    if s.BOT_AUTH_TOTP_SECRET is None:
        logger.warning("BOT_AUTH_TOTP_SECRET is not set; /auth will be unavailable.")

    # High severity check for default QBT credentials
    if s.QBT_USER == "admin" and s.QBT_PASS == "adminadmin":  # noqa: S105 # nosec B105
        logger.warning(
            "CRITICAL SECURITY: Bot is using default qBittorrent credentials (admin/adminadmin). "
            "Please set QBT_USER and QBT_PASS environment variables."
        )

    if s.DEFAULT_MANAGED_HOST and not any(
        host.matches(s.DEFAULT_MANAGED_HOST) for host in s.MANAGED_HOSTS
    ):
        logger.warning(
            "DEFAULT_MANAGED_HOST=%s does not match any configured MANAGED_HOSTS entry.",
            s.DEFAULT_MANAGED_HOST,
        )

    for host in s.MANAGED_HOSTS:
        if host.ssh_password:
            logger.warning(
                "Managed host %r embeds an ssh_password inline; inline SSH "
                "passwords are deprecated. Use ssh_password_env or SSH keys instead.",
                host.name,
            )


def get_managed_host(name_or_alias: str) -> ManagedHost | None:
    """Return a configured managed host by name or alias."""
    needle = (name_or_alias or "").strip()
    if not needle:
        return None
    s = get_settings()
    for host in s.MANAGED_HOSTS:
        if host.matches(needle):
            return host
    return None


def default_managed_host() -> ManagedHost | None:
    """Return the configured default managed host, if any."""
    s = get_settings()
    if s.DEFAULT_MANAGED_HOST:
        host = get_managed_host(s.DEFAULT_MANAGED_HOST)
        if host is not None:
            return host
    if len(s.MANAGED_HOSTS) == 1:
        return s.MANAGED_HOSTS[0]
    return None


def get_data_dir() -> Path:
    """Return the configured data directory (defaults to /app/data)."""
    raw = (os.environ.get("DATA_DIR") or "").strip()
    if raw:
        return Path(raw)
    return Path(get_settings().DATA_DIR)


def get_timezone() -> ZoneInfo:
    """Return the configured ZoneInfo from TZ (defaults to Asia/Jerusalem)."""
    tz_name = (os.environ.get("TZ") or "").strip() or get_settings().TZ
    try:
        return ZoneInfo(tz_name)
    except Exception:
        logger.warning("Invalid TZ %r, falling back to %s", tz_name, DEFAULT_TIMEZONE)
        return ZoneInfo(DEFAULT_TIMEZONE)


# Support legacy module-level attribute access by proxying to get_settings()
class _SettingsProxy:
    def __getattr__(self, name: str) -> Any:
        return getattr(get_settings(), name)


settings = _SettingsProxy()

_LEGACY_EXPORTS: dict[str, str] = {
    "TOKEN": "BOT_TOKEN",  # noqa: S105 # nosec B105
    "ALLOWED": "ALLOWED_CHAT_IDS",
}


def __getattr__(name: str) -> Any:
    """Lazily resolve module-level config exports against ``get_settings()``."""
    target = _LEGACY_EXPORTS.get(name, name)
    s = get_settings()
    if hasattr(s, target):
        return getattr(s, target)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(
        set(globals())
        | set(_LEGACY_EXPORTS)
        | set(Settings.__dataclass_fields__.keys())
    )
