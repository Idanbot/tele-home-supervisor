from __future__ import annotations

import asyncio
import html
import logging
import math
import time

import pyotp
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from .. import config, services, view
from ..background import ensure_started
from ..commands import COMMANDS, GROUP_ORDER
from .common import (
    auth_ttl_seconds,
    get_state,
    guard,
    guard_owner,
    guard_sensitive,
    tracked_reply_photo,
)

logger = logging.getLogger(__name__)
_FAILED_AUTH_LIMIT = 5
_FAILED_AUTH_COOLDOWN_S = 3600.0


def _render_help() -> str:
    by_group: dict[str, list[str]] = {}
    for spec in COMMANDS:
        line = (
            f"<code>{html.escape(spec.usage)}</code> – {html.escape(spec.description)}"
        )
        by_group.setdefault(spec.group, []).append(line)
    lines: list[str] = ["Hi! Commands:\n"]
    for group in GROUP_ORDER:
        entries = by_group.get(group, [])
        if not entries:
            continue
        lines.append(f"<b>{html.escape(group)}</b>")
        lines.extend(entries)
        lines.append("")
    return "\n".join(lines).strip()


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    try:
        ensure_started(context.application)
    except Exception as e:
        logger.debug("ensure_started failed: %s", e)
    await update.message.reply_text(_render_help(), parse_mode=ParseMode.HTML)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def cmd_whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    c = update.effective_chat
    u = update.effective_user
    username = f"@{u.username}" if u and u.username else "(no username)"
    msg = f"chat_id: {c.id}\nchat_type: {c.type}\nuser: {username}"
    await update.message.reply_text(msg)


async def cmd_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    try:
        info = await services.get_version_info()
        lines = ["<b>Version Info</b>"]

        def add(label: str, key: str) -> None:
            val = info.get(key)
            if val:
                lines.append(
                    f"• {html.escape(label)}: <code>{html.escape(str(val))}</code>"
                )

        add("Build", "build")
        add("Deployed", "started")
        add("Run Number", "run_number")
        add("Run ID", "run_id")
        add("Workflow", "workflow")
        add("Repository", "repository")
        add("Ref", "ref_name")
        add("Commit", "commit_hash")
        add("Commit Time", "last_commit")
        add("Image", "image")
        add("Image Tag", "image_tag")
        add("Image Digest", "image_digest")
        add("Python", "python")
        add("Host", "host")

        msg = "\n".join(lines)
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.exception("Version command failed")
        await update.message.reply_text(
            f"❌ Error getting version info: {html.escape(str(e))}"
        )


async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    if not config.BOT_AUTH_TOTP_SECRET:
        await update.message.reply_text("⛔ BOT_AUTH_TOTP_SECRET is not configured.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /auth <code>")
        return
    state = get_state(context.application)
    user_id = update.effective_user.id
    cooldown_until = state.auth_cooldown_until(user_id)
    if cooldown_until is not None:
        await update.message.reply_text(
            "⏳ Too many failed auth attempts. "
            f"Try again in {_format_cooldown_remaining(cooldown_until)}."
        )
        return
    provided = "".join(context.args).strip().replace("-", "")
    if not provided.isdigit():
        cooldown_until = await _handle_failed_auth(
            update, context, state, reason="non-digit auth code"
        )
        await _reply_auth_rejected(update, cooldown_until, "❌ Invalid auth code.")
        return
    try:
        totp = pyotp.TOTP(config.BOT_AUTH_TOTP_SECRET)
        valid = totp.verify(provided, valid_window=1)
    except Exception as e:
        logger.exception("TOTP validation failed")
        await update.message.reply_text(f"❌ Auth error: {e}")
        return
    if not valid:
        cooldown_until = await _handle_failed_auth(
            update, context, state, reason="invalid TOTP code"
        )
        await _reply_auth_rejected(update, cooldown_until, "❌ Invalid auth code.")
        return
    if not state.claim_totp_code(user_id, provided):
        logger.warning("Rejected replayed TOTP code for user %s", user_id)
        cooldown_until = await _handle_failed_auth(
            update, context, state, reason="replayed TOTP code"
        )
        await _reply_auth_rejected(
            update,
            cooldown_until,
            "❌ This code was already used. Wait for a new code.",
        )
        return
    ttl = auth_ttl_seconds()
    granted_at = time.time()
    expiry = granted_at + ttl
    user = update.effective_user
    full_name = " ".join(
        part
        for part in (
            getattr(user, "first_name", "") or "",
            getattr(user, "last_name", "") or "",
        )
        if part
    ).strip()
    persisted = state.grant_auth(
        user_id,
        expiry,
        granted_at=granted_at,
        username=getattr(user, "username", None),
        user_name=full_name or getattr(user, "username", None),
    )
    ttl_hours = ttl / 3600
    if ttl_hours % 24 == 0 and ttl_hours >= 24:
        duration = f"{int(ttl_hours // 24)} day{'s' if ttl_hours // 24 != 1 else ''}"
    else:
        duration = f"{int(ttl_hours)} hour{'s' if int(ttl_hours) != 1 else ''}"
    if persisted:
        await update.message.reply_text(f"✅ Authorized for {duration}.")
    else:
        await update.message.reply_text(
            f"✅ Authorized for {duration}.\n"
            "⚠️ Warning: failed to persist auth to disk; it may not survive a restart."
        )


