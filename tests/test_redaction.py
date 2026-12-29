"""Tests for secret redaction of data leaving the host."""

from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from tele_home_supervisor import redaction, utils

SECRET_ENV = {
    "Name": "/app",
    "Config": {
        "Env": [
            "TZ=Asia/Jerusalem",
            "PUID=1000",
            "LC_ALL=C.UTF-8",
            "BOT_TOKEN=123:abc",
            "QBT_PASS=hunter2",
            "DATABASE_URL=postgres://user:pw@db/app",
            "MALFORMED",
        ],
        "Labels": {"com.example.apikey": "k-123", "com.example.title": "App"},
        "Cmd": ["--user", "admin", "--password=cli-secret", "--token", "tok-1"],
        "Image": "app:latest",
    },
    "HostConfig": {"Privileged": False, "Binds": ["/data:/data"]},
}


def test_redact_env_keeps_names_and_allowlisted_values():
    out = redaction.redact_env(SECRET_ENV["Config"]["Env"])

    assert out == [
        "TZ=Asia/Jerusalem",
        "PUID=1000",
        "LC_ALL=C.UTF-8",
        "BOT_TOKEN=<redacted>",
        "QBT_PASS=<redacted>",
        "DATABASE_URL=<redacted>",
        "<redacted>",
    ]


def test_redact_env_treats_lowercase_allowlisted_names_as_safe():
    assert redaction.redact_env(["tz=UTC", "path=/usr/bin"]) == [
        "tz=UTC",
        "path=/usr/bin",
    ]


@pytest.mark.parametrize(
    "key", ["password", "API_KEY", "db-pass", "SECRET", "auth", "credentials"]
)
def test_secret_looking_keys_are_redacted(key):
    assert redaction.redact_structure({key: "value"}) == {key: "<redacted>"}


@pytest.mark.parametrize("key", ["Name", "Path", "Status", "HostnamePath", "Pid"])
def test_ordinary_keys_are_preserved(key):
    assert redaction.redact_structure({key: "value"}) == {key: "value"}


def test_redact_structure_handles_nested_containers_and_secret_lists():
    doc = {
        "a": {"Token": "t", "keep": 1, "Nested": [{"password": "p", "x": None}]},
        "tokens": ["1", "2"],
        "auth": {"user": "u", "password": "p"},
        "empty": {"secret": "", "other": None},
    }

    out = redaction.redact_structure(doc)

    assert out == {
        "a": {
            "Token": "<redacted>",
            "keep": 1,
            "Nested": [{"password": "<redacted>", "x": None}],
        },
        "tokens": ["<redacted>", "<redacted>"],
        "auth": {"user": "u", "password": "<redacted>"},
        "empty": {"secret": "", "other": None},
    }


def test_redact_structure_redacts_secret_flags_in_argument_lists():
    out = redaction.redact_structure(
        ["run", "--user", "admin", "--password=cli-secret", "--token", "tok-1", "-v"]
    )

    assert out == [
        "run",
        "--user",
        "admin",
        "--password=<redacted>",
        "--token",
        "<redacted>",
        "-v",
    ]


def test_redact_container_inspect_does_not_mutate_input():
    attrs = json.loads(json.dumps(SECRET_ENV))

    out = redaction.redact_container_inspect(attrs)

    assert "hunter2" not in json.dumps(out)
    assert "cli-secret" not in json.dumps(out)
    assert "tok-1" not in json.dumps(out)
    assert "k-123" not in json.dumps(out)
    assert out["Config"]["Env"][0] == "TZ=Asia/Jerusalem"
    assert out["Config"]["Labels"]["com.example.title"] == "App"
    assert out["Config"]["Cmd"][1] == "admin"
    assert out["HostConfig"]["Binds"] == ["/data:/data"]
    # Original attrs are untouched
    assert attrs == SECRET_ENV
    assert attrs["Config"]["Env"][3] == "BOT_TOKEN=123:abc"


@pytest.mark.asyncio
async def test_get_container_inspect_redacts_env_secrets():
    container = Mock()
    container.attrs = json.loads(json.dumps(SECRET_ENV))
    client = Mock()
    client.containers.get.return_value = container

    with patch("tele_home_supervisor.utils.client", client):
        data = await utils.get_container_inspect("app")

    assert "123:abc" not in json.dumps(data)
    assert data["Config"]["Env"][3] == "BOT_TOKEN=<redacted>"
    assert data["Name"] == "/app"
