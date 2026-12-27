"""Media-only configuration. Never call load_settings() or dotenv in this process."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from config import _boolean, _integer, _public_prepare_source_bytes
from core.instagram_apify import APIFY_SOCKET
from core.scheduling import DEFAULT_REQUEST_TIMEOUT, MAX_REQUEST_TIMEOUT
from services.cobalt_wire import COBALT_RELAY_SOCKET, COBALT_SOCKET
from services.cookies import remote_profile


@dataclass(frozen=True)
class WorkerSettings:
    request_timeout: int = DEFAULT_REQUEST_TIMEOUT
    download_timeout: int = 300
    extractor_timeout: int = 45
    process_timeout: int = 300
    max_download_bytes: int = 64 * 1024**2
    max_upload_bytes: int = 49_000_000
    max_duration: int = 1800
    max_photos: int = 100
    video_encoder: str = "libx264"
    tiktok_live_photos: bool = True
    cookies_file: Path | None = None
    profile: str = ""
    cobalt_socket: Path | None = None
    ytdlp: str = "yt-dlp"
    gallerydl: str = "gallery-dl"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    deno: str = "deno"
    slots: int = 1
    network_processes: int = 1
    threads: int = 0
    compute_processes: int = 1
    live_photo_limit: int = 0
    slideshow_seconds: int = 3
    media_mode: str = "local"
    public_prepare_source_bytes: int = 0
    apify_enabled: bool = False


def load_worker(authorized: bool) -> WorkerSettings:
    forbidden = {
        "BOT_TOKEN",
        "BOT_TOKEN_FILE",
        "COOKIES_FILE",
        "BOT_API_BASE_URL",
        "DATA_DIR",
        "DATABASE_KEY_VERSION",
        "ATTACHMENT_KEY_VERSION",
        "APIFY_API_TOKEN",
        "TELEGRAM_API_ID",
        "TELEGRAM_API_HASH",
    }
    if forbidden.intersection(os.environ) or any(
        name.startswith(("STORAGE_", "VAULT_", "ARCHIVE_")) for name in os.environ
    ):
        raise ValueError("Unexpected Core configuration")
    path = os.getenv("WORKER_COOKIES_FILE", "")
    epoch = os.getenv("MEDIA_AUTH_PROFILE", "")
    if authorized:
        if not (Path(path).is_absolute() and Path(path).is_file() and re.fullmatch("[A-Za-z0-9_-]{1,64}", epoch)):
            raise ValueError("Missing authorized worker configuration")
    elif path or epoch:
        raise ValueError("Unexpected public worker credentials")
    cobalt = os.getenv("MEDIA_COBALT_SOCKET", "")
    if cobalt and (authorized or cobalt not in {str(COBALT_SOCKET), str(COBALT_RELAY_SOCKET)}):
        raise ValueError("Invalid public Cobalt socket")
    apify = os.getenv("MEDIA_APIFY_SOCKET", "")
    if apify and (authorized or apify != str(APIFY_SOCKET) or not os.getenv("MEDIA_EGRESS_SOCKET")):
        raise ValueError("Invalid public Apify socket")
    if os.getenv("APIFY_API_TOKEN_FILE"):
        raise ValueError("Apify credentials belong in egress only")
    encoder = os.getenv("FFMPEG_VIDEO_ENCODER", "libx264")
    if encoder not in {"libx264", "h264_nvenc"}:
        raise ValueError("Invalid encoder")
    slots = _integer("MEDIA_SLOTS", 1, maximum=16)
    return WorkerSettings(
        slots=slots,
        network_processes=_integer("DOWNLOAD_NETWORK_PROCESSES", 1, maximum=slots),
        compute_processes=_integer("MEDIA_COMPUTE_PROCESSES", 1, maximum=slots),
        threads=_integer("MEDIA_THREADS", 2, maximum=16),
        request_timeout=_integer("REQUEST_TIMEOUT_SECONDS", DEFAULT_REQUEST_TIMEOUT, maximum=MAX_REQUEST_TIMEOUT),
        download_timeout=_integer("DOWNLOAD_TIMEOUT_SECONDS", 300, maximum=7200),
        extractor_timeout=_integer("EXTRACTOR_TIMEOUT_SECONDS", 45, maximum=300),
        process_timeout=_integer("PROCESS_TIMEOUT_SECONDS", 300, maximum=7200),
        max_download_bytes=_integer("MAX_DOWNLOAD_MB", 64) * 1024**2,
        public_prepare_source_bytes=0 if authorized else _public_prepare_source_bytes(),
        max_upload_bytes=_integer("MAX_UPLOAD_MB", 49, maximum=2000) * 1_000_000,
        max_duration=_integer("MAX_DURATION_SECONDS", 1800),
        max_photos=_integer("MAX_PHOTOS", 100, maximum=1000),
        video_encoder=encoder,
        tiktok_live_photos=_boolean("TIKTOK_LIVE_PHOTOS", True),
        cookies_file=Path(path) if path else None,
        profile=remote_profile(epoch),
        cobalt_socket=Path(cobalt) if cobalt else None,
        apify_enabled=bool(apify),
    )
