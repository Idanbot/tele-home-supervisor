"""Regression tests for Telegram HTML escaping, parse_mode, chunking, and truncation."""

from __future__ import annotations

import re
import time
from unittest.mock import AsyncMock, patch

import pytest
from telegram.constants import ParseMode

from tele_home_supervisor import config, view
from tele_home_supervisor.handlers import (
    alerts,
    audit,
    cb_docker,
    docker,
    meta,
    network,
    network_wol,
    system,
    torrents,
)
from tele_home_supervisor.handlers.common import get_state
from tele_home_supervisor.models.audit import AuditEntry
from tele_home_supervisor.models.cache import CacheEntry
from tele_home_supervisor.models.managed_host import ManagedHost
from tests.conftest import DummyContext, DummyMessage, DummyUpdate

TELEGRAM_HTML_TAGS = {
    "a",
    "b",
    "blockquote",
    "code",
    "del",
    "em",
    "i",
    "ins",
    "pre",
    "s",
    "span",
    "strike",
    "strong",
    "tg-emoji",
    "tg-spoiler",
    "u",
}

_TAG_OR_LT_RE = re.compile(
    r"(?P<close></(?P<close_name>[a-zA-Z][a-zA-Z0-9-]*)>)"
    r"|(?P<open><(?P<open_name>[a-zA-Z][a-zA-Z0-9-]*)(?:\s[^<>]*)?>)"
    r"|(?P<bad_lt><)"
)


def assert_valid_telegram_html(text: str, *, max_len: int | None = None) -> None:
    """Assert that *text* is well-formed Telegram HTML with balanced supported tags."""
    if max_len is not None:
        assert len(text) <= max_len, f"Payload too long: {len(text)} > {max_len}"

    stack: list[str] = []
    for match in _TAG_OR_LT_RE.finditer(text):
        if match.group("bad_lt"):
            snippet = text[max(0, match.start() - 10) : match.start() + 30]
            raise AssertionError(f"Unescaped '<' in Telegram HTML near: {snippet!r}")
        open_name = match.group("open_name")
        if open_name:
            tag = open_name.lower()
            assert tag in TELEGRAM_HTML_TAGS, f"Unsupported Telegram HTML tag: <{tag}>"
            stack.append(tag)
            continue
        close_name = match.group("close_name")
        if close_name:
            tag = close_name.lower()
            assert tag in TELEGRAM_HTML_TAGS, f"Unsupported Telegram HTML tag: </{tag}>"
            assert stack, f"Unexpected closing tag </{tag}> with empty stack"
            top = stack.pop()
            assert top == tag, f"Mismatched closing tag </{tag}>; expected </{top}>"

    assert not stack, f"Unclosed Telegram HTML tags: {stack}"


def assert_reply_safe(message: DummyMessage, index: int = -1) -> None:
    """Validate a recorded reply: if ParseMode.HTML, enforce Telegram HTML validity."""
    text = message.replies[index]
    kwargs = message.reply_kwargs[index]
    if kwargs.get("parse_mode") == ParseMode.HTML:
        assert_valid_telegram_html(text, max_len=4096)


# ---------------------------------------------------------------------------
# view.truncate_html, view.chunk_pre, and HTML-aware view.chunk
# ---------------------------------------------------------------------------


def test_truncate_html_never_breaks_tags_or_entities() -> None:
    sample = (
        "<b>Header &amp; Title</b>\n"
        "<pre>alpha &lt;beta&gt; gamma &quot;delta&quot; " + "x" * 60 + "</pre>\n"
        "<i>footer &lt;end&gt;</i>"
    )
    for limit in range(1, len(sample) + 5):
        truncated = view.truncate_html(sample, max_len=limit)
        assert len(truncated) <= limit
        if limit >= 4:
            assert_valid_telegram_html(truncated, max_len=limit)
            assert not re.search(r"&[a-zA-Z0-9#]+$", truncated)


