"""Translate new Telegram messages into optional Chat Tools requests."""

from aiogram import Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.types import Message

from services.application import Application

router = Router()


@router.message()
@router.business_message()
async def handle_chat_tools(message: Message, app: Application):
    tools = getattr(app, "chat_tools", None)
    if tools is None or not tools.handle(message):
        return UNHANDLED
