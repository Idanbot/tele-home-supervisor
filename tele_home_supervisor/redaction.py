"""Redaction helpers for data that leaves the host (for example ``docker inspect``).

Container inspect output embeds every environment variable of a container, which
routinely includes API tokens and passwords. These helpers produce a redacted
copy so callers never forward raw secrets to chats or files.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

REDACTED = "<redacted>"

# Environment variables that are safe to show in clear. Everything else is
# redacted: secret names are unpredictable (``DATABASE_URL`` embeds a password),
# so the default is deny.
_SAFE_ENV_NAMES = frozenset(
    {
        "TZ",
        "PUID",
        "PGID",
        "UID",
        "GID",
        "USER_ID",
        "GROUP_ID",
        "PATH",
        "HOME",
        "LANG",
        "LANGUAGE",
        "TERM",
        "HOSTNAME",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONIOENCODING",
        "DEBIAN_FRONTEND",
    }
)
_SAFE_ENV_PREFIXES = ("LC_",)

# Substrings (matched against a lower-cased, punctuation-stripped name) that
# mark a mapping key or command-line flag as carrying a secret.
_SECRET_NAME_PARTS = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "token",
    "apikey",
    "privatekey",
    "credential",
    "authorization",
    "accesskey",
    "signingkey",
    "sessionkey",
    "cookie",
    "bearer",
)

_SECRET_FLAG_RE = re.compile(
    r"^(?P<flag>--?[A-Za-z0-9][A-Za-z0-9-]*)(?P<assign>=?)(?P<value>.*)$",
    re.DOTALL,
)


def _is_safe_env_name(name: str) -> bool:
    upper = name.strip().upper()
    return upper in _SAFE_ENV_NAMES or upper.startswith(_SAFE_ENV_PREFIXES)


def _looks_secret(name: Any) -> bool:
    """Return ``True`` when *name* (a key or flag) looks like it holds a secret."""
    normalized = re.sub(r"[^a-z0-9]", "", str(name).lower())
    if not normalized:
        return False
    if normalized == "auth" or normalized.endswith(("pass", "pwd", "key")):
        return True
    return any(part in normalized for part in _SECRET_NAME_PARTS)


def redact_env(entries: Sequence[Any]) -> list[str]:
    """Return ``KEY=VALUE`` entries with every non-allowlisted value redacted."""
    redacted: list[str] = []
    for entry in entries:
        text = str(entry)
        name, sep, value = text.partition("=")
        if not sep or not name:
            redacted.append(REDACTED)
        elif _is_safe_env_name(name):
            redacted.append(f"{name}={value}")
        else:
            redacted.append(f"{name}={REDACTED}")
    return redacted


def _redact_sequence(items: list[Any]) -> list[Any]:
    out: list[Any] = []
    redact_next = False
    for item in items:
        if isinstance(item, str) and item.startswith("-"):
            match = _SECRET_FLAG_RE.match(item)
            if match is not None and _looks_secret(match.group("flag")):
                if match.group("assign"):
                    out.append(f"{match.group('flag')}={REDACTED}")
                else:
                    out.append(match.group("flag"))
                    redact_next = True
                continue
        if redact_next and isinstance(item, str):
            out.append(REDACTED)
            redact_next = False
            continue
        redact_next = False
        out.append(redact_structure(item))
    return out


def redact_structure(value: Any) -> Any:
    """Return a deep copy of *value* with secret-looking entries redacted."""
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            if not _looks_secret(key):
                out[key] = redact_structure(item)
            elif isinstance(item, Mapping):
                out[key] = redact_structure(item)
            elif isinstance(item, (list, tuple)):
                out[key] = [REDACTED for _ in item]
            elif item is None or item == "":
                out[key] = item
            else:
                out[key] = REDACTED
        return out
    if isinstance(value, (list, tuple)):
        return _redact_sequence(list(value))
    return value


def redact_container_inspect(attrs: Mapping[str, Any]) -> dict[str, Any]:
    """Return a redacted copy of ``docker inspect`` output for one container."""
    redacted = redact_structure(attrs)
    config = redacted.get("Config")
    if isinstance(config, dict) and "Env" in config:
        env = config["Env"]
        config["Env"] = redact_env(env) if isinstance(env, (list, tuple)) else REDACTED
    return redacted