def test_chunk_pre_splits_before_wrapping_and_escapes_entities() -> None:
    raw = "\n".join(f"line {i}: <tag> & value={i}" for i in range(40))
    header = view.bold("Output <raw>:")
    parts = view.chunk_pre(raw, header=header, size=120)
    assert len(parts) > 2
    assert parts[0].startswith(f"{header}\n<pre>")
    for part in parts:
        assert_valid_telegram_html(part, max_len=120)
        assert "<pre>" in part and "</pre>" in part


def test_chunk_pre_handles_single_long_line_with_entities() -> None:
    raw = "<>&" * 80
    parts = view.chunk_pre(raw, header=view.bold("Ports:"), size=80)
    assert len(parts) > 3
    for part in parts:
        assert_valid_telegram_html(part, max_len=80)
        assert not re.search(r"&[a-zA-Z0-9#]+</pre>", part)


def test_chunk_html_preserves_balanced_pre_and_nested_tags() -> None:
    inner = "\n".join(f"row {i}: &lt;item&gt; &amp; data" for i in range(30))
    html_msg = f"{view.bold('Debug:')}\n<pre>{inner}</pre>\n<i>done</i>"
    parts = view.chunk(html_msg, size=140)
    assert len(parts) > 2
    for part in parts:
        assert_valid_telegram_html(part, max_len=140)


def test_chunk_html_splits_single_long_html_line_safely() -> None:
    html_msg = f"<b>Title</b> <pre>{'&lt;abc&gt;' * 40}</pre>"
    parts = view.chunk(html_msg, size=60)
    assert len(parts) > 3
    for part in parts:
        assert_valid_telegram_html(part, max_len=60)


# ---------------------------------------------------------------------------
# Unescaped placeholder / ParseMode.HTML handler regressions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_usage_messages_are_html_safe(monkeypatch) -> None:
    async def allow(_update, _context):
        return True

    for mod in (alerts, torrents, system, network, docker):
        monkeypatch.setattr(mod, "guard_sensitive", allow)

    # /alerts add, remove, edit, invalid operator
    for args in (
        ["add"],
        ["remove"],
        ["edit"],
        ["add", "cpu", "??", "80"],
    ):
        upd = DummyUpdate(chat_id=1, user_id=1)
        await alerts.cmd_alerts(upd, DummyContext(args=args))
        assert upd.message.replies
        assert_reply_safe(upd.message)

    # /tadd, /pbsearch, /tstop, /tstart, /tdelete
    upd = DummyUpdate(chat_id=1, user_id=1)
    await torrents.cmd_torrent_add(upd, DummyContext(args=[]))
    assert_reply_safe(upd.message)

    for args in ([], ["   "]):
        upd = DummyUpdate(chat_id=1, user_id=1)
        await torrents.cmd_pbsearch(upd, DummyContext(args=args))
        assert_reply_safe(upd.message)

    for fn in (
        torrents.cmd_torrent_stop,
        torrents.cmd_torrent_start,
        torrents.cmd_torrent_delete,
    ):
        upd = DummyUpdate(chat_id=1, user_id=1)
        ctx = DummyContext(args=[])
        state = get_state(ctx.application)
        state.caches["torrents"] = CacheEntry(
            items={"ubuntu.iso"}, updated_at=time.monotonic()
        )
        await fn(upd, ctx)
        assert_reply_safe(upd.message)

    # /ping, /dns, /traceroute
    for fn in (system.cmd_ping, network.cmd_dns, network.cmd_traceroute):
        upd = DummyUpdate(chat_id=1, user_id=1)
        await fn(upd, DummyContext(args=[]))
        assert_reply_safe(upd.message)

    # /dlogs unknown container (usage includes --since <time>)
    upd = DummyUpdate(chat_id=1, user_id=1)
    ctx = DummyContext(args=["missing_container"])
    state = get_state(ctx.application)
    state.caches["containers"] = CacheEntry(
        items={"nginx"}, updated_at=time.monotonic()
    )
    await docker.cmd_dlogs(upd, ctx)
    assert_reply_safe(upd.message)


