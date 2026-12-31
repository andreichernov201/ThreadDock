"""Environment configuration. Importing this module has no side effects."""

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from dotenv import load_dotenv

from core import image_policy
from core import texts as T
from core.instagram_apify import FREE_CYCLE_CENTS
from core.scheduling import DEFAULT_REQUEST_TIMEOUT, MAX_REQUEST_TIMEOUT
from services.chat_tools.commands import PREFIXES

PROJECT_ROOT = Path(__file__).resolve().parent
PUBLIC_PREPARE_SOURCE_MAX_BYTES = 256 * 1024**2


def _integer(name: str, default: int, minimum: int = 1, maximum: int = 10**9) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as error:
        raise ValueError(T.CONFIG_INTEGER_REQUIRED.format(name=name)) from error
    if not minimum <= value <= maximum:
        raise ValueError(T.CONFIG_INTEGER_RANGE.format(name=name, minimum=minimum, maximum=maximum))
    return value


def _public_prepare_source_bytes() -> int:
    unit = 1024**2
    return (
        _integer("MEDIA_PUBLIC_PREPARE_SOURCE_MB", 0, minimum=0, maximum=PUBLIC_PREPARE_SOURCE_MAX_BYTES // unit) * unit
    )


def _storage_pin(name: str) -> int | None:
    value = os.getenv(name)
    if value is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise ValueError(f"Invalid storage pin: {name}")
    return int(value)


def _boolean(name: str, default: bool) -> bool:
    value = os.getenv(name, str(default)).strip().lower()
    if value not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError(T.CONFIG_BOOLEAN_REQUIRED.format(name=name))
    return value in {"true", "1", "yes"}


def _ids(name: str) -> frozenset[int]:
    try:
        return frozenset(int(value.strip()) for value in os.getenv(name, "").split(",") if value.strip())
    except ValueError as error:
        raise ValueError(T.CONFIG_ID_LIST_REQUIRED.format(name=name)) from error


@dataclass(frozen=True)
class Settings:
    token: str
    data_dir: Path = PROJECT_ROOT / "data"
    workers: int = 2
    queue_capacity: int = 200
    download_timeout: int = 300
    extractor_timeout: int = 45
    request_timeout: int = DEFAULT_REQUEST_TIMEOUT
    process_timeout: int = 300
    max_download_bytes: int = 500 * 1024 * 1024
    max_upload_bytes: int = 49_000_000
    max_duration: int = 1800
    max_photos: int = 100
    cache_ttl: int = 3 * 86400
    cache_max_bytes: int = 5 * 1024**3
    min_free_bytes: int = 1024**3
    retries: int = 2
    retention_days: int = 7
    shutdown_timeout: int = 30
    ytdlp: str = "yt-dlp"
    gallerydl: str = "gallery-dl"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    deno: str = "deno"
    cookies_file: Path | None = None
    cookies_allowed_user_ids: frozenset[int] = frozenset()
    tiktok_live_photos: bool = True
    slideshow_seconds: int = 3
    live_photo_limit: int = 0
    groups_enabled: frozenset[int] = frozenset()
    business_enabled: bool = True
    business_chats: frozenset[int] = frozenset()
    api_base: str = ""
    api_files_directory: Path | None = None
    api_server_files_directory: Path | None = None
    media_disk_spool: Path | None = None
    inline_cache_chat_id: int = 0
    network_processes: int = 2
    compute_processes: int = 1
    video_encoder: str = "libx264"
    queue_user_capacity: int = 20
    media_mode: str = "local"
    media_socket: str = "/run/media/public.sock"
    media_auth_socket: str = ""
    media_auth_profile: str = ""
    preview_socket: str = "/run/preview/offline.sock"
    extra_media_sockets: tuple[str, ...] = ()
    media_shared_slots: int = 0
    storage_mode: str = "sqlite"
    storage_expected_generation: int | None = None
    storage_key_directory: Path | None = None
    storage_media_scratch: Path | None = None
    media_scratch_min_free_bytes: int | None = None
    database_key_version: int | None = None
    attachment_key_version: int | None = None
    public_prepare_source_bytes: int = 0
    apify_enabled: bool = False
    apify_monthly_max_cents: int = FREE_CYCLE_CENTS
    apify_allowed_user_ids: frozenset[int] = frozenset()
    chat_tools_enabled: bool = False
    chat_tools_owner_ids: frozenset[int] = frozenset()
    chat_tools_test_owner_ids: frozenset[int] = frozenset()
    chat_tools_prefix: str = "."
    chat_tools_socket: str = "/run/chat-tools/offline.sock"
    expected_bot_username: str = ""

    def __post_init__(self) -> None:
        if (
            type(self.chat_tools_enabled) is not bool
            or type(self.chat_tools_prefix) is not str
            or self.chat_tools_prefix not in PREFIXES
            or any(type(value) is not int or not 1 <= value < 2**52 for value in self.chat_tools_owner_ids)
            or not self.chat_tools_test_owner_ids <= self.chat_tools_owner_ids
            or (self.chat_tools_enabled and not self.chat_tools_owner_ids)
        ):
            raise ValueError(T.CONFIG_CHAT_TOOLS)
        tool_socket = PurePosixPath(self.chat_tools_socket)
        if (
            not tool_socket.is_absolute()
            or ".." in tool_socket.parts
            or tool_socket.as_posix() != self.chat_tools_socket
            or tool_socket.name in {"", "."}
            or tool_socket
            in map(
                PurePosixPath,
                (self.media_socket, self.media_auth_socket, self.preview_socket, *self.extra_media_sockets),
            )
        ):
            raise ValueError("MEDIA_CHAT_TOOLS_SOCKET requires a distinct absolute path")
        if self.expected_bot_username and not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{4,31}", self.expected_bot_username):
            raise ValueError("BOT_EXPECTED_USERNAME requires a Telegram username")
        if (
            type(self.public_prepare_source_bytes) is not int
            or not 0 <= self.public_prepare_source_bytes <= PUBLIC_PREPARE_SOURCE_MAX_BYTES
            or (self.public_prepare_source_bytes and self.media_mode != "isolated")
        ):
            raise ValueError("Invalid MEDIA_PUBLIC_PREPARE_SOURCE_MB")
        if self.media_scratch_min_free_bytes is not None and (
            self.storage_mode != "sqlcipher"
            or type(self.media_scratch_min_free_bytes) is not int
            or self.media_scratch_min_free_bytes <= 0
        ):
            raise ValueError("A separate media scratch reserve requires protected storage and a positive limit")
        versions = (self.database_key_version, self.attachment_key_version)
        if self.storage_mode == "sqlcipher":
            if (
                self.media_mode != "isolated"
                or type(self.storage_expected_generation) is not int
                or not 0 < self.storage_expected_generation < 2**63
                or not self.storage_key_directory
                or not self.storage_key_directory.is_absolute()
                or not self.storage_media_scratch
                or not self.storage_media_scratch.is_absolute()
                or any(type(version) is not int or not 0 < version < 2**32 for version in versions)
            ):
                raise ValueError(
                    "SQLCipher requires isolated media, private key and scratch paths, generation and key versions"
                )
        elif (
            self.storage_mode != "sqlite"
            or self.storage_expected_generation is not None
            or self.storage_key_directory is not None
            or self.storage_media_scratch is not None
            or versions != (None, None)
        ):
            raise ValueError("Key settings require explicit STORAGE_MODE=sqlcipher")
        if type(self.apify_monthly_max_cents) is not int or not 0 <= self.apify_monthly_max_cents <= 10**9:
            raise ValueError("Invalid APIFY_MONTHLY_MAX_CENTS")
        if any(user_id <= 0 for user_id in self.apify_allowed_user_ids) or (
            (self.apify_enabled or self.apify_allowed_user_ids) and self.media_mode != "isolated"
        ):
            raise ValueError("APIFY_ALLOWED_USER_IDS requires isolated media and positive user IDs")
        if self.media_mode not in {"local", "isolated"}:
            raise ValueError("Invalid MEDIA_MODE")
        if type(self.media_shared_slots) is not int or not 0 <= self.media_shared_slots <= 16:
            raise ValueError("Invalid MEDIA_SHARED_SLOTS")
        if self.media_shared_slots and self.media_mode != "isolated":
            raise ValueError("MEDIA_SHARED_SLOTS requires isolated mode")
        if self.media_mode == "local":
            image_policy.require_local_media()
        if self.extra_media_sockets or self.media_mode == "isolated":
            paths = [Path(path) for path in (self.preview_socket, self.media_socket, *self.extra_media_sockets)]
            if self.media_auth_socket:
                paths.append(Path(self.media_auth_socket))
            # Use the runtime filesystem's rules before resolving aliases. In particular,
            # a root-only path such as /run/media.sock has no drive on Windows.
            if (
                self.media_mode != "isolated"
                or len(self.extra_media_sockets) > 15
                or any(not path.is_absolute() for path in paths)
                or len({path.resolve() for path in paths}) != len(paths)
            ):
                raise ValueError("Invalid MEDIA_EXTRA_SOCKETS")
        if self.media_mode == "isolated":
            if self.cookies_file or not Path(self.media_socket).is_absolute():
                raise ValueError("Isolated Core requires absolute MEDIA_SOCKET and no COOKIES_FILE")
            if self.media_auth_socket:
                if (
                    not Path(self.media_auth_socket).is_absolute()
                    or Path(self.media_socket).resolve() == Path(self.media_auth_socket).resolve()
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.media_auth_profile)
                ):
                    raise ValueError("Invalid MEDIA_AUTH_SOCKET or MEDIA_AUTH_PROFILE")
            elif self.media_auth_profile or self.cookies_allowed_user_ids:
                raise ValueError("Missing MEDIA_AUTH_SOCKET")
        if any(user_id <= 0 for user_id in self.cookies_allowed_user_ids):
            raise ValueError(T.CONFIG_ID_LIST_REQUIRED.format(name="COOKIES_ALLOWED_USER_IDS"))
        positive = (
            self.workers,
            self.queue_capacity,
            self.queue_user_capacity,
            self.download_timeout,
            self.extractor_timeout,
            self.request_timeout,
            self.process_timeout,
            self.max_download_bytes,
            self.max_upload_bytes,
            self.cache_ttl,
            self.cache_max_bytes,
            self.min_free_bytes,
            self.max_duration,
            self.max_photos,
            self.network_processes,
            self.compute_processes,
        )
        if any(not math.isfinite(value) or value <= 0 for value in positive):
            raise ValueError(T.CONFIG_POSITIVE_SETTINGS_REQUIRED)
        if self.request_timeout > MAX_REQUEST_TIMEOUT:
            raise ValueError(
                T.CONFIG_INTEGER_RANGE.format(name="REQUEST_TIMEOUT_SECONDS", minimum=1, maximum=MAX_REQUEST_TIMEOUT)
            )
        if self.api_base:
            endpoint = urlsplit(self.api_base)
            if (
                endpoint.scheme not in {"http", "https"}
                or not endpoint.hostname
                or endpoint.username is not None
                or endpoint.password is not None
                or endpoint.query
                or endpoint.fragment
                or any(char.isspace() or char in "{}" for char in self.api_base)
            ):
                raise ValueError("BOT_API_BASE_URL requires a private HTTP(S) endpoint without credentials")
        for path in (self.api_files_directory, self.api_server_files_directory, self.media_disk_spool):
            if path is not None and (not path.is_absolute() or path == path.parent or ".." in path.parts):
                raise ValueError("Expected an absolute local path for the Bot API file directory or media spool")
        if (self.api_files_directory is not None and not self.api_base) or (
            self.api_server_files_directory is not None and self.api_files_directory is None
        ):
            raise ValueError("A shared file directory requires BOT_API_BASE_URL and BOT_API_FILES_DIRECTORY")
        if self.media_disk_spool is not None and (
            self.media_mode != "isolated" or self.media_auth_socket or self.api_files_directory is None
        ):
            raise ValueError(
                "MEDIA_DISK_SPOOL requires isolated public media and a shared Local Bot API file directory"
            )
        if self.api_base and self.max_upload_bytes > 2_000_000_000:
            raise ValueError("Local Bot API uploads cannot exceed 2000 MB")
        if not self.api_base and self.max_upload_bytes > 50_000_000:
            raise ValueError(T.CONFIG_LOCAL_API_REQUIRED)
        if self.video_encoder not in {"libx264", "h264_nvenc"}:
            raise ValueError(T.CONFIG_VIDEO_ENCODER_REQUIRED)

    @property
    def effective_media_min_free_bytes(self) -> int:
        if self.media_disk_spool is None and self.media_scratch_min_free_bytes is not None:
            return self.media_scratch_min_free_bytes
        return self.min_free_bytes


