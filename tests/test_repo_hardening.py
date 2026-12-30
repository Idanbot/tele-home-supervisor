"""Repository hardening checks: image pinning, signed images, and CI policy."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE = REPO_ROOT / "docker-compose.yml"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify-image.sh"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-cd.yml"
PRECOMMIT = REPO_ROOT / ".pre-commit-config.yaml"
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
LICENSE = REPO_ROOT / "LICENSE"
BASH = shutil.which("bash") or "/bin/bash"

DIGEST_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
ACTION_USES_RE = re.compile(r"^\s*(?:- )?uses:\s*(\S+)@([0-9a-f]{40})\s*$")
VERSION_COMMENT_RE = re.compile(r"^\s*#\s+\S+\s+v?\d[\w.]*\s*$")
FAKE_DIGEST = "sha256:" + "a" * 64


def test_sidecar_images_are_pinned_by_digest():
    compose = yaml.safe_load(COMPOSE.read_text())

    services = compose["services"]
    for name in ("docker-proxy", "watchtower"):
        assert DIGEST_RE.match(services[name]["image"]), (
            f"{name} image must be pinned by digest"
        )


def test_license_file_is_present_and_matches_readme():
    license_text = LICENSE.read_text()

    assert license_text.startswith("MIT License\n")
    assert "Copyright (c) 2025 Idan Botbol" in license_text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in license_text
    assert "MIT" in (REPO_ROOT / "README.md").read_text()


def test_env_example_does_not_enable_debug_logging():
    lines = ENV_EXAMPLE.read_text().splitlines()

    assert "LOG_LEVEL=INFO" in lines
    assert not any(line.startswith("LOG_LEVEL=DEBUG") for line in lines)


def test_workflow_token_permissions_are_read_only():
    workflow = yaml.safe_load(WORKFLOW.read_text())

    assert workflow["permissions"] == {"contents": "read"}


def test_workflow_actions_are_pinned_to_shas_with_version_comments():
    lines = WORKFLOW.read_text().splitlines()
    pinned = 0
    for index, line in enumerate(lines):
        if not re.match(r"^\s*(?:- )?uses:", line):
            continue
        match = ACTION_USES_RE.match(line)
        assert match, f"action must be pinned to a full commit SHA: {line}"
        pinned += 1
        version_comment = None
        for previous in reversed(lines[:index]):
            stripped = previous.lstrip()
            if not stripped.startswith("#"):
                break
            if VERSION_COMMENT_RE.match(previous):
                version_comment = previous
                break
        assert version_comment, f"missing version comment above: {line}"

    assert pinned >= 10


def test_workflow_run_blocks_do_not_interpolate_expressions():
    workflow = yaml.safe_load(WORKFLOW.read_text())

    def run_blocks(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "run" and isinstance(value, str):
                    yield value
                else:
                    yield from run_blocks(value)
        elif isinstance(node, list):
            for item in node:
                yield from run_blocks(item)

    scripts = list(run_blocks(workflow))
    assert scripts
    for script in scripts:
        assert "${{" not in script, "pass contexts through env instead"


def test_pre_commit_hooks_are_pinned_to_shas():
    config = yaml.safe_load(PRECOMMIT.read_text())

    repos = [repo for repo in config["repos"] if repo["repo"] != "local"]
    assert repos
    for repo in repos:
        assert re.fullmatch(r"[0-9a-f]{40}", str(repo["rev"])), (
            f"{repo['repo']} must be pinned to a full commit SHA"
        )


def test_dependabot_delays_updates_for_every_ecosystem():
    config = yaml.safe_load(DEPENDABOT.read_text())

    ecosystems = {update["package-ecosystem"] for update in config["updates"]}
    assert {"github-actions", "pip", "docker"} <= ecosystems
    for update in config["updates"]:
        assert update["cooldown"]["default-days"] >= 7, update["package-ecosystem"]


def test_quality_job_runs_supply_chain_scanners_and_declares_them():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    quality = workflow["jobs"]["quality"]
    scripts = "\n".join(step.get("run", "") for step in quality["steps"])
    actions = [step.get("uses", "") for step in quality["steps"]]

    assert "pip-audit" in scripts
    assert "zizmor ." in scripts
    assert any(ref.startswith("gitleaks/gitleaks-action@") for ref in actions)

    dev_deps = tomllib.loads(PYPROJECT.read_text())["dependency-groups"]["dev"]
    dev_names = {re.split(r"[<>=!~\[ ]", dep, maxsplit=1)[0] for dep in dev_deps}
    assert {"zizmor", "pip-audit"} <= dev_names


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
    identity = args[args.index("--certificate-identity-regexp") + 1]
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
    identity = args[args.index("--certificate-identity-regexp") + 1]
    assert identity == (
        r"(?i)^https://github\.com/Owner/Repo/\.github/workflows/ci-cd\.yml@.+$"
    )
