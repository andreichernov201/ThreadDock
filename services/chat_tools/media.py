"""Business command adapter. Consume a Telegram attachment once, send one validated result."""

from dataclasses import replace
from typing import TYPE_CHECKING

from aiogram.types import FSInputFile

from core import texts as T
from core.errors import MediaError, QueueFull
from core.scheduling import upload_timeout
from services.chat_tools.conversion import COMMANDS, ConversionRequest, Output
from services.chat_tools.conversion_wire import ConversionResult
from services.chat_tools.media_input import check_source, temporary_input
from services.chat_tools.models import ChatToolError, ChatToolRequest
from services.delivery import target_options
from services.links import LinkError, extract_urls, normalize_url
from services.media_ipc import RemoteMedia, media_budget

if TYPE_CHECKING:
    from services.application import Application

_ERROR_KEYS = {
    "invalid_media_source": "CHAT_MEDIA_ATTACH",
    "protected_media_source": "CHAT_MEDIA_PROTECTED",
    "telegram_file_unavailable": "CHAT_MEDIA_FETCH",
    "round_duration": "CHAT_MEDIA_ROUND_LIMIT",
    "invalid_range": "CHAT_MEDIA_RANGE",
    "duration_limit": "CHAT_MEDIA_DURATION_LIMIT",
    "processing_timeout": "CHAT_MEDIA_TIMEOUT",
    "timeout": "CHAT_MEDIA_TIMEOUT",
    "worker_unavailable": "CHAT_MEDIA_WORKER",
    "encoder_unavailable": "CHAT_MEDIA_WORKER",
    "input_file_too_large": "CHAT_MEDIA_INPUT_LIMIT",
    "file_too_large": "CHAT_MEDIA_BYTE_LIMIT",
    "disk_full": "CHAT_MEDIA_STORAGE",
    "invalid_media": "CHAT_MEDIA_BAD_INPUT",
    "no_audio": "CHAT_MEDIA_NO_AUDIO",
    "no_video": "CHAT_MEDIA_NO_VIDEO",
    "permission_revoked": "CHAT_MEDIA_PERMISSION",
}


class MediaCommands:
    names = COMMANDS | {"download"}

    def __init__(self, app: "Application"):
        self.app = app
        self.remote = RemoteMedia.offline_chat_tools(app.settings, admission=app.pipeline.admission)

    async def run(self, request: ChatToolRequest) -> tuple[int, ...] | None:
        try:
            if request.name == "download":
                self._download(request)
                return None
            try:
                work = ConversionRequest.parse(request.name, request.arguments)
            except ValueError as exc:
                raise ChatToolError("CHAT_MEDIA_ARGUMENTS") from exc
            work = replace(work, prefer_voice=bool(getattr(request.source, "voice", None)))
            async with media_budget(self.app.settings.request_timeout):
                async with temporary_input(self.app, request) as (source, directory):
                    if not request.can_send():
                        return None
                    result = await self.remote.chat_transform(work, source, directory)
                    return await self._send(request, result)
        except MediaError as exc:
            raise ChatToolError(_ERROR_KEYS.get(exc.code, "CHAT_MEDIA_FAILED")) from exc

    def _download(self, request: ChatToolRequest) -> None:
        if not request.can_send():
            return
        text, entities = request.arguments, ()
        if not text and request.source is not None and request.source is not request.message:
            check_source(request, request.source)
            source = request.source
            text = source.text or source.caption or ""
            entities = source.entities if source.text else source.caption_entities
        links = {}
        for url in extract_urls(text, entities or ()):
            try:
                link = normalize_url(url)
            except LinkError:
                continue
            if not link.is_live:
                links[link.cache_key] = link.url
        if len(links) != 1:
            raise ChatToolError("CHAT_MEDIA_PUBLIC_LINK")
        try:
            count, errors = self.app.submit(
                request.destination, next(iter(links.values())), direct=False, from_chat_tool=True
            )
        except QueueFull as exc:
            raise ChatToolError("CORE_ERRORS_QUEUE_FULL") from exc
        if errors or not count:
            raise ChatToolError("CHAT_MEDIA_NOT_QUEUED")

    async def _send(self, request: ChatToolRequest, result: ConversionResult) -> tuple[int, ...] | None:
        options = target_options(request.destination)
        # Recheck the latest route/owner/settings immediately before invoking Bot API.
        if not request.can_send():
            return None
        bot = self.app.bot
        details = result.details
        if result.path is None:
            message = await bot.send_message(
                **options,
                text=T.text("CHAT_MEDIA_INFO", request.destination.language).format(
                    format=details.format_name,
                    size=f"{details.size / 1_000_000:.2f}",
                    duration=f"{details.duration:.3f}",
                    width=details.width,
                    height=details.height,
                    fps=f"{details.fps:.2f}",
                    bitrate=details.bitrate // 1000,
                    video=details.video or "–",
                    audio=details.audio or "–",
                ),
                parse_mode=None,
            )
            return (message.message_id,)
        file = FSInputFile(result.path)
        options["request_timeout"] = upload_timeout(details.size, self.app.settings.request_timeout)
        duration = int(details.duration)
        match result.output:
            case Output.CIRCLE:
                message = await bot.send_video_note(**options, video_note=file, duration=duration, length=details.width)
            case Output.MP4:
                message = await bot.send_video(
                    **options,
                    video=file,
                    duration=duration,
                    width=details.width,
                    height=details.height,
                    supports_streaming=True,
                )
            case Output.VOICE:
                message = await bot.send_voice(**options, voice=file, duration=duration)
            case Output.MP3 | Output.M4A:
                message = await bot.send_audio(**options, audio=file, duration=duration)
            case Output.GIF:
                message = await bot.send_animation(
                    **options,
                    animation=file,
                    duration=duration,
                    width=details.width,
                    height=details.height,
                )
            case _:
                # A conversion must preserve the exact output bytes, not ask
                # Telegram to resize photos or re-encode non-native containers.
                message = await bot.send_document(**options, document=file)
        return (message.message_id,)
