"""Background jobs (started once per Application)."""

from __future__ import annotations

import asyncio
import html
import itertools
import logging
import tempfile
import time
from collections.abc import Callable, Coroutine, Sequence
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from telegram.constants import ParseMode
from telegram.ext import Application

from . import alerting, intel, network_inventory, release_monitor
from . import scheduled as scheduled_fetchers
from .config import settings
from .models.torrent_snapshot import TorrentSnapshot
from .state import BOT_STATE_KEY, BotState
from .torrent import fmt_bytes_compact_decimal, get_manager, reset_manager

logger = logging.getLogger(__name__)

_TASK_HEARTBEAT = "heartbeat"
_TASK_TORRENT_COMPLETION = "torrent_completion"
_TASK_GAMEOFFERS = "gameoffers_scheduler"
_TASK_INTEL_BRIEFING = "intel_briefing_scheduler"
_TASK_ALERTS = "alerts_scheduler"
_TASK_MEDIA_CLEANUP = "media_cleanup"
_TASK_REMINDERS = "reminders_scheduler"
_TASK_NETWORK_INVENTORY = "network_inventory_scheduler"
_TASK_RELEASE_WATCHES = "release_watch_scheduler"

_HEARTBEAT_INTERVAL_S = 30.0
_POLL_INTERVAL_S = 30.0
_ALERT_POLL_INTERVAL_S = 60.0
_MEDIA_CLEANUP_INTERVAL_S = 900.0  # check every 15 minutes
_ISRAEL_TZ = ZoneInfo("Asia/Jerusalem")
_HEARTBEAT_FILE = Path(tempfile.gettempdir()) / "bot_heartbeat"

# ---------------------------------------------------------------------------
# Graceful shutdown coordination & task tracking
# ---------------------------------------------------------------------------

_shutdown_event: asyncio.Event | None = None
_shutdown_event_loop: asyncio.AbstractEventLoop | None = None
_dynamic_task_counter = itertools.count(1)


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _get_shutdown_event() -> asyncio.Event:
    """Return a shutdown Event valid for the active running loop, if any."""
    global _shutdown_event, _shutdown_event_loop
    loop = _running_loop()
    if _shutdown_event is None or (
        _shutdown_event_loop is not None
        and (
            _shutdown_event_loop.is_closed()
            or (loop is not None and _shutdown_event_loop is not loop)
        )
    ):
        _shutdown_event = asyncio.Event()
        _shutdown_event_loop = loop
    elif loop is not None and _shutdown_event_loop is None:
        _shutdown_event_loop = loop
    return _shutdown_event


def is_shutdown_requested() -> bool:
    """Return whether background task shutdown has been requested."""
    return _get_shutdown_event().is_set()


def reset_shutdown() -> None:
    """Reset the shutdown signal for a fresh background lifecycle."""
    global _shutdown_event, _shutdown_event_loop
    loop = _running_loop()
    if _shutdown_event is None or (
        _shutdown_event_loop is not None
        and (
            _shutdown_event_loop.is_closed()
            or (loop is not None and _shutdown_event_loop is not loop)
        )
    ):
        _shutdown_event = asyncio.Event()
        _shutdown_event_loop = loop
    else:
        # Clear in place when on the same loop so active waiters stay attached.
        _shutdown_event.clear()
        if loop is not None and _shutdown_event_loop is None:
            _shutdown_event_loop = loop


async def _interruptible_sleep(seconds: float) -> bool:
    """Sleep for up to *seconds*, waking immediately on shutdown.

    Returns ``True`` if shutdown was requested (callers should break out of
    their loop), ``False`` on a normal timeout.
    """
    event = _get_shutdown_event()
    if event.is_set():
        return True
    if seconds <= 0:
        await asyncio.sleep(0)
        return event.is_set()
    try:
        await asyncio.wait_for(event.wait(), timeout=seconds)
        return True
    except TimeoutError:
        return event.is_set()


def request_shutdown() -> None:
    """Signal all background loops to exit immediately."""
    _get_shutdown_event().set()


def track_task(
    state: BotState,
    name: str,
    task: Any,
    *,
    unique: bool = False,
    on_done: Callable[[Any], None] | None = None,
) -> str:
    """Register a task in ``state.tasks`` so shutdown cancels and awaits it."""
    key = f"{name}:{next(_dynamic_task_counter)}" if unique else name
    state.tasks[key] = task

    add_done_callback = getattr(task, "add_done_callback", None)
    if callable(add_done_callback):

        def _cleanup(done_task: Any) -> None:
            if state.tasks.get(key) is done_task:
                state.tasks.pop(key, None)
            if on_done is not None:
                on_done(done_task)

        add_done_callback(_cleanup)

    return key