# ---------------------------------------------------------------------------
# cmd_wifiqr escaping & multi-word passwords
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_wifiqr_escapes_html_and_preserves_password_spaces(
    monkeypatch,
) -> None:
    async def allow(_update, _context):
        return True

    monkeypatch.setattr(network, "guard_sensitive", allow)

    captured_qr: list[str] = []
    real_make = network.qrcode.make

    def spy_make(data: str):
        captured_qr.append(data)
        return real_make(data)

    monkeypatch.setattr(network.qrcode, "make", spy_make)

    upd = DummyUpdate(chat_id=1, user_id=1)
    ctx = DummyContext(args=["Home<Net>&5G", "my", "sec<ret>", "&", "pass"])
    await network.cmd_wifiqr(upd, ctx)

    assert len(captured_qr) == 1
    assert "P:my sec<ret> & pass;;" in captured_qr[0]
    assert len(upd.message.photos) == 1
    _, caption = upd.message.photos[0]
    assert upd.message.photo_kwargs[0].get("parse_mode") == ParseMode.HTML
    assert_valid_telegram_html(caption, max_len=1024)
    assert "Home&lt;Net&gt;&amp;5G" in caption
    # The password lives only inside the QR image, never in the caption.
    assert "sec&lt;ret&gt;" not in caption
    assert "my sec" not in caption
    assert "Password included" in caption


# ---------------------------------------------------------------------------
# cmd_wol & cmd_wolshutdown error parse_mode + HTML safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_wol_and_wolshutdown_errors_use_valid_html(monkeypatch) -> None:
    async def allow(_update, _context):
        return True

    monkeypatch.setattr(network_wol, "guard_sensitive", allow)
    monkeypatch.setattr(config, "WOL_TARGET_IP", "")
    monkeypatch.setattr(config, "WOL_TARGET_MAC", "")
    monkeypatch.setattr(config, "WOL_SSH_TARGET", "")
    monkeypatch.setattr(config, "WOL_SHUTDOWN_REMOTE_CMD", "")

    host_missing = ManagedHost(name="pc<1>", ping_host="", mac="")
    monkeypatch.setattr(config, "MANAGED_HOSTS", [host_missing])
    monkeypatch.setattr(config, "default_managed_host", lambda: None)
    monkeypatch.setattr(
        config,
        "get_managed_host",
        lambda name: host_missing if name == "pc<1>" else None,
    )

    # /wol with no args -> usage error (escaped <mac|ip>)
    upd = DummyUpdate(chat_id=1, user_id=1)
    await network.cmd_wol(upd, DummyContext(args=[]))
    assert upd.message.reply_kwargs[-1].get("parse_mode") == ParseMode.HTML
    assert_reply_safe(upd.message)

    # /wol for host missing MAC -> HTML <code> error
    upd = DummyUpdate(chat_id=1, user_id=1)
    await network.cmd_wol(upd, DummyContext(args=["pc<1>"]))
    assert upd.message.reply_kwargs[-1].get("parse_mode") == ParseMode.HTML
    assert "<code>pc&lt;1&gt;</code>" in upd.message.replies[-1]
    assert_reply_safe(upd.message)

    # /wolshutdown for host missing ssh_target -> HTML <code> error
    upd = DummyUpdate(chat_id=1, user_id=1)
    await network.cmd_wolshutdown(upd, DummyContext(args=["pc<1>"]))
    assert upd.message.reply_kwargs[-1].get("parse_mode") == ParseMode.HTML
    assert "<code>ssh_target</code>" in upd.message.replies[-1]
    assert_reply_safe(upd.message)


