"""Entrypoint for running the Telegram bot from the package.

This module wires up the Application, registers handlers and runs polling.
"""

from __future__ import annotations

import inspect
import logging

from telegram import BotCommand
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from . import clients, config
from .background import cancel_tasks, ensure_started
from .commands import COMMANDS
from .handlers import dispatch
from .handlers.callbacks import handle_callback_query
from .handlers.common import guard_unhandled_message
from .logger import setup_logging
from .runtime import STARTUP_TIME
from .state import BOT_STATE_KEY, BotState

logger = logging.getLogger(__name__)


def build_application() -> Application:
    # Validate settings before building the application
    config.validate_settings()

    if config.TOKEN is None:
        raise RuntimeError("BOT_TOKEN environment variable is not set")

    app = Application.builder().token(config.TOKEN).build()

    state: BotState = app.bot_data.setdefault(BOT_STATE_KEY, BotState())
    state.bind_runtime()
    state.load_state()
    persistence_ok, persistence_message = state.persistence_status()
    if persistence_ok:
        logger.info(persistence_message)
    else:
        logger.warning(persistence_message)

    for spec in COMMANDS:
        fn = getattr(dispatch, spec.handler)
        triggers = [spec.name, *spec.aliases]
        app.add_handler(CommandHandler(triggers, fn))

    # Register callback query handler for inline keyboards
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    # Catch unknown commands and non-command messages for unauthorized-attempt alerts.
    app.add_handler(MessageHandler(filters.ALL, guard_unhandled_message))

    return app


async def register_bot_commands(app: Application) -> None:
    """Register bot commands for Telegram autocomplete."""
    try:
        # Build command list from COMMANDS registry
        bot_commands = []
        for spec in COMMANDS:
            # Skip aliases, only register primary command names
            bot_commands.append(BotCommand(spec.name, spec.description))

        await app.bot.set_my_commands(bot_commands)

        logger.info(f"Registered {len(bot_commands)} commands for autocomplete")
    except Exception as e:
        logger.warning(f"Failed to register bot commands: {e}")


async def send_startup_notification(app: Application) -> None:
    """Send startup notification to all allowed chat IDs."""
    try:
        ensure_started(app)
    except Exception as e:
        logger.warning("Failed to start background tasks: %s", e)

    # Register commands for autocomplete
    await register_bot_commands(app)

    logger.info(f"Sending startup notification to {len(config.ALLOWED)} chat(s)")
    if not config.ALLOWED:
        logger.warning("No ALLOWED_CHAT_IDS configured, skipping startup notification")
        return

    startup_msg = f"🤖 Bot is deployed at {STARTUP_TIME.strftime('%Y-%m-%d %H:%M:%S')}"
    for chat_id in config.ALLOWED:
        try:
            await app.bot.send_message(chat_id=chat_id, text=startup_msg)
            logger.info(f"Sent startup notification to chat_id {chat_id}")
        except Exception as e:
            logger.warning(
                f"Failed to send startup notification to chat_id {chat_id}: {e}"
            )


async def _post_shutdown(app: Application) -> None:
    """Gracefully stop background tasks on application shutdown."""
    state: BotState = app.bot_data.get(BOT_STATE_KEY)  # type: ignore[assignment]
    if state is not None:
        await cancel_tasks(state)
        flush = getattr(state, "flush_persistence", None)
        if inspect.iscoroutinefunction(flush):
            await flush()
        state.save(force=True)
    await clients.close_all()
    logger.info("Shutdown complete")


def run() -> None:
    setup_logging()
    logger.info("Starting tele_home_supervisor")
    app = build_application()

    # Register post_init callback to send startup notification
    app.post_init = send_startup_notification
    app.post_shutdown = _post_shutdown

    # run polling; keep the stop_signals None so container shutdown behaves normally
    app.run_polling(stop_signals=None)


if __name__ == "__main__":
    run()
