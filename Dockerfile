# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin

# OS deps: git for cloner, gh for command-line ops, gnupg/curl for installs,
# nodejs/npm for the agentic CLIs, ca-certificates for TLS.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git \
      ca-certificates \
      curl \
      gnupg \
      tini \
      passwd \
 && install -d -m 755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | gpg --dearmor -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
 && apt-get install -y --no-install-recommends gh nodejs \
 && rm -rf /var/lib/apt/lists/*

# supercronic — single-process, container-friendly cron
ARG SUPERCRONIC_VERSION=v0.2.34
ARG SUPERCRONIC_SHA1SUM=e8631edc1775000d119b70fd40339a7238eece14
RUN curl -fsSLo /usr/local/bin/supercronic \
      "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-amd64" \
 && echo "${SUPERCRONIC_SHA1SUM}  /usr/local/bin/supercronic" | sha1sum -c - \
 && chmod +x /usr/local/bin/supercronic

# gitleaks — pre-prompt secret scan
ARG GITLEAKS_VERSION=8.21.4
RUN curl -fsSLo /tmp/gitleaks.tar.gz \
      "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz" \
 && tar -xzf /tmp/gitleaks.tar.gz -C /usr/local/bin gitleaks \
 && chmod +x /usr/local/bin/gitleaks \
 && rm /tmp/gitleaks.tar.gz

# Agentic CLIs
RUN npm install -g @anthropic-ai/claude-code @openai/codex \
 && npm cache clean --force

WORKDIR /app

# Python deps first for caching (do NOT build the project itself yet — README.md
# and src/ are copied below, hatchling needs them to validate metadata).
COPY pyproject.toml uv.lock* ./
RUN uv sync --frozen --no-install-project --no-dev \
 || uv sync --no-install-project --no-dev

# Source + readme (hatchling reads README.md for the `readme` metadata field).
COPY src ./src
COPY README.md ./
COPY crontab /etc/crontab.app

# Now install the project itself (cheap — deps are already in .venv).
RUN uv sync --frozen --no-dev || uv sync --no-dev

# Bot runs as a non-root user but uid is configurable so bind-mounts are happy
ARG REVIEWER_UID=1000
ARG REVIEWER_GID=1000
RUN /usr/sbin/groupadd -g ${REVIEWER_GID} reviewer || true \
 && /usr/sbin/useradd -m -u ${REVIEWER_UID} -g ${REVIEWER_GID} -s /bin/bash reviewer || true \
 && mkdir -p /app/data /repos \
 && chown -R reviewer:reviewer /app /repos

USER reviewer

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["supercronic", "/etc/crontab.app"]
