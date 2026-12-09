"""Shared handler helpers: auth guard, rate limit, suggestions."""

from __future__ import annotations

import asyncio
import functools
import html
import logging
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from telegram.constants import ParseMode

from .. import config, messages, security
from ..models.audit import AuditEntry
from ..state import BOT_STATE_KEY, BotState, DebugRecorder

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from telegram import Update
    from telegram.ext import ContextTypes


# _last_command_ts removed in favor of per-user/per-command tracking in BotState.
_AUTH_FLAG_KEY = "_auth_ok"
_AUDIT_TARGET_KEY = "_audit_target"
_OWNER_ONLY_MSG = messages.MSG_OWNER_ONLY
_UNAUTHORIZED_NOTICE_COOLDOWN_S = 300.0
_MAX_UNAUTHORIZED_NOTICE_KEYS = 512
MAX_ARG_LEN = 512


def sanitize_args(args: list[str]) -> list[str]:
    """Truncate arguments to MAX_ARG_LEN to prevent oversized payloads/logs."""
    return [a[:MAX_ARG_LEN] for a in args]


def auth_ttl_seconds() -> float:
    """Return auth TTL in seconds from configured BOT_AUTH_TTL_HOURS (default 168 = 7 days)."""
    return config.BOT_AUTH_TTL_HOURS * 3600


def get_state(app) -> BotState:
    """Retrieve or initialize the bot state from application data.

    Args:
        app: The Telegram Application instance

    Returns:
        BotState object containing runtime state, caches, and subscriptions.

    Note:
        Automatically loads persisted state on first access to ensure auth
        grants and other settings survive restarts.
    """
    state = app.bot_data.setdefault(BOT_STATE_KEY, BotState())
    state.load_state()  # Safe to call multiple times (has _state_loaded guard)
    return state


def is_owner_user_id(user_id: int | None) -> bool:
    return (
        user_id is not None
        and config.OWNER_ID is not None
        and user_id == config.OWNER_ID
    )


def blocked_user_ids(state: BotState | None = None) -> set[int]:
    blocked = set(config.BLOCKED_IDS)
    if state is not None:
        blocked |= state.blocked_ids
    if config.OWNER_ID is not None:
        blocked.discard(config.OWNER_ID)
    return blocked


def is_blocked_user_id(user_id: int | None, state: BotState | None = None) -> bool:
    return user_id is not None and user_id in blocked_user_ids(state)


# ── Media tracking helpers ───────────────────────────────────────────


async def tracked_reply_photo(message, state: BotState, **kwargs) -> object:
    """Send a photo reply and record it for auto-deletion.

    Accepts the same keyword arguments as ``message.reply_photo``.
    Returns the sent :class:`telegram.Message`.
    """
    sent = await message.reply_photo(**kwargs)
    if sent and hasattr(sent, "message_id"):
        chat_id = getattr(getattr(sent, "chat", None), "id", None)
        if chat_id is not None:
            state.track_media_message(chat_id, sent.message_id)
    return sent


async def tracked_send_photo(bot, state: BotState, *, chat_id: int, **kwargs) -> object:
    """Send a photo via *bot* and record it for auto-deletion.

    Accepts the same keyword arguments as ``bot.send_photo``.
    Returns the sent :class:`telegram.Message`.
    """
    sent = await bot.send_photo(chat_id=chat_id, **kwargs)
    if sent and hasattr(sent, "message_id"):
        state.track_media_message(chat_id, sent.message_id)
    return sent


async def tracked_reply_video(message, state: BotState, **kwargs) -> object:
    """Send a video reply and record it for auto-deletion."""
    sent = await message.reply_video(**kwargs)
    if sent and hasattr(sent, "message_id"):
        chat_id = getattr(getattr(sent, "chat", None), "id", None)
        if chat_id is not None:
            state.track_media_message(chat_id, sent.message_id)
    return sent


async def tracked_reply_voice(message, state: BotState, **kwargs) -> object:
    """Send a voice reply and record it for auto-deletion."""
    sent = await message.reply_voice(**kwargs)
    if sent and hasattr(sent, "message_id"):
        chat_id = getattr(getattr(sent, "chat", None), "id", None)
        if chat_id is not None:
            state.track_media_message(chat_id, sent.message_id)
    return sent


