"""Explicit, same-chat tools and a separate opt-in personal sound collection."""

import asyncio
import secrets
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramServerError
from aiogram.types import BufferedInputFile, FSInputFile, InlineQuery, InlineQueryResultCachedVoice, LinkPreviewOptions

from core import texts as T
from core.errors import MediaError
from core.scheduling import upload_timeout
from services.chat_tools.extra_wire import (
    AUTHOR_CHARACTERS,
    QUOTE_CHARACTERS,
    TTS_CHARACTERS,
    ExtraRequest,
    ExtraResult,
)
from services.chat_tools.media_input import check_source, download_attachment, temporary_input, temporary_work
from services.chat_tools.models import ChatToolError, ChatToolRequest
from services.delivery import target_options
from services.media_ipc import RemoteMedia, media_budget
from storage.chat_sounds import Sound, SoundLibrary, valid_sound_identifier

if TYPE_CHECKING:
    from services.application import Application

SOUND_PAGE_SIZE = 20

_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_AVATAR_LIMIT = 1024**2
_ERRORS = {
    "invalid_media_source": "CHAT_TOOLS_EXTRA_REPLY",
    "protected_media_source": "CHAT_TOOLS_SOURCE_RESTRICTED",
    "file_too_large": "CHAT_TOOLS_EXTRA_SIZE",
    "invalid_image": "CHAT_TOOLS_EXTRA_BAD_IMAGE",
    "invalid_media": "CHAT_TOOLS_EXTRA_BAD_MEDIA",
    "no_audio": "CHAT_TOOLS_EXTRA_NO_AUDIO",
    "encoder_unavailable": "CHAT_TOOLS_EXTRA_ENGINE",
    "worker_unavailable": "CHAT_TOOLS_EXTRA_ENGINE",
    "disk_full": "CHAT_MEDIA_STORAGE",
    "telegram_file_unavailable": "CHAT_MEDIA_FETCH",
    "permission_revoked": "CHAT_MEDIA_PERMISSION",
    "timeout": "CHAT_TOOLS_TIMEOUT",
}


def _text(key: str, request: ChatToolRequest, **values) -> str:
    return T.text(key, request.destination.language).format(**values)


def _image_source(source) -> bool:
    return bool(source.photo or (source.document and source.document.mime_type in _IMAGE_TYPES))


def _video_source(source) -> bool:
    return bool(
        source.video
        or source.video_note
        or source.animation
        or (source.document and (source.document.mime_type or "").startswith("video/"))
    )


def _text_source(request: ChatToolRequest) -> str:
    source = request.source
    check_source(request, source)
    if source is request.message or source.forward_origin or source.sender_business_bot or source.sender_chat:
        raise ChatToolError("CHAT_TOOLS_EXTRA_REPLY")
    value = (source.text or source.caption or "").strip()
    if not value:
        raise ChatToolError("CHAT_TOOLS_EXTRA_REPLY")
    return value