async def cmd_check_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    if not config.BOT_AUTH_TOTP_SECRET:
        await update.message.reply_text("⛔ BOT_AUTH_TOTP_SECRET is not configured.")
        return
    user_id = update.effective_user.id
    state = get_state(context.application)
    expiry = state.auth_grants.get(user_id)
    now = time.time()
    if not expiry or expiry <= now:
        state.revoke_auth(user_id)
        await update.message.reply_text(
            "🔒 Not authenticated. Use /auth <code> to authenticate."
        )
        return
    remaining = expiry - now
    days, day_rem = divmod(int(remaining), 86400)
    hours, remainder = divmod(day_rem, 3600)
    minutes, seconds = divmod(remainder, 60)
    if days > 0:
        time_str = f"{days}d {hours}h {minutes}m"
    elif hours > 0:
        time_str = f"{hours}h {minutes}m"
    elif minutes > 0:
        time_str = f"{minutes}m {seconds}s"
    else:
        time_str = f"{seconds}s"
    await update.message.reply_text(f"✅ Authenticated. Expires in {time_str}.")


async def cmd_auth_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show all authenticated user IDs and expiry from the persistence file."""
    if not await guard_sensitive(update, context):
        return

    state = get_state(context.application)
    state.prune_expired_auth()
    records = sorted(state.auth_records.values(), key=lambda record: record.expires_at)
    if not records:
        records = [
            rec
            for uid in sorted(state.auth_grants)
            if (rec := state.auth_record_for(uid)) is not None
        ]

    if not records:
        await update.message.reply_text(
            "No active authentication grants found in memory."
        )
        return

    lines = ["🔐 <b>Active Auth Grants</b>\n"]
    for record in records:
        if record is None:
            continue
        start_str = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(record.granted_at)
        )
        exp_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.expires_at))
        header = f"👤 <code>{record.user_id}</code>"
        if record.username:
            header = f"{header} (@{html.escape(record.username)})"
        lines.append(header)
        if record.user_name:
            lines.append(f"  🙍 Name:  {html.escape(record.user_name)}")
        lines.append(f"  🏁 Start: {html.escape(start_str)}")
        lines.append(f"  ⌛ End:   {html.escape(exp_str)}")
        lines.append("")

    msg = "\n".join(lines).strip()
    if not msg or msg == "🔐 <b>Active Auth Grants</b>":
        await update.message.reply_text("No active authentication grants found.")
    else:
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Persistently ban a user ID. Owner only."""
    if not await guard_owner(update, context):
        return
    if not context.args or not context.args[0].strip().isdigit():
        await update.message.reply_text("Usage: /ban <user_id>")
        return
    target_id = int(context.args[0].strip())
    if config.OWNER_ID is not None and target_id == config.OWNER_ID:
        await update.message.reply_text("⛔ Cannot ban OWNER_ID.")
        return

    state = get_state(context.application)
    if target_id in config.BLOCKED_IDS and target_id not in state.blocked_ids:
        await update.message.reply_text(
            f"🚫 <code>{target_id}</code> is already blocked via BLOCKED_IDS.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not state.block_user(target_id):
        await update.message.reply_text(
            f"🚫 <code>{target_id}</code> is already blocked.",
            parse_mode=ParseMode.HTML,
        )
        return

    await update.message.reply_text(
        f"✅ Blocked <code>{target_id}</code> persistently.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove a user ID from the persistent ban list. Owner only."""
    if not await guard_owner(update, context):
        return
    if not context.args or not context.args[0].strip().isdigit():
        await update.message.reply_text("Usage: /unban <user_id>")
        return
    target_id = int(context.args[0].strip())
    state = get_state(context.application)
    removed = state.unblock_user(target_id)
    if removed and target_id in config.BLOCKED_IDS:
        await update.message.reply_text(
            f"⚠️ Removed <code>{target_id}</code> from persisted blocks, but it is still blocked via BLOCKED_IDS.",
            parse_mode=ParseMode.HTML,
        )
        return
    if removed:
        await update.message.reply_text(
            f"✅ Unblocked <code>{target_id}</code> from persisted blocks.",
            parse_mode=ParseMode.HTML,
        )
        return
    if target_id in config.BLOCKED_IDS:
        await update.message.reply_text(
            f"⚠️ <code>{target_id}</code> is blocked via BLOCKED_IDS and cannot be removed by /unban.",
            parse_mode=ParseMode.HTML,
        )
        return
    await update.message.reply_text(
        f"ℹ️ <code>{target_id}</code> is not in the persisted block list.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_banlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show aggregated blocked IDs from env and persisted state. Owner only."""
    if not await guard_owner(update, context):
        return
    state = get_state(context.application)
    aggregated = sorted(set(config.BLOCKED_IDS) | set(state.blocked_ids))
    persisted = set(state.blocked_ids)
    env_blocked = set(config.BLOCKED_IDS)

    if config.OWNER_ID is not None:
        aggregated = [uid for uid in aggregated if uid != config.OWNER_ID]
        persisted.discard(config.OWNER_ID)
        env_blocked.discard(config.OWNER_ID)

    if not aggregated:
        await update.message.reply_text("No blocked user IDs found.")
        return

    lines = ["🚫 <b>Blocked User IDs</b>\n"]
    for uid in aggregated:
        sources: list[str] = []
        if uid in env_blocked:
            sources.append("env")
        if uid in persisted:
            sources.append("file")
        source_text = ", ".join(sources) if sources else "runtime"
        lines.append(f"• <code>{uid}</code> <i>({html.escape(source_text)})</i>")

    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


def _format_cooldown_remaining(
    cooldown_until: float, *, now: float | None = None
) -> str:
    current = now if now is not None else time.time()
    remaining = max(0, math.ceil(cooldown_until - current))
    minutes, seconds = divmod(remaining, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


async def _reply_auth_rejected(
    update: Update, cooldown_until: float | None, message: str
) -> None:
    """Tell the user why auth was rejected, preferring an active cooldown notice."""
    if cooldown_until is not None:
        message = (
            "⏳ Too many failed auth attempts. "
            f"Try again in {_format_cooldown_remaining(cooldown_until)}."
        )
    await update.message.reply_text(message)


async def _handle_failed_auth(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state,
    *,
    reason: str,
) -> float | None:
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if user_id is None:
        return None
    attempts, cooldown_until = state.record_failed_auth(
        user_id,
        max_failures=_FAILED_AUTH_LIMIT,
        base_cooldown_s=_FAILED_AUTH_COOLDOWN_S,
    )

    # Only notify owner when a cooldown is triggered to reduce noise/spam
    # and rate-limit notifications for the same user.
    if cooldown_until is not None:
        last_notif = getattr(state, "_last_auth_notif", {}).get(user_id, 0)
        if time.time() - last_notif > 300:  # 5 minute cooldown for notifications
            if not hasattr(state, "_last_auth_notif"):
                state._last_auth_notif = {}
            state._last_auth_notif[user_id] = time.time()
            await _notify_owner_auth_failure(
                update,
                context,
                reason=reason,
                attempts=attempts,
                cooldown_until=cooldown_until,
            )
    return cooldown_until


async def _notify_owner_auth_failure(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    reason: str,
    attempts: int,
    cooldown_until: float | None,
) -> None:
    owner_id = config.OWNER_ID
    if owner_id is None:
        return
    app = getattr(context, "application", None)
    bot = getattr(app, "bot", None)
    send_message = getattr(bot, "send_message", None)
    if not callable(send_message):
        return

    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    username = getattr(user, "username", None) or "-"
    # Mask User ID for privacy in notification
    masked_uid = f"{str(user_id)[:3]}...{str(user_id)[-3:]}" if user_id else "-"
    lines = [
        "🚨 <b>Auth Cooldown Triggered</b>",
        f"User: <code>{masked_uid}</code> (@{html.escape(username)})",
        f"Reason: {html.escape(reason)}",
    ]
    if cooldown_until is not None:
        lines.append(
            "Locked until: "
            f"<code>{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(cooldown_until))}</code>"
        )
    try:
        await send_message(
            chat_id=owner_id, text="\n".join(lines), parse_mode=ParseMode.HTML
        )
    except Exception as exc:
        logger.warning("Failed to notify owner about failed auth: %s", exc)


async def cmd_metrics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    state = get_state(context.application)
    metrics = state.command_metrics

    # Generate chart image
    chart = await asyncio.to_thread(view.render_metrics_chart, metrics)
    if chart:
        caption = view.render_command_metrics(metrics)
        # Truncate caption if too long for photo caption (1024 chars)
        caption = view.truncate_html(caption, 1000)
        try:
            await tracked_reply_photo(
                update.message,
                state,
                photo=chart,
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as e:
            logger.warning("Failed to send metrics chart: %s", e)
            # Fall through to text-only response

    # Fallback to text-only
    msg = view.render_command_metrics(metrics)
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    state = get_state(context.application)
    command = context.args[0].lower() if context.args else None
    data = state.get_debug(command)
    if not data:
        await update.message.reply_text("No debug entries.")
        return
    lines: list[str] = []
    for key in sorted(data.keys()):
        entries = data[key][-10:]
        lines.append(view.bold(f"Debug: {html.escape(key)}"))
        for entry in entries:
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry.timestamp))
            lines.append(f"{html.escape(ts)} - {html.escape(entry.message)}")
            if entry.details:
                detail = entry.details
                if len(detail) > 1200:
                    detail = f"{detail[:1200]}..."
                lines.append(view.pre(detail))
        lines.append("")
    msg = "\n".join(lines).strip()
    for part in view.chunk(msg, size=4000):
        await update.message.reply_text(part, parse_mode=ParseMode.HTML)
