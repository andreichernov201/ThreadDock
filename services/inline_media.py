"""Render cached Telegram files as inline results and message edits."""

import hashlib

from aiogram.types import (
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultCachedDocument,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    InputRichBlockAudio,
    InputRichBlockDocument,
    InputRichBlockPhoto,
    InputRichBlockSlideshow,
    InputRichBlockVideo,
    InputRichMessage,
    InputRichMessageContent,
    RichBlockCaption,
)

from core import texts as T
from core.models import Asset, DeliveryMode, MediaBundle
from services.comments import comment_caption

InlineResult = (
    InlineQueryResultCachedVideo
    | InlineQueryResultCachedPhoto
    | InlineQueryResultCachedAudio
    | InlineQueryResultCachedDocument
    | InlineQueryResultArticle
)

MODE_TITLE = {
    "video": "INLINE_SEND_MEDIA",
    "album": "INLINE_SEND_ALBUM",
    "photos": "INLINE_SEND_PHOTOS",
    "audio": "INLINE_SEND_AUDIO",
}
MEDIA_TITLE = {
    "video": "INLINE_SEND_VIDEO",
    "photo": "INLINE_SEND_PHOTO",
    "document": "INLINE_SEND_DOCUMENT",
}


def inline_result(key: str, bundle: MediaBundle, mode: DeliveryMode, files: list[tuple[Asset, str]]) -> InlineResult:
    identifier = key if mode == "video" else hashlib.sha256(f"{key}:{mode}".encode()).hexdigest()
    caption = comment_caption(bundle.comment) if bundle.comment and mode != "audio" else None
    if len(files) > 1:
        rich = _rich_album(files, caption)
        return InlineQueryResultArticle(
            id=identifier,
            title=T.text(MODE_TITLE["photos" if mode == "photos" else "album"]),
            input_message_content=InputRichMessageContent(rich_message=rich),
        )
    asset, file_id = files[0]
    options = {"id": identifier, "caption": caption, "parse_mode": None}
    if asset.kind == "audio":
        return InlineQueryResultCachedAudio(audio_file_id=file_id, **options)
    title = T.text(MEDIA_TITLE[asset.kind])
    if asset.kind == "video":
        return InlineQueryResultCachedVideo(video_file_id=file_id, title=title, **options)
    if asset.kind == "photo":
        return InlineQueryResultCachedPhoto(photo_file_id=file_id, title=title, **options)
    return InlineQueryResultCachedDocument(document_file_id=file_id, title=title, **options)


def _rich_album(files: list[tuple[Asset, str]], caption: str | None) -> InputRichMessage:
    blocks = []
    for asset, file_id in files:
        if asset.kind == "photo":
            blocks.append(InputRichBlockPhoto(photo=InputMediaPhoto(media=file_id)))
        elif asset.kind == "video":
            blocks.append(InputRichBlockVideo(video=InputMediaVideo(media=file_id, supports_streaming=True)))
        elif asset.kind == "audio":
            blocks.append(InputRichBlockAudio(audio=InputMediaAudio(media=file_id)))
        else:
            blocks.append(InputRichBlockDocument(document=InputMediaDocument(media=file_id)))
    if all(asset.kind in {"photo", "video"} for asset, _ in files):
        groups = [blocks[index : index + 10] for index in range(0, len(blocks), 10)]
        blocks = [InputRichBlockSlideshow(blocks=group) if len(group) > 1 else group[0] for group in groups]
    if caption:
        blocks[0] = blocks[0].model_copy(update={"caption": RichBlockCaption(text=caption)})
    return InputRichMessage(blocks=blocks, skip_entity_detection=True)


def edit_media(
    result: InlineResult,
) -> InputRichMessage | InputMediaVideo | InputMediaPhoto | InputMediaAudio | InputMediaDocument:
    if isinstance(result, InlineQueryResultArticle):
        return result.input_message_content.rich_message
    options = {"caption": result.caption, "parse_mode": None}
    if isinstance(result, InlineQueryResultCachedVideo):
        return InputMediaVideo(media=result.video_file_id, supports_streaming=True, **options)
    if isinstance(result, InlineQueryResultCachedPhoto):
        return InputMediaPhoto(media=result.photo_file_id, **options)
    if isinstance(result, InlineQueryResultCachedAudio):
        return InputMediaAudio(media=result.audio_file_id, **options)
    return InputMediaDocument(media=result.document_file_id, **options)
