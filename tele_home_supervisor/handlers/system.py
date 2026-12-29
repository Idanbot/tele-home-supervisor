from __future__ import annotations

import asyncio
import html
import logging
import time

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from .. import config, services, view
from ..background import delete_media_messages
from .common import get_state, guard_sensitive, set_audit_target, tracked_reply_photo

logger = logging.getLogger(__name__)


def _draw_bar(percent: float, length: int = 10) -> str:
    """Draw a simple ASCII progress bar."""
    filled = int((percent / 100.0) * length)
    empty = length - filled
    # safe clamp
    filled = max(0, min(length, filled))
    empty = max(0, min(length, empty))
    return "█" * filled + "░" * empty


async def cmd_diskusage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return

    stats = await services.get_disk_usage_stats(config.WATCH_PATHS)
    if not stats:
        await update.message.reply_text("No disk stats available.")
        return

    lines = ["<b>Disk Usage:</b>"]
    for s in stats:
        path = s["path"]
        pct = s["percent"]
        used = services.utils.fmt_bytes(s["used"])
        total = services.utils.fmt_bytes(s["total"])
        bar = _draw_bar(pct)
        lines.append(f"<code>{path}</code>")
        lines.append(f"<code>[{bar}] {pct}% ({used}/{total})</code>")

    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return

    args = [a.strip() for a in (context.args or []) if a.strip()]
    if not args:
        await update.message.reply_text(
            "Usage: /remind <minutes> <message> OR /remind list | cancel <id>"
        )
        return

    state = get_state(context.application)
    chat_id = update.effective_chat.id

    if args[0].lower() == "list":
        reminders = state.get_reminders(chat_id)
        if not reminders:
            await update.message.reply_text("No active reminders.")
            return
        lines = ["<b>Your Reminders:</b>"]
        for r in reminders:
            due = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["target_time"]))
            lines.append(
                f"• <code>{r['id']}</code>: {html.escape(r['text'])} (due {due})"
            )
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return

    if args[0].lower() == "cancel":
        if len(args) < 2:
            await update.message.reply_text("Usage: /remind cancel <id>")
            return
        reminder_id = args[1]
        if state.remove_reminder(chat_id, reminder_id):
            await update.message.reply_text(
                f"✅ Reminder <code>{reminder_id}</code> cancelled.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.message.reply_text("❌ Reminder not found.")
        return

    if len(args) < 2:
        await update.message.reply_text("Usage: /remind <minutes> <message>")
        return

    try:
        minutes = float(args[0])
        text = " ".join(args[1:])
    except ValueError:
        await update.message.reply_text("Invalid duration (must be a number).")
        return

    if minutes <= 0:
        await update.message.reply_text("Duration must be positive.")
        return

    # Cap to 30 days
    if minutes > 43200:
        await update.message.reply_text(
            "❌ Duration too long (max 30 days / 43200 minutes)."
        )
        return

    target_time = time.time() + (minutes * 60)
    reminder_id = state.add_reminder(chat_id, text, target_time)

    await update.message.reply_text(
        f"⏰ Reminder set for {minutes} minute(s).\nID: <code>{reminder_id}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_ip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    lan = await services.utils.get_primary_ip()
    wan = await services.utils.get_wan_ip()

    # Simple formatting inline since it's just two lines
    msg = f"<b>LAN IP:</b> <code>{html.escape(lan)}</code>\n<b>WAN IP:</b> <code>{html.escape(wan)}</code>"
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return

    data = await services.host_health(config.SHOW_WAN, config.WATCH_PATHS)
    msg = view.render_host_health(data, show_wan=config.SHOW_WAN)
    metrics = get_state(context.application).command_metrics
    msg = f"{msg}\n\n{view.render_command_metrics(metrics)}"

    # Send chart image if available
    chart = await asyncio.to_thread(view.render_health_chart, data)
    if chart:
        state = get_state(context.application)
        await tracked_reply_photo(
            update.message, state, photo=chart, caption="Health Dashboard"
        )

    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_uptime(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    uptime = await services.get_uptime_info()
    msg = f"<b>Uptime:</b> {uptime}"
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    if not context.args or len(context.args) == 0:
        await update.message.reply_text("Usage: /ping <ip_or_host> [count]")
        return
    host = context.args[0]
    if not services.utils.is_valid_host_or_ip(host):
        await update.message.reply_text(
            "❌ Invalid host. Use an IP address or hostname.", parse_mode=ParseMode.HTML
        )
        return
    set_audit_target(context, host)
    count = 3
    if len(context.args) > 1 and context.args[1].isdigit():
        count = min(int(context.args[1]), 10)

    msg = await services.ping_host(host, count)
    # Simple formatting: wrapping in pre
    formatted = f"<b>Ping {html.escape(host)}:</b>\n<pre>{html.escape(msg)}</pre>"
    await update.message.reply_text(formatted, parse_mode=ParseMode.HTML)


async def cmd_temp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    msg = await services.get_cpu_temp()
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    raw = await services.get_top_processes()
    msg = f"<b>Top Processes:</b>\n<pre>{html.escape(raw)}</pre>"
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete all tracked media messages from the chat immediately."""
    if not await guard_sensitive(update, context):
        return

    state = get_state(context.application)
    entries = state.pop_all_media()

    if not entries:
        await update.message.reply_text("No tracked media to delete.")
        return

    deleted = await delete_media_messages(context.application, entries)
    state.save()
    await update.message.reply_text(
        f"🗑 Deleted {deleted}/{len(entries)} media messages.",
        parse_mode=ParseMode.HTML,
    )
