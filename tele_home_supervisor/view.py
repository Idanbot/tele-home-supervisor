"""View layer for formatting Telegram messages (HTML)."""

from __future__ import annotations

import html
import math
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

# Re-export chart functions so existing ``view.render_*_chart`` calls keep
# working without touching every call-site.  New code should import from
# ``charts`` directly.
from .charts import (  # noqa: F401
    render_alerts_chart,
    render_audit_chart,
    render_docker_stats_chart,
    render_health_chart,
    render_metrics_chart,
    render_speedtest_chart,
    render_torrent_chart,
    render_traceroute_chart,
)


def bold(text: str) -> str:
    return f"<b>{html.escape(str(text))}</b>"


def code(text: str) -> str:
    return f"<code>{html.escape(str(text))}</code>"


def pre(text: str) -> str:
    return f"<pre>{html.escape(str(text))}</pre>"


_HTML_TOKEN_RE = re.compile(
    r"(?P<close></(?P<close_name>[a-zA-Z][a-zA-Z0-9-]*)>)"
    r"|(?P<open><(?P<open_name>[a-zA-Z][a-zA-Z0-9-]*)(?:\s[^<>]*)?>)"
    r"|(?P<entity>&(?:[a-zA-Z][a-zA-Z0-9]+|#\d+|#x[0-9a-fA-F]+);)"
    r"|(?P<text>[^<&]+|.)",
    re.DOTALL,
)


def _closing_tags_len(stack: list[tuple[str, str]]) -> int:
    return sum(len(name) + 3 for name, _ in stack)


def _closing_tags_str(stack: list[tuple[str, str]]) -> str:
    return "".join(f"</{name}>" for name, _ in reversed(stack))


def _pop_tag(stack: list[tuple[str, str]], name: str) -> None:
    target = name.lower()
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx][0].lower() == target:
            stack.pop(idx)
            return