def get_state_and_recorder(context) -> tuple[BotState, DebugRecorder]:
    state = get_state(context.application)
    return state, state.debug_recorder()


def _set_auth_flag(context, ok: bool) -> None:
    if context is None:
        return
    try:
        context.chat_data[_AUTH_FLAG_KEY] = ok
    except Exception:
        return


def set_audit_target(context, target: str | None) -> None:
    if context is None:
        return
    try:
        if target:
            context.chat_data[_AUDIT_TARGET_KEY] = target
        else:
            context.chat_data.pop(_AUDIT_TARGET_KEY, None)
    except Exception:
        return


def _pop_audit_target(context) -> str | None:
    if context is None:
        return None
    try:
        return context.chat_data.pop(_AUDIT_TARGET_KEY, None)
    except Exception:
        return None


def _format_user_name(user) -> str:
    if not user:
        return "unknown"
    username = getattr(user, "username", None)
    if username:
        return f"@{username}"
    first = getattr(user, "first_name", "") or ""
    last = getattr(user, "last_name", "") or ""
    name = " ".join(part for part in (first, last) if part).strip()
    if name:
        return name
    user_id = getattr(user, "id", None)
    return str(user_id) if user_id is not None else "unknown"


def _unauthorized_interaction_name(update) -> str:
    query = getattr(update, "callback_query", None)
    callback_data = getattr(query, "data", None)
    if callback_data:
        return f"callback: {str(callback_data).split(':', 1)[0][:80]}"

    message = getattr(update, "effective_message", None) or getattr(
        update, "message", None
    )
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    if text and str(text).strip().startswith("/"):
        command = str(text).strip().split(maxsplit=1)[0]
        return command[:120]
    return "message"


