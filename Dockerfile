# syntax=docker/dockerfile:1

# Both stages must use the same Python image: the venv links to its interpreter.
# For reproducible builds pin these by digest as well (image:tag@sha256:...).
ARG PYTHON_IMAGE=python:3.12-slim
ARG UV_VERSION=0.9.3

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# --- build: locked dependencies and the package into /app/.venv ---------------
FROM ${PYTHON_IMAGE} AS builder

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first: this layer is rebuilt only when the lock file changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --no-install-project

# Then the project itself, as a regular (non-editable) install.
# LICENSE* matches nothing if the file is absent; README.md keeps the COPY valid.
COPY README.md LICENSE* ./
COPY src/ ./src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- runtime: the venv only, non-root, read-only root filesystem ----------------
FROM ${PYTHON_IMAGE} AS runtime

LABEL org.opencontainers.image.title="freelance-radar" \
      org.opencontainers.image.description="Collects, filters and ranks freelance DevOps leads from public job boards. Read-only by design." \
      org.opencontainers.image.source="https://github.com/your-account/freelance-radar" \
      org.opencontainers.image.licenses="MIT"

# Fixed ids so volume ownership and runAsUser/fsGroup are predictable.
RUN groupadd --system --gid 10001 radar \
    && useradd --system --uid 10001 --gid 10001 --no-create-home \
       --home-dir /nonexistent --shell /usr/sbin/nologin radar \
    && mkdir -p /config /data \
    && chown 10001:10001 /data

COPY --from=builder /app/.venv /app/.venv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    RADAR_CONFIG=/config/config.yaml \
    RADAR_DB_PATH=/data/radar.db \
    RADAR_FX_CACHE_PATH=/data/fx.json

# /data is the only writable path: SQLite database, its WAL files and the FX
# cache (fx.cache_path: /data/fx.json in the config). It is also the working
# directory, so SQLite and tempfile fall back to it when /tmp is read-only.
# The config is mounted read-only at /config/config.yaml; secrets come from
# RADAR_* environment variables.
WORKDIR /data
VOLUME /data

USER 10001:10001

# `radar --version` loads the package and its entry point without touching
# the network, the config or the database.
HEALTHCHECK --interval=5m --timeout=10s --start-period=10s --retries=3 \
    CMD ["/app/.venv/bin/radar", "--version"]

ENTRYPOINT ["radar"]
CMD ["run"]
