from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    Message,
)

from core import texts as T
from services.application import Application
from services.inline_video import inline_link, pending_result_id, video_link
from services.links import extract_urls

router = Router()
HELP_START_PARAMETER = "inline_help"


@router.guest_message(F.guest_query_id, F.text)
async def handle_guest_video(message: Message, app: Application) -> None:
    if not app.accepting or not message.from_user or message.from_user.is_bot or message.sender_business_bot:
        return
    urls = extract_urls(message.text or "", message.entities or ())
    if not urls:
        return
    link = video_link(urls[0]) if len(urls) == 1 else None
    await app.inline_videos.submit_guest(message.guest_query_id, message.from_user.id, link)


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
    render = app.inline_videos.render(query.from_user.id)
    result = app.inline_videos.result(link, render)
    if result:
        await query.answer([result], cache_time=0, is_personal=True)
        return
    if app.settings.inline_cache_chat_id:
        public_url = app.archive.config.public_url
        pending = InlineQueryResultArticle(
            id=pending_result_id(link),
            title=T.text("INLINE_SEND_VIDEO"),
            thumbnail_url=f"{public_url}/assets/inline-video.png" if public_url else None,
            thumbnail_width=128 if public_url else None,
            thumbnail_height=128 if public_url else None,
            input_message_content=InputTextMessageContent(message_text=T.text("INLINE_LOADING")),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=T.text("INLINE_STATUS"), callback_data="inline:video:status")]
                ]
            ),
        )
        await query.answer([pending], cache_time=0, is_personal=True)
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
    if link and choice.result_id == pending_result_id(link):
        await app.inline_videos.submit_inline(choice.inline_message_id, choice.from_user.id, link)


@router.callback_query(F.inline_message_id, F.data == "inline:video:status")
async def show_inline_status(query: CallbackQuery) -> None:
    await query.answer()


@router.message(CommandStart(deep_link=True, magic=F.args == HELP_START_PARAMETER), F.chat.type == "private")
async def start_inline_help(message: Message) -> None:
    await message.answer(
        T.text("INLINE_HELP").format(open_bot=T.text("INLINE_OPEN_BOT"), return_to_chat=T.text("INLINE_RETURN")),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=T.text("INLINE_HELP_TRY"), switch_inline_query="")]]
        ),
    )


@router.message(CommandStart(deep_link=True, magic=F.args.startswith("iv_")), F.chat.type == "private")
async def start_inline(message: Message, command: CommandObject, app: Application) -> None:
    if not message.from_user or not command.args:
        return
    raw = app.inline_videos.consume(message.from_user.id, command.args)
    link = inline_link(raw or "")
    if not link:
        await message.answer(T.text("INLINE_EXPIRED"))
        return
    destination = await app.destination(message)
    if destination is None:
        return
    _, errors = app.submit(destination, link.url, force_video=True)
    if errors:
        await message.answer("\n".join(errors))
        return
    await message.answer(
        T.text("INLINE_QUEUED"),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=T.text("INLINE_RETURN"), switch_inline_query=raw)]]
        ),
    )
