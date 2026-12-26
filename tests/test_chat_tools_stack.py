"""One Telegram-shaped command through the actual dispatcher, IPC and FFmpeg."""

import asyncio
import time
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.methods import GetFile, SendVideo, SendVideoNote
from aiogram.types import File, Message, Update

from handlers import archive, chat_tools, links
from services.application import Application
from services.chat_tools.models import ChatScope
from services.media_wire import OFFLINE_CHAT
from services.telegram_setup import localize_update
from tests.support import DatabaseFixture
from tests.test_chat_media import FFMPEG, FFPROBE, _clip, _MemoryWriter
from tests.test_chat_tools import TelegramFixture
from worker.server import Server
from worker.settings import WorkerSettings

OWNER, CHAT, CONNECTION = 10, 110, "biz-10"


class FixtureTelegram(TelegramFixture):
    def __init__(self):
        super().__init__()
        self.files = {}
        self.outputs = []

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetFile):
            data = self.files[method.file_id]
            return File(
                file_id=method.file_id, file_unique_id=method.file_id, file_path=method.file_id, file_size=len(data)
            )
        if not isinstance(method, (SendVideoNote, SendVideo)):
            return await super().make_request(bot, method, timeout)
        key = f"result-{len(self.outputs)}"
        upload = method.video_note if isinstance(method, SendVideoNote) else method.video
        data = Path(upload.path).read_bytes()
        self.files[key] = data
        attachment = {"file_id": key, "file_unique_id": key, "duration": method.duration}
        if isinstance(method, SendVideoNote):
            media = {"video_note": {**attachment, "length": method.length}}
        else:
            media = {"video": {**attachment, "width": method.width, "height": method.height}}
        message = Message(
            message_id=900 + len(self.outputs),
            chat={"id": method.chat_id, "type": "private"},
            date=self.seconds,
            business_connection_id=method.business_connection_id,
            from_user=self.user(OWNER),
            sender_business_bot=self.user(bot.id, is_bot=True),
            **media,
        )
        self.outputs.append((method, message))
        return message


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg integration tools not installed")
class ChatToolsStackTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_round_then_video_from_same_chat_uses_real_worker_and_telegram_method_shapes(self):
        clip = self.root / "fixture.mp4"
        await asyncio.to_thread(_clip, clip, "testsrc2=size=128x96:rate=15", 2)
        telegram = FixtureTelegram()
        telegram.files["original"] = clip.read_bytes()
        bot = Bot(self.settings.token, session=telegram)
        self.addAsyncCleanup(bot.session.close)
        settings = replace(
            self.settings,
            chat_tools_enabled=True,
            chat_tools_owner_ids=frozenset({OWNER}),
            chat_tools_socket="/run/chat-tools/stack.sock",
        )
        app = Application(settings, self.database, bot, None)
        self.addAsyncCleanup(app.chat_tools.close)
        now = int(time.time()) + 1
        self.database.save_connection(CONNECTION, OWNER, True, True)
        app.archive.repository.save_connection(CONNECTION, OWNER, True, {"can_reply": True}, connected_at=now)
        self.database.touch_business_chat(CONNECTION, CHAT, now)
        dispatcher = Dispatcher(app=app)
        dispatcher.update.outer_middleware(localize_update)
        dispatcher.include_routers(deepcopy(archive.router), deepcopy(chat_tools.router), deepcopy(links.router))
        worker = Server(WorkerSettings(profile=OFFLINE_CHAT, request_timeout=30))
        self.addAsyncCleanup(worker.shutdown)

        connections = []
        tasks = set()

        async def ipc(socket, *args, **kwargs):
            connections.append(socket)
            client, server = asyncio.StreamReader(), asyncio.StreamReader()
            task = asyncio.create_task(worker.handle(server, _MemoryWriter(client)))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            return client, _MemoryWriter(server)

        async def file(_bot, path, destination, **kwargs):
            destination.write(telegram.files[path])

        async def command(identifier, name, source):
            message = Message(
                message_id=identifier,
                date=now,
                chat={"id": CHAT, "type": "private"},
                from_user=telegram.user(OWNER),
                business_connection_id=CONNECTION,
                text=name,
                reply_to_message=source,
            )
            await dispatcher.feed_update(bot, Update(update_id=identifier, business_message=message))
            async with asyncio.timeout(30):
                while any(app.chat_tools.jobs.counts(ChatScope(OWNER, CHAT, CONNECTION))):
                    await asyncio.sleep(0.01)
            self.assertFalse(telegram.calls, "Unexpected error or fallback message")
            return telegram.outputs[-1]

        original = Message(
            message_id=77,
            chat={"id": CHAT, "type": "private"},
            date=now,
            from_user=telegram.user(CHAT),
            video={"file_id": "original", "file_unique_id": "original", "width": 128, "height": 96, "duration": 2},
        )
        with (
            patch("services.media_ipc.asyncio.open_unix_connection", new=ipc, create=True),
            patch.object(Bot, "download_file", autospec=True, side_effect=file),
        ):
            circular, circle = await command(81, ".round", original)
            normal, video = await command(82, ".video", circle)
            await asyncio.gather(*tasks)
        self.assertIsInstance(circular, SendVideoNote)
        self.assertIsInstance(normal, SendVideo)
        self.assertEqual((circular.chat_id, normal.chat_id), (CHAT, CHAT))
        self.assertEqual((circular.business_connection_id, normal.business_connection_id), (CONNECTION, CONNECTION))
        self.assertEqual((circle.video_note.length, video.video.width, video.video.height), (96, 96, 96))
        self.assertEqual((circular.reply_parameters.message_id, normal.reply_parameters.message_id), (81, 82))
        self.assertEqual(connections, [settings.chat_tools_socket, settings.chat_tools_socket])
        self.assertEqual(self.database.connection.execute("SELECT COUNT(*) FROM archive_messages").fetchone()[0], 0)
