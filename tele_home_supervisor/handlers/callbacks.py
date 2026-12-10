"""Callback query dispatcher.

Routes incoming ``CallbackQuery`` data to domain-specific handler modules:
- :mod:`.cb_docker` – Docker containers and log viewing
- :mod:`.cb_torrents` – Torrent management
- :mod:`.cb_media` – TMDB, ProtonDB, PirateBay, free games
"""

from __future__ import annotations

import html
import logging

from telegram.constants import ParseMode

# Sub-module handlers
from . import ai, cb_docker, cb_media, cb_torrents, notifications, pc
from . import alerts as alerts_handler

# ---------------------------------------------------------------------------
# Re-exports for backward compatibility – other modules import these names
# from ``handlers.callbacks``.
# ---------------------------------------------------------------------------
from .cb_docker import (  # noqa: F401
    DOCKER_PAGE_SIZE,
    LOG_PAGE_SIZE,
    LOG_PAGE_STEP,
    _get_log_lines,
    _parse_log_page_payload,
    _render_logs_page,
    build_dlogs_selection_keyboard,
    build_docker_keyboard,
    normalize_docker_page,
)
from .cb_helpers import (
    parse_page as _parse_page,
)
from .cb_helpers import (
    run_audit_action as _run_audit_action,
)

# Shared helpers (used by the router and also re-exported)
from .cb_helpers import (  # noqa: F401 – re-exported
    safe_edit_message_text as _safe_edit_message_text,
)
from .cb_media import (  # noqa: F401
    build_free_games_keyboard,
    build_protondb_keyboard,
    build_tmdb_keyboard,
)
from .cb_torrents import (  # noqa: F401
    TORRENT_PAGE_SIZE,
    build_torrent_delete_confirm_keyboard,
    build_torrent_keyboard,
    normalize_torrent_page,
    paginate_torrents,
)
from .common import (
    allowed,
    get_state,
    guard_sensitive,
    is_blocked_user_id,
    notify_owner_unauthorized_attempt,
)

logger = logging.getLogger(__name__)


def _allowed_for_callback(update, state) -> bool:
    try:
        return allowed(update, state)
    except TypeError:
        return allowed(update)


# ---------------------------------------------------------------------------
# Alert payload parser (kept here – tiny and only used by the router)
# ---------------------------------------------------------------------------


def _parse_alerts_payload(data: str) -> tuple[str, str] | None:
    parts = data.split(":")
    if len(parts) != 3:
        return None
    _, action, rule_id = parts
    if not action or not rule_id:
        return None
    return action, rule_id


# ---------------------------------------------------------------------------
# Central callback dispatcher
# ---------------------------------------------------------------------------


_NOOP_CALLBACKS = frozenset({"dlogs:noop", "docker:noop", "torrent:noop"})
_SENSITIVE_CALLBACK_PREFIXES = (
    "alerts:",
    "dlogs:",
    "dhealth:",
    "dstats:",
    "docker:",
    "tstop:",
    "tstart:",
    "tinfo:",
    "tdelete:",
    "tdelete_confirm:",
    "tdelete_cancel:",
    "torrent:",
    "pbmagnet:",
    "pbselect:",
    "pbadd:",
)


