"""Repository-level hardening checks: image pinning and signed-image verification."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE = REPO_ROOT / "docker-compose.yml"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify-image.sh"
BASH = shutil.which("bash") or "/bin/bash"

DIGEST_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
FAKE_DIGEST = "sha256:" + "a" * 64


def test_sidecar_images_are_pinned_by_digest():
    compose = yaml.safe_load(COMPOSE.read_text())

    services = compose["services"]
    for name in ("docker-proxy", "watchtower"):
        assert DIGEST_RE.match(services[name]["image"]), (
            f"{name} image must be pinned by digest"
        )


def test_main_image_can_be_pinned_through_telebot_image():
    compose = yaml.safe_load(COMPOSE.read_text())

    image = compose["services"]["rpi_telebot"]["image"]
    assert image.startswith("${TELEBOT_IMAGE:-")
    assert image.endswith("}")


# The script only needs these real tools; everything else is stubbed so the
# tests do not depend on what happens to be installed.
_REAL_TOOLS = ("dirname", "sed", "tr")
_STUBS = {
    "docker": f'printf \'"%s"\\n\' "{FAKE_DIGEST}"\n',
    "cosign": 'printf "%s\\n" "$@" > "$COSIGN_LOG"\nexit "${COSIGN_EXIT:-0}"\n',
}


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!{BASH}\n{body}")
    path.chmod(0o755)


def _isolated_path(tmp_path: Path, *, stubs: dict[str, str]) -> Path:
    """Return a directory holding only the real tools above plus *stubs*."""
    bin_dir = tmp_path / "pathbin"
    bin_dir.mkdir()
    for tool in _REAL_TOOLS:
        real = shutil.which(tool)
        assert real, f"{tool} is required to run these tests"
        os.symlink(real, bin_dir / tool)
    for name, body in stubs.items():
        _write_stub(bin_dir, name, body)
    return bin_dir


@pytest.fixture
def verify_env(tmp_path, monkeypatch):
    log = tmp_path / "cosign.log"
    bin_dir = _isolated_path(tmp_path, stubs=_STUBS)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("COSIGN_LOG", str(log))
    monkeypatch.setenv("REPOSITORY", "owner/repo")
    monkeypatch.delenv("TELEBOT_IMAGE", raising=False)
    monkeypatch.delenv("COSIGN_EXIT", raising=False)
    return log


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - arguments are test-controlled
        [BASH, str(VERIFY_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )


def _cosign_args(log: Path) -> list[str]:
    return log.read_text().splitlines()


def test_verify_image_checks_signature_against_workflow_identity(verify_env):
    result = _run()

    assert result.returncode == 0, result.stderr
    assert "OK: signature verified" in result.stdout
    assert f"TELEBOT_IMAGE=ghcr.io/owner/repo:latest@{FAKE_DIGEST}" in result.stdout
    args = _cosign_args(verify_env)
    assert args[:2] == ["verify", f"ghcr.io/owner/repo:latest@{FAKE_DIGEST}"]
    issuer = args[args.index("--certificate-oidc-issuer") + 1]
    identity = args[args.index("--certificate-identity-regex") + 1]
    assert issuer == "https://token.actions.githubusercontent.com"
    assert identity == (
        r"(?i)^https://github\.com/owner/repo/\.github/workflows/ci-cd\.yml@.+$"
    )


def test_verify_image_fails_when_signature_is_invalid(verify_env, monkeypatch):
    monkeypatch.setenv("COSIGN_EXIT", "1")

    result = _run()

    assert result.returncode != 0
    assert "OK: signature verified" not in result.stdout


def test_verify_image_does_not_double_a_digest_reference(verify_env):
    result = _run("ghcr.io/owner/repo@sha256:" + "b" * 64)

    assert result.returncode == 0, result.stderr
    assert _cosign_args(verify_env)[1] == f"ghcr.io/owner/repo@{FAKE_DIGEST}"


def test_verify_image_requires_cosign(tmp_path, monkeypatch):
    bin_dir = _isolated_path(tmp_path, stubs={"docker": _STUBS["docker"]})
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("REPOSITORY", "owner/repo")

    result = _run()

    assert result.returncode == 2
    assert "cosign is required" in result.stderr


def test_verify_image_reports_missing_repository(tmp_path, monkeypatch):
    stubs = {**_STUBS, "git": "exit 1\n"}
    monkeypatch.setenv("PATH", str(_isolated_path(tmp_path, stubs=stubs)))
    monkeypatch.setenv("REPOSITORY", "")

    result = _run()

    assert result.returncode == 2
    assert "REPOSITORY=owner/name" in result.stderr


def test_verify_image_derives_default_image_from_git_remote(tmp_path, monkeypatch):
    log = tmp_path / "cosign.log"
    stubs = {
        **_STUBS,
        "git": "printf '%s\\n' 'git@github.com:Owner/Repo.git'\n",
    }
    monkeypatch.setenv("PATH", str(_isolated_path(tmp_path, stubs=stubs)))
    monkeypatch.setenv("COSIGN_LOG", str(log))
    monkeypatch.setenv("REPOSITORY", "")

    result = _run()

    assert result.returncode == 0, result.stderr
    # The image name is lower-cased for the registry; the identity keeps the
    # repository name as written and matches case-insensitively.
    assert f"TELEBOT_IMAGE=ghcr.io/owner/repo:latest@{FAKE_DIGEST}" in result.stdout
    args = _cosign_args(log)
    identity = args[args.index("--certificate-identity-regex") + 1]
    assert identity == (
        r"(?i)^https://github\.com/Owner/Repo/\.github/workflows/ci-cd\.yml@.+$"
    )
