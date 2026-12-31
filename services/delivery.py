"""Telegram transport: scoped file_id cache and durable delivery checkpoints."""

import asyncio
import hashlib
import logging
import time
from itertools import groupby
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    ReplyParameters,
)

from config import Settings
from core import texts as T
from core.errors import MediaError, MissingAsset
from core.models import Asset, Destination, Job, MediaBundle
from core.scheduling import upload_timeout
from services.access import business_delivery_permitted, job_origin_permitted, sender_permitted
from services.chat_activity import ChatActivity, prepare_action, upload_action
from services.comments import media_caption
from services.cookies import job_permitted
from storage.database import Database

logger = logging.getLogger(__name__)


def target_options(destination: Destination) -> dict:
    return {
        "chat_id": destination.chat_id,
        "message_thread_id": destination.thread_id,
        "business_connection_id": destination.business_id or None,
        "reply_parameters": ReplyParameters(message_id=destination.message_id, allow_sending_without_reply=True),
    }


def is_file_id_error(error: TelegramBadRequest) -> bool:
    text = error.message.lower()
    return any(part in text for part in ("wrong file", "file reference", "file_id", "failed to get http url content"))


def album_pieces(items: tuple[Asset, ...]) -> list[tuple[Asset, ...]]:
    """Telegram accepts mixed photos/videos, but documents and audio need separate albums."""
    pieces = []
    for _, run in groupby(items, key=lambda asset: "visual" if asset.kind in {"photo", "video"} else asset.kind):
        group = tuple(run)
        pieces.extend(group[i : i + 10] for i in range(0, len(group), 10))
    return pieces


async def send_group(bot, assets, inputs, options, caption_options=None):
    media = []
    for index, (asset, value) in enumerate(zip(assets, inputs, strict=True)):
        item_options = (caption_options or {}) if index == 0 else {}
        if asset.kind == "photo":
            item = InputMediaPhoto(media=value, **item_options)
        elif asset.kind == "video":
            item = InputMediaVideo(
                media=value,
                duration=int(asset.duration),
                width=asset.width,
                height=asset.height,
                supports_streaming=True,
                **item_options,
            )
        elif asset.kind == "audio":
            item = InputMediaAudio(media=value, duration=int(asset.duration), **item_options)
        else:
            item = InputMediaDocument(media=value, **item_options)
        media.append(item)
    return await bot.send_media_group(**options, media=media)


async def send_single(bot, asset, value, options, *, title="", markup=None):
    if asset.kind == "video":
        return await bot.send_video(
            **options,
            video=value,
            duration=int(asset.duration),
            width=asset.width,
            height=asset.height,
            supports_streaming=True,
            reply_markup=markup,
        )
    if asset.kind == "audio":
        return await bot.send_audio(
            **options,
            audio=value,
            title=asset.audio_title or title[:64],
            duration=int(asset.duration),
            reply_markup=markup,
            **({"performer": asset.audio_performer} if asset.audio_performer else {}),
        )
    if asset.kind == "photo":
        return await bot.send_photo(**options, photo=value, reply_markup=markup)
    return await bot.send_document(**options, document=value)


def sent_file_id(message, asset: Asset) -> str | None:
    remote = getattr(message, asset.kind, None)
    if asset.kind == "photo" and remote:
        remote = remote[-1]
    return remote.file_id if remote else None