def _advance_tag_stack(
    text: str, stack: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    updated = list(stack)
    for match in _HTML_TOKEN_RE.finditer(text):
        open_name = match.group("open_name")
        if open_name:
            updated.append((open_name, match.group("open")))
        else:
            close_name = match.group("close_name")
            if close_name:
                _pop_tag(updated, close_name)
    return updated


def truncate_html(msg: str, max_len: int = 4000, suffix: str = "...") -> str:
    """Truncate a Telegram HTML string without breaking tags or entities."""
    if len(msg) <= max_len:
        return msg
    if max_len <= 0:
        return ""
    if max_len <= len(suffix):
        return suffix[:max_len]

    out: list[str] = []
    out_len = 0
    stack: list[tuple[str, str]] = []
    suffix_len = len(suffix)

    for match in _HTML_TOKEN_RE.finditer(msg):
        open_name = match.group("open_name")
        if open_name:
            tok = match.group("open")
            new_close_len = _closing_tags_len(stack) + len(open_name) + 3
            if out_len + len(tok) + suffix_len + new_close_len > max_len:
                break
            out.append(tok)
            out_len += len(tok)
            stack.append((open_name, tok))
            continue

        close_name = match.group("close_name")
        if close_name:
            tok = match.group("close")
            _pop_tag(stack, close_name)
            out.append(tok)
            out_len += len(tok)
            continue

        entity = match.group("entity")
        if entity:
            if out_len + len(entity) + suffix_len + _closing_tags_len(stack) > max_len:
                break
            out.append(entity)
            out_len += len(entity)
            continue

        text = match.group("text")
        avail = max_len - out_len - suffix_len - _closing_tags_len(stack)
        if len(text) <= avail:
            out.append(text)
            out_len += len(text)
        else:
            if avail > 0:
                out.append(text[:avail])
                out_len += avail
            break

    # Drop trailing open tags that received no content before truncation.
    while out and stack and out[-1] == stack[-1][1]:
        out.pop()
        stack.pop()

    out.append(_closing_tags_str(stack))
    out.append(suffix)
    return "".join(out)


def chunk_pre(text: str, *, header: str = "", size: int = 4000) -> list[str]:
    """Chunk raw text before wrapping each chunk in <pre>...</pre> tags."""
    raw = str(text)
    chunks: list[str] = []
    header_prefix = f"{header}\n" if header else ""

    def _prefix_for_next() -> str:
        return f"{header_prefix}<pre>" if not chunks else "<pre>"

    prefix = _prefix_for_next()
    suffix = "</pre>"
    if len(prefix) + len(suffix) >= size and header:
        chunks.append(truncate_html(header, size))
        header_prefix = ""
        prefix = "<pre>"

    max_body = max(1, size - len(prefix) - len(suffix))
    current = ""

    def _flush() -> None:
        nonlocal current, prefix, max_body
        chunks.append(f"{prefix}{current}{suffix}")
        current = ""
        prefix = _prefix_for_next()
        max_body = max(1, size - len(prefix) - len(suffix))

    raw_lines = raw.splitlines()
    if not raw_lines:
        return [f"{prefix}{suffix}"]

    for raw_line in raw_lines:
        esc_line = html.escape(raw_line)
        added_len = len(esc_line) + (1 if current else 0)
        if len(current) + added_len <= max_body:
            current = f"{current}\n{esc_line}" if current else esc_line
            continue

        if current:
            _flush()

        if len(esc_line) <= max_body:
            current = esc_line
            continue

        # Single line exceeds chunk budget: split raw characters before escaping
        # so HTML entities are never broken across chunks.
        piece = ""
        for ch in raw_line:
            esc_ch = html.escape(ch)
            if piece and len(piece) + len(esc_ch) > max_body:
                current = piece
                _flush()
                piece = esc_ch
            else:
                piece += esc_ch
        current = piece

    if current or not chunks:
        _flush()
    return chunks


def chunk(msg: str, size: int = 4000) -> list[str]:
    """Split message into HTML-safe chunks ensuring no chunk exceeds size limit."""
    if len(msg) <= size:
        return [msg]

    lines = msg.splitlines()
    chunks: list[str] = []
    stack: list[tuple[str, str]] = []
    buf: list[str] = []
    buf_len = 0
    has_content = False

    def _flush() -> None:
        nonlocal buf, buf_len, has_content
        if not has_content:
            return
        chunks.append("".join(buf) + _closing_tags_str(stack))
        buf = [open_tag for _, open_tag in stack]
        buf_len = sum(len(open_tag) for _, open_tag in stack)
        has_content = False

    def _append_long_line(line: str) -> None:
        nonlocal buf_len, has_content
        for match in _HTML_TOKEN_RE.finditer(line):
            open_name = match.group("open_name")
            if open_name:
                tok = match.group("open")
                new_close_len = _closing_tags_len(stack) + len(open_name) + 3
                if has_content and buf_len + len(tok) + new_close_len > size:
                    _flush()
                buf.append(tok)
                buf_len += len(tok)
                stack.append((open_name, tok))
                has_content = True
                continue

            close_name = match.group("close_name")
            if close_name:
                tok = match.group("close")
                _pop_tag(stack, close_name)
                buf.append(tok)
                buf_len += len(tok)
                has_content = True
                continue

            entity = match.group("entity")
            if entity:
                if (
                    has_content
                    and buf_len + len(entity) + _closing_tags_len(stack) > size
                ):
                    _flush()
                buf.append(entity)
                buf_len += len(entity)
                has_content = True
                continue

            text = match.group("text")
            pos = 0
            while pos < len(text):
                avail = size - buf_len - _closing_tags_len(stack)
                if avail <= 0:
                    if has_content:
                        _flush()
                        avail = size - buf_len - _closing_tags_len(stack)
                    if avail <= 0:
                        avail = 1
                part = text[pos : pos + avail]
                buf.append(part)
                buf_len += len(part)
                has_content = True
                pos += len(part)
                if pos < len(text):
                    _flush()

    for line in lines:
        next_stack = _advance_tag_stack(line, stack)
        next_close_len = _closing_tags_len(next_stack)
        sep = "\n" if has_content else ""
        if buf_len + len(sep) + len(line) + next_close_len <= size:
            if sep:
                buf.append(sep)
                buf_len += 1
            buf.append(line)
            buf_len += len(line)
            stack = next_stack
            has_content = True
            continue

        if has_content:
            _flush()

        if buf_len + len(line) + next_close_len <= size:
            buf.append(line)
            buf_len += len(line)
            stack = next_stack
            has_content = True
        else:
            _append_long_line(line)

    if has_content:
        _flush()
    return chunks


def render_host_health(data: Mapping[str, Any], show_wan: bool = False) -> str:
    lines = [
        f"{bold('Host:')} {code(data['host'])} <i>{html.escape(data['system'])} {html.escape(data['release'])}</i>",
        f"{bold('Time:')} {html.escape(data['time'])}",
        f"{bold('LAN IP:')} {code(data['lan_ip'])}",
    ]
    if show_wan:
        lines.append(f"{bold('WAN IP:')} {code(data['wan_ip'])}")

    disks_html = (
        " | ".join(html.escape(d) for d in data["disks"]) if data["disks"] else "n/a"
    )

    lines.extend(
        [
            f"{bold('Uptime:')} {data['uptime']} | {bold('Load:')} {data['load']}",
            f"{bold('CPU:')} {data['cpu_pct']}% | {bold('Mem:')} {data['mem_used']}/{data['mem_total']} ({data['mem_pct']}%) | {bold('Temp:')} {html.escape(data['temp'])}",
            f"{bold('Disks:')} {disks_html}",
        ]
    )
    return "\n".join(lines)


def _format_timestamp(ts: float | None) -> str:
    if not ts:
        return "never"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[idx]


def render_command_metrics(metrics: dict) -> str:
    if not metrics:
        return "<i>No command metrics recorded yet.</i>"

    lines = [bold("Command Metrics:")]
    for name in sorted(metrics.keys()):
        entry = metrics[name]
        avg = (entry.total_latency_s / entry.count) if entry.count else 0.0
        p95 = _p95(entry.latencies_s)
        last_run = _format_timestamp(entry.last_run_ts)
        line = (
            f"{code(name)} runs {entry.count} ok {entry.success} err {entry.error} "
            f"rl {entry.rate_limited} avg {avg * 1000:.1f}ms "
            f"p95 {p95 * 1000:.1f}ms max {entry.max_latency_s * 1000:.1f}ms "
            f"last {html.escape(last_run)}"
        )
        lines.append(line)
    return "\n".join(lines)


def render_container_list(containers: list[dict]) -> str:
    if not containers:
        return "<i>No containers found.</i>"

    lines = [bold("Containers:")]
    for c in containers:
        if "error" in c:
            lines.append(f"{code(c.get('name', 'unknown'))} • error")
            continue

        name = code(c["name"])
        image = code(c["image"])
        status = html.escape(c["status"])
        ports = html.escape(c["ports"])
        lines.append(f"{name} • {status} • {image} • {ports}")
    return "\n".join(lines)


def render_container_list_page(
    containers: list[dict], page: int, total_pages: int
) -> str:
    if not containers:
        return "<i>No containers found.</i>"

    page_label = f"Containers (page {page + 1}/{max(total_pages, 1)}):"
    lines = [bold(page_label)]
    for c in containers:
        if "error" in c:
            lines.append(f"{code(c.get('name', 'unknown'))} • error")
            continue

        name = code(c["name"])
        image = code(c["image"])
        status = html.escape(c["status"])
        ports = html.escape(c["ports"])
        lines.append(f"{name} • {status} • {image} • {ports}")
    return "\n".join(lines)


def render_container_stats(stats: list[dict]) -> str:
    if not stats:
        return "<i>No running containers.</i>"

    lines = [bold("Container Detailed Stats:")]
    for s in stats:
        lines.append(
            f"{code(s['name'])} CPU {s['cpu']} MEM {s['mem_pct']} ({s['mem_usage']})\n"
            f"Net I/O: {s['netio']} Block I/O: {s['blockio']} PIDs: {s['pids']}"
        )
    return "\n\n".join(lines)


def render_tmdb_list(title: str, items: list[dict[str, object]]) -> str:
    if not items:
        return "<i>No results found.</i>"
    lines = [bold(title)]
    for idx, item in enumerate(items, start=1):
        name = html.escape(str(item.get("title") or item.get("name") or "Unknown"))
        year = html.escape(str(item.get("year") or ""))
        rating = item.get("rating")
        rating_text = f"{rating:.1f}" if isinstance(rating, (int, float)) else "-"
        suffix = f" ({year})" if year else ""
        lines.append(f"{idx}. {name}{suffix} - ⭐ {rating_text}")
    return "\n".join(lines)


def render_logs(container: str, logs: str, direction: str, count: str) -> str:
    safe_name = html.escape(container)
    return (
        f"{bold(f'Logs for {safe_name}')} <i>({direction} {count} lines)</i>\n"
        f"{pre(logs)}"
    )


def render_torrent_list(torrents: list[dict]) -> str:
    if not torrents:
        return "No active torrents found."

    return "\n\n".join(_render_torrent_lines(torrents))


def render_torrent_list_page(torrents: list[dict], page: int, total_pages: int) -> str:
    if not torrents:
        return "No active torrents found."

    page_label = f"Torrents (page {page + 1}/{max(total_pages, 1)}):"
    lines = [bold(page_label)]
    lines.extend(_render_torrent_lines(torrents))
    return "\n\n".join(lines)


def _render_torrent_lines(torrents: list[dict]) -> list[str]:
    parts: list[str] = []
    for t in torrents:
        name = bold(t["name"])
        state = html.escape(t["state"])

        progress_line = f"  Progress: {t['progress']:.1f}%"
        if t.get("size_summary"):
            progress_line += f" ({t['size_summary']})"

        parts.append(
            f"{name}\n"
            f"  Status: {state}\n"
            f"{progress_line}\n"
            f"  Speed: {t['dlspeed']:.1f} KiB/s"
        )
    return parts


def render_protondb_list(title: str, games: Sequence[Mapping[str, Any]]) -> str:
    if not games:
        return "<i>No games found.</i>"
    lines = [bold(title)]
    for idx, game in enumerate(games, start=1):
        name = html.escape(str(game.get("name") or "Unknown"))
        lines.append(f"{idx}. {name}")
    return "\n".join(lines)
