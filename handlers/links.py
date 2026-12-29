import logging

from aiogram import F, Router
from aiogram.types import Message

from core.errors import MediaError
from core.messages import has_media
from services.apify_requests import apify_link
from services.application import Application
from services.links import extract_urls

router = Router()
logger = logging.getLogger(__name__)


@router.message(F.text | F.caption)
@router.business_message()
async def handle_links(message: Message, app: Application) -> None:
    destination = await app.destination(message)
    if destination is None:
        return
    if has_media(message):
        logger.info(
            "download_skip reason=existing_media business=%s forwarded=%s",
            bool(destination.business_id),
            bool(message.forward_origin),
        )
        return
    text = message.text or message.caption or ""
    if text.startswith("/"):
        return
    entities = message.entities if message.text else message.caption_entities
    eligible = bool(
        getattr(app.settings, "apify_enabled", False)
        and not message.has_protected_content
        and not message.forward_origin
        and any(apify_link(url) for url in extract_urls(text, entities or ()))
    )
    try:
        _, errors = app.submit(
            destination,
            text,
            entities or (),
            direct=message.chat.type == "private",
            **({"instagram": True} if eligible else {}),
        )
    except MediaError as error:
        await app.delivery.text(destination, str(error))
        return
    # No acknowledgements or unsupported-site chatter in groups and managed chats.
    if message.chat.type == "private" and not destination.business_id:
        if errors:
            await app.delivery.text(destination, "\n".join(errors))
