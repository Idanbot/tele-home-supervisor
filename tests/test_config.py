import json
import logging
import os
from unittest import mock

import pytest

from tele_home_supervisor import config, intel


def test_settings_defaults():
    # Mock environment to be empty
    with mock.patch.dict(os.environ, {}, clear=True):
        settings = config._read_settings()
        assert settings.BOT_TOKEN is None
        assert settings.OWNER_ID is None
        assert settings.BLOCKED_IDS == set()
        assert settings.RATE_LIMIT_S == 1.0
        assert settings.QBT_HOST == "qbittorrent"
        assert settings.QBT_PORT == 8080
        assert settings.QBT_TIMEOUT_S == 8.0
        assert settings.OLLAMA_ALLOWED_HOSTS == []
        assert settings.WOL_TARGET_IP == ""
        assert settings.WOL_TARGET_MAC == ""
        assert settings.WOL_PORT == 9
        assert settings.WOL_SSH_TARGET == ""
        assert settings.WOL_SSH_PORT == 22
        assert settings.WOL_SSH_PASSWORD == ""
        assert settings.WOL_SHUTDOWN_REMOTE_CMD == ""
        assert settings.WOL_VERIFY_TIMEOUT_S == 180.0
        assert settings.WOL_VERIFY_INTERVAL_S == 5.0
        assert settings.DEFAULT_MANAGED_HOST == ""
        assert settings.MANAGED_HOSTS == []
        assert settings.NETWORK_INVENTORY_TARGETS == []
        assert settings.NETWORK_INVENTORY_INTERVAL_S == 21600.0
        assert settings.NETWORK_INVENTORY_RETENTION_DAYS == 14.0
        assert settings.NETWORK_INVENTORY_MAX_SCANS_PER_DEVICE == 20
        assert settings.NETWORK_INVENTORY_SCAN_TIMEOUT_S == 300
        assert settings.NETWORK_INVENTORY_NMAP_ARGS == ["-T3", "-F", "--open"]
        assert settings.DATA_DIR == "/app/data"
        assert settings.DOCKER_LOG_MAX_LINES == 5000
        assert settings.DOCKER_LOG_MAX_BYTES == 5 * 1024 * 1024
        assert settings.TZ == "Asia/Jerusalem"
        assert settings.INTEL_RECIPIENT_NAME == "Idan"
        assert len(settings.INTEL_WEATHER_LOCATIONS) == 3
        assert settings.TORRENT_SAVE_PATHS == ["/downloads"]
        assert settings.WIFI_GUEST_SSID == ""
        assert settings.WIFI_GUEST_PASSWORD == ""


def test_torrent_save_paths_parsing():
    env = {
        "TORRENT_SAVE_PATHS": "/media/torrents/, /downloads, relative/path, /a/../b",
    }
    with mock.patch.dict(os.environ, env, clear=True):
        settings = config._read_settings()
    # Trailing slashes are normalized, duplicates collapse, invalid entries are dropped.
    assert settings.TORRENT_SAVE_PATHS == ["/media/torrents", "/downloads", "/b"]

    with mock.patch.dict(os.environ, {"TORRENT_SAVE_PATHS": "relative"}, clear=True):
        settings = config._read_settings()
    assert settings.TORRENT_SAVE_PATHS == ["/downloads"]


def test_validate_settings_warns_on_inline_ssh_password(caplog, monkeypatch):
    hosts = [
        {
            "name": "gaming-pc",
            "ssh_target": "user@host",
            "ssh_password": "inline-secret-value",
        }
    ]
    with mock.patch.dict(
        os.environ, {"MANAGED_HOSTS_JSON": json.dumps(hosts)}, clear=True
    ):
        settings = config._read_settings()
    monkeypatch.setattr(config, "get_settings", lambda: settings)

    with caplog.at_level(logging.WARNING, logger=config.__name__):
        config.validate_settings()

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "gaming-pc" in message and "ssh_password" in message and "deprecated" in message
        for message in messages
    )
    assert not any("inline-secret-value" in message for message in messages)


def test_validate_settings_allows_ssh_password_env(caplog, monkeypatch):
    hosts = [
        {
            "name": "gaming-pc",
            "ssh_target": "user@host",
            "ssh_password_env": "GAMING_PC_SSH_PASSWORD",
        }
    ]
    with mock.patch.dict(
        os.environ, {"MANAGED_HOSTS_JSON": json.dumps(hosts)}, clear=True
    ):
        settings = config._read_settings()
    monkeypatch.setattr(config, "get_settings", lambda: settings)

    with caplog.at_level(logging.WARNING, logger=config.__name__):
        config.validate_settings()

    messages = [record.getMessage() for record in caplog.records]
    assert not any("deprecated" in message for message in messages)


