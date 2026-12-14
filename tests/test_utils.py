import logging
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from tele_home_supervisor import cli, utils


@pytest.mark.asyncio
async def test_get_primary_ip_success():
    fake_sock = Mock()
    fake_sock.__enter__ = Mock(return_value=fake_sock)
    fake_sock.__exit__ = Mock(return_value=False)
    fake_sock.getsockname.return_value = ("192.168.1.50", 54321)

    with patch("tele_home_supervisor.utils.socket.socket", return_value=fake_sock):
        ip = await utils.get_primary_ip()
        assert ip == "192.168.1.50"
        fake_sock.connect.assert_called_once_with(("1.1.1.1", 80))


@pytest.mark.asyncio
async def test_get_wan_ip_failure():
    fake_http = AsyncMock()
    fake_http.get.side_effect = httpx.ConnectTimeout("timeout")
    fake_http.__aenter__.return_value = fake_http
    fake_http.__aexit__.return_value = False

    with patch("tele_home_supervisor.utils.httpx.AsyncClient", return_value=fake_http):
        ip = await utils.get_wan_ip()
        assert ip == "n/a"


@pytest.mark.asyncio
async def test_get_wan_ip_fallback_and_validation():
    bad_resp = Mock()
    bad_resp.raise_for_status = Mock()
    bad_resp.text = "<html>error</html>"

    good_resp = Mock()
    good_resp.raise_for_status = Mock()
    good_resp.text = "203.0.113.42\n"

    fake_http = AsyncMock()
    fake_http.get.side_effect = [
        httpx.ConnectError("down"),
        bad_resp,
        good_resp,
    ]
    fake_http.__aenter__.return_value = fake_http
    fake_http.__aexit__.return_value = False

    with patch("tele_home_supervisor.utils.httpx.AsyncClient", return_value=fake_http):
        ip = await utils.get_wan_ip()
        assert ip == "203.0.113.42"
        assert fake_http.get.await_count == 3


@pytest.mark.asyncio
async def test_cli_run_cmd_timeout_reaps_and_redacts_args(caplog):
    fake_proc = Mock()
    fake_proc.communicate = AsyncMock(side_effect=TimeoutError)
    fake_proc.kill = Mock()
    fake_proc.wait = AsyncMock(return_value=-9)

    with (
        patch(
            "tele_home_supervisor.cli.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=fake_proc),
        ),
        caplog.at_level(logging.WARNING, logger="tele_home_supervisor.cli"),
    ):
        rc, out, err = await cli.run_cmd(
            ["ssh", "user@host", "--token=supersecret"], timeout=1
        )

    assert (rc, out, err) == (124, "", "timeout")
    fake_proc.kill.assert_called_once()
    fake_proc.wait.assert_awaited_once()
    assert "supersecret" not in caplog.text
    assert "ssh" in caplog.text


@pytest.mark.asyncio
async def test_cli_run_cmd_decodes_invalid_utf8_with_replace():
    fake_proc = Mock()
    fake_proc.returncode = 0
    fake_proc.communicate = AsyncMock(return_value=(b"ok-\xff\xfe", b"err-\x80"))

    with patch(
        "tele_home_supervisor.cli.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=fake_proc),
    ):
        rc, out, err = await cli.run_cmd(["echo", "binary"], timeout=5)

    assert rc == 0
    assert out.startswith("ok-")
    assert "\ufffd" in out
    assert "\ufffd" in err


@pytest.mark.asyncio
async def test_container_stats_rich_parsing():
    stats_payload = {
        "cpu_stats": {
            "cpu_usage": {"total_usage": 1250, "percpu_usage": [1, 1]},
            "system_cpu_usage": 100000,
            "online_cpus": 2,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 1000, "percpu_usage": [1, 1]},
            "system_cpu_usage": 90000,
        },
        "memory_stats": {"usage": 50 * 1024 * 1024, "limit": 500 * 1024 * 1024},
        "networks": {"eth0": {"rx_bytes": 1024, "tx_bytes": 2048}},
        "blkio_stats": {
            "io_service_bytes_recursive": [
                {"op": "Read", "value": 4096},
                {"op": "Write", "value": 8192},
            ]
        },
        "pids_stats": {"current": 123},
    }

    fake_container = Mock()
    fake_container.name = "my-container"
    fake_container.stats.return_value = stats_payload

    fake_client = Mock()
    fake_client.containers.list.return_value = [fake_container]

    with patch("tele_home_supervisor.utils.client", fake_client):
        stats = await utils.container_stats_rich()
    assert len(stats) == 1
    assert stats[0]["name"] == "my-container"
    assert stats[0]["cpu"] == "5.00%"
    assert stats[0]["pids"] == "123"


@pytest.mark.asyncio
async def test_speedtest_parser_success():
    with (
        patch("shutil.which", return_value="/usr/bin/curl"),
        patch("tele_home_supervisor.cli.run_cmd", new_callable=AsyncMock) as mock_run,
    ):
        # curl -w "TIME:%{time_total} SIZE:%{size_download}" output
        # 2.0 seconds, 10,000,000 bytes (10MB)
        mock_run.return_value = (0, "TIME:2.0 SIZE:10000000", "")

        result = await utils.speedtest_download(10)
        assert "Size: 10.0MB" in result
        assert "Time: 2.00s" in result
        # 10MB / 2s = 5MB/s. 5MB/s * 8 = 40Mbps = 40.00 Mb/s
        assert "40.00 Mb/s" in result


@pytest.mark.asyncio
async def test_speedtest_curl_missing():
    with patch("shutil.which", return_value=None):
        result = await utils.speedtest_download()
        assert "curl not available" in result
