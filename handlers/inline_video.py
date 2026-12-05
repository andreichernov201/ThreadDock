from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InlineQuery, InlineQueryResultsButton, Message

from core import texts as T
from services.application import Application
from services.inline_video import inline_link, video_link
from services.links import extract_urls

router = Router()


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
    link = inline_link(query.query)
    if not link or not app.accepting:
        await query.answer([], cache_time=0, is_personal=True)
        return
    render = app.inline_videos.render(query.from_user.id)
    result = app.inline_videos.result(link, render)
    if result:
        await query.answer([result], cache_time=0, is_personal=True)
        return
    preparing = app.inline_videos.prepare(link, render)
    token = app.inline_videos.ticket(query.from_user.id, query.query.strip())
    await query.answer(
        [],
        cache_time=0,
        is_personal=True,
        button=InlineQueryResultsButton(
            text=T.INLINE_PREPARING if preparing else T.INLINE_OPEN_BOT, start_parameter=token
        ),
    )


@router.message(CommandStart(deep_link=True, magic=F.args.startswith("iv_")), F.chat.type == "private")
async def start_inline(message: Message, command: CommandObject, app: Application) -> None:
    if not message.from_user or not command.args:
        return
    raw = app.inline_videos.consume(message.from_user.id, command.args)
    link = inline_link(raw or "")
    if not link:
        await message.answer(T.INLINE_EXPIRED)
        return
    destination = await app.destination(message)
    if destination is None:
        return
    _, errors = app.submit(destination, link.url, force_video=True)
    if errors:
        await message.answer("\n".join(errors))
        return
    await message.answer(
        T.INLINE_QUEUED,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=T.INLINE_RETURN, switch_inline_query=raw)]]
        ),
    )