def test_settings_custom():
    managed_hosts = [
        {
            "name": "gaming-pc",
            "ping_host": "192.168.1.10",
            "mac": "aa:bb:cc:dd:ee:ff",
            "wol_broadcast_ip": "192.168.1.255",
            "wol_port": 7,
            "ssh_target": "pc-user@192.168.1.10",
            "ssh_port": 2222,
            "ssh_password": "topsecret",
            "ssh_password_env": "PC1_SSH_PASSWORD",
            "shutdown_command": "sudo poweroff",
            "aliases": ["pc", "gaming"],
        }
    ]
    env = {
        "BOT_TOKEN": "123:ABC",
        "OWNER_ID": "999",
        "ALLOWED_CHAT_IDS": "123, 456",
        "BLOCKED_IDS": "111, 222",
        "RATE_LIMIT_S": "2.5",
        "SHOW_WAN": "true",
        "QBT_PORT": "9090",
        "QBT_TIMEOUT_S": "12.5",
        "OLLAMA_ALLOWED_HOSTS": "http://192.168.1.20:11434, ollama.lan",
        "MANAGED_HOSTS_JSON": json.dumps(managed_hosts),
        "DEFAULT_MANAGED_HOST": "gaming-pc",
        "WOL_VERIFY_TIMEOUT_S": "90",
        "WOL_VERIFY_INTERVAL_S": "2",
        "NETWORK_INVENTORY_TARGETS": "192.168.1.0/24,192.168.1.10",
        "NETWORK_INVENTORY_INTERVAL_S": "3600",
        "NETWORK_INVENTORY_RETENTION_DAYS": "7",
        "NETWORK_INVENTORY_MAX_SCANS_PER_DEVICE": "5",
        "NETWORK_INVENTORY_SCAN_TIMEOUT_S": "60",
        "NETWORK_INVENTORY_NMAP_ARGS": "-sn,-n",
        "DATA_DIR": "/var/lib/telebot",
        "DOCKER_LOG_MAX_LINES": "2000",
        "DOCKER_LOG_MAX_BYTES": "1048576",
    }
    with mock.patch.dict(os.environ, env, clear=True):
        settings = config._read_settings()
        assert settings.BOT_TOKEN == "123:ABC"
        assert settings.OWNER_ID == 999
        assert settings.ALLOWED_CHAT_IDS == {123, 456}
        assert settings.BLOCKED_IDS == {111, 222}
        assert settings.RATE_LIMIT_S == 2.5
        assert settings.SHOW_WAN is True
        assert settings.QBT_PORT == 9090
        assert settings.QBT_TIMEOUT_S == 12.5
        assert settings.OLLAMA_ALLOWED_HOSTS == [
            "http://192.168.1.20:11434",
            "ollama.lan",
        ]
        assert settings.DEFAULT_MANAGED_HOST == "gaming-pc"
        assert len(settings.MANAGED_HOSTS) == 1
        host = settings.MANAGED_HOSTS[0]
        assert host.name == "gaming-pc"
        assert host.ping_host == "192.168.1.10"
        assert host.mac == "aa:bb:cc:dd:ee:ff"
        assert host.wol_broadcast_ip == "192.168.1.255"
        assert host.wol_port == 7
        assert host.ssh_target == "pc-user@192.168.1.10"
        assert host.ssh_port == 2222
        assert host.ssh_password == "topsecret"
        assert host.ssh_password_env == "PC1_SSH_PASSWORD"
        assert host.shutdown_command == "sudo poweroff"
        assert host.aliases == ("pc", "gaming")
        assert settings.WOL_VERIFY_TIMEOUT_S == 90.0
        assert settings.WOL_VERIFY_INTERVAL_S == 2.0
        assert settings.NETWORK_INVENTORY_TARGETS == [
            "192.168.1.0/24",
            "192.168.1.10",
        ]
        assert settings.NETWORK_INVENTORY_INTERVAL_S == 3600.0
        assert settings.NETWORK_INVENTORY_RETENTION_DAYS == 7.0
        assert settings.NETWORK_INVENTORY_MAX_SCANS_PER_DEVICE == 5
        assert settings.NETWORK_INVENTORY_SCAN_TIMEOUT_S == 60
        assert settings.NETWORK_INVENTORY_NMAP_ARGS == ["-sn", "-n"]
        assert settings.DATA_DIR == "/var/lib/telebot"
        assert settings.DOCKER_LOG_MAX_LINES == 2000
        assert settings.DOCKER_LOG_MAX_BYTES == 1048576


