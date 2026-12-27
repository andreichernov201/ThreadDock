"""Receive a selected ordinary Bot API attachment in managed temporary storage."""

import errno
import shutil
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramAPIError
from aiohttp import ClientError

from core import texts as T
from core.errors import MediaError
from core.messages import is_disappearing
from core.paths import local_path

if TYPE_CHECKING:
    from services.application import Application

    from .models import ChatToolRequest

HOSTED_DOWNLOAD_BYTES = 20 * 1024**2
SCRATCH_RESERVE = 16 * 1024**2


def check_source(request: "ChatToolRequest", source) -> None:
    target, command = request.destination, request.message
    if (
        source is None
        or (source is not command and source is not command.reply_to_message)
        or source.chat.id != target.chat_id
        or source.chat.type != "private"
        or source.message_id <= 0
        or source.message_thread_id != target.thread_id
        or command.message_thread_id != target.thread_id
        or command.external_reply
        or command.forward_origin
        or (source.business_connection_id and source.business_connection_id != target.business_id)
        or command.chat.id != target.chat_id
        or (command.business_connection_id or "") != target.business_id
    ):
        raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media_source")
    if (
        any(
            getattr(item, field, None)
            for item in (source, command)
            for field in (
                "has_protected_content",
                "ephemeral_message_id",
                "receiver_user",
                "paid_media",
                "paid_star_count",
                "story",
            )
        )
        or is_disappearing(source)
        or is_disappearing(command)
    ):
        raise MediaError(T.ARCHIVE_WEB_PROTECTED_MEDIA, code="protected_media_source")


def select_attachment(request: "ChatToolRequest"):
    source = request.source
    check_source(request, source)
    for name in ("video", "video_note", "audio", "voice", "animation", "document", "photo"):
        if media := getattr(source, name, None):
            return media[-1] if name == "photo" else media
    raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media_source")


class _CappedWriter:
    def __init__(self, stream, limit: int):
        self.stream, self.limit = stream, limit
        self.count = 0

    def write(self, data: bytes) -> int:
        if len(data) > self.limit - self.count:
            raise MediaError(T.SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE, code="input_file_too_large")
        written = self.stream.write(data)
        self.count += written
        return written

    def flush(self) -> None:
        self.stream.flush()


@contextmanager
def temporary_work(app: "Application"):
    # Protected deployments already provision a verified scratch mount. The
    # local container uses /tmp (tmpfs), not the persistent application volume.
    root = (
        local_path(app.pipeline.media_root, "work")
        if app.settings.storage_mode == "sqlcipher"
        else Path(tempfile.gettempdir())
    )
    with tempfile.TemporaryDirectory(prefix="chat-tool-", dir=root) as work:
        yield Path(work)


def _check_transfer_size(size: int | None, limit: int) -> None:
    if size is not None and (type(size) is not int or size < 0 or size > limit):
        raise MediaError(T.SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE, code="input_file_too_large")


async def download_attachment(app: "Application", media, path: Path, *, limit: int, can_read) -> None:
    """Download a Bot API attachment already selected by the caller's policy."""
    if not can_read():
        raise MediaError(T.SERVICES_DELIVERY_PERMISSION_REVOKED, code="permission_revoked")
    if not app.settings.api_base:
        limit = min(HOSTED_DOWNLOAD_BYTES, limit)
    declared = getattr(media, "file_size", None)
    _check_transfer_size(declared, limit)
    try:
        resource_limit = shutil.disk_usage(path.parent).free - SCRATCH_RESERVE
        if resource_limit <= 0 or (declared or 0) > resource_limit:
            raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full")
        remote = await app.bot.get_file(media.file_id)
        if not remote.file_path:
            raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media_source")
        _check_transfer_size(remote.file_size, limit)
        if (remote.file_size or 0) > resource_limit:
            raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full")
        if not can_read():
            raise MediaError(T.SERVICES_DELIVERY_PERMISSION_REVOKED, code="permission_revoked")
        with path.open("xb") as stream:
            writer = _CappedWriter(stream, min(limit, resource_limit))
            await app.bot.download_file(remote.file_path, writer, timeout=app.settings.download_timeout, seek=False)
        if not writer.count or (remote.file_size and remote.file_size != writer.count):
            raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media_source")
    except (TelegramAPIError, ClientError, TimeoutError) as exc:
        raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="telegram_file_unavailable") from exc
    except OSError as exc:
        if exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}:
            raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full") from exc
        raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="telegram_file_unavailable") from exc


@asynccontextmanager
async def temporary_input(app: "Application", request: "ChatToolRequest"):
    media = select_attachment(request)
    with temporary_work(app) as work:
        path = work / "input"
        await download_attachment(app, media, path, limit=app.settings.max_download_bytes, can_read=request.can_send)
        yield path, work
