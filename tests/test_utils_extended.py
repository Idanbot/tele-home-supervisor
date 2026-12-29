from __future__ import annotations

import builtins
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from tele_home_supervisor import utils


@pytest.mark.asyncio
async def test_get_primary_ip_falls_back_to_psutil(monkeypatch):
    monkeypatch.setattr(utils, "_probe_primary_ip", lambda: None)
    monkeypatch.setattr(
        utils.psutil,
        "net_if_addrs",
        lambda: {
            "lo": [SimpleNamespace(family=socket.AF_INET, address="127.0.0.1")],
            "eth0": [SimpleNamespace(family=socket.AF_INET, address="192.168.1.5")],
        },
    )

    assert await utils.get_primary_ip() == "192.168.1.5"


@pytest.mark.asyncio
async def test_host_health_collects_expected_fields(monkeypatch):
    monkeypatch.setattr(utils, "get_primary_ip", AsyncMock(return_value="192.168.1.5"))
    monkeypatch.setattr(utils, "get_wan_ip", AsyncMock(return_value="8.8.8.8"))
    monkeypatch.setattr(utils, "get_temp", AsyncMock(return_value="45C"))
    monkeypatch.setattr(utils, "human_uptime", lambda: "1 day")
    monkeypatch.setattr(utils.os, "getloadavg", lambda: (1.0, 2.0, 3.0))
    monkeypatch.setattr(utils.psutil, "cpu_percent", lambda interval=0.2: 12.3)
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

    data = await utils.host_health(["/"], show_wan=True)

    assert data["lan_ip"] == "192.168.1.5"
    assert data["wan_ip"] == "8.8.8.8"
    assert data["cpu_pct"] == 12
    assert data["disks"] == ["/: 100.0 B/200.0 B (50%)"]


@pytest.mark.asyncio
async def test_host_health_skips_wan_lookup_by_default(monkeypatch):
    wan_mock = AsyncMock(return_value="8.8.8.8")
    monkeypatch.setattr(utils, "get_primary_ip", AsyncMock(return_value="192.168.1.5"))
    monkeypatch.setattr(utils, "get_wan_ip", wan_mock)
    monkeypatch.setattr(utils, "get_temp", AsyncMock(return_value="45C"))
    monkeypatch.setattr(utils, "human_uptime", lambda: "1 day")
    monkeypatch.setattr(utils.os, "getloadavg", lambda: (1.0, 2.0, 3.0))
    monkeypatch.setattr(utils.psutil, "cpu_percent", lambda interval=0.2: 12.3)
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

    data = await utils.host_health(["/"])

    wan_mock.assert_not_awaited()
    assert data["lan_ip"] == "192.168.1.5"
    assert data["wan_ip"] == "n/a"


@pytest.mark.asyncio
async def test_get_temp_reads_host_thermal_mount(monkeypatch, tmp_path):
    sensor = tmp_path / "temp"
    sensor.write_text("42500\n", encoding="utf-8")
    real_open = builtins.open

    monkeypatch.setattr(utils.os.path, "exists", lambda p: p == "/host_thermal/temp")

    def fake_open(path, *args, **kwargs):
        if path == "/host_thermal/temp":
            return real_open(sensor, *args, **kwargs)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)

    assert await utils.get_temp() == "42.5°C"


@pytest.mark.asyncio
async def test_container_helpers_with_fake_client():
    container = Mock()
    container.name = "app"
    container.image.tags = ["app:latest"]
    container.image.short_id = "sha256:abc"
    container.status = "running"
    container.attrs = {
        "NetworkSettings": {"Ports": {"80/tcp": [{"HostPort": "8080"}]}},
        "State": {"Health": {"Status": "healthy"}},
    }
    container.logs.return_value = b"line1\nline2\nline3"
    client = Mock()
    client.containers.list.return_value = [container]
    client.containers.get.return_value = container

    with patch("tele_home_supervisor.utils.client", client):
        assert await utils.list_container_names() == {"app"}
        basic = await utils.list_containers_basic()
        assert basic[0]["ports"] == "8080->80/tcp"
        assert await utils.get_container_logs("app", lines=2) == "line1\nline2\nline3"
        assert (
            await utils.get_container_logs_full("app", since=123)
            == "line1\nline2\nline3"
        )
        assert await utils.healthcheck_container("app") == "Health: healthy"
        assert await utils.get_container_inspect("app") == container.attrs


@pytest.mark.asyncio
async def test_get_container_logs_full_enforces_line_and_byte_caps():
    container = Mock()
    container.logs.return_value = b"line1\nline2\nline3\nline4\nline5\n"
    fake_client = Mock()
    fake_client.containers.get.return_value = container

    with patch("tele_home_supervisor.utils.client", fake_client):
        capped_lines = await utils.get_container_logs_full(
            "app", since=10, max_lines=3, max_bytes=1024
        )
        assert capped_lines.startswith("[... logs truncated to last 3 lines ...]\n")
        assert capped_lines.splitlines()[1:] == ["line3", "line4", "line5"]
        container.logs.assert_called_with(stdout=True, stderr=True, since=10, tail=4)

        capped_bytes = await utils.get_container_logs_full(
            "app", max_lines=100, max_bytes=14
        )
        assert capped_bytes.startswith("[... logs truncated to max 14.0 B ...]\n")
        assert "line5" in capped_bytes
        assert "line1" not in capped_bytes


