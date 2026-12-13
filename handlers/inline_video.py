from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputRichMessageContent,
    InputTextMessageContent,
    Message,
)

from core import texts as T
from core.errors import InvalidInlineTicket, QueueFull
from core.models import DeliveryMode
from services.application import Application
from services.inline_media import MODE_TITLE
from services.inline_video import INLINE_MODES, inline_link, pending_result_id, video_link
from services.links import VideoLink, extract_urls

router = Router()
HELP_START_PARAMETER = "inline_help"


def pending_result(link: VideoLink, mode: DeliveryMode, public_url: str) -> InlineQueryResultArticle:
    thumbnail = public_url and mode == "video"
    return InlineQueryResultArticle(
        id=pending_result_id(link, mode),
        title=T.text(MODE_TITLE[mode]),
        thumbnail_url=f"{public_url}/assets/inline-video.png" if thumbnail else None,
        thumbnail_width=128 if thumbnail else None,
        thumbnail_height=128 if thumbnail else None,
        input_message_content=InputTextMessageContent(message_text=T.text("INLINE_LOADING")),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=T.text("INLINE_STATUS"), callback_data="inline:video:status")]]
        ),
    )


@router.guest_message(F.guest_query_id, F.text)
async def handle_guest_video(message: Message, app: Application) -> None:
    if not app.accepting or not message.from_user or message.from_user.is_bot or message.sender_business_bot:
        return
    urls = extract_urls(message.text or "", message.entities or ())
    if not urls:
        return
    link = video_link(urls[0]) if len(urls) == 1 else None
    await app.inline_videos.submit_guest(
        message.guest_query_id,
        message.from_user.id,
        link,
        language=T.normalize_language(message.from_user.language_code),
    )


@router.inline_query()
async def handle_inline(query: InlineQuery, app: Application) -> None:
    if not app.accepting:
        await query.answer([], cache_time=0, is_personal=True)
        return
    link = inline_link(query.query)
    if link is None:
        await query.answer(
            [],
            cache_time=0,
            is_personal=True,
            button=InlineQueryResultsButton(text=T.text("INLINE_HELP_BUTTON"), start_parameter=HELP_START_PARAMETER),
        )
        return
    videos = app.inline_videos
    context = videos.context(query.from_user.id)
    can_upload = bool(app.settings.inline_cache_chat_id)
    options = []
    for mode in videos.modes(link, context):
        if result := videos.result(link, context, mode):
            options.append((mode, result))
        elif can_upload:
            options.append((mode, pending_result(link, mode, app.archive.config.public_url)))
    if options:
        try:
            await query.answer([result for _, result in options], cache_time=0, is_personal=True)
        except TelegramBadRequest:
            if not any(isinstance(result.input_message_content, InputRichMessageContent) for _, result in options):
                raise
            results = []
            for mode, result in options:
                if not isinstance(result.input_message_content, InputRichMessageContent):
                    results.append(result)
                elif can_upload:
                    results.append(pending_result(link, mode, app.archive.config.public_url))
            if results:
                await query.answer(results, cache_time=0, is_personal=True)
                return
        else:
            return
    token = app.inline_videos.ticket(query.from_user.id, query.query.strip())
    await query.answer(
        [],
        cache_time=0,
        is_personal=True,
        button=InlineQueryResultsButton(text=T.text("INLINE_OPEN_BOT"), start_parameter=token),
    )


@router.chosen_inline_result(F.inline_message_id, F.result_id.startswith("pending_"))
async def handle_inline_choice(choice: ChosenInlineResult, app: Application) -> None:
    if not app.accepting or not app.settings.inline_cache_chat_id:
        return
    link = inline_link(choice.query)
    if link:
        for mode in INLINE_MODES:
            if choice.result_id == pending_result_id(link, mode):
                await app.inline_videos.submit_inline(
                    choice.inline_message_id,
                    choice.from_user.id,
                    link,
                    mode,
                    language=T.normalize_language(choice.from_user.language_code),
                )
                return


@router.callback_query(F.inline_message_id, F.data == "inline:video:status")
async def show_inline_status(query: CallbackQuery) -> None:
    await query.answer()


@router.message(CommandStart(deep_link=True, magic=F.args == HELP_START_PARAMETER), F.chat.type == "private")
async def start_inline_help(message: Message) -> None:
    await message.answer(T.text("INLINE_HELP"))


@router.message(CommandStart(deep_link=True, magic=F.args.startswith("iv_")), F.chat.type == "private")
async def start_inline(message: Message, command: CommandObject, app: Application) -> None:
    if not message.from_user or not command.args:
        return
    destination = await app.destination(message)
    if destination is None:
        return
    # Resolve the URL for parsing. SQLite revalidates and redeems the ticket
    # in the same transaction as admission, including after a restart.
    ticket = app.inline_videos.lookup_ticket(message.from_user.id, command.args)
    if ticket is None:
        await message.answer(T.text("INLINE_EXPIRED"))
        return
    raw, mode = ticket
    link = inline_link(raw)
    if not link:
        await message.answer(T.text("INLINE_EXPIRED"))
        return
    try:
        _, errors = app.submit(destination, link.url, mode=mode, inline_ticket=command.args)
    except (QueueFull, InvalidInlineTicket) as error:
        await message.answer(str(error))
        return
    if errors:
        await message.answer("\n".join(errors))
        return
    app.inline_videos.forget_ticket(command.args)
    await message.answer(
        T.text("INLINE_QUEUED"),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=T.text("INLINE_RETURN"), switch_inline_query=raw)]]
        ),
    )
