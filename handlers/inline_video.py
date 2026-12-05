from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InlineQuery, InlineQueryResultsButton, Message

from core import texts as T
from services.application import Application
from services.inline_video import inline_link

router = Router()
HELP_START_PARAMETER = "inline_help"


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
            button=InlineQueryResultsButton(text=T.INLINE_HELP_BUTTON, start_parameter=HELP_START_PARAMETER),
        )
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


@router.message(CommandStart(deep_link=True, magic=F.args == HELP_START_PARAMETER), F.chat.type == "private")
async def start_inline_help(message: Message) -> None:
    await message.answer(T.INLINE_HELP)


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