class ExtraCommands:
    names = frozenset({"q", "ocr", "sticker", "tts", "sound"})

    def __init__(self, app: "Application"):
        self.app = app
        # No decoding/synthesis in the bot, even for standalone link downloads.
        self.remote = RemoteMedia.offline_chat_tools(app.settings, admission=app.pipeline.admission)
        # The collection contains scoped Telegram file references and labels,
        # not raw files. Persist it only in the protected database.
        self.sounds = (
            SoundLibrary(app.database.connection, app.bot.id) if app.settings.storage_mode == "sqlcipher" else None
        )

    async def run(self, request: ChatToolRequest) -> tuple[int, ...] | None:
        if not request.can_send():
            return None
        try:
            async with media_budget(self.app.settings.request_timeout):
                match request.name:
                    case "q":
                        return await self._quote(request)
                    case "tts":
                        return await self._speech(request)
                    case "sound":
                        await self._sound(request)
                        return None
                    case "ocr" | "sticker":
                        return await self._image(request)
                    case _:
                        raise ValueError("Invalid extra tool")
        except MediaError as error:
            key = (
                "CHAT_TOOLS_EXTRA_QUOTE_LAYOUT"
                if request.name == "q" and error.code == "invalid_image"
                else _ERRORS.get(error.code, "CHAT_TOOLS_FAILED")
            )
            raise ChatToolError(key) from error

    async def _process(self, request: ExtraRequest, source: Path | None, directory: Path) -> ExtraResult:
        return await self.remote.extra(request, directory, source=source)

    async def _avatar(self, request: ChatToolRequest, directory: Path) -> Path | None:
        user = request.source.from_user
        if user is None or not request.can_send():
            return None
        target = directory / "avatar"
        try:
            async with asyncio.timeout(6):
                photos = await self.app.bot.get_user_profile_photos(user_id=user.id, limit=1, request_timeout=5)
                if not photos.photos or not photos.photos[0] or not request.can_send():
                    return None
                small = min(photos.photos[0], key=lambda photo: photo.width * photo.height)
                await download_attachment(self.app, small, target, limit=_AVATAR_LIMIT, can_read=request.can_send)
        except (
            MediaError,
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNetworkError,
            TelegramServerError,
            TimeoutError,
        ):
            target.unlink(missing_ok=True)
            return None
        return target

    async def _quote(self, request: ChatToolRequest) -> tuple[int, ...] | None:
        if request.arguments:
            raise ChatToolError("CHAT_TOOLS_NO_ARGUMENTS", command="q")
        text = _text_source(request)
        if len(text) > QUOTE_CHARACTERS:
            raise ChatToolError("CHAT_TOOLS_EXTRA_QUOTE_LENGTH", maximum=QUOTE_CHARACTERS)
        user = request.source.from_user
        if user is None or user.is_bot:
            raise ChatToolError("CHAT_TOOLS_EXTRA_REPLY")
        operation = ExtraRequest("quote", text=text, author=user.full_name.strip()[:AUTHOR_CHARACTERS])
        with temporary_work(self.app) as directory:
            avatar = await self._avatar(request, directory)
            if not request.can_send():
                return None
            result = await self._process(replace(operation, avatar=avatar is not None), avatar, directory)
            return await self._send(request, result)

    async def _speech(self, request: ChatToolRequest) -> tuple[int, ...] | None:
        language = "en" if request.destination.language == "en" else "ru"
        arguments = request.arguments.strip()
        for choice in ("en", "ru"):
            if arguments.startswith(choice + ":"):
                arguments = arguments[3:].strip()
                language = choice
                break
        value = arguments or _text_source(request)
        if len(value) > TTS_CHARACTERS:
            raise ChatToolError("CHAT_TOOLS_EXTRA_SPEECH_LENGTH", maximum=TTS_CHARACTERS)
        with temporary_work(self.app) as directory:
            result = await self._process(ExtraRequest("tts", text=value, language=language), None, directory)
            return await self._send(request, result)

    async def _image(self, request: ChatToolRequest) -> tuple[int, ...] | None:
        source = request.source
        check_source(request, source)
        if request.name == "ocr":
            if not _image_source(source):
                raise ChatToolError("CHAT_TOOLS_EXTRA_PHOTO")
            language = request.arguments.strip().lower() or ("en" if request.destination.language == "en" else "en+ru")
            if language not in ("en", "ru", "en+ru"):
                raise ChatToolError("CHAT_TOOLS_EXTRA_OCR_USAGE")
            operation = ExtraRequest("ocr", language=language)
        else:
            if request.arguments:
                raise ChatToolError("CHAT_TOOLS_NO_ARGUMENTS", command="sticker")
            if _image_source(source):
                operation = ExtraRequest("sticker_photo")
            elif _video_source(source):
                operation = ExtraRequest("sticker_video")
            else:
                raise ChatToolError("CHAT_TOOLS_EXTRA_STICKER_SOURCE")
        async with temporary_input(self.app, request) as (path, directory):
            if not request.can_send():
                return None
            result = await self._process(operation, path, directory)
            return await self._send(request, result)

    async def _send(self, request: ChatToolRequest, result: ExtraResult) -> tuple[int, ...] | None:
        if not request.can_send():
            return None
        bot = self.app.bot
        options = target_options(request.destination)
        if result.path is not None:
            options["request_timeout"] = upload_timeout(result.size, self.app.settings.request_timeout)
            attachment = FSInputFile(result.path)
            if request.name in {"q", "sticker"}:
                message = await bot.send_sticker(**options, sticker=attachment)
            else:
                message = await bot.send_voice(**options, voice=attachment)
        elif request.name == "ocr":
            text = (
                _text("CHAT_TOOLS_EXTRA_OCR_RESULT", request, text=result.text)
                if result.text
                else _text("CHAT_TOOLS_EXTRA_OCR_EMPTY", request)
            )
            if len(text.encode("utf-16-le")) <= 2 * 4096:
                message = await bot.send_message(
                    **options, text=text, parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True)
                )
            else:
                message = await bot.send_document(
                    **options, document=BufferedInputFile(result.text.encode(), "ocr.txt")
                )
        else:
            raise ValueError("Unexpected text result")
        return (message.message_id,)

    async def _notice(self, request: ChatToolRequest, key: str) -> None:
        if request.can_send():
            await self.app.bot.send_message(
                **target_options(request.destination), text=_text(key, request), parse_mode=None
            )

    async def _sound(self, request: ChatToolRequest) -> None:
        library = self.sounds
        if library is None:
            raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_STORAGE")
        owner = request.destination.requester_id
        title = " ".join(request.arguments.split())
        action, _, identifier = title.partition(" ")
        if action.casefold() == "delete":
            if not valid_sound_identifier(identifier):
                raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_DELETE_USAGE")
            removed = library.delete(owner, clip_id=identifier)
            await self._notice(
                request, "CHAT_TOOLS_EXTRA_SOUND_DELETED" if removed else "CHAT_TOOLS_EXTRA_SOUND_MISSING"
            )
            return
        if not 1 <= len(title) <= 64 or "\0" in title:
            raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_USAGE")
        source = request.source
        check_source(request, source)
        if (
            not source.from_user
            or source.from_user.id != owner
            or source.from_user.is_bot
            or source.forward_origin
            or source.sender_business_bot
            or source.sender_chat
            or source.via_bot
            or not self._has_sound_source(source)
        ):
            raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_OWNER")
        if not library.has_space(owner):
            raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_FULL")
        async with temporary_input(self.app, request) as (path, directory):
            if not request.can_send():
                return
            result = await self._process(ExtraRequest("sound"), path, directory)
            if result.path is None:
                raise ValueError("Missing sound output")
            if not request.can_send():
                return
            identifier = secrets.token_hex(10)
            try:
                # A personal collection upload never goes to the Business chat or an operator channel.
                sent = await self.app.bot.send_voice(
                    chat_id=owner,
                    voice=FSInputFile(result.path),
                    caption=_text("CHAT_TOOLS_EXTRA_SOUND_DM", request, title=title, clip=identifier),
                    parse_mode=None,
                    request_timeout=upload_timeout(result.size, self.app.settings.request_timeout),
                )
            except TelegramForbiddenError as error:
                raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_BOT_CHAT") from error
            except TelegramBadRequest as error:
                if "chat not found" in error.message.lower():
                    raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_BOT_CHAT") from error
                raise
            if not request.can_send():
                return
            if not sent.voice or not library.save(owner, Sound(identifier, title, sent.voice.file_id)):
                raise ChatToolError("CHAT_TOOLS_EXTRA_SOUND_SAVE_FAILED")
        # Do not record the private bot chat ID as a reversible Business message.
        await self._notice(request, "CHAT_TOOLS_EXTRA_SOUND_SAVED")

    @staticmethod
    def _has_sound_source(source) -> bool:
        return bool(
            source.voice
            or source.audio
            or source.video
            or source.video_note
            or (source.document and (source.document.mime_type or "").startswith(("video/", "audio/")))
        )

    async def inline_sounds(self, query: InlineQuery) -> bool:
        word, _, search = query.query.strip().partition(" ")
        if word.casefold() != "sounds":
            return False
        user_id = query.from_user.id
        results = []
        next_offset = ""
        if (
            self.app.accepting
            and self.sounds is not None
            and self.app.settings.chat_tools_enabled
            and user_id in self.app.settings.chat_tools_owner_ids
            and not query.from_user.is_bot
        ):
            offset = query.offset
            if not offset or (len(offset) <= 2 and offset.isascii() and offset.isdecimal()):
                start = int(offset or "0")
                if start % SOUND_PAGE_SIZE == 0:
                    stop = start + SOUND_PAGE_SIZE
                    page = self.sounds.search(user_id, search)[start : stop + 1]
                    if len(page) > SOUND_PAGE_SIZE:
                        next_offset = str(stop)
                    results = [
                        InlineQueryResultCachedVoice(
                            id="sound_" + item.id, voice_file_id=item.file_id, title=item.title
                        )
                        for item in page[:SOUND_PAGE_SIZE]
                    ]
        await query.answer(results, cache_time=0, is_personal=True, next_offset=next_offset)
        return True