# ---------------------------------------------------------------------------
# End-to-end handler chunking & truncation HTML safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handlers_chunk_and_truncate_valid_html(monkeypatch) -> None:
    async def allow(_update, _context):
        return True

    for mod in (docker, network, audit, meta, torrents):
        monkeypatch.setattr(mod, "guard_sensitive", allow)

    long_output = "\n".join(f"tcp 0.0.0.0:{1000 + i} <listen> & ok" for i in range(200))

    # /ports
    with patch(
        "tele_home_supervisor.services.get_listening_ports",
        new=AsyncMock(return_value=long_output),
    ):
        upd = DummyUpdate(chat_id=1, user_id=1)
        await docker.cmd_ports(upd, DummyContext())
        assert len(upd.message.replies) >= 2
        for idx in range(len(upd.message.replies)):
            assert_reply_safe(upd.message, idx)

    # /traceroute
    with patch(
        "tele_home_supervisor.services.traceroute_host",
        new=AsyncMock(return_value=long_output),
    ):
        upd = DummyUpdate(chat_id=1, user_id=1)
        await network.cmd_traceroute(upd, DummyContext(args=["example.com"]))
        assert len(upd.message.replies) >= 2
        for idx in range(len(upd.message.replies)):
            assert_reply_safe(upd.message, idx)

    # /audit
    upd = DummyUpdate(chat_id=1, user_id=1)
    ctx = DummyContext(args=["100"])
    state = get_state(ctx.application)
    now = time.time()
    for i in range(100):
        state.record_audit_entry(
            AuditEntry(
                id=f"a{i}",
                chat_id=1,
                user_id=1,
                user_name=f"user<{i}>",
                action="cmd",
                target="x" * 60 + f"<{i}>",
                status="ok",
                duration_ms=10,
                created_at=now,
            )
        )
    monkeypatch.setattr(view, "render_audit_chart", lambda _entries: None)
    await audit.cmd_audit(upd, ctx)
    assert len(upd.message.replies) >= 2
    for idx in range(len(upd.message.replies)):
        assert_reply_safe(upd.message, idx)

    # /debug
    upd = DummyUpdate(chat_id=1, user_id=1)
    ctx = DummyContext()
    state = get_state(ctx.application)
    for i in range(6):
        state.add_debug("net", f"err <{i}>", details=f"<detail {i}> " + "y" * 900)
    await meta.cmd_debug(upd, ctx)
    assert len(upd.message.replies) >= 2
    for idx in range(len(upd.message.replies)):
        assert_reply_safe(upd.message, idx)

    # /metrics photo caption truncation (>1000 chars)
    upd = DummyUpdate(chat_id=1, user_id=1)
    ctx = DummyContext()
    state = get_state(ctx.application)
    for i in range(40):
        state.record_command(f"cmd_{i:02d}_<name>", 0.1, ok=True, error_msg=None)
    monkeypatch.setattr(view, "render_metrics_chart", lambda _m: b"PNG")
    await meta.cmd_metrics(upd, ctx)
    assert len(upd.message.photos) == 1
    _, caption = upd.message.photos[0]
    assert_valid_telegram_html(caption, max_len=1000)

    # /tstatus truncation (>4000 chars)
    huge_torrents = [
        {
            "name": f"Torrent <{i}> & " + "A" * 1000,
            "state": "downloading",
            "progress": 50.0,
            "dlspeed": 100.0,
            "hash": f"hash{i:04d}",
        }
        for i in range(5)
    ]
    with patch(
        "tele_home_supervisor.services.get_torrent_list",
        new=AsyncMock(return_value=huge_torrents),
    ):
        monkeypatch.setattr(view, "render_torrent_chart", lambda _t: None)
        upd = DummyUpdate(chat_id=1, user_id=1)
        ctx = DummyContext()
        await torrents.cmd_torrent_status(upd, ctx)
        assert len(upd.message.replies) == 1
        assert_valid_telegram_html(upd.message.replies[0], max_len=4000)

    # cb_docker.handle_dlogs_page truncation (>4000 chars)
    class DummyQuery:
        def __init__(self) -> None:
            self.edits: list[tuple[str, dict]] = []

        async def edit_message_text(self, text: str, **kwargs) -> None:
            self.edits.append((text, kwargs))

    query = DummyQuery()
    ctx = DummyContext()
    state = get_state(ctx.application)
    state.set_log_cache("app", [f"<line {i}> " + "z" * 400 for i in range(50)])
    await cb_docker.handle_dlogs_page(
        query, ctx, "app", start=0, since=None, refresh=False
    )
    assert len(query.edits) == 1
    edited_text, edit_kwargs = query.edits[0]
    assert edit_kwargs.get("parse_mode") == ParseMode.HTML
    assert_valid_telegram_html(edited_text, max_len=4000)
