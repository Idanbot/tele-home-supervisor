# 🤖 Tele-Home Supervisor

[![CI/CD](https://github.com/idanbot/tele-home-supervisor/actions/workflows/ci-cd.yml/badge.svg?branch=main)](https://github.com/idanbot/tele-home-supervisor/actions/workflows/ci-cd.yml)
[![Docker Image](https://img.shields.io/badge/docker-ghcr.io-blue?logo=docker)](https://github.com/idanbot/tele-home-supervisor/pkgs/container/tele-home-supervisor)
[![Python 3.14](https://img.shields.io/badge/python-3.14-yellow.svg)](https://python.org)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**Tele-Home Supervisor** is a powerful, all-in-one Telegram bot designed to monitor and manage your home server (Raspberry Pi, Linux VPS, NAS) remotely. 

It unifies system monitoring, Docker management, torrenting, AI interaction, and media discovery into a single, secure chat interface.

---

## ✨ Key Features

### 🖥️ System & Network
*   **Real-time Monitoring**: Visual bars for CPU, RAM, and Disk usage (`/health`, `/diskusage`).
*   **Network Tools**: Ping, DNS lookup, Traceroute, Speedtest, and persisted nmap inventory scans (`/netinventory`).
*   **Wake-on-LAN**: Wake named managed devices and track power-up/status directly from the bot.
*   **Guest WiFi**: Generate QR codes for instant WiFi access (`/wifiqr`).
*   **Utilities**: Set async reminders (`/remind`), check uptime, and view top processes.
*   **Intel Briefing**: Daily 8 AM summary of weather, news, system health, stoic wisdom, and configurable Reddit posts.
*   **Alerts**: Threshold-based notifications with per-chat rules (`/alerts`).
*   **Audit Log**: Recent command/callback history (`/audit`).

### 🐳 Docker Management
*   **Interactive Control**: List and inspect containers directly from Telegram.
*   **Deep Inspection**: View logs, stats (CPU/Mem/Net/Block IO), and health status.
*   **Port Visibility**: See which ports your containers are exposing.

### 🎬 Media & Torrents
*   **Torrent Manager**: Full qBittorrent control (Add, Pause, Delete) with completion notifications.
*   **Discovery**: Search torrent providers (`/pbsearch`) or check trending movies/shows on TMDB.
*   **Release Watches**: Daily one-shot checks for movies, TV episodes, and PC games, with minimum video-quality filters.
*   **Gaming**: Check Linux/Steam Deck compatibility via ProtonDB (`/protondb`) and track free game giveaways (Epic, Steam, GOG).

### 🧠 Local & Cloud AI Integration
*   **Ollama Support**: Chat with local LLMs (Llama 3, Mistral, etc.) directly in Telegram.
*   **Cloudflare Workers AI**: Text-to-speech audio (`/cftts`), image generation (`/cfimagegen`), persistent speech/image model selection (`/cfmodels`), Aura-2 news voice presets (`/cfvoice`), and usage statistics (`/cfusage`).

*   **Smart Splitting**: Automatically handles long responses by splitting them into multiple readable messages.
*   **Model Management**: List, pull, and switch models on the fly.


---

## 🚀 Quick Start (Docker Compose)

This is the recommended way to run the bot.

### 1. Get the Code
```bash
git clone https://github.com/idanbot/tele-home-supervisor.git
cd tele-home-supervisor
```

### 2. Configure Environment
Create a `.env` file with your secrets. **Do not commit this file.**

```bash
# Telegram (Required)
BOT_TOKEN=123456789:ABCdefGHIjklMNOpqrsTUVwxyz
OWNER_ID=12345678
ALLOWED_CHAT_IDS=12345678,87654321

# Docker (Required for permissions)
# Run `getent group docker | cut -d: -f3` to find your ID
DOCKER_GID=999

# Optional: Secure Auth (for critical commands)
# Generate a Base32 secret for Google Authenticator.
# You can generate one with: python -c "import pyotp; print(pyotp.random_base32())"
BOT_AUTH_TOTP_SECRET=<insert-base32-secret-here>

# Optional: External Services
OLLAMA_HOST=http://192.168.1.100:11434
QBT_HOST=qbittorrent
TMDB_API_KEY=your_tmdb_api_key

# Optional: Managed hosts/devices (recommended for /wol and /wolshutdown)
DEFAULT_MANAGED_HOST=gaming-pc
# REPLACE MAC AND TARGETS WITH YOUR DEVICE'S REAL DATA
MANAGED_HOSTS_JSON=[{"name":"gaming-pc","ping_host":"192.168.1.10","mac":"00:11:22:33:44:55","wol_broadcast_ip":"192.168.1.255","wol_port":9,"ssh_target":"myuser@192.168.1.10","ssh_port":22,"shutdown_command":"sudo systemctl poweroff","aliases":["pc","windows"]}]
```

### 3. Run
```bash
docker compose up -d
```

### Verifying the image before it runs

CI signs every published image (keyless, bound to this repository's workflow) and verifies the
signature before the pipeline succeeds. Deploy-time verification is up to you: Watchtower pulls
`:latest` without checking signatures, so if you want a verified deployment, run the check
yourself and pin the digest it prints:

```bash
# Requires cosign v2+ (https://github.com/sigstore/cosign) and Docker with buildx
scripts/verify-image.sh                      # verifies ghcr.io/<owner>/tele-home-supervisor:latest
TELEBOT_IMAGE=ghcr.io/<owner>/tele-home-supervisor@sha256:<digest> docker compose up -d
```

The sidecar images in `docker-compose.yml` (`docker-socket-proxy`, `watchtower`) are pinned by
digest for the same reason. To upgrade one, resolve the new digest with
`docker buildx imagetools inspect <image>:<tag>` and replace it in the compose file.

---

## ⚙️ Configuration Reference

### PC1 Controls and Security Activity

Use `/pc1` for a status message with **Wake**, **Scan**, and **Refresh** buttons.
Configure a managed host named `pc1`, or add `pc1` to an existing host's `aliases`
in `MANAGED_HOSTS_JSON`. Set its `mac`, `ping_host`, and `wol_broadcast_ip` to
your PC's MAC, LAN address, and LAN broadcast address. For example:

```dotenv
MANAGED_HOSTS_JSON=[{"name":"pc1","ping_host":"192.168.1.10","mac":"AA:BB:CC:DD:EE:FF","wol_broadcast_ip":"192.168.1.255"}]
NETWORK_INVENTORY_TARGETS=192.168.1.0/24
```

Replace these example addresses with your LAN settings. `/pc1` requires the same
authorization as `/wol`, including `/auth`. Wake checks for ping responses for up
to 60 seconds in the background. Ping reachability is an observation, not proof
of the machine's power state. Scan searches by MAC and persists the found IP and
timestamp in the existing network inventory. Status prefers the latest recorded
address for that MAC. LAN broadcasts and MAC discovery depend on Docker's network
connectivity; on a bridge network, check that directed broadcasts reach the LAN
and use the existing host ARP mount for discovery. A missing MAC result does not
prove the PC is offline.

Use the owner-only `/security` command to review the latest 10 unauthorized
identities, with first/last timestamps, attempt counts, and the latest command.
`/security ban <user_id>` uses the existing persistent ban list. Owner alerts
go to `OWNER_ID`: the first attempt alerts immediately, and subsequent alerts
include the accumulated count when another attempt arrives after five minutes.
Suppressed attempts are still recorded. Command arguments, message contents,
and callback parameters are excluded from history. Records and alert cooldowns
survive container restarts in the existing SQLite database on `telebot_data`.
Activity older than 90 days is pruned on reads/writes, with a maximum of 1,000
user/chat identities. The schema migration runs automatically at startup.

### Core & Security
| Variable | Required | Description |
|:---|:---:|:---|
| `BOT_TOKEN` | ✅ | Your Telegram Bot API Token. |
| `OWNER_ID` | ❌ | Owner's private Telegram user/chat ID. Required for owner-only commands and unauthorized-interaction alerts. |
| `ALLOWED_CHAT_IDS` | ✅ | Comma-separated list of user IDs allowed to interact with the bot. |
| `BOT_AUTH_TOTP_SECRET` | ❌ | Base32 secret for 2FA (`/auth`). Use if you want extra security for critical commands. |
| `DOCKER_GID` | ❌ | Group ID of the docker group on the host (enables `/docker` commands). |

### Integrations
| Variable | Description |
|:---|:---|
| `OLLAMA_HOST` | URL for Ollama API (e.g., `http://172.17.0.1:11434` for host access). |
| `OLLAMA_MODEL` | Default model to use (default: `llama2`). |
| `ORANGE_ECHO_BASE_URL` | Base URL for Cloudflare Workers AI service (default: `https://orange-echo.botbolidan.workers.dev`). |
| `ORANGE_ECHO_API_KEY` | API key for Cloudflare Workers AI service (enables `/cftts`, `/cfimagegen`, `/cfmodels`, `/cfvoice`, `/cfusage`). |
| `QBT_HOST` | qBittorrent hostname/IP. |
| `QBT_PORT` | qBittorrent WebUI port (default: `8080`). |
| `QBT_USER` | qBittorrent username. |
| `QBT_PASS` | qBittorrent password. |
| `TORRENT_SAVE_PATHS` | Comma-separated directory roots that `/tadd` may write to inside qBittorrent (default: `/downloads`). Other paths are rejected. |
| `TMDB_API_KEY` | API Key for Movie/TV metadata (The Movie Database). |

Reddit briefings use public Old Reddit listings when accessible. If a listing
is unavailable, the bot queries recent posts for that subreddit from the
[Arctic Shift public archive](https://github.com/ArthurHeitmann/arctic_shift/blob/master/api/README.md).
With archive results, `top` ranks the last day's candidates by archived scores
and comment counts, `trending` uses recent posts, and `random` samples recent posts.
Archived counts can lag Reddit. The bot caches successful subreddit/sort results
for 30 minutes. No Reddit account or app credentials are required.

Built-in briefing groups are `fun` (`funny`, `memes`, `videos`), `tech`
(`programming`, `technology`), and `devops` (`devops`, `cloudcomputing`,
`artificial`). They and the `/reddit_fetch` curated picker are defined in
`tele_home_supervisor/models/reddit_settings.py`.

### TTS announcer contract

When the scheduled or on-demand Intel Briefing has TTS enabled, the bot makes
two requests to the Orange Echo Worker. The first request is sent to the
briefing optimizer (the LLM agent); the second synthesizes its response into an
OGG voice message. The optimizer receives no Telegram identifiers, credentials,
or raw API responses.

`$RAW_BRIEFING` is clean, sectioned plaintext assembled in this fixed order:
`Greeting`, `Weather`, `Israel and World News`, `Hacker News`, and `Reddit
Trends`. It is capped at 1,200 characters before optimization; Reddit is
removed first and Hacker News second if it exceeds that limit. Disabled TTS
sections are omitted.

The Stoic quote is intentionally excluded from `$RAW_BRIEFING`. When available,
it is supplied separately as `$STOIC_QUOTE` so the optimizer can retain the
quote and author exactly rather than paraphrasing them.

```http
POST ${ORANGE_ECHO_BASE_URL}/v1/inference/optimize
Authorization: Bearer ${ORANGE_ECHO_API_KEY}
Content-Type: application/json
```

```json
{
  "intel": "$RAW_BRIEFING",
  "target_characters": 1400,
  "stoic_quote": {
    "text": "$STOIC_QUOTE_TEXT",
    "author": "$STOIC_QUOTE_AUTHOR"
  }
}
```

`stoic_quote` is omitted when the quote TTS section is disabled or the quote
source is unavailable. The optimizer returns:

```json
{
  "narration": "$OPTIMIZED_NARRATION"
}
```

Before synthesis, the bot verifies that the narration still contains enough
briefing content and includes the exact Stoic quote and author. A sparse or
quote-altering optimizer response is replaced with a bounded fallback assembled
from every enabled source section, followed by the verbatim quote.

The bot then sends that value to speech synthesis. `$SPEECH_MODEL` and
`$VOICE_PRESET` are the per-chat selections from `/cfmodels` and `/cfvoice`.

```http
POST ${ORANGE_ECHO_BASE_URL}/v1/inference/speech
Authorization: Bearer ${ORANGE_ECHO_API_KEY}
Content-Type: application/json
```

```json
{
  "text": "$OPTIMIZED_NARRATION",
  "model": "$SPEECH_MODEL",
  "voice_preset": "$VOICE_PRESET"
}
```

The expected response is `audio/ogg` beginning with the OGG `OggS` container
header. For an older deployed Worker that rejects `model` or `voice_preset`,
the bot retries once with `{ "text": "$OPTIMIZED_NARRATION" }`; this keeps
announcements working but uses that Worker’s default voice. Deploy the current
Orange Echo Worker to enable the selected model and accent.

### Customization
| Variable | Default | Description |
|:---|:---:|:---|
| `RATE_LIMIT_S` | `1.0` | Minimum seconds between commands per user/command. |
| `ALERT_PING_LAN_TARGETS` | `` | Comma-separated LAN ping targets for `/alerts` reachability checks. |
| `ALERT_PING_WAN_TARGETS` | `` | Comma-separated WAN ping targets for `/alerts` reachability checks. |
| `DEFAULT_MANAGED_HOST` | `` | Default managed host/device name used by `/wol` and `/wolshutdown`. |
| `MANAGED_HOSTS_JSON` | `` | JSON array of managed host/device objects with `name`, `ping_host`, `mac`, WOL, and SSH shutdown fields. |
| `WATCH_PATHS` | `/` | Comma-separated paths to monitor for disk usage. |
| `MEDIA_PATH` | `/srv/media` | Host media directory mounted read-only at `/srv/media`. |
| `THERMAL_PATH` | `/sys/class/thermal/thermal_zone0` | Host thermal sensor path mounted read-only at `/host_thermal`. |
| `SHOW_WAN` | `false` | Set to `true` to show public IP in `/health`. |
| `WIFI_GUEST_SSID` | `` | Guest network name; lets `/wifiqr` run with no arguments. |
| `WIFI_GUEST_PASSWORD` | `` | Guest network password for `/wifiqr`. |
| `LOG_LEVEL` | `DEBUG` | logging verbosity. |
| `LOG_FORMAT` | `text` | set to `json` for structured logging. |

For `/wolshutdown`, SSH key authentication is recommended. Storing `ssh_password`
inline in `MANAGED_HOSTS_JSON` is deprecated (startup logs a warning); reference
an environment variable with `ssh_password_env` instead and keep the secret in
`.env`, for example
`{"name":"gaming-pc","ssh_target":"user@host","ssh_password_env":"GAMING_PC_SSH_PASSWORD"}`.

### Persistence and migrations

Persistent bot state is stored in SQLite at
`/app/data/tele_home_supervisor.sqlite3` inside the `telebot_data` Docker
volume. Compact settings use a state document, while audit entries, magnet
cache records, and per-device network scans use indexed tables with bounded
retention.

Schema migrations run transactionally during startup. On the first SQLite
startup, existing `bot_state.json`, `audit_log.json`, `magnet_cache.json`, and
`network_inventory.json` files are imported once. Import markers prevent stale
JSON from overwriting SQLite on later restarts, and the original files remain
unchanged as rollback copies.

---

## 📚 Commands

### Info

| Command | Description |
| :--- | :--- |
| `/start` | show help |
| `/help` | this menu |
| `/whoami` | show chat and user info |
| `/auth <code>` | authorize sensitive commands for 7 days (each code is accepted once) |
| `/check_auth` | check auth status and time remaining |
| `/auth_file` | show all persisted authenticated user IDs and expiry |
| `/ban <user_id>` | owner-only persistent block for a user ID |
| `/unban <user_id>` | owner-only remove a user ID from persistent blocks |
| `/banlist` | owner-only view aggregated blocked user IDs |
| `/version` | bot version and build info |
| `/metrics` | command metrics summary |
| `/audit [n]` | show recent audit entries (or /audit clear) |
| `/debug [command]` | recent errors/debug info |

### System

| Command | Description |
| :--- | :--- |
| `/ip` | private LAN IP |
| `/health` | CPU/RAM/disk/load/uptime (and WAN if enabled) |
| `/uptime` | system uptime |
| `/temp` | CPU temperature (reads /host_thermal/temp) |
| `/top` | top CPU processes |
| `/diskusage` | visual disk usage bars |
| `/remind <minutes> <msg>` | set a reminder timer |
| `/cleanup` | delete all tracked media messages now |

### Docker

| Command | Description |
| :--- | :--- |
| `/docker` | list containers, status, ports |
| `/dinspect <container>` | inspect (JSON, file if large); environment values and secret fields are redacted |
| `/dockerstats` | CPU/MEM per running container |
| `/dstatsrich` | detailed Docker stats (net/block IO) |
| `/dlogs <container> [page] [--since <time>] [--file]` | container logs (default sends file; use page for pagination) |
| `/dhealth <container>` | container health check |

### Network

| Command | Description |
| :--- | :--- |
| `/ping <ip> [count]` | ping an IP or hostname |
| `/ports` | listening ports (inside container) |
| `/dns <name>` | DNS lookup |
| `/traceroute <host> [max_hops]` | trace network route |
| `/speedtest [MB]` | quick download speed test |
| `/wifiqr <ssid> [password]` | generate WiFi QR code (no arguments uses the configured guest network; the password is embedded in the QR code and never echoed as text) |
| `/wol [host|mac|ip]` | send Wake-on-LAN packet and watch for ping response |
| `/wolshutdown [host|ip]` | run configured remote shutdown and watch for ping failure |
| `/netinventory [history [ip]]` | show the latest LAN inventory or retained scan history |

### Torrents

| Command | Description |
| :--- | :--- |
| `/tadd <torrent> [save_path]` | add torrent (magnet/URL); `save_path` must be inside `TORRENT_SAVE_PATHS` |
| `/tstatus` | show torrent status |
| `/tstop <torrent>` | pause torrent(s) by name |
| `/tstart <torrent>` | resume torrent(s) by name |
| `/tdelete <torrent> yes` | delete torrent(s) and files |
| `/tclean yes` | remove torrents with missing files |
| `/subscribe [on|off|status]` | torrent completion notifications |
| `/pbtop [category]` | top Pirate Bay torrents (audio, video, apps, games, porn, other) |
| `/pbsearch <query>` | search Pirate Bay torrents |
| `/pbprovider [provider]` | show or set forced torrent provider |
| `/pbtoggle <provider>` | toggle torrent provider on/off |

### Notifications

| Command | Description |
| :--- | :--- |
| `/alerts` | alert rules and status |
| `/mute_gameoffers` | toggle Game Offers daily notifications (8 PM) |
| `/mute_hackernews` | toggle Hacker News daily digest (8 AM) |
| `/gameoffers` | show combined game offers (Epic/Steam/GOG/Humble) |
| `/epicgames` | check current Epic Games free games |
| `/hackernews [n]` | show top N Hacker News stories (default: 5) |
| `/steamfree [n]` | show current Steam free-to-keep games |
| `/gogfree` | show current GOG free games |
| `/humblefree` | show current Humble Bundle free games |
| `/intel_settings` | Intel Briefing settings (toggle modules, edit scheduled fire time, toggle TTS Announcer voice narration) |
| `/tts_settings` | TTS Announcer settings (toggle individual speech narration sections ON/OFF) |


| `/intel_briefing` | fetch Intel Briefing on demand |
| `/reddit_settings` | show Reddit briefing groups, custom subreddits, count, and mode |
| `/reddit_settings group fun\|tech\|devops on\|off` | enable or disable a built-in subreddit group |
| `/reddit_settings add r/subreddit` | add a custom subreddit |
| `/reddit_settings remove r/subreddit` | remove a custom subreddit |
| `/reddit_settings count 1-5` | set the total number of Reddit posts |
| `/reddit_settings mode mixed\|top\|trending\|random` | choose Reddit post selection mode |
| `/reddit_fetch <subreddit> [trending\|random\|top]` | fetch one Reddit photo, video, or text post; no arguments opens the curated picker |
| `/releasewatch add movie 1080p <title>` | watch for a movie at the selected quality or above |
| `/releasewatch add episode 720p <show S01E01>` | watch for a TV episode at the selected quality or above |
| `/releasewatch add game <title>` | watch for a PC game release |
| `/releasewatch remove <id>` | remove a release watch |
| `/releasewatch enable <id>` | reactivate a disabled one-shot watch |
| `/releasewatch check` | run this chat's active release watches immediately |

Release watches run daily at 9 AM Israel time. A matching watch is disabled only
after its Telegram notification is delivered successfully. Reddit settings,
release watches, check timestamps, and trigger results persist in SQLite under
the `telebot_data` Docker volume.

### Media

| Command | Description |
| :--- | :--- |
| `/movies` | TMDB trending movies |
| `/shows` | TMDB trending shows |
| `/incinema` | TMDB in cinemas now |
| `/tmdb <query>` | TMDB search (movies + shows) |
| `/protondb <game>` | ProtonDB Linux/Steam Deck compatibility |

### AI

| Command | Description |
| :--- | :--- |
| `/ask <question>` | ask a question, flags: --temp|-t 0.4 --top-k|-k 40 --top-p|-p 0.9 --num-predict|-n 640 |
| `/askreset` | reset custom AI generation parameters |
| `/cftts <prompt>` | generate speech audio via Cloudflare Workers AI (or reply to text file/message) |
| `/cfimagegen <prompt>` | generate image via Cloudflare Workers AI (or reply to text file/message) |
| `/cfmodels` | select persistent speech and image models with high-limit neuron estimates and relative quality ratings |
| `/cfvoice` | select an Aura news voice preset, including British and Australian accents; changes the matching speech model |
| `/cfusage` | show Cloudflare Workers AI usage and daily allowances |


| `/ollamahost <http://host:port>` | set Ollama host target |

| `/ollamamodel <model>` | set Ollama model |
| `/ollamareset` | reset Ollama host/model overrides |
| `/ollamashow` | show current Ollama host/model |
| `/ollamalist` | list available Ollama models |
| `/ollamapull <model>` | download an Ollama model |
| `/ollamastatus` | show current Ollama download status |
| `/ollamacancel` | cancel current Ollama download |

---

## 🛠 Development

We use [`uv`](https://github.com/astral-sh/uv) for lightning-fast dependency management.

```bash
# 1. Install dependencies
uv sync --all-extras --dev

# 2. Run tests
uv run pytest

# 3. Start bot locally
export BOT_TOKEN="xyz"
export ALLOWED_CHAT_IDS="123"
uv run bot.py
```

The CI workflow grants read-only token permissions by default, pins every action and
pre-commit hook to a full commit SHA, and runs `pip-audit`, `zizmor`, and gitleaks
alongside linting, tests, and image scanning.

## 📄 License

MIT © [Idan](https://github.com/idanbot)