def track_app_task(
    app: Any,
    name: str,
    task: Any,
    *,
    unique: bool = False,
    on_done: Callable[[Any], None] | None = None,
) -> str | None:
    """Register a task on ``app``'s ``BotState.tasks`` when available."""
    bot_data = getattr(app, "bot_data", None)
    if isinstance(bot_data, dict):
        state = bot_data.setdefault(BOT_STATE_KEY, BotState())
        if isinstance(state, BotState):
            return track_task(state, name, task, unique=unique, on_done=on_done)

    add_done_callback = getattr(task, "add_done_callback", None)
    if on_done is not None and callable(add_done_callback):
        add_done_callback(on_done)
    return None


async def cancel_tasks(state: BotState) -> None:
    """Cancel all tracked background tasks and wait for them to finish."""
    request_shutdown()
    tasks_map = getattr(state, "tasks", None)
    if not isinstance(tasks_map, dict):
        return

    current = asyncio.current_task()
    tracked = list(tasks_map.items())
    to_cancel: list[tuple[str, asyncio.Future[Any]]] = []

    for name, task in tracked:
        if isinstance(task, asyncio.Future) and task is not current and not task.done():
            task.cancel()
            to_cancel.append((name, task))

    for name, task in to_cancel:
        try:
            await task
        except asyncio.CancelledError:
            logger.warning("Background task %s cancelled", name)
        except Exception:
            logger.warning(
                "Background task %s raised during cancel", name, exc_info=True
            )
        logger.info("Background task %s stopped", name)

    if to_cancel:
        # Flush done callbacks queued for tasks that completed while awaiting earlier tasks.
        await asyncio.sleep(0)

    tasks_map.clear()


def _start_loop(
    state: BotState,
    name: str,
    coro_factory: Callable[[], Coroutine[Any, Any, None]],
) -> None:
    task = state.tasks.get(name)
    if not isinstance(task, asyncio.Task) or task.done():
        track_task(state, name, asyncio.create_task(coro_factory(), name=name))


def ensure_started(app: Application) -> None:
    """Reset shutdown coordination and start any inactive background loops."""
    reset_shutdown()
    state: BotState = app.bot_data.setdefault(BOT_STATE_KEY, BotState())

    # Load persisted state
    state.load_state()

    _start_loop(state, _TASK_HEARTBEAT, lambda: _heartbeat_loop(app))
    _start_loop(state, _TASK_TORRENT_COMPLETION, lambda: _torrent_completion_loop(app))
    _start_loop(state, _TASK_GAMEOFFERS, lambda: _game_offers_scheduler(app))
    _start_loop(state, _TASK_INTEL_BRIEFING, lambda: _intel_briefing_scheduler(app))
    _start_loop(state, _TASK_ALERTS, lambda: _alerts_loop(app))
    _start_loop(state, _TASK_MEDIA_CLEANUP, lambda: _media_cleanup_loop(app))
    _start_loop(state, _TASK_REMINDERS, lambda: _reminders_loop(app))
    if settings.NETWORK_INVENTORY_TARGETS:
        _start_loop(
            state, _TASK_NETWORK_INVENTORY, lambda: _network_inventory_loop(app)
        )
    _start_loop(state, _TASK_RELEASE_WATCHES, lambda: _release_watch_scheduler(app))


def _get_state(app: Application) -> BotState:
    return app.bot_data.setdefault(BOT_STATE_KEY, BotState())


def _get_torrent_hash(torrent_obj: object) -> str | None:
    for attr in ("hash", "info_hash", "hashString"):
        val = getattr(torrent_obj, attr, None)
        if val:
            return str(val)
    return None