class TelegramDelivery:
    def __init__(self, bot: Bot, database: Database, settings: Settings):
        self.bot, self.database, self.settings = bot, database, settings
        self.activity = ChatActivity(bot, self.permitted)

    def preparing(self, job: Job):
        # Mirrored Business jobs can be prepared on both routes; only the chosen
        # and permitted route should show an action when it actually uploads.
        return self.activity.hold(job.destination, prepare_action(job.mode), enabled=not job.destination.business_id)

    def permitted(self, destination: Destination) -> bool:
        if destination.business_id:
            return business_delivery_permitted(self.settings, self.database, destination)
        if destination.chat_id < 0:
            return self.database.group_enabled(destination.chat_id, self.settings.groups_enabled)
        return True

    async def text(self, destination: Destination, text: str, markup=None) -> None:
        if self.permitted(destination):
            await self.bot.send_message(**target_options(destination), text=text, reply_markup=markup)

    def cached(self, job: Job) -> MediaBundle | None:
        if not job_permitted(self.settings, job) or not job_origin_permitted(self.settings, self.database, job):
            return None
        return self.database.get_delivery_cache(self.bot.id, job.cache_key, job.mode)

    def _check_send(self, job: Job) -> float:
        if not job_permitted(self.settings, job) or not job_origin_permitted(self.settings, self.database, job):
            raise MediaError(T.text("SERVICES_DELIVERY_PERMISSION_REVOKED"), code="permission_revoked")
        remaining = self.database.request_remaining(job.id, self.settings.request_timeout)
        if remaining <= 0:
            raise MediaError(
                T.text("DOWNLOAD_TIME_LIMIT").format(seconds=int(self.settings.request_timeout)), code="request_expired"
            )
        return remaining

    def _input(self, job: Job, bundle: MediaBundle, asset: Asset, *, use_cache: bool = True):
        cached = (
            self.database.file_id(
                self.bot.id, job.cache_key, asset.filename, asset.kind, generation=bundle.directory.name
            )
            if use_cache
            else None
        )
        if cached:
            return cached
        path = asset.path(bundle.directory)
        if not path.is_file():
            raise MissingAsset()
        if path.stat().st_size > self.settings.max_upload_bytes:
            raise MediaError(T.text("SERVICES_DELIVERY_FILE_TOO_LARGE"), code="file_too_large")
        return FSInputFile(path)

    @staticmethod
    def keyboard(job: Job, bundle: MediaBundle) -> InlineKeyboardMarkup | None:
        buttons = []
        if bundle.originals and job.mode not in {"photos", "album"} and (bundle.video or bundle.media):
            buttons.append(
                InlineKeyboardButton(
                    text=T.text("SERVICES_DELIVERY_ORIGINAL_PHOTOS").format(value1=len(bundle.originals)),
                    callback_data=f"m:{job.id}:photos",
                )
            )
        if (bundle.audio or bundle.audio_source) and job.mode != "audio":
            buttons.append(
                InlineKeyboardButton(text=T.text("SERVICES_DELIVERY_AUDIO"), callback_data=f"m:{job.id}:audio")
            )
        return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None

    async def _send_piece(self, job: Job, bundle: MediaBundle, assets: tuple[Asset, ...], use_cache: bool, caption=""):
        inputs = [self._input(job, bundle, asset, use_cache=use_cache) for asset in assets]
        size = sum(Path(value.path).stat().st_size for value in inputs if isinstance(value, FSInputFile))
        options = target_options(job.destination)
        options["request_timeout"] = upload_timeout(size, self._check_send(job))
        self.database.status(job.id, "sending")
        caption_options = {"caption": caption, "parse_mode": None} if caption else {}
        with self.activity.hold(job.destination, upload_action(assets), uploading=True, enabled=bool(size)):
            if len(assets) > 1:
                return await send_group(self.bot, assets, inputs, options, caption_options)
            options.update(caption_options)
            result = await send_single(
                self.bot, assets[0], inputs[0], options, title=bundle.title, markup=self.keyboard(job, bundle)
            )
            return [result]

    async def deliver(self, job: Job, bundle: MediaBundle) -> None:
        if not self.database.business_delivery_allowed(job.id):
            raise MediaError("", code="business_standby")
        if (
            not job_permitted(self.settings, job)
            or not job_origin_permitted(self.settings, self.database, job)
            or not self.permitted(job.destination)
            or not await sender_permitted(self.bot, self.database, job.destination)
        ):
            raise MediaError(T.text("SERVICES_DELIVERY_PERMISSION_REVOKED"), code="permission_revoked")
        items = bundle.items(job.mode)
        if not items:
            raise MediaError(T.text("SERVICES_DELIVERY_REQUESTED_MEDIA_MISSING"), code="no_asset")
        pieces = album_pieces(items)
        # Keep the existing hash format so an unchanged in-flight generation can resume.
        manifest = (bundle.directory.name, job.mode, pieces)
        digest = hashlib.sha256(repr(manifest).encode()).hexdigest()
        if not self.database.bind_album(job.id, digest, len(pieces)):
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="album_changed")
        # Preflight before the first API request; a stale disk cache can be refetched safely.
        for piece in pieces[job.progress :]:
            for asset in piece:
                for part in asset.parts:
                    self._input(job, bundle, part)
        for index, piece in enumerate(pieces):
            if index < job.progress:
                continue
            if not self.permitted(job.destination) or (
                index > job.progress and not await sender_permitted(self.bot, self.database, job.destination)
            ):
                raise MediaError(T.text("SERVICES_DELIVERY_SEND_PERMISSION_REVOKED"), code="permission_revoked")
            started = time.monotonic()
            outcome = "error"
            try:
                caption = media_caption(bundle, job.mode) if index == 0 else ""
                try:
                    messages = await self._send_piece(job, bundle, piece, use_cache=True, caption=caption)
                except TelegramBadRequest as error:
                    if not is_file_id_error(error):
                        raise
                    self.database.status(job.id, "running")
                    for asset in piece:
                        for part in asset.parts:
                            self.database.forget_file_id(
                                self.bot.id, job.cache_key, part.filename, part.kind, generation=bundle.directory.name
                            )
                    if not self.permitted(job.destination) or not await sender_permitted(
                        self.bot, self.database, job.destination
                    ):
                        raise MediaError(T.text("SERVICES_DELIVERY_SEND_PERMISSION_REVOKED"), code="permission_revoked")
                    messages = await self._send_piece(job, bundle, piece, use_cache=False, caption=caption)
                # Save checkpoint before cache writes: a crash must not replay an accepted album.
                if len(messages) != len(piece):
                    raise RuntimeError("Incomplete Telegram receipt")
                self.database.delivered_piece(job.id, index, [message.message_id for message in messages])
                outcome = "ok"
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            finally:
                logger.info(
                    "media_stage stage=telegram_send outcome=%s elapsed_ms=%d",
                    outcome,
                    round((time.monotonic() - started) * 1000),
                )
            for asset, message in zip(piece, messages, strict=True):
                if file_id := sent_file_id(message, asset):
                    self.database.save_file_id(
                        self.bot.id,
                        job.cache_key,
                        asset.filename,
                        asset.kind,
                        file_id,
                        generation=bundle.directory.name,
                    )
            self.database.remember_delivery(job.cache_key, bundle)
            if (
                len(piece) > 1
                and index == len(pieces) - 1
                and self.keyboard(job, bundle)
                and self.database.request_remaining(job.id, self.settings.request_timeout) > 0
            ):
                # Clients do not display keyboards on media-group members. Keep
                # controls in a separate reply after the confirmed final album.
                # This runs only for a newly accepted piece, never on recovery.
                from aiogram.exceptions import TelegramAPIError

                try:
                    options = target_options(job.destination)
                    options["reply_parameters"] = ReplyParameters(
                        message_id=messages[-1].message_id, allow_sending_without_reply=True
                    )
                    budget = min(2.0, self.database.request_remaining(job.id, self.settings.request_timeout))
                    async with asyncio.timeout(budget):
                        if (
                            self.permitted(job.destination)
                            and job_origin_permitted(self.settings, self.database, job)
                            and await sender_permitted(self.bot, self.database, job.destination)
                        ):
                            await self.bot.send_message(
                                **options,
                                text=T.text("SERVICES_DELIVERY_ALBUM_ACTIONS"),
                                reply_markup=self.keyboard(job, bundle),
                            )
                except (TelegramAPIError, TimeoutError) as error:
                    logger.info("album_controls_unavailable type=%s", type(error).__name__)
