FROM ghcr.io/astral-sh/uv:0.13.13 AS uv
FROM denoland/deno:bin-2.9.8 AS deno
FROM python:3.15-slim AS media-base

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH" \
    DENO_DIR=/tmp/deno-cache DENO_NO_UPDATE_CHECK=1 DENO_NO_PROMPT=1

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates age \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=deno /deno /usr/local/bin/deno
WORKDIR /app
LABEL org.opencontainers.image.source="https://github.com/andreichernov201/ThreadDock" \
      org.opencontainers.image.title="ThreadDock" \
      org.opencontainers.image.licenses="MIT"
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --extra media
FROM python:3.15-slim AS egress
WORKDIR /app
COPY core/ core/
COPY services/__init__.py services/network.py services/egress.py services/
RUN install -d -o 10003 -g 10001 -m 0750 /run/egress /run/egress-auth
USER 10003:10001
CMD ["python", "-B", "-m", "services.egress"]

FROM media-base AS media-worker
COPY core/ core/
COPY services/ services/
COPY worker/ worker/
COPY config.py .
RUN install -d -o 10002 -g 10001 -m 0750 /run/media /run/media-auth /run/preview
ENV HOME=/tmp
USER 10002:10001
ENTRYPOINT ["python", "-m", "worker"]

FROM media-base AS bot
ENV DATA_DIR=/app/data
COPY *.py ./
COPY archive/ archive/
COPY core/ core/
COPY handlers/ handlers/
COPY services/ services/
COPY storage/ storage/
COPY scripts/ scripts/
RUN groupadd -g 10001 bot && useradd --uid 10001 -g bot --create-home bot \
    && mkdir -p /app/data && chown bot:bot /app/data \
    && python main.py --check --no-token
USER bot
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python", "health.py"]
CMD ["python", "main.py"]
