FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM denoland/deno:bin-2.9.8@sha256:b507583d3c68ba69f3ed2ce5969ae5b8b70f43421c781279c7aea06435263543 AS deno
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS runtime

# Runtime targets use only the interpreter and locked dependencies.
# Strip the bundled installer too, including its vendored package metadata.
RUN python -m pip --disable-pip-version-check uninstall -y pip \
    && rm -rf /usr/local/lib/python3.15/ensurepip \
    && python -c "from importlib.util import find_spec; assert not any(map(find_spec, ('pip', 'ensurepip', 'setuptools')))"

FROM runtime AS media-base

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH" \
    DENO_DIR=/tmp/deno-cache DENO_NO_UPDATE_CHECK=1 DENO_NO_PROMPT=1

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates age \
    && rm -rf /var/lib/apt/lists/*
COPY --from=deno /deno /usr/local/bin/deno
WORKDIR /app
LABEL org.opencontainers.image.source="https://github.com/andreichernov201/ThreadDock" \
      org.opencontainers.image.title="ThreadDock" \
      org.opencontainers.image.licenses="MIT"
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --locked --no-dev --extra media
FROM runtime AS egress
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

# Candidate only: the existing bot target remains the default for local mode.
# Never deploy this target with the single-container backup/deploy scripts.
FROM runtime AS core-isolated
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH" \
    DATA_DIR=/app/data MEDIA_MODE=isolated
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --no-dev --no-install-project
COPY main.py config.py health.py ./
COPY archive/ archive/
COPY core/ core/
COPY handlers/ handlers/
COPY services/ services/
COPY storage/ storage/
RUN touch /app/.isolated-core \
    && groupadd -g 10001 bot && useradd --uid 10001 -g bot --create-home bot \
    && install -d -o 10001 -g 10001 -m 0700 /app/data
USER 10001:10001
RUN python -c "import shutil; from importlib.util import find_spec; from core import image_policy; assert image_policy.ISOLATED_CORE; assert not any(map(shutil.which, ('ffmpeg', 'ffprobe', 'yt-dlp', 'gallery-dl', 'deno', 'age', 'uv'))); assert not any(map(find_spec, ('yt_dlp', 'gallery_dl', 'curl_cffi')))" \
    && python main.py --check --no-token
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python", "health.py"]
CMD ["python", "main.py"]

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
