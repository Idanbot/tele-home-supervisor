FROM python:3.14-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Jerusalem \
    # TELL UV TO USE SYSTEM PYTHON (Fixes the mismatch)
    UV_PROJECT_ENVIRONMENT=/usr/local

# Install build deps
RUN apt-get update && apt-get install -y --no-install-recommends \
      gcc build-essential python3-dev curl libffi-dev libssl-dev pkg-config \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /app

# Install dependencies
COPY pyproject.toml uv.lock README.md ./
# Compile bytecode for faster startup
# We use --no-install-project because we don't need to pip-install the bot itself, just its deps
RUN uv sync --frozen --no-dev --compile-bytecode --no-install-project \
    && rm -rf /usr/local/lib/python3.14/site-packages/pip* /usr/local/bin/pip*

# --------------------------------------------------------

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Jerusalem

ARG APP_UID=10001
ARG APP_GID=10001
ARG DOCKER_GID=0

ARG BUILD_VERSION=dev
ARG BUILD_RUN_NUMBER=""
ARG BUILD_RUN_ID=""
ARG BUILD_REF_NAME=""
ARG BUILD_WORKFLOW=""
ARG BUILD_REPOSITORY=""
ARG BUILD_COMMIT=""
ARG BUILD_COMMIT_TIME=""

ENV TELE_HOME_SUPERVISOR_BUILD_VERSION=$BUILD_VERSION \
    GITHUB_RUN_NUMBER=$BUILD_RUN_NUMBER \
    GITHUB_RUN_ID=$BUILD_RUN_ID \
    GITHUB_REF_NAME=$BUILD_REF_NAME \
    GITHUB_WORKFLOW=$BUILD_WORKFLOW \
    GITHUB_REPOSITORY=$BUILD_REPOSITORY \
    TELE_HOME_SUPERVISOR_COMMIT=$BUILD_COMMIT \
    TELE_HOME_SUPERVISOR_COMMIT_TIME=$BUILD_COMMIT_TIME

# Runtime deps
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
    curl iproute2 tzdata git ca-certificates iputils-ping iputils-tracepath nmap procps openssh-client sshpass fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g ${APP_GID} app \
    && useradd -u ${APP_UID} -g ${APP_GID} -M -s /usr/sbin/nologin app \
    && if [ "${DOCKER_GID}" != "0" ]; then groupadd -g "${DOCKER_GID}" docker; fi \
    && if [ "${DOCKER_GID}" != "0" ]; then usermod -aG "${DOCKER_GID}" app; fi

WORKDIR /app

# Create data directory
RUN mkdir -p /app/data && chown -R app:app /app

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.14/site-packages /usr/local/lib/python3.14/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Remove pip and any vendored internal SBOMs from runtime image
RUN rm -rf /usr/local/lib/python3.14/site-packages/pip* \
           /usr/local/lib/python3.14/site-packages/setuptools* \
           /usr/local/bin/pip* \
    && find / -name "*bom.cdx.json" -delete 2>/dev/null || true

# Copy source code
COPY --chown=app:app . .

USER app

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import time, os; t=float(open('/tmp/bot_heartbeat').read()); exit(0 if time.time()-t < 120 else 1)" || exit 1

CMD ["python", "/app/bot.py"]