@pytest.mark.asyncio
async def test_command_helpers_and_version(monkeypatch):
    monkeypatch.setattr(utils.shutil, "which", lambda name: f"/usr/bin/{name}")
    run = AsyncMock(
        side_effect=[
            (0, "ping output", ""),
            (0, "USER PID\nroot 1\napp 2\n", ""),
            (0, "LISTEN 0 1", ""),
            (0, "2026-01-01 00:00:00", ""),
            (0, "abc123", ""),
            (0, "", "trace err"),
        ]
    )
    monkeypatch.setattr(utils.cli, "run_cmd", run)

    assert await utils.ping_host("host", 2) == "ping output"
    assert "root 1" in await utils.get_top_processes()
    assert await utils.get_listening_ports() == "LISTEN 0 1"
    version = await utils.get_version_info()
    assert version["last_commit"] == "2026-01-01 00:00:00"
    assert version["commit_hash"] == "abc123"
    assert await utils.traceroute_host("host", 4) == "trace err"


@pytest.mark.parametrize(
    "host",
    [
        "192.168.1.1",
        "10.0.0.1",
        "2001:db8::1",
        "example.com",
        "example.com.",
        "host-1.lan",
        "localhost",
        "8.8.8.8",
    ],
)
def test_is_valid_host_or_ip_accepts_addresses_and_hostnames(host):
    assert utils.is_valid_host_or_ip(host)


@pytest.mark.parametrize(
    "host",
    [
        "-f",
        "--flood",
        "-R",
        "-",
        "example.com -f",
        "example.com;id",
        "$(id)",
        "../../etc/passwd",
        "user@host",
        "host/24",
        "",
        "   ",
        "x" * 254,
    ],
)
def test_is_valid_host_or_ip_rejects_option_like_or_malformed_input(host):
    assert not utils.is_valid_host_or_ip(host)


@pytest.mark.asyncio
async def test_ping_and_traceroute_refuse_to_execute_option_like_hosts(monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(utils.cli, "run_cmd", run)
    monkeypatch.setattr(utils.shutil, "which", lambda name: f"/usr/bin/{name}")

    with pytest.raises(ValueError, match="Invalid host"):
        await utils.ping_host("-f", 2)
    with pytest.raises(ValueError, match="Invalid host"):
        await utils.traceroute_host("--help", 4)

    run.assert_not_called()


@pytest.mark.asyncio
async def test_dns_lookup_disk_usage_and_speedtest_edges(monkeypatch):
    monkeypatch.setattr(
        utils.socket,
        "getaddrinfo",
        lambda *_: [
            (socket.AF_INET, None, None, None, ("1.2.3.4", 0)),
            (socket.AF_INET6, None, None, None, ("2001:db8::1", 0)),
        ],
    )
    assert "1.2.3.4" in await utils.dns_lookup("example.com")

    monkeypatch.setattr(
        utils.psutil,
        "disk_usage",
        lambda path: SimpleNamespace(total=100, used=40, free=60, percent=40.0),
    )
    assert await utils.get_disk_usage_stats(["/"]) == [
        {"path": "/", "total": 100, "used": 40, "free": 60, "percent": 40.0}
    ]

    monkeypatch.setattr(utils.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(
        utils.cli,
        "run_cmd",
        AsyncMock(
            side_effect=[
                (1, "", "fail"),
                (0, "bad output", ""),
                (0, "TIME:0 SIZE:1", ""),
            ]
        ),
    )
    assert (await utils.speedtest_download(1)).startswith("Speedtest failed")
    assert (
        await utils.speedtest_download(1) == "Speedtest failed: invalid output format"
    )
    assert await utils.speedtest_download(1) == "Invalid duration"


def test_split_telegram_message_long_lines_and_code_blocks():
    text = "```python\n" + ("x" * 120) + "\n```\nend"
    chunks = utils.split_telegram_message(text, limit=50)

    assert len(chunks) > 1
    assert all(len(chunk) <= 60 for chunk in chunks)
    assert chunks[0].startswith("```python")
    assert chunks[-1].endswith("end")


def test_rate_formatting_and_port_formatting():
    assert utils._fmt_rate_kbits(500_000) == "500.00 Kb/s"
    assert utils._fmt_rate_kbits(2_000_000) == "2.00 Mb/s"
    assert utils._format_ports(None) == "-"
    assert utils._format_ports({"80/tcp": None}) == "80/tcp"