async def handle_callback_query(update, context) -> None:
    query = update.callback_query
    state = get_state(context.application)
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if is_blocked_user_id(user_id, state):
        await notify_owner_unauthorized_attempt(update, context, state)
        return

    await query.answer()

    data = query.data

    if not _allowed_for_callback(update, state):
        await _safe_edit_message_text(query, "⛔ Not authorized")
        await notify_owner_unauthorized_attempt(update, context, state)
        return

    try:
        if data.startswith("pc1:"):
            await pc.handle_pc_callback(update, context)
            return
        if data in _NOOP_CALLBACKS:
            return
        if data.startswith(_SENSITIVE_CALLBACK_PREFIXES):
            if not await guard_sensitive(update, context):
                return
        # --- Alerts ----------------------------------------------------------
        if data.startswith("alerts:"):
            alert_payload = _parse_alerts_payload(data)
            if alert_payload:
                action, rule_id = alert_payload
                await _run_audit_action(
                    update,
                    context,
                    f"alerts_{action}",
                    rule_id,
                    alerts_handler.handle_alerts_callback(
                        query, context, action, rule_id
                    ),
                )
            else:
                await _safe_edit_message_text(query, "❓ Invalid alert action")

        # --- Docker / Logs ---------------------------------------------------
        elif data.startswith("dlogs:page:"):
            log_payload = cb_docker._parse_log_page_payload(data, "dlogs:page:")
            if log_payload:
                container, start, since = log_payload
                await _run_audit_action(
                    update,
                    context,
                    "dlogs_page",
                    container,
                    cb_docker.handle_dlogs_page(
                        query, context, container, start, since=since, refresh=False
                    ),
                )
        elif data.startswith("dlogs:refresh:"):
            log_payload = cb_docker._parse_log_page_payload(data, "dlogs:refresh:")
            if log_payload:
                container, start, since = log_payload
                await _run_audit_action(
                    update,
                    context,
                    "dlogs_refresh",
                    container,
                    cb_docker.handle_dlogs_page(
                        query, context, container, start, since=since, refresh=True
                    ),
                )
        elif data.startswith("dlogs:file:"):
            log_payload = cb_docker._parse_log_page_payload(data, "dlogs:file:")
            if log_payload:
                container, _, since = log_payload
                await _run_audit_action(
                    update,
                    context,
                    "dlogs_file",
                    container,
                    cb_docker.handle_dlogs_file(query, context, container, since),
                )
        elif data.startswith("dlogs:list:"):
            page = _parse_page(data, "dlogs:list:")
            await _run_audit_action(
                update,
                context,
                "dlogs_list",
                str(page),
                cb_docker.handle_dlogs_list(query, context, page),
            )
        elif data == "dlogs:back":
            await _run_audit_action(
                update,
                context,
                "dlogs_back",
                None,
                cb_docker.handle_dlogs_list(query, context, 0),
            )
        elif data.startswith("dlogs:"):
            container = data[6:]
            await _run_audit_action(
                update,
                context,
                "dlogs",
                container,
                cb_docker.handle_dlogs_callback(query, context, container),
            )
        elif data.startswith("dhealth:"):
            container = data[8:]
            await _run_audit_action(
                update,
                context,
                "dhealth",
                container,
                cb_docker.handle_dhealth_callback(query, context, container),
            )
        elif data.startswith("dstats:"):
            container = data[7:]
            await _run_audit_action(
                update,
                context,
                "dstats",
                container,
                cb_docker.handle_dstats_callback(query, context, container),
            )
        elif data == "docker:refresh":
            await _run_audit_action(
                update,
                context,
                "docker_refresh",
                "0",
                cb_docker.handle_docker_refresh(query, context, 0),
            )
        elif data.startswith("docker:refresh:"):
            page = _parse_page(data, "docker:refresh:")
            await _run_audit_action(
                update,
                context,
                "docker_refresh",
                str(page),
                cb_docker.handle_docker_refresh(query, context, page),
            )
        elif data.startswith("docker:page:"):
            page = _parse_page(data, "docker:page:")
            await _run_audit_action(
                update,
                context,
                "docker_page",
                str(page),
                cb_docker.handle_docker_page(query, context, page),
            )

        # --- Torrents --------------------------------------------------------
        elif data.startswith("tstop:"):
            torrent_hash = data[6:]
            await _run_audit_action(
                update,
                context,
                "tstop",
                torrent_hash,
                cb_torrents.handle_torrent_stop(query, context, torrent_hash),
            )
        elif data.startswith("tstart:"):
            torrent_hash = data[7:]
            await _run_audit_action(
                update,
                context,
                "tstart",
                torrent_hash,
                cb_torrents.handle_torrent_start(query, context, torrent_hash),
            )
        elif data.startswith("tinfo:"):
            torrent_hash = data[6:]
            await _run_audit_action(
                update,
                context,
                "tinfo",
                torrent_hash,
                cb_torrents.handle_torrent_info(query, context, torrent_hash),
            )
        elif data.startswith("tdelete:"):
            torrent_hash = data[8:]
            await _run_audit_action(
                update,
                context,
                "tdelete",
                torrent_hash,
                cb_torrents.handle_torrent_delete(query, context, torrent_hash),
            )
        elif data.startswith("tdelete_confirm:"):
            torrent_hash = data[len("tdelete_confirm:") :]
            await _run_audit_action(
                update,
                context,
                "tdelete_confirm",
                torrent_hash,
                cb_torrents.handle_torrent_delete_confirm(query, context, torrent_hash),
            )
        elif data.startswith("tdelete_cancel:"):
            torrent_hash = data[len("tdelete_cancel:") :]
            await _run_audit_action(
                update,
                context,
                "tdelete_cancel",
                torrent_hash,
                cb_torrents.handle_torrent_delete_cancel(query, context, torrent_hash),
            )
        elif data == "torrent:refresh":
            await _run_audit_action(
                update,
                context,
                "torrent_refresh",
                "0",
                cb_torrents.handle_torrent_refresh(query, context, 0),
            )
        elif data.startswith("torrent:refresh:"):
            page = _parse_page(data, "torrent:refresh:")
            await _run_audit_action(
                update,
                context,
                "torrent_refresh",
                str(page),
                cb_torrents.handle_torrent_refresh(query, context, page),
            )
        elif data.startswith("torrent:page:"):
            page = _parse_page(data, "torrent:page:")
            await _run_audit_action(
                update,
                context,
                "torrent_page",
                str(page),
                cb_torrents.handle_torrent_page(query, context, page),
            )

        # --- Media (TMDB, ProtonDB, PirateBay, Games) -----------------------
        elif data.startswith("games:"):
            game_type = data[6:]
            await _run_audit_action(
                update,
                context,
                "games",
                game_type,
                cb_media.handle_games_callback(query, context, game_type),
            )
        elif data.startswith("pbmagnet:"):
            key = data[len("pbmagnet:") :]
            await _run_audit_action(
                update,
                context,
                "pbmagnet",
                key,
                cb_media.handle_piratebay_magnet(query, context, key),
            )
        elif data.startswith("pbselect:"):
            key = data[len("pbselect:") :]
            await _run_audit_action(
                update,
                context,
                "pbselect",
                key,
                cb_media.handle_piratebay_select(query, context, key),
            )
        elif data.startswith("pbadd:"):
            key = data[len("pbadd:") :]
            await _run_audit_action(
                update,
                context,
                "pbadd",
                key,
                cb_media.handle_piratebay_add(query, context, key),
            )
        elif data.startswith("tmdbpage:"):
            await _run_audit_action(
                update,
                context,
                "tmdbpage",
                None,
                cb_media.handle_tmdb_page(query, context, data),
            )
        elif data.startswith("tmdbinfo:"):
            await _run_audit_action(
                update,
                context,
                "tmdbinfo",
                data,
                cb_media.handle_tmdb_info(query, context, data),
            )
        elif data.startswith("protondbinfo:"):
            await _run_audit_action(
                update,
                context,
                "protondbinfo",
                data,
                cb_media.handle_protondb_info(query, context, data),
            )
        elif data.startswith("cfvoice:"):
            await _run_audit_action(
                update,
                context,
                "cf_voice",
                data,
                ai.handle_cf_voice_callback(update, context),
            )
        elif data.startswith("cfmodel:"):
            await _run_audit_action(
                update,
                context,
                "cf_model",
                data,
                ai.handle_cf_model_callback(update, context),
            )
        elif data.startswith("reddit_fetch:"):
            await _run_audit_action(
                update,
                context,
                "reddit_fetch",
                data,
                notifications.handle_reddit_fetch_callback(update, context),
            )
        elif data.startswith(("intel_", "tts_sec_toggle:")):
            await _run_audit_action(
                update,
                context,
                "intel_setting",
                data,
                notifications.cb_intel_toggle(update, context),
            )

        else:
            await _safe_edit_message_text(query, "❓ Unknown action")
    except Exception as e:
        logger.exception("Callback query error")
        try:
            await query.message.reply_text(
                f"❌ Error: {html.escape(str(e))}", parse_mode=ParseMode.HTML
            )
        except Exception as notify_error:
            logger.error(f"Failed to send error notification: {notify_error}")
