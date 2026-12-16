"""Network inventory and MAC scanning command handlers."""

from __future__ import annotations

import html
import ipaddress
import logging
from datetime import datetime

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from .. import config, network_inventory, services
from .common import (
    get_state,
    get_state_and_recorder,
    guard_sensitive,
    record_error,
    set_audit_target,
)
from .network_wol import _looks_like_ipv4, _normalize_mac

logger = logging.getLogger(__name__)


async def cmd_netinventory(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard_sensitive(update, context):
        return
    state = get_state(context.application)
    summary = state.network_inventory_last_summary
    latest = state.latest_network_inventory()
    if summary is None:
        if config.NETWORK_INVENTORY_TARGETS:
            await update.message.reply_text(
                "No network inventory scan has completed yet.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.message.reply_text(
                "Network inventory is disabled. Set NETWORK_INVENTORY_TARGETS.",
                parse_mode=ParseMode.HTML,
            )
        return

    ts = datetime.fromtimestamp(summary.scanned_at).strftime("%Y-%m-%d %H:%M")
    lines = [
        "🧭 <b>Network Inventory</b>",
        f"Last scan: <code>{html.escape(ts)}</code>",
        f"Scanner: <code>{html.escape(summary.scanner or 'unknown')}</code>",
        f"Targets: <code>{html.escape(', '.join(summary.targets) or '-')}</code>",
        f"Devices seen: <code>{summary.devices_seen}</code>",
    ]
    if summary.error:
        lines.append(f"Error: <code>{html.escape(summary.error)}</code>")
    if summary.new_devices:
        lines.append(f"New: <code>{html.escape(', '.join(summary.new_devices))}</code>")
    if summary.missing_devices:
        lines.append(
            f"Missing: <code>{html.escape(', '.join(summary.missing_devices))}</code>"
        )
    for device in latest[:15]:
        label = device.hostname or device.mac or device.vendor or ""
        services = ", ".join(
            f"{svc.port}/{svc.protocol}" for svc in device.services[:5]
        )
        suffix = f" ({html.escape(label)})" if label else ""
        service_part = (
            f" ports: <code>{html.escape(services)}</code>" if services else ""
        )
        lines.append(f"• <code>{html.escape(device.ip)}</code>{suffix}{service_part}")
    if len(latest) > 15:
        lines.append(f"… and {len(latest) - 15} more")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_scanmac(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Scan networks for a specific MAC address."""
    if not await guard_sensitive(update, context):
        return

    if not context.args:
        msg = (
            "🔍 <b>Usage:</b> <code>/scanmac &lt;mac|host&gt; [target_network]</code>\n\n"
            "Scan the network to locate a device by its MAC address.\n\n"
            "<b>Examples:</b>\n"
            "• <code>/scanmac AA:BB:CC:DD:EE:FF</code>\n"
            "• <code>/scanmac 00:11:22:33:44:55 192.168.1.0/24</code>\n"
            "• <code>/scanmac desktop</code> <i>(if configured in managed hosts)</i>"
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        return

    raw_target = context.args[0].strip()
    set_audit_target(context, raw_target)

    # Check if target matches a managed host
    managed_host = config.get_managed_host(raw_target)
    host_label = None
    target_mac = None

    if managed_host and managed_host.mac:
        target_mac = _normalize_mac(managed_host.mac)
        host_label = managed_host.name
    else:
        target_mac = _normalize_mac(raw_target)

    if not target_mac:
        if managed_host and not managed_host.mac:
            err = (
                f"❌ Host <code>{html.escape(managed_host.name)}</code> has no MAC address "
                "configured in <code>MANAGED_HOSTS_JSON</code>."
            )
        else:
            err = (
                f"❌ Invalid MAC address: <code>{html.escape(raw_target)}</code>\n"
                "Provide a valid MAC address (e.g. <code>AA:BB:CC:DD:EE:FF</code>) "
                "or a configured managed host name."
            )
        await update.message.reply_text(err, parse_mode=ParseMode.HTML)
        return

    # Determine target networks
    if len(context.args) > 1:
        targets = [arg.strip() for arg in context.args[1:] if arg.strip()]
    else:
        lan_ip = await services.utils.get_primary_ip()
        targets = _resolve_default_scan_targets(lan_ip)

    if not targets:
        await update.message.reply_text(
            "❌ No network targets configured.\n"
            "Please provide a subnet to scan (e.g. <code>/scanmac "
            f"{html.escape(target_mac.upper())} 192.168.1.0/24</code>) "
            "or set <code>NETWORK_INVENTORY_TARGETS</code> in your environment.",
            parse_mode=ParseMode.HTML,
        )
        return

    # Check historical cache in BotState for context
    state = get_state(context.application)
    historical_match = None
    last_seen_time = None
    if state and state.network_inventory:
        for _ip, scans in state.network_inventory.items():
            for s in reversed(scans):
                if _normalize_mac(s.mac) == target_mac:
                    historical_match = s
                    last_seen_time = s.scanned_at
                    break
            if historical_match:
                break

    targets_str = ", ".join(targets)
    status_msg = await update.message.reply_text(
        f"🔍 Scanning <code>{html.escape(targets_str)}</code> for MAC <code>{html.escape(target_mac.upper())}</code>...",
        parse_mode=ParseMode.HTML,
    )

    _, recorder = get_state_and_recorder(context)
    try:
        found_device, all_devices, summary = await network_inventory.find_device_by_mac(
            target_mac,
            targets,
            timeout_s=min(config.NETWORK_INVENTORY_SCAN_TIMEOUT_S, 60),
        )
    except Exception as exc:
        await record_error(
            recorder,
            "scanmac",
            f"MAC scan failed for {target_mac}",
            exc,
            status_msg.edit_text,
        )
        return

    if found_device:
        # Record newly verified device into inventory
        if state:
            state.network_inventory.setdefault(found_device.ip, []).append(found_device)
            state.prune_network_inventory(
                retention_days=config.NETWORK_INVENTORY_RETENTION_DAYS,
                max_scans_per_device=config.NETWORK_INVENTORY_MAX_SCANS_PER_DEVICE,
            )
            try:
                state.save_network_inventory()
            except Exception as save_err:
                logger.debug(
                    "Failed to save network inventory after scanmac: %s", save_err
                )

        lines = [
            "🎯 <b>Device Found!</b>",
            "",
            f"• <b>MAC:</b> <code>{html.escape(target_mac.upper())}</code>",
            f"• <b>IP:</b> <code>{html.escape(found_device.ip)}</code>",
            f"• <b>Status:</b> 🟢 {html.escape(found_device.status or 'up')}",
        ]
        if host_label:
            lines.append(f"• <b>Host:</b> <code>{html.escape(host_label)}</code>")
        elif found_device.hostname:
            lines.append(
                f"• <b>Hostname:</b> <code>{html.escape(found_device.hostname)}</code>"
            )

        if found_device.vendor:
            lines.append(f"• <b>Vendor:</b> {html.escape(found_device.vendor)}")

        if found_device.services:
            ports = ", ".join(
                f"{svc.port}/{svc.protocol}"
                + (f" ({svc.service})" if svc.service else "")
                for svc in found_device.services[:5]
            )
            lines.append(f"• <b>Open Ports:</b> <code>{html.escape(ports)}</code>")

        lines.append(
            f"• <b>Scanned Network:</b> <code>{html.escape(targets_str)}</code>"
        )
        if summary.scanner:
            lines.append(
                f"• <b>Scanner:</b> <code>{html.escape(summary.scanner)}</code>"
            )

        await status_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)
    else:
        lines = [
            "🔍 <b>MAC Address Not Found</b>",
            "",
            f"MAC <code>{html.escape(target_mac.upper())}</code> was not detected on <code>{html.escape(targets_str)}</code>.",
            f"Active hosts seen: <code>{len(all_devices)}</code>",
        ]
        if summary.error:
            lines.append(f"⚠️ Scan notice: <code>{html.escape(summary.error)}</code>")

        if historical_match and last_seen_time:
            ts = datetime.fromtimestamp(last_seen_time).strftime("%Y-%m-%d %H:%M")
            lines.append(
                f"\n💡 <i>Previously seen at <code>{html.escape(historical_match.ip)}</code> on {ts}</i>"
            )

        await status_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)


def _resolve_default_scan_targets(lan_ip: str | None = None) -> list[str]:
    """Resolve default target networks, escaping Docker bridge to host LAN if needed."""
    if config.NETWORK_INVENTORY_TARGETS:
        return list(config.NETWORK_INVENTORY_TARGETS)

    # 1. Deduce physical LAN from WOL_BROADCAST_IP (e.g. 192.168.1.255 -> 192.168.1.0/24)
    if config.WOL_BROADCAST_IP and config.WOL_BROADCAST_IP != "255.255.255.255":
        try:
            return [
                str(ipaddress.ip_network(f"{config.WOL_BROADCAST_IP}/24", strict=False))
            ]
        except ValueError:
            pass

    # 2. Deduce physical LAN from managed hosts
    for host in config.MANAGED_HOSTS:
        candidate_ip = (host.ping_host or host.wol_broadcast_ip or "").strip()
        if (
            candidate_ip
            and not candidate_ip.startswith("127.")
            and not candidate_ip.startswith("172.")
        ):
            try:
                return [str(ipaddress.ip_network(f"{candidate_ip}/24", strict=False))]
            except ValueError:
                pass

    # 3. Deduce physical LAN from ALERT_PING_LAN_TARGETS
    for target in config.ALERT_PING_LAN_TARGETS:
        t = target.strip()
        if t and not t.startswith("127.") and not t.startswith("172."):
            try:
                if "/" in t:
                    return [str(ipaddress.ip_network(t, strict=False))]
                return [str(ipaddress.ip_network(f"{t}/24", strict=False))]
            except ValueError:
                pass

    # 4. Fall back to container LAN IP
    if lan_ip and lan_ip != "unknown" and _looks_like_ipv4(lan_ip):
        try:
            return [str(ipaddress.ip_network(f"{lan_ip}/24", strict=False))]
        except ValueError:
            pass

    return []