def load_settings(*, require_token: bool = True) -> Settings:
    load_dotenv(PROJECT_ROOT / ".env")
    token = os.getenv("BOT_TOKEN", "").strip()
    if require_token and not token:
        raise ValueError(T.CONFIG_TOKEN_REQUIRED)
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    if not data_dir.is_absolute():
        data_dir = PROJECT_ROOT / data_dir
    cookies = os.getenv("COOKIES_FILE", "").strip()
    return Settings(
        token=token,
        media_mode=os.getenv("MEDIA_MODE", "local"),
        media_shared_slots=_integer("MEDIA_SHARED_SLOTS", 0, minimum=0, maximum=16),
        extra_media_sockets=tuple(filter(None, os.getenv("MEDIA_EXTRA_SOCKETS", "").split(","))),
        media_socket=os.getenv("MEDIA_SOCKET", "/run/media/public.sock"),
        preview_socket=os.getenv("MEDIA_PREVIEW_SOCKET", "/run/preview/offline.sock"),
        media_auth_socket=os.getenv("MEDIA_AUTH_SOCKET", ""),
        media_auth_profile=os.getenv("MEDIA_AUTH_PROFILE", ""),
        data_dir=data_dir.resolve(),
        workers=_integer("DOWNLOAD_WORKERS", 2, maximum=16),
        storage_mode=os.getenv("STORAGE_MODE", "sqlite"),
        storage_expected_generation=_storage_pin("STORAGE_EXPECTED_GENERATION"),
        storage_media_scratch=Path(os.environ["STORAGE_MEDIA_SCRATCH"])
        if "STORAGE_MEDIA_SCRATCH" in os.environ
        else None,
        storage_key_directory=Path(os.environ["STORAGE_KEY_DIRECTORY"])
        if "STORAGE_KEY_DIRECTORY" in os.environ
        else None,
        database_key_version=_storage_pin("DATABASE_KEY_VERSION"),
        attachment_key_version=_storage_pin("ATTACHMENT_KEY_VERSION"),
        queue_capacity=_integer("QUEUE_CAPACITY", 200),
        queue_user_capacity=_integer("QUEUE_USER_CAPACITY", 20),
        download_timeout=_integer("DOWNLOAD_TIMEOUT_SECONDS", 300, maximum=7200),
        extractor_timeout=_integer("EXTRACTOR_TIMEOUT_SECONDS", 45, maximum=300),
        request_timeout=_integer("REQUEST_TIMEOUT_SECONDS", DEFAULT_REQUEST_TIMEOUT, maximum=MAX_REQUEST_TIMEOUT),
        process_timeout=_integer("PROCESS_TIMEOUT_SECONDS", 300, maximum=7200),
        max_download_bytes=_integer("MAX_DOWNLOAD_MB", 500) * 1024**2,
        public_prepare_source_bytes=_public_prepare_source_bytes(),
        max_upload_bytes=_integer("MAX_UPLOAD_MB", 49, maximum=2000) * 1_000_000,
        max_duration=_integer("MAX_DURATION_SECONDS", 1800),
        max_photos=_integer("MAX_PHOTOS", 100, maximum=1000),
        cache_ttl=min(72, _integer("CACHE_TTL_HOURS", 72)) * 3600,
        cache_max_bytes=_integer("CACHE_MAX_MB", 5120) * 1024**2,
        min_free_bytes=_integer("MIN_FREE_DISK_MB", 1024) * 1024**2,
        media_scratch_min_free_bytes=_integer("MEDIA_SCRATCH_MIN_FREE_MB", 1) * 1024**2
        if "MEDIA_SCRATCH_MIN_FREE_MB" in os.environ
        else None,
        retries=_integer("DOWNLOAD_RETRIES", 2, minimum=0, maximum=10),
        retention_days=_integer("JOB_RETENTION_DAYS", 7),
        shutdown_timeout=_integer("SHUTDOWN_TIMEOUT_SECONDS", 30),
        ytdlp=os.getenv("YTDLP_EXECUTABLE", "yt-dlp"),
        gallerydl=os.getenv("GALLERYDL_EXECUTABLE", "gallery-dl"),
        ffmpeg=os.getenv("FFMPEG_EXECUTABLE", "ffmpeg"),
        ffprobe=os.getenv("FFPROBE_EXECUTABLE", "ffprobe"),
        deno=os.getenv("DENO_EXECUTABLE", "deno"),
        cookies_file=(PROJECT_ROOT / cookies).resolve() if cookies else None,
        cookies_allowed_user_ids=_ids("COOKIES_ALLOWED_USER_IDS"),
        apify_enabled=_boolean("APIFY_ENABLED", bool(_ids("APIFY_ALLOWED_USER_IDS"))),
        apify_monthly_max_cents=_integer("APIFY_MONTHLY_MAX_CENTS", FREE_CYCLE_CENTS, minimum=0),
        apify_allowed_user_ids=_ids("APIFY_ALLOWED_USER_IDS"),
        tiktok_live_photos=_boolean("TIKTOK_LIVE_PHOTOS", True),
        groups_enabled=_ids("ALLOWED_GROUP_IDS"),
        business_enabled=_boolean("ENABLE_BUSINESS", True),
        business_chats=_ids("BUSINESS_ALLOWED_CHAT_IDS"),
        chat_tools_enabled=_boolean("ENABLE_CHAT_TOOLS", False),
        chat_tools_owner_ids=_ids("CHAT_TOOLS_OWNER_IDS"),
        chat_tools_test_owner_ids=_ids("CHAT_TOOLS_TEST_OWNER_IDS"),
        chat_tools_prefix=os.getenv("CHAT_TOOLS_PREFIX", ".").strip(),
        chat_tools_socket=os.getenv("MEDIA_CHAT_TOOLS_SOCKET", "/run/chat-tools/offline.sock"),
        expected_bot_username=os.getenv("BOT_EXPECTED_USERNAME", "").strip().removeprefix("@"),
        api_base=os.getenv("BOT_API_BASE_URL", "").strip().rstrip("/"),
        api_files_directory=Path(value) if (value := os.getenv("BOT_API_FILES_DIRECTORY")) else None,
        api_server_files_directory=Path(value) if (value := os.getenv("BOT_API_SERVER_FILES_DIRECTORY")) else None,
        media_disk_spool=Path(value) if (value := os.getenv("MEDIA_DISK_SPOOL")) else None,
        inline_cache_chat_id=_integer("INLINE_CACHE_CHAT_ID", 0, minimum=-(10**15), maximum=0),
        network_processes=_integer("DOWNLOAD_NETWORK_PROCESSES", 2, maximum=16),
        compute_processes=_integer("MEDIA_COMPUTE_PROCESSES", 1, maximum=16),
        video_encoder=os.getenv("FFMPEG_VIDEO_ENCODER", "libx264").strip(),
    )


def get_bot_token() -> str:
    return load_settings().token