def _snapshot_torrents() -> dict[str, TorrentSnapshot] | None:
    mgr = get_manager()
    if mgr is None or mgr.qbt_client is None:
        return None
    try:
        torrents: Sequence[Any] = mgr.qbt_client.torrents_info() or []
    except Exception:
        logger.exception("Failed to query torrents_info()")
        reset_manager()
        return None

    out: dict[str, TorrentSnapshot] = {}
    for t in torrents:
        torrent_hash = _get_torrent_hash(t)
        if not torrent_hash:
            continue

        name = str(getattr(t, "name", "") or "")
        progress_frac = getattr(t, "progress", 0.0) or 0.0
        try:
            progress_frac = float(progress_frac)
        except Exception:
            progress_frac = 0.0

        amount_left_raw = getattr(t, "amount_left", None)
        try:
            amount_left = int(amount_left_raw) if amount_left_raw is not None else None
        except Exception:
            amount_left = None

        is_complete = bool(amount_left == 0 or progress_frac >= 0.9999)

        total_size_raw = getattr(t, "total_size", None)
        if total_size_raw is None:
            total_size_raw = getattr(t, "size", None)
        try:
            total_size = int(total_size_raw or 0)
        except Exception:
            total_size = 0

        downloaded_raw = None
        for attr in ("completed", "downloaded", "downloaded_session"):
            val = getattr(t, attr, None)
            if val is None:
                continue
            downloaded_raw = val
            break
        try:
            downloaded = int(downloaded_raw or 0)
        except Exception:
            downloaded = 0
        if downloaded <= 0 and total_size > 0:
            downloaded = int(progress_frac * total_size)
        if total_size > 0:
            downloaded = max(0, min(downloaded, total_size))

        out[torrent_hash] = TorrentSnapshot(
            torrent_hash=torrent_hash,
            name=name,
            is_complete=is_complete,
            total_size=total_size,
            downloaded=downloaded,
        )
    return out


def _format_completion_message(t: TorrentSnapshot) -> str:
    name = html.escape(t.name or "<unknown>")
    size_part = ""
    if t.total_size > 0:
        size_part = f" (<code>{fmt_bytes_compact_decimal(t.downloaded)}/{fmt_bytes_compact_decimal(t.total_size)}</code>)"
    return f"✅ Torrent completed: <b>{name}</b>{size_part}"


def _write_heartbeat(state: BotState) -> None:
    """Update runtime heartbeat timestamp and atomically write Docker HEALTHCHECK file."""
    state.update_heartbeat()
    tmp_file = _HEARTBEAT_FILE.with_name(f".{_HEARTBEAT_FILE.name}.tmp")
    try:
        tmp_file.write_text(str(state.last_heartbeat), encoding="utf-8")
        tmp_file.replace(_HEARTBEAT_FILE)
    except Exception:
        logger.debug("Failed to write heartbeat file", exc_info=True)


async def _heartbeat_loop(app: Application) -> None:
    """Periodically write container healthcheck heartbeat independent of qBittorrent."""
    logger.info("Starting heartbeat loop (interval=%ss)", _HEARTBEAT_INTERVAL_S)
    while not is_shutdown_requested():
        try:
            start = time.monotonic()
            state = _get_state(app)
            _write_heartbeat(state)
            elapsed = time.monotonic() - start
            if await _interruptible_sleep(max(0.0, _HEARTBEAT_INTERVAL_S - elapsed)):
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Heartbeat loop error")
            if await _interruptible_sleep(_HEARTBEAT_INTERVAL_S):
                break
    logger.info("Heartbeat loop stopped")


async def _torrent_completion_loop(app: Application) -> None:
    initialized = False
    seen_complete: dict[str, bool] = {}

    logger.info("Starting torrent completion loop (interval=%ss)", _POLL_INTERVAL_S)
    while not is_shutdown_requested():
        try:
            start = time.monotonic()
            snapshot = await asyncio.to_thread(_snapshot_torrents)
            if snapshot is None:
                if await _interruptible_sleep(_POLL_INTERVAL_S):
                    break
                continue

            if not initialized:
                seen_complete = {h: t.is_complete for h, t in snapshot.items()}
                initialized = True
                if await _interruptible_sleep(_POLL_INTERVAL_S):
                    break
                continue

            current_complete = {h: t.is_complete for h, t in snapshot.items()}
            new_completions: list[TorrentSnapshot] = []
            for h, t in snapshot.items():
                if t.is_complete and not seen_complete.get(h, False):
                    new_completions.append(t)

            seen_complete = current_complete

            state = _get_state(app)

            if new_completions and state.torrent_completion_subscribers:
                subs = list(state.torrent_completion_subscribers)
                for t in new_completions:
                    msg = _format_completion_message(t)
                    for chat_id in subs:
                        try:
                            await app.bot.send_message(
                                chat_id=chat_id, text=msg, parse_mode=ParseMode.HTML
                            )
                        except Exception:
                            logger.exception(
                                "Failed sending torrent completion to chat_id=%s",
                                chat_id,
                            )

            elapsed = time.monotonic() - start
            if await _interruptible_sleep(max(0.0, _POLL_INTERVAL_S - elapsed)):
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Torrent completion loop error")
            if await _interruptible_sleep(_POLL_INTERVAL_S):
                break
    logger.info("Torrent completion loop stopped")


