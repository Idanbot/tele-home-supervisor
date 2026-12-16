"""Cloudflare Workers AI (Orange Echo) handlers for TTS, image gen, and usage."""

from __future__ import annotations

import html
import logging
from io import BytesIO

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from .. import config
from ..models.bot_state import CFRunRecord
from ..orange_echo import (
    FALLBACK_MODELS,
    FALLBACK_VOICE_PRESETS,
    ModelChoice,
    OrangeEchoClient,
    OrangeEchoError,
    VoicePreset,
    track_cf_action,
)
from .common import (
    get_state,
    guard,
    tracked_reply_photo,
    tracked_reply_voice,
)

logger = logging.getLogger(__name__)


async def extract_text_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> str:
    """Extract text prompt from command args or replied text message/file."""
    if context.args:
        return " ".join(context.args).strip()

    reply = update.message.reply_to_message if update and update.message else None
    if reply:
        if reply.document:
            try:
                tg_file = await context.bot.get_file(reply.document.file_id)
                data = await tg_file.download_as_bytearray()
                return data.decode("utf-8", errors="replace").strip()
            except Exception as e:
                logger.warning(
                    "Failed to download or decode text file from reply: %s", e
                )
                return ""
        if reply.text:
            return reply.text.strip()
        if reply.caption:
            return reply.caption.strip()
    return ""


async def cmd_cftts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate speech audio via Cloudflare Workers AI."""
    if not await guard(update, context):
        return

    prompt = await extract_text_prompt(update, context)
    if not prompt:
        await update.message.reply_text(
            "Usage: /cftts <prompt> (or reply to a text message or file)"
        )
        return

    if not config.ORANGE_ECHO_API_KEY:
        await update.message.reply_text(
            "❌ ORANGE_ECHO_API_KEY environment variable is not configured."
        )
        return

    if len(prompt) > 1600:
        prompt = prompt[:1600]

    status_msg = await update.message.reply_text(
        "🔄 Synthesizing speech via Cloudflare AI..."
    )

    client = OrangeEchoClient(
        base_url=config.ORANGE_ECHO_BASE_URL,
        api_key=config.ORANGE_ECHO_API_KEY,
    )
    try:
        state = get_state(context.application)
        model = state.get_cf_model(update.effective_chat.id, "speech")
        voice_preset = state.get_cf_voice(update.effective_chat.id)
        audio_bytes = await track_cf_action(
            client,
            state,
            "TTS (/cftts)",
            client.synthesize(prompt, model=model, voice_preset=voice_preset),
        )
        voice_file = BytesIO(audio_bytes)
        voice_file.name = "speech.ogg"

        if status_msg:
            try:
                await status_msg.delete()
            except Exception as exc:
                logger.debug("Failed to delete status message: %s", exc)

        await tracked_reply_voice(
            update.message,
            state,
            voice=voice_file,
            caption=f"🗣️ Cloudflare TTS · {model}/{voice_preset} ({len(prompt)} chars)",
        )
    except OrangeEchoError as e:
        logger.warning("Cloudflare TTS API error: %s", e)
        error_text = e.user_friendly_message()
        if status_msg:
            await status_msg.edit_text(error_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(error_text, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.exception("Cloudflare TTS failed: %s", e)
        error_text = f"❌ <b>Cloudflare TTS failed</b>: {html.escape(str(e))}"
        if status_msg:
            await status_msg.edit_text(error_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(error_text, parse_mode=ParseMode.HTML)
    finally:
        await client.close()


async def cmd_cfimagegen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate an image via Cloudflare Workers AI."""
    if not await guard(update, context):
        return

    prompt = await extract_text_prompt(update, context)
    if not prompt:
        await update.message.reply_text(
            "Usage: /cfimagegen <prompt> (or reply to a text message or file)"
        )
        return

    if not config.ORANGE_ECHO_API_KEY:
        await update.message.reply_text(
            "❌ ORANGE_ECHO_API_KEY environment variable is not configured."
        )
        return

    if len(prompt) > 2048:
        prompt = prompt[:2048]

    status_msg = await update.message.reply_text(
        "🎨 Generating image via Cloudflare AI..."
    )

    client = OrangeEchoClient(
        base_url=config.ORANGE_ECHO_BASE_URL,
        api_key=config.ORANGE_ECHO_API_KEY,
    )
    try:
        state = get_state(context.application)
        model = state.get_cf_model(update.effective_chat.id, "image")
        generated = await track_cf_action(
            client,
            state,
            "ImageGen (/cfimagegen)",
            client.generate_image(prompt, model=model),
        )
        suffix = {
            "image/jpeg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
        }.get(generated.mime_type, "jpg")

        photo_file = BytesIO(generated.content)
        photo_file.name = f"image.{suffix}"

        state = get_state(context.application)
        if status_msg:
            try:
                await status_msg.delete()
            except Exception as exc:
                logger.debug("Failed to delete status message: %s", exc)

        caption = f"🎨 Model: {generated.model}\nPrompt: {prompt[:200]}"
        await tracked_reply_photo(
            update.message,
            state,
            photo=photo_file,
            caption=caption,
        )
    except OrangeEchoError as e:
        logger.warning("Cloudflare ImageGen API error: %s", e)
        error_text = e.user_friendly_message()
        if status_msg:
            await status_msg.edit_text(error_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(error_text, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.exception("Cloudflare ImageGen failed: %s", e)
        error_text = f"❌ <b>Cloudflare ImageGen failed</b>: {html.escape(str(e))}"
        if status_msg:
            await status_msg.edit_text(error_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(error_text, parse_mode=ParseMode.HTML)
    finally:
        await client.close()


def _relative_rating(value: float) -> str:
    return f"{value:g}"


def build_cf_models_keyboard(
    state, chat_id: int, catalog: dict[str, list[ModelChoice]]
) -> InlineKeyboardMarkup:
    """Build both model selectors through one shared renderer."""
    rows: list[list[InlineKeyboardButton]] = []
    for kind, icon in (("speech", "🗣️"), ("image", "🎨")):
        selected = state.get_cf_model(chat_id, kind)
        for choice in catalog.get(kind, []):
            marker = "✅" if choice.alias == selected else icon
            quality = _relative_rating(choice.relative_quality)
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{marker} {choice.label} · "
                        f"~{choice.estimated_neurons_at_limit:,} neurons · {quality}Q",
                        callback_data=f"cfmodel:{kind}:{choice.alias}",
                    )
                ]
            )
    return InlineKeyboardMarkup(rows)


