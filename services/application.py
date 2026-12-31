"""Composition of use cases. Telegram handlers only validate context and submit jobs."""

import hashlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.types import BusinessConnection, Message

from archive.intake import ArchiveIngressRouting
from archive.service import ArchiveService
from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import CHAT_TOOL_DOWNLOAD_PREFIX, CacheScope, DeliveryMode, Destination, RenderOptions
from services.access import (
    business_requester_permitted,
    chat_tool_route_permitted,
    confirmed_business_peer,
    sender_permitted,
    strict_business_owner,
)
from services.apify_fallback import FALLBACK_PREFIX, accepts_fallback
from services.chat_tools.runtime import ChatTools
from services.cookies import private_scope
from services.delivery import TelegramDelivery
from services.http import PublicHttp
from services.inline_video import InlineVideos
from services.jobs import JobQueue
from services.links import LinkError, extract_urls, normalize_url
from services.pipeline import MediaPipeline
from services.ports import MediaExecutor
from storage.database import Database

if TYPE_CHECKING:
    from archive.blobs import ProtectedBlobStore

logger = logging.getLogger(__name__)


class Application:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        bot: Bot,
        http: PublicHttp | None,
        *,
        executor: MediaExecutor | None = None,
        media_root: Path | None = None,
        blob_store: "ProtectedBlobStore | None" = None,
        archive_ingress: ArchiveIngressRouting | None = None,
        private_archive_default: bool = False,
    ):
        if settings.storage_mode == "sqlcipher":
            from archive.encrypted_blobs import EncryptedBlobs

            if not isinstance(blob_store, EncryptedBlobs) or blob_store.scratch != settings.storage_media_scratch:
                raise ValueError("Encrypted storage requires a protected attachment store and scratch")
        self.settings, self.database, self.bot = settings, database, bot
        self.pipeline = MediaPipeline(settings, database, http, executor=executor, media_root=media_root)
        self.delivery = TelegramDelivery(bot, database, settings)
        self.inline_videos = InlineVideos(settings, database, bot, self.pipeline)
        self.queue = JobQueue(
            settings, database, self.pipeline, self.delivery, prepare_activity=self.delivery.preparing
        )
        self.archive = ArchiveService(
            settings,
            database,
            bot,
            blob_store=blob_store,
            media_admission=self.pipeline.admission,
            ingress=archive_ingress,
        )
        if private_archive_default:
            from archive.private_vault_default import default_ingress

            if archive_ingress is not None:
                raise ValueError("Default private archive needs one trusted composition")
            self.archive._ingress = default_ingress(self.archive.repository.db)
        self.accepting = True
        self.chat_tools = ChatTools(self) if settings.chat_tools_enabled else None

    def telegram_language(self, user, *, private: bool = False) -> str:
        owner = self.archive.repository.owner(user.id) if user and private else None
        return T.normalize_language(owner["language"] if owner else getattr(user, "language_code", None))

    def connection_changed(self, connection: BusinessConnection) -> None:
        self.database.save_connection(
            connection.id,
            connection.user.id,
            connection.is_enabled,
            bool(connection.rights and connection.rights.can_reply),
        )
        self.archive.connection_changed(connection)
        if self.chat_tools is not None:
            self.chat_tools.connection_changed(connection.id)

    async def destination(self, message: Message) -> Destination | None:
        if not message.from_user or message.from_user.is_bot or message.sender_business_bot:
            return None
        identifier = message.business_connection_id or ""
        if identifier:
            if not self.settings.business_enabled or (
                self.settings.business_chats and message.chat.id not in self.settings.business_chats
            ):
                return None
            info = self.database.connection_info(identifier)
            if info is None:
                current = await self.bot.get_business_connection(identifier)
                if current.id != identifier:
                    return None
                info, _ = self.database.discover_connection(
                    identifier, current.user.id, current.is_enabled, bool(current.rights and current.rights.can_reply)
                )
                if info is None or info["owner_id"] != current.user.id:
                    return None
            if not info or not info["enabled"] or not info["can_reply"]:
                return None
            owner = info["owner_id"]
            strict = strict_business_owner(self.settings, owner)
            if owner != message.from_user.id:
                if strict and not confirmed_business_peer(
                    message, owner, message.chat.id, identifier, current_update=True
                ):
                    return None
                self.database.touch_business_chat(identifier, message.chat.id, message.date.timestamp())
            if not business_requester_permitted(
                self.settings, owner, message.chat.id, message.from_user.id, message.message_thread_id
            ):
                return None
            if owner == message.from_user.id:
                # Outgoing messages do not extend Telegram's incoming-message window.
                reply = message.reply_to_message
                if reply and reply.from_user and reply.from_user.id != owner and not reply.from_user.is_bot:
                    if not strict or confirmed_business_peer(reply, owner, message.chat.id, identifier):
                        self.database.touch_business_chat(identifier, message.chat.id, reply.date.timestamp())
                if not self.database.business_can_send(identifier, message.chat.id):
                    return None
        elif message.chat.type in {"group", "supergroup"}:
            if not self.database.group_enabled(message.chat.id, self.settings.groups_enabled):
                return None
        elif message.chat.type != "private":
            return None
        destination = Destination(
            message.chat.id,
            message.message_id,
            message.from_user.id,
            message.message_thread_id,
            identifier,
            int(message.date.timestamp()),
            T.normalize_language(message.from_user.language_code)
            if identifier or message.chat.type != "private"
            else self.telegram_language(message.from_user, private=True),
        )
        return destination if await sender_permitted(self.bot, self.database, destination) else None

    def submit(
        self,
        destination: Destination,
        text: str,
        entities=(),
        *,
        mode: DeliveryMode | None = None,
        direct: bool = False,
        inline_ticket: str | None = None,
        from_chat_tool: bool = False,
        instagram: bool = False,
        apify_fallback: bool = False,
    ) -> tuple[int, list[str]]:
        if from_chat_tool:
            if direct or inline_ticket:
                raise ValueError("Chat Tools downloads must use the public chat-scoped queue")
            if not chat_tool_route_permitted(self.settings, self.database, destination):
                raise MediaError(T.text("SERVICES_DELIVERY_PERMISSION_REVOKED"), code="permission_revoked")
        errors: list[str] = []
        requests = []
        prefix = CHAT_TOOL_DOWNLOAD_PREFIX if from_chat_tool else "message:"
        if (instagram or inline_ticket) and not from_chat_tool:
            prefix = "instagram:"
        seen: set[str] = set()
        connection = self.database.connection_info(destination.business_id) if destination.business_id else None
        if (
            connection
            and strict_business_owner(self.settings, connection["owner_id"])
            and not self.delivery.permitted(destination)
        ):
            return 0, []
        scope, subject = (
            ("group", destination.chat_id)
            if destination.chat_id < 0
            else ("user", connection["owner_id"] if connection else destination.requester_id)
        )
        prefs = self.database.preferences(scope, subject)
        mode = mode or ("album" if prefs["mode"] == "photos" else "video")
        render = RenderOptions(prefs["photo_seconds"], prefs["live_limit"], slideshow=mode not in {"photos", "album"})
        cache_scope = (
            private_scope(self.settings, destination)
            if direct
            else CacheScope.route(destination.chat_id, destination.requester_id, destination.business_id)
        )
        for url in extract_urls(text, entities):
            try:
                link = normalize_url(url)
            except LinkError as error:
                # Unsupported links are ordinary chat content, not download requests.
                if error.key != "SERVICES_LINKS_UNSUPPORTED_SITE":
                    errors.append(str(error))
                continue
            if link.cache_key not in seen:
                seen.add(link.cache_key)
                route = prefix
                if (
                    (apify_fallback or inline_ticket)
                    and not from_chat_tool
                    and mode != "audio"
                    and accepts_fallback(link.url)
                ):
                    route = FALLBACK_PREFIX
                request_key = (
                    f"{route}{destination.business_id}:{destination.chat_id}:{destination.message_id}:{link.cache_key}"
                )
                requests.append(
                    (
                        request_key,
                        link.url,
                        cache_scope.media_key(render.cache_key(link.cache_key, platform=link.platform)),
                    )
                )
        if not self.accepting:
            return 0, [T.text("SERVICES_APPLICATION_RESTARTING")]
        event = ""
        if connection and destination.sent_at:
            # The two Business accounts have different message IDs. Match the
            # sender, Telegram timestamp and payload; store only a digest.
            event = hashlib.sha256(
                json.dumps(
                    [destination.requester_id, destination.sent_at, text, [url for _, url, _ in requests]],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        count = (
            self.database.enqueue(
                requests,
                destination,
                mode,
                self.settings.queue_capacity,
                render,
                business_event=event,
                inline_ticket=inline_ticket,
                user_capacity=self.settings.queue_user_capacity,
            )
            if requests
            else 0
        )
        if count:
            self.queue.wake()
        if requests:
            logger.info(
                "download_submit business=%s links=%s queued=%s suppressed=%s",
                bool(destination.business_id),
                len(requests),
                count,
                len(requests) - count,
            )
        return count, list(dict.fromkeys(errors))
