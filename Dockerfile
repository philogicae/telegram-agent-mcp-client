FROM ghcr.io/astral-sh/uv:python3.14-trixie-slim AS runner
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/app \
    PLAYWRIGHT_BROWSERS_PATH=/app/.playwright
WORKDIR /app
RUN apt-get update && \
    apt-get install -y --no-install-recommends nodejs npm tzdata ffmpeg && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --gid 1000 app && \
    useradd --uid 1000 --gid app --home-dir /app --shell /usr/sbin/nologin app

FROM runner AS builder
COPY pyproject.toml uv.lock README.md /app/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-dev
COPY telegram_agent /app/telegram_agent
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

FROM runner
COPY --from=builder --chown=app:app /app /app
ENV PATH="/app/.venv/bin:$PATH"
RUN npx -y patchright@latest install --with-deps chromium && \
    npx -y patchright@latest install --with-deps chrome && \
    npm install -g @playwright/cli@latest && \
    rm -rf /app/.npm && \
    chown -R app:app /app/.playwright && \
    chown app:app /app
USER app