async def _load_cf_model_catalog(
    client: OrangeEchoClient,
) -> dict[str, list[ModelChoice]]:
    try:
        catalog = await client.get_models()
        if catalog.get("speech") and catalog.get("image"):
            return catalog
    except Exception as exc:
        logger.warning("Using fallback Cloudflare model catalog: %s", exc)
    return FALLBACK_MODELS


async def _load_cf_voice_presets(client: OrangeEchoClient) -> list[VoicePreset]:
    try:
        presets = await client.get_voice_presets()
        if presets:
            return presets
    except Exception as exc:
        if isinstance(exc, OrangeEchoError) and exc.code == "not_found":
            logger.info("Cloudflare worker has no voice preset catalog yet")
        else:
            logger.warning("Using fallback Cloudflare voice presets: %s", exc)
    return FALLBACK_VOICE_PRESETS


def build_cf_voice_keyboard(
    state, chat_id: int, presets: list[VoicePreset]
) -> InlineKeyboardMarkup:
    selected = state.get_cf_voice(chat_id)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"{'✅' if preset.alias == selected else '🗣️'} "
                    f"{preset.label} · {preset.accent}",
                    callback_data=f"cfvoice:{preset.alias}",
                )
            ]
            for preset in presets
        ]
    )


async def cmd_cfmodels(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Select persistent Cloudflare speech and image models."""
    if not await guard(update, context):
        return
    state = get_state(context.application)
    client = OrangeEchoClient(
        base_url=config.ORANGE_ECHO_BASE_URL,
        api_key=config.ORANGE_ECHO_API_KEY,
    )
    try:
        catalog = await _load_cf_model_catalog(client)
        await update.message.reply_text(
            "Cloudflare AI models\nNeurons = estimated use at limit · Q = relative quality",
            reply_markup=build_cf_models_keyboard(
                state, update.effective_chat.id, catalog
            ),
        )
    finally:
        await client.close()


async def cmd_cfvoice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Select a persistent Aura news voice preset and matching model."""
    if not await guard(update, context):
        return
    state = get_state(context.application)
    client = OrangeEchoClient(
        base_url=config.ORANGE_ECHO_BASE_URL,
        api_key=config.ORANGE_ECHO_API_KEY,
    )
    try:
        presets = await _load_cf_voice_presets(client)
        await update.message.reply_text(
            "Aura news voice\nSelecting a preset also selects its matching model.",
            reply_markup=build_cf_voice_keyboard(
                state, update.effective_chat.id, presets
            ),
        )
    finally:
        await client.close()


async def handle_cf_model_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    parts = (query.data or "").split(":", 2)
    if len(parts) != 3 or parts[1] not in {"speech", "image"}:
        await query.edit_message_text("Invalid Cloudflare model selection.")
        return
    _, kind, alias = parts
    state = get_state(context.application)
    client = OrangeEchoClient(
        base_url=config.ORANGE_ECHO_BASE_URL,
        api_key=config.ORANGE_ECHO_API_KEY,
    )
    try:
        catalog = await _load_cf_model_catalog(client)
        choices = catalog.get(kind, [])
        if alias not in {choice.alias for choice in choices}:
            await query.edit_message_text("That model is no longer available.")
            return
        if kind == "speech":
            default_voice = "angus" if alias == "balanced" else "luna"
            state.set_cf_voice_preset(update.effective_chat.id, default_voice, alias)
        else:
            state.set_cf_model(update.effective_chat.id, kind, alias)
        await query.edit_message_text(
            "Cloudflare AI models\nNeurons = estimated use at limit · Q = relative quality",
            reply_markup=build_cf_models_keyboard(
                state, update.effective_chat.id, catalog
            ),
        )
    finally:
        await client.close()


async def handle_cf_voice_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    _, _, alias = (query.data or "").partition(":")
    if not alias:
        await query.edit_message_text("Invalid Cloudflare voice selection.")
        return
    state = get_state(context.application)
    if state.get_cf_voice(update.effective_chat.id) == alias:
        return
    client = OrangeEchoClient(
        base_url=config.ORANGE_ECHO_BASE_URL,
        api_key=config.ORANGE_ECHO_API_KEY,
    )
    try:
        presets = await _load_cf_voice_presets(client)
        if alias not in {preset.alias for preset in presets}:
            await query.edit_message_text("That voice preset is no longer available.")
            return
        preset = next(preset for preset in presets if preset.alias == alias)
        state.set_cf_voice_preset(
            update.effective_chat.id, preset.alias, preset.model_alias
        )
        await query.edit_message_text(
            "Aura news voice\nSelecting a preset also selects its matching model.",
            reply_markup=build_cf_voice_keyboard(
                state, update.effective_chat.id, presets
            ),
        )
    finally:
        await client.close()


def _format_allowances_json(
    data: dict[str, object],
    recent_logs: list[CFRunRecord] | None = None,
    averages: dict[str, tuple[float, int]] | None = None,
) -> str:
    """Format allowances dictionary into a readable Telegram HTML message with averages and local run logs."""
    lines = [
        "📊 <b>Cloudflare Workers AI Allowances & Usage</b>",
        "<i>Free tier provides 10,000 Neurons daily (resets 00:00 UTC).</i>\n",
    ]

    reset_info = ""
    reset_in = data.get("reset_in")
    if isinstance(reset_in, dict) and "formatted" in reset_in:
        reset_info = f"Resets in: {html.escape(str(reset_in['formatted']))}"

    target_dict = data
    if "allowances" in data and isinstance(data["allowances"], dict):
        target_dict = data["allowances"]

    for key, value in target_dict.items():
        label = html.escape(key.replace("_", " ").title())
        if isinstance(value, dict):
            used = value.get("used")
            limit = value.get("limit")
            remaining = value.get("remaining")
            unit = "neurons" if "neuron" in key.lower() else "uses"
            details = []
            if used is not None and limit is not None:
                details.append(
                    f"{_format_allowance_count(used)} / "
                    f"{_format_allowance_count(limit)} {unit}"
                )
            elif used is not None:
                details.append(f"used: {_format_allowance_count(used)} {unit}")
            if remaining is not None:
                details.append(
                    f"remaining: {_format_allowance_count(remaining)} {unit}"
                )

            if not details:
                details = [f"{k}: {v}" for k, v in value.items()]

            lines.append(
                f"• <b>{label}</b>: {html.escape(', '.join(str(d) for d in details))}"
            )
        elif key not in ("date", "reset_at", "reset_in"):
            lines.append(f"• <b>{label}</b>: <code>{html.escape(str(value))}</code>")

    if reset_info:
        lines.append(f"\n⏳ <b>Reset Window</b>: <code>{reset_info}</code>")

    if len(lines) <= 2:
        lines.append("No detailed allowance breakdown returned by Worker.")

    if averages:
        lines.append("\n📈 <b>Average Neurons per Command (Last 5 Runs):</b>")
        for action, (avg, count) in averages.items():
            lines.append(
                f"• <b>{html.escape(action)}</b>: <code>~{avg:,.1f} neurons/run</code> ({count} samples)"
            )

    if recent_logs:
        lines.append("\n🕒 <b>Recent Cloudflare Runs (Last 5):</b>")
        for rec in reversed(recent_logs[-5:]):
            lines.append(
                f"• <b>{rec.timestamp}</b> — {html.escape(rec.action)}: "
                f"<code>+{rec.neurons_used:,} neurons</code> (Total: {rec.total_used_after:,})"
            )

    return "\n".join(lines)


def _format_allowance_count(value: object) -> str:
    """Format numeric API values while tolerating string-valued JSON fields."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    try:
        return f"{int(str(value)):,}"
    except ValueError:
        return str(value)


async def cmd_cfusage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check Cloudflare Workers AI usage and daily allowances."""
    if not await guard(update, context):
        return

    if not config.ORANGE_ECHO_API_KEY:
        await update.message.reply_text(
            "❌ ORANGE_ECHO_API_KEY environment variable is not configured."
        )
        return

    status_msg = await update.message.reply_text(
        "🔄 Fetching Cloudflare AI allowances..."
    )

    client = OrangeEchoClient(
        base_url=config.ORANGE_ECHO_BASE_URL,
        api_key=config.ORANGE_ECHO_API_KEY,
    )
    try:
        state = get_state(context.application)
        data = await client.get_allowances()
        recent_logs = state.get_recent_cf_run_logs(5)
        averages = state.get_cf_command_averages(5)
        message_text = _format_allowances_json(
            data, recent_logs=recent_logs, averages=averages
        )
        if status_msg:
            await status_msg.edit_text(message_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(message_text, parse_mode=ParseMode.HTML)
    except OrangeEchoError as e:
        logger.warning("Cloudflare allowances API error: %s", e)
        error_text = e.user_friendly_message()
        if status_msg:
            await status_msg.edit_text(error_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(error_text, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.exception("Failed to fetch Cloudflare allowances: %s", e)
        error_text = f"❌ <b>Failed to fetch allowances</b>: {html.escape(str(e))}"
        if status_msg:
            await status_msg.edit_text(error_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(error_text, parse_mode=ParseMode.HTML)
    finally:
        await client.close()