async def notify_owner_unauthorized_attempt(
    update,
    context,
    state: BotState | None = None,
) -> None:
    """Notify the configured owner about a rate-limited unauthorized interaction."""
    owner_id = config.OWNER_ID
    app = getattr(context, "application", None)
    bot = getattr(app, "bot", None)
    send_message = getattr(bot, "send_message", None)

    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    chat_id = getattr(chat, "id", None)
    user_id = getattr(user, "id", None)
    if state is None and app is not None:
        state = get_state(app)
    attempts = 1
    persisted = False
    if state is not None and chat_id is not None:
        try:
            notify, attempts = await asyncio.to_thread(
                security.record_attempt,
                state._database_file,
                chat_id,
                user_id if user_id is not None else 0,
                _format_user_name(user),
                _unauthorized_interaction_name(update),
                time.time(),
            )
            persisted = True
            if not notify:
                return
        except Exception as exc:
            logger.warning("Failed to persist unauthorized attempt: %s", exc)
    if owner_id is None or not callable(send_message):
        return
    if state is not None and not persisted:
        key = (chat_id, user_id)
        now = time.time()
        notices = state._last_unauthorized_notice_ts
        last_notice = notices.get(key, 0.0)
        if now - last_notice < _UNAUTHORIZED_NOTICE_COOLDOWN_S:
            return
        if len(notices) >= _MAX_UNAUTHORIZED_NOTICE_KEYS:
            cutoff = now - _UNAUTHORIZED_NOTICE_COOLDOWN_S
            notices = {item: ts for item, ts in notices.items() if ts >= cutoff}
            if len(notices) >= _MAX_UNAUTHORIZED_NOTICE_KEYS:
                oldest = min(notices, key=lambda item: notices[item])
                notices.pop(oldest, None)
            state._last_unauthorized_notice_ts = notices
        notices[key] = now

    username = getattr(user, "username", None)
    display_name = _format_user_name(user)
    chat_type = getattr(chat, "type", None) or "unknown"
    username_text = f"@{username}" if username else "not set"
    lines = [
        "🚨 <b>Unauthorized Bot Interaction</b>",
        f"User: <b>{html.escape(display_name)}</b>",
        f"User ID: <code>{html.escape(str(user_id))}</code>",
        f"Username: {html.escape(username_text)}",
        f"Chat: <code>{html.escape(str(chat_id))}</code> ({html.escape(str(chat_type))})",
        f"Attempt: <code>{html.escape(_unauthorized_interaction_name(update))}</code>",
        f"Attempts since previous alert: {attempts}",
    ]
    try:
        await send_message(
            chat_id=owner_id,
            text="\n".join(lines),
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.warning("Failed to notify owner about unauthorized interaction: %s", exc)


def _mask_sensitive(value: str | None) -> str | None:
    if not value:
        return value
    lowered = value.lower()
    if "magnet:?" in lowered:
        return "magnet:?<redacted>"
    if "token" in lowered or "secret" in lowered:
        return "<redacted>"
    if len(value) > 120:
        return f"{value[:117]}..."
    return value


def record_audit_event(
    context,
    update,
    action: str,
    target: str | None,
    status: str,
    duration_ms: int,
) -> None:
    if not context or not update:
        return
    chat = getattr(update, "effective_chat", None)
    if not chat:
        return
    user = getattr(update, "effective_user", None)
    state = get_state(context.application)
    entry = AuditEntry(
        id=secrets.token_hex(4),
        chat_id=chat.id,
        user_id=getattr(user, "id", None),
        user_name=_format_user_name(user),
        action=action,
        target=_mask_sensitive(target),
        status=status,
        duration_ms=max(0, int(duration_ms)),
        created_at=time.time(),
    )
    state.record_audit_entry(entry)


async def record_error(
    recorder,
    command: str,
    message: str,
    exc: Exception,
    reply,
    log: logging.Logger | None = None,
):
    (log or logger).exception(message)
    recorder.record(command, message, str(exc))
    await reply(f"❌ Error: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


def allowed(update: Update, state: BotState | None = None) -> bool:
    """Check if the update sender is authorized to use the bot.

    Args:
        update: Telegram Update object containing chat information

    Returns:
        True if the chat ID is in the ALLOWED list, False otherwise.

    Note:
        Returns False if ALLOWED_CHAT_IDS is empty or update has no chat.
    """
    if not update.effective_chat:
        return False
    chat_id = update.effective_chat.id
    effective_user = getattr(update, "effective_user", None)
    user_id = getattr(effective_user, "id", None)
    if is_blocked_user_id(user_id, state):
        return False
    if is_owner_user_id(user_id):
        return chat_id == user_id
    if not config.ALLOWED:
        return False
    # Allow only private chats where chat_id == user_id and user is on the allowlist.
    if user_id is None:
        return chat_id in config.ALLOWED
    return chat_id == user_id and user_id in config.ALLOWED


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Guard function to check authorization before executing commands."""
    app = getattr(context, "application", None)
    state = get_state(app) if app is not None else None
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if is_blocked_user_id(user_id, state):
        await notify_owner_unauthorized_attempt(update, context, state)
        _set_auth_flag(context, False)
        return False

    # Sanitize arguments here to protect all guarded commands
    if context.args:
        context.args = sanitize_args(context.args)

    if allowed(update, state):
        _set_auth_flag(context, True)
        return True
    if update and update.effective_chat:
        await update.effective_chat.send_message(messages.MSG_NOT_AUTHORIZED)
    await notify_owner_unauthorized_attempt(update, context, state)
    _set_auth_flag(context, False)
    return False


async def guard_unhandled_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Apply authorization handling to messages not matched by a command handler."""
    await guard(update, context)


async def guard_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Allow only the configured owner to continue."""
    # Sanitize arguments here too
    if context.args:
        context.args = sanitize_args(context.args)

    app = getattr(context, "application", None)
    state = get_state(app) if app is not None else None
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)

    if is_blocked_user_id(user_id, state):
        await notify_owner_unauthorized_attempt(update, context, state)
        _set_auth_flag(context, False)
        return False
    if config.OWNER_ID is None:
        if update and update.effective_chat:
            await update.effective_chat.send_message("⛔ OWNER_ID is not configured.")
        _set_auth_flag(context, False)
        return False
    if chat_id != user_id:
        if update and update.effective_chat:
            await update.effective_chat.send_message("⛔ Not authorized")
        await notify_owner_unauthorized_attempt(update, context, state)
        _set_auth_flag(context, False)
        return False
    if is_owner_user_id(user_id):
        _set_auth_flag(context, True)
        return True
    if not await guard(update, context):
        return False
    if update and update.effective_chat:
        await update.effective_chat.send_message(_OWNER_ONLY_MSG)
    _set_auth_flag(context, False)
    return False


def _auth_valid(state: BotState, user_id: int) -> bool:
    now = time.time()
    expiry = state.auth_grants.get(user_id)
    if not expiry or expiry <= now:
        state.revoke_auth(user_id)
        return False
    return True


async def guard_sensitive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not await guard(update, context):
        return False

    # (guard already sanitized args)

    if not config.BOT_AUTH_TOTP_SECRET:
        if update and update.effective_chat:
            await update.effective_chat.send_message(
                "⛔ Auth secret not configured. Set BOT_AUTH_TOTP_SECRET."
            )
        _set_auth_flag(context, False)
        return False
    if not update or not update.effective_user:
        _set_auth_flag(context, False)
        return False
    state = get_state(context.application)
    if _auth_valid(state, update.effective_user.id):
        _set_auth_flag(context, True)
        return True
    if update and update.effective_chat:
        await update.effective_chat.send_message(
            messages.MSG_AUTH_REQUIRED,
            parse_mode=ParseMode.HTML,
        )
    _set_auth_flag(context, False)
    return False


def rate_limit(func: Callable, name: str | None = None) -> Callable:
    """Decorator to enforce per-user/per-command rate limiting on command handlers.

    Args:
        func: The async command handler function to wrap

    Returns:
        Wrapped function that enforces rate limiting based on config.RATE_LIMIT_S
    """

    command_name = name or func.__name__.removeprefix("cmd_")

    @functools.wraps(func)
    async def wrapper(
        update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs
    ):
        state = get_state(context.application)
        chat_id = update.effective_chat.id if update and update.effective_chat else 0

        now = time.monotonic()
        last_ts = state.get_last_command_ts(chat_id, command_name)
        elapsed = now - last_ts

        if elapsed < config.RATE_LIMIT_S:
            try:
                if update and getattr(update, "effective_message", None):
                    await update.effective_message.reply_text(
                        messages.MSG_RATE_LIMIT.format(config.RATE_LIMIT_S - elapsed),
                    )
            except Exception as e:
                logger.debug("rate-limit notice failed to send: %s", e)
            try:
                state.record_rate_limited(command_name)
            except Exception as e:
                logger.debug("metrics rate-limit record failed: %s", e)
            return

        state.set_last_command_ts(chat_id, command_name, now)
        chat_data = getattr(context, "chat_data", None)
        if chat_data is not None:
            chat_data.pop(_AUDIT_TARGET_KEY, None)
            chat_data.pop(_AUTH_FLAG_KEY, None)
        start = time.perf_counter()
        ok = False
        error_msg = None
        try:
            result = await func(update, context, *args, **kwargs)
            ok = True
        except Exception as e:
            error_msg = str(e)
            latency_s = time.perf_counter() - start
            try:
                state = get_state(context.application)
                state.record_command(
                    command_name, latency_s, ok=False, error_msg=str(e)
                )
            except Exception as metrics_error:
                logger.debug("metrics record failed: %s", metrics_error)
            raise
        finally:
            latency_s = time.perf_counter() - start
            auth_flag = None
            try:
                auth_flag = context.chat_data.pop(_AUTH_FLAG_KEY, None)
            except Exception:
                auth_flag = None
            target = _pop_audit_target(context)
            status = "ok" if ok else "error"
            if auth_flag is False:
                status = "denied"
            try:
                record_audit_event(
                    context,
                    update,
                    command_name,
                    target,
                    status,
                    int(latency_s * 1000),
                )
            except Exception as audit_error:
                logger.debug("audit record failed: %s", audit_error)
            if ok and error_msg is None and auth_flag is not False:
                try:
                    state = get_state(context.application)
                    state.record_command(
                        command_name, latency_s, ok=True, error_msg=None
                    )
                except Exception as metrics_error:
                    logger.debug("metrics record failed: %s", metrics_error)
        return result

    return wrapper


def _format_suggestions(names: list[str]) -> str:
    if not names:
        return ""
    return "\n<i>Suggestions:</i>\n" + "\n".join(
        f"• <code>{html.escape(n)}</code>" for n in names
    )


async def reply_usage_with_suggestions(
    update: Update,
    usage_html: str,
    names: list[str] | None = None,
) -> None:
    hint = _format_suggestions(names or [])
    await update.message.reply_text(
        f"<i>Usage:</i> {usage_html}{hint}", parse_mode=ParseMode.HTML
    )