def test_settings_custom_with_quoted_managed_hosts_json():
    managed_hosts = [
        {
            "name": "pc1",
            "ping_host": "192.0.2.29",
            "mac": "aa:bb:cc:dd:ee:29",
            "wol_broadcast_ip": "192.0.2.255",
            "wol_port": 9,
            "ssh_target": "user@192.0.2.29",
            "ssh_port": 22,
            "ssh_password": "secret123",
            "ssh_password_env": "PC1_SSH_PASSWORD",
            "shutdown_command": "sudo systemctl poweroff",
            "aliases": ["pc", "windows"],
        }
    ]
    env = {
        "MANAGED_HOSTS_JSON": "'" + json.dumps(managed_hosts) + "'",
        "DEFAULT_MANAGED_HOST": "pc1",
    }
    with mock.patch.dict(os.environ, env, clear=True):
        settings = config._read_settings()
        assert settings.DEFAULT_MANAGED_HOST == "pc1"
        assert len(settings.MANAGED_HOSTS) == 1
        host = settings.MANAGED_HOSTS[0]
        assert host.name == "pc1"
        assert host.ping_host == "192.0.2.29"
        assert host.mac == "aa:bb:cc:dd:ee:29"
        assert host.ssh_password == "secret123"
        assert host.ssh_password_env == "PC1_SSH_PASSWORD"
        assert host.aliases == ("pc", "windows")


def test_settings_legacy_wol_populates_default_managed_host():
    env = {
        "WOL_TARGET_IP": "192.168.1.10",
        "WOL_TARGET_MAC": "aa:bb:cc:dd:ee:ff",
        "WOL_BROADCAST_IP": "192.168.1.255",
        "WOL_PORT": "9",
        "WOL_SSH_TARGET": "pc-user@192.168.1.10",
        "WOL_SSH_PORT": "22",
        "WOL_SSH_PASSWORD": "hunter2",
        "WOL_SHUTDOWN_REMOTE_CMD": "sudo poweroff",
    }
    with mock.patch.dict(os.environ, env, clear=True):
        settings = config._read_settings()
        assert settings.DEFAULT_MANAGED_HOST == "default"
        assert len(settings.MANAGED_HOSTS) == 1
        host = settings.MANAGED_HOSTS[0]
        assert host.name == "default"
        assert host.ping_host == "192.168.1.10"
        assert host.mac == "aa:bb:cc:dd:ee:ff"
        assert settings.WOL_SSH_PASSWORD == "hunter2"
        assert host.ssh_password_env == "WOL_SSH_PASSWORD"


def test_lazy_config_exports_refresh_after_cache_clear(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "lazy-token-1")
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "-1001234567890, 42")
    config.get_settings.cache_clear()
    try:
        assert config.TOKEN == "lazy-token-1"
        assert config.ALLOWED == {-1001234567890, 42}

        monkeypatch.setenv("BOT_TOKEN", "lazy-token-2")
        config.get_settings.cache_clear()
        assert config.TOKEN == "lazy-token-2"

        with pytest.raises(AttributeError):
            _ = config.NON_EXISTENT_SETTING_XYZ
    finally:
        config.get_settings.cache_clear()


def test_timezone_and_intel_profile_configuration(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("INTEL_RECIPIENT_NAME", "Alex")
    monkeypatch.setenv(
        "INTEL_WEATHER_LOCATIONS_JSON",
        json.dumps([{"name": "London", "lat": 51.5072, "lon": -0.1276}]),
    )
    config.get_settings.cache_clear()
    try:
        assert str(config.get_timezone()) == "UTC"
        assert "Alex" in intel.get_greeting()
        assert config.INTEL_WEATHER_LOCATIONS == [
            {"name": "London", "lat": 51.5072, "lon": -0.1276}
        ]

        monkeypatch.setenv("TZ", "Not/A_Real_Zone")
        assert str(config.get_timezone()) == "Asia/Jerusalem"
    finally:
        config.get_settings.cache_clear()
