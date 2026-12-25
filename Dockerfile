# Optional local verification only: --build-arg MEDIA_VARIANT=minimal
ARG MEDIA_VARIANT=debian
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM denoland/deno:bin-2.9.8@sha256:b507583d3c68ba69f3ed2ce5969ae5b8b70f43421c781279c7aea06435263543 AS deno
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS runtime

# Debian DSA-6714-1: upgrade shadow binaries once for all runtime targets.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade login.defs passwd \
    && for package in login.defs passwd; do \
        version="$(dpkg-query -W -f='${Version}' "$package")" \
            && dpkg --compare-versions "$version" ge '1:4.17.5-0+deb13u1' || exit 1; \
    done \
    && rm -rf /var/lib/apt/lists/*

# Runtime targets use only the interpreter and locked dependencies.
# Strip the bundled installer too, including its vendored package metadata.
RUN python -m pip --disable-pip-version-check uninstall -y pip \
    && rm -rf /usr/local/lib/python3.15/ensurepip \
    && python -c "from importlib.util import find_spec; assert not any(map(find_spec, ('pip', 'ensurepip', 'setuptools')))"

# Rebuild the current Debian security source with explicit local-only codecs.
# No compiler, build headers or unrestricted distro FFmpeg in the candidate.
FROM runtime AS ffmpeg-builder
WORKDIR /build
COPY packaging/ffmpeg/ /recipe/
RUN test "$(dpkg --print-architecture)" = amd64 \
    && sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends build-essential nasm pkg-config \
        libdav1d-dev libffmpeg-nvenc-dev libopus-dev libvpx-dev libwebp-dev libx264-dev libzimg-dev zlib1g-dev \
    && test "$(LC_ALL=C apt-cache policy ffmpeg | awk '/Candidate:/ {print $2}')" = '7:7.1.6-0+deb13u1' \
    && apt-get source --download-only ffmpeg=7:7.1.6-0+deb13u1 \
    && sha256sum --check /recipe/SHA256SUMS
RUN --network=none dpkg-source -x ffmpeg_7.1.6-0+deb13u1.dsc source \
    && cd source && sh /recipe/configure.sh && make -j4 ffmpeg ffprobe && sh /recipe/package.sh

FROM runtime AS media-minimal
RUN --mount=from=ffmpeg-builder,source=/build/threaddock-ffmpeg.deb,target=/tmp/threaddock-ffmpeg.deb \
    apt-get update && apt-get install -y --no-install-recommends /tmp/threaddock-ffmpeg.deb ca-certificates age \
    && rm -rf /var/lib/apt/lists/*
RUN --network=none python /usr/share/threaddock-ffmpeg/source/check.py

FROM runtime AS media-debian
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates age \
    && rm -rf /var/lib/apt/lists/*

FROM media-${MEDIA_VARIANT} AS media-base

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH" \
    DENO_DIR=/tmp/deno-cache DENO_NO_UPDATE_CHECK=1 DENO_NO_PROMPT=1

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
COPY services/__init__.py services/network.py services/egress.py services/cobalt_wire.py services/apify_gateway.py services/
RUN install -d -o 10003 -g 10001 -m 0750 /run/egress /run/egress-auth /run/cobalt /run/egress-cobalt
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

# Opt-in offline transformations. Keep OCR, fonts and speech off the regular
# bot, public extractor and archive preview images.
FROM media-worker AS chat-tools-worker
USER root
RUN install -d -o 10002 -g 10001 -m 0750 /run/chat-tools
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core tesseract-ocr-eng tesseract-ocr-rus tesseract-ocr espeak-ng \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --locked --no-dev --extra media --extra chat-tools
RUN --network=none tesseract --list-langs | grep -Fx rus \
    && espeak-ng --version \
    && python -B -c "from PIL import features; assert features.check('webp')"
USER 10002:10001

# Candidate only: the existing bot target remains the default for local mode.
# Never deploy this target with the single-container backup/deploy scripts.
FROM node:24-bookworm-slim AS vault-client
WORKDIR /src
COPY LICENSE ./
COPY prototypes/private_vault/client/ prototypes/private_vault/client/
WORKDIR /src/prototypes/private_vault/client
RUN mkdir /vault && npm ci --ignore-scripts --no-audit --no-fund && npm run build:candidate -- /vault/client \
    && cd /vault/client && sha256sum manifest.json | cut -d' ' -f1 > manifest.sha256 \
    && chmod 755 /vault/client
ADD --checksum=sha256:63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd https://github.com/FiloSottile/age/releases/download/v1.4.0/age-v1.4.0-linux-amd64.tar.gz /tmp/age.tar.gz
RUN tar -C /vault --strip-components=1 -xzf /tmp/age.tar.gz age/age && chmod 755 /vault/age && /vault/age --version

FROM runtime AS core-isolated
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH" \
    DATA_DIR=/app/data MEDIA_MODE=isolated
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --no-dev --no-install-project --group crypto-lab
RUN --network=none python -c "import sqlcipher3; from cryptography.hazmat.primitives.ciphers.aead import AESGCM; db=sqlcipher3.connect(':memory:'); assert db.execute('PRAGMA cipher_version').fetchone()[0]; db.execute('CREATE VIRTUAL TABLE probe USING fts5(body)'); db.close()"
COPY --from=vault-client /vault/ /opt/vault/
COPY prototypes/private_vault/*.py prototypes/private_vault/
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

# One-shot backup and offline restore tooling. No bot dependencies or credentials.
# The separate Compose candidate selects the encrypted stream, never the legacy tar.
FROM runtime AS backup
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends age \
    && rm -rf /var/lib/apt/lists/*
# Only the locked native storage wheels, no bot SDK or extractor dependencies.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH"
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --only-group crypto-lab --no-install-project --no-build --no-python-downloads
COPY scripts/backup.py scripts/restore.py scripts/protected_backup.py scripts/protected_migrate.py scripts/
COPY core/paths.py core/
COPY archive/blobs.py archive/categories.py archive/encrypted_blobs.py archive/
COPY storage/keys.py storage/cipher.py storage/v2_schema.py storage/
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
RUN --network=none age --version \
    && tar --version >/dev/null && find --version >/dev/null && du --version >/dev/null \
    && python -B -m scripts.backup --help >/dev/null \
    && python -B -m scripts.restore --help >/dev/null \
    && python -B -m scripts.protected_backup --help >/dev/null \
    && python -B -m scripts.protected_migrate --help >/dev/null \
    && python -B -c "import sqlcipher3; from storage.keys import CoreKeys, FileKeyProvider, KeyID; from archive.encrypted_blobs import EncryptedBlobs; assert sqlcipher3.connect(':memory:').execute('PRAGMA cipher_version').fetchone()[0]" \
    && python -B -c "import shutil; from importlib.util import find_spec; assert not any(map(shutil.which, ('ffmpeg', 'ffprobe', 'yt-dlp', 'gallery-dl', 'deno', 'uv'))); assert not any(map(find_spec, ('aiogram', 'yt_dlp', 'gallery_dl', 'worker', 'storage.database', 'archive.service', 'main')))"
CMD ["python", "-B", "-m", "scripts.backup", "--help"]

FROM media-base AS bot
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --locked --no-dev --extra media --group crypto-lab
COPY --from=vault-client /vault/ /opt/vault/
COPY prototypes/private_vault/*.py prototypes/private_vault/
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
