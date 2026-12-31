"""Startup checks deliberately run before opening any Telegram session."""

import shutil
import subprocess
from typing import TYPE_CHECKING

from config import Settings
from core import image_policy
from core import texts as T
from services.processes import worker_environment

if TYPE_CHECKING:
    from services.secure_storage import RuntimeStorage


def validate_runtime(settings: Settings, *, require_token: bool = True) -> "RuntimeStorage":
    # Worker images use validate_tools, but must never depend on storage or archive code.
    from archive.config import ArchiveSettings
    from services.secure_storage import RuntimeStorage

    ArchiveSettings.from_environment()
    if settings.api_files_directory is not None:
        from services.local_bot_api import LocalBotApiFiles

        LocalBotApiFiles(settings.api_files_directory, settings.api_server_files_directory).check_mount()
    if require_token:
        from aiogram.utils.token import TokenValidationError, validate_token

        try:
            validate_token(settings.token)
        except TokenValidationError as error:
            raise ValueError(T.SERVICES_RUNTIME_INVALID_TOKEN) from error
    if settings.media_mode == "local":
        validate_tools(settings)
    return RuntimeStorage.prepare(settings)


def validate_tools(settings):
    image_policy.require_local_media()
    for name, executable, flag in (
        ("yt-dlp", settings.ytdlp, "--version"),
        ("gallery-dl", settings.gallerydl, "--version"),
        ("FFmpeg", settings.ffmpeg, "-version"),
        ("ffprobe", settings.ffprobe, "-version"),
        ("Deno", settings.deno, "--version"),
    ):
        resolved = shutil.which(executable)
        if not resolved:
            raise ValueError(T.SERVICES_RUNTIME_EXECUTABLE_MISSING.format(name=name))
        try:
            result = subprocess.run(
                [resolved, flag],
                env=worker_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(T.SERVICES_RUNTIME_EXECUTABLE_START_FAILED.format(name=name)) from error
        if result.returncode:
            raise ValueError(T.SERVICES_RUNTIME_EXECUTABLE_CHECK_FAILED.format(name=name))
    if settings.cookies_file and not settings.cookies_file.is_file():
        raise ValueError(T.SERVICES_RUNTIME_COOKIE_FILE_MISSING)


def check_configuration(require_token: bool = True) -> int:
    from config import load_settings

    try:
        validate_runtime(load_settings(require_token=require_token), require_token=require_token)
    except Exception as error:
        # Token validation exceptions include no token, but keep output explicit and fixed.
        print(str(error) if isinstance(error, ValueError) else T.SERVICES_RUNTIME_CHECK_FAILED)
        return 1
    print(T.SERVICES_RUNTIME_CHECK_PASSED)
    return 0