async def _alerts_loop(app: Application) -> None:
    logger.info("Starting alerts loop (interval=%ss)", _ALERT_POLL_INTERVAL_S)
    while not is_shutdown_requested():
        try:
            start = time.monotonic()
            state = _get_state(app)
            if not state.alerts_enabled:
                if await _interruptible_sleep(_ALERT_POLL_INTERVAL_S):
                    break
                continue
            metrics = await alerting.collect_alert_metrics(state)
            if metrics:
                notifications, changed = alerting.evaluate_alert_rules(state, metrics)
                for chat_id, message in notifications:
                    try:
                        await app.bot.send_message(
                            chat_id=chat_id,
                            text=message,
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        logger.exception(
                            "Failed sending alert notification to chat_id=%s", chat_id
                        )
                if changed:
                    state.save()
            elapsed = time.monotonic() - start
            if await _interruptible_sleep(max(0.0, _ALERT_POLL_INTERVAL_S - elapsed)):
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Alerts loop error")
            if await _interruptible_sleep(_ALERT_POLL_INTERVAL_S):
                break
    logger.info("Alerts loop stopped")


def _seconds_until_time(target_hour: int, target_minute: int = 0) -> float:
    """Calculate seconds until next occurrence of target time in Israel timezone."""
    now = datetime.now(_ISRAEL_TZ)
    target = now.replace(
        hour=target_hour, minute=target_minute, second=0, microsecond=0
    )

    if now >= target:
        # Target time has passed today, schedule for tomorrow
        target = target + timedelta(days=1)

    delta = (target - now).total_seconds()
    return max(0.0, delta)


def _intel_briefing_due(state: BotState, chat_id: int, now: float) -> bool:
    """Return whether a chat is inside its fire window and has not run recently."""
    hour, minute = state.get_intel_fire_time(chat_id)
    time_until = _seconds_until_time(hour, minute)
    in_fire_window = time_until < 120 or time_until > (23 * 3600 + 58 * 60)
    last_run = state.get_last_intel_briefing_run(chat_id)
    return in_fire_window and (now - last_run) >= (20 * 3600)


async def _game_offers_scheduler(app: Application) -> None:
    """Schedule combined Game Offers notification at 8 PM Israel time daily."""
    logger.info("Starting Game Offers scheduler (8 PM Israel time)")

    while not is_shutdown_requested():
        try:
            wait_seconds = _seconds_until_time(20, 0)
            logger.info(
                "Game Offers: waiting %.1f seconds until next run", wait_seconds
            )
            if await _interruptible_sleep(wait_seconds):
                break

            state = _get_state(app)
            now = time.time()
            # Prevent double-fire if clock drift or loop wakes up early
            # Allow 22 hour gap
            if (now - state.last_game_offers_run) < (22 * 3600):
                logger.info("Game Offers: already ran recently, skipping")
                if await _interruptible_sleep(300):
                    break
                continue

            if not settings.ALLOWED_CHAT_IDS:
                logger.warning("No allowed chat IDs configured")
                if await _interruptible_sleep(3600):
                    break
                continue

            (
                combined_msg,
                image_url,
            ) = await scheduled_fetchers.build_combined_game_offers(5)

            for chat_id in settings.ALLOWED_CHAT_IDS:
                if state.is_gameoffers_muted(chat_id):
                    continue
                try:
                    if image_url:
                        try:
                            sent = await app.bot.send_photo(
                                chat_id=chat_id,
                                photo=image_url,
                                caption=combined_msg,
                                parse_mode=ParseMode.HTML,
                            )
                            if sent and hasattr(sent, "message_id"):
                                state.track_media_message(chat_id, sent.message_id)
                        except Exception as img_err:
                            logger.warning(
                                "Failed to send Game Offers image, sending text: %s",
                                img_err,
                            )
                            await app.bot.send_message(
                                chat_id=chat_id,
                                text=combined_msg,
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )
                    else:
                        await app.bot.send_message(
                            chat_id=chat_id,
                            text=combined_msg,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                except Exception:
                    logger.exception(
                        "Failed to send Game Offers notification to chat_id=%s", chat_id
                    )

            state.last_game_offers_run = now
            state.save()
            if await _interruptible_sleep(120):
                break

        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Game Offers scheduler error")
            if await _interruptible_sleep(3600):
                break
    logger.info("Game Offers scheduler stopped")


async def _intel_briefing_scheduler(app: Application) -> None:
    """Schedule Intel Briefing based on per-chat configured fire time (Israel time)."""
    logger.info("Starting Intel Briefing scheduler")

    while not is_shutdown_requested():
        try:
            state = _get_state(app)
            allowed_chats = settings.ALLOWED_CHAT_IDS
            if not allowed_chats:
                logger.warning("No allowed chat IDs configured for Intel Briefing")
                if await _interruptible_sleep(3600):
                    break
                continue

            # Calculate wait times per chat
            waits = []
            for chat_id in allowed_chats:
                h, m = state.get_intel_fire_time(chat_id)
                waits.append(_seconds_until_time(h, m))

            next_wait = min(waits) if waits else 3600
            # Cap wait to 60s to dynamically pick up setting changes in /intel_settings
            sleep_time = min(next_wait, 60.0)
            if sleep_time > 0.5:
                if await _interruptible_sleep(sleep_time):
                    break

            now = time.time()
            for chat_id in allowed_chats:
                if _intel_briefing_due(state, chat_id, now):
                    logger.info("Firing Intel Briefing for chat_id=%s", chat_id)
                    try:
                        message = await intel.build_intel_briefing(chat_id, state)
                        await app.bot.send_message(
                            chat_id=chat_id,
                            text=message,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                        state.mark_intel_briefing_run(chat_id, now)

                        # Check if TTS Announcer is enabled for this chat
                        if state.is_tts_announcer_enabled(chat_id):
                            logger.info(
                                "Generating TTS Announcer audio for chat_id=%s",
                                chat_id,
                            )
                            raw_text = await intel.build_tts_announcer_briefing(
                                chat_id, state
                            )
                            (
                                audio_bytes,
                                error_reason,
                            ) = await intel.generate_tts_announcer_audio(
                                raw_text, state, chat_id
                            )

                            if audio_bytes:
                                voice_file = BytesIO(audio_bytes)
                                voice_file.name = "intel_narration.ogg"
                                await app.bot.send_voice(
                                    chat_id=chat_id,
                                    voice=voice_file,
                                    caption="🗣️ Morning Intel Briefing",
                                )
                            else:
                                await app.bot.send_message(
                                    chat_id=chat_id,
                                    text=(
                                        "⚠️ <b>TTS Announcer Voice Generation Failed</b>\n"
                                        f"{error_reason or 'Unknown error'}"
                                    ),
                                    parse_mode=ParseMode.HTML,
                                )

                    except Exception:
                        logger.exception(
                            "Failed to send Intel Briefing notification to chat_id=%s",
                            chat_id,
                        )

        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Intel Briefing scheduler error")
            if await _interruptible_sleep(3600):
                break
    logger.info("Intel Briefing scheduler stopped")


async def check_release_watches(app: Application, *, chat_id: int | None = None) -> int:
    """Check active watches and disable each one after a successful notification."""
    state = _get_state(app)
    watches = state.get_release_watches(chat_id, enabled_only=True)
    triggered = 0

    for watch in watches:
        checked_at = time.time()
        try:
            match = await release_monitor.check_watch(watch)
            if match is None:
                state.mark_release_watch_checked(watch.id, checked_at)
                continue

            message = release_monitor.format_match(watch, match)
            await app.bot.send_message(
                chat_id=watch.chat_id,
                text=message,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            state.mark_release_watch_checked(
                watch.id,
                checked_at,
                matched_name=str(match.get("name") or watch.query),
            )
            triggered += 1
        except Exception:
            logger.exception("Release watch %s check failed", watch.id)

    return triggered


async def _release_watch_scheduler(app: Application) -> None:
    """Run persisted release watches daily at 9 AM Israel time."""
    logger.info("Starting release watch scheduler (9 AM Israel time)")

    while not is_shutdown_requested():
        try:
            wait_seconds = _seconds_until_time(9, 0)
            if await _interruptible_sleep(wait_seconds):
                break

            state = _get_state(app)
            now = time.time()
            if (now - state.last_release_watch_run) < (22 * 3600):
                if await _interruptible_sleep(300):
                    break
                continue

            await check_release_watches(app)
            state.last_release_watch_run = now
            state.save(force=True)
            if await _interruptible_sleep(120):
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Release watch scheduler error")
            if await _interruptible_sleep(3600):
                break

    logger.info("Release watch scheduler stopped")


# ---------------------------------------------------------------------------
# Media auto-delete loop
# ---------------------------------------------------------------------------


async def delete_media_messages(
    app: Application, entries: list[tuple[int, int]]
) -> int:
    """Delete a batch of tracked media messages.

    Returns the number of successfully deleted messages.
    """
    deleted = 0
    for chat_id, message_id in entries:
        try:
            await app.bot.delete_message(chat_id=chat_id, message_id=message_id)
            deleted += 1
        except Exception:
            logger.debug(
                "Could not delete media message %s in chat %s", message_id, chat_id
            )
    return deleted


async def _media_cleanup_loop(app: Application) -> None:
    """Periodically delete tracked media older than the configured TTL."""
    max_age_s = settings.BOT_AUTO_DELETE_MEDIA_HOURS * 3600
    logger.info(
        "Starting media cleanup loop (TTL=%sh, interval=%ss)",
        settings.BOT_AUTO_DELETE_MEDIA_HOURS,
        _MEDIA_CLEANUP_INTERVAL_S,
    )
    while not is_shutdown_requested():
        try:
            state = _get_state(app)
            expired = state.pop_expired_media(max_age_s)
            if expired:
                deleted = await delete_media_messages(app, expired)
                state.save()
                logger.info(
                    "Auto-deleted %d/%d expired media messages", deleted, len(expired)
                )
            if await _interruptible_sleep(_MEDIA_CLEANUP_INTERVAL_S):
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Media cleanup loop error")
            if await _interruptible_sleep(_MEDIA_CLEANUP_INTERVAL_S):
                break
    logger.info("Media cleanup loop stopped")


async def _reminders_loop(app: Application) -> None:
    """Periodically check and send due reminders."""
    logger.info("Starting reminders loop (interval=30s)")
    while not is_shutdown_requested():
        try:
            state = _get_state(app)
            due = state.pop_due_reminders()
            for r in due:
                try:
                    await app.bot.send_message(
                        chat_id=r["chat_id"],
                        text=f"⏰ <b>Reminder:</b> {html.escape(r['text'])}",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    logger.exception("Failed to send reminder to %s", r["chat_id"])

            if await _interruptible_sleep(30.0):
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Reminders loop error")
            if await _interruptible_sleep(30.0):
                break
    logger.info("Reminders loop stopped")


async def _network_inventory_loop(app: Application) -> None:
    """Periodically scan configured LAN targets and persist bounded history."""
    interval_s = max(300.0, settings.NETWORK_INVENTORY_INTERVAL_S)
    logger.info(
        "Starting network inventory loop (targets=%s, interval=%ss)",
        ",".join(settings.NETWORK_INVENTORY_TARGETS),
        interval_s,
    )
    while not is_shutdown_requested():
        try:
            start = time.monotonic()
            state = _get_state(app)
            summary, devices = await network_inventory.scan_network_inventory(
                settings.NETWORK_INVENTORY_TARGETS,
                nmap_args=settings.NETWORK_INVENTORY_NMAP_ARGS,
                timeout_s=settings.NETWORK_INVENTORY_SCAN_TIMEOUT_S,
            )
            state.record_network_inventory_scan(
                summary,
                devices,
                retention_days=settings.NETWORK_INVENTORY_RETENTION_DAYS,
                max_scans_per_device=settings.NETWORK_INVENTORY_MAX_SCANS_PER_DEVICE,
            )
            if summary.error:
                logger.warning("Network inventory scan failed: %s", summary.error)
            else:
                logger.info(
                    "Network inventory scan %s saw %d device(s)",
                    summary.scan_id,
                    summary.devices_seen,
                )
            elapsed = time.monotonic() - start
            if await _interruptible_sleep(max(0.0, interval_s - elapsed)):
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Network inventory loop error")
            if await _interruptible_sleep(interval_s):
                break
    logger.info("Network inventory loop stopped")
