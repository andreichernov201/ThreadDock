"""Start the actual polling loop twice against a fake Telegram getUpdates transport."""

import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import GetMe, GetUpdates, GetWebhookInfo
from aiogram.types import Update, User

import main
from archive.intake import ArchiveCaptureInterrupted


class BusinessPollingTests(unittest.IsolatedAsyncioTestCase):
    async def test_uncommitted_update_is_not_acknowledged_and_replays_once(self):
        token = "9:fixture"
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        saved = self.enterContext(closing(sqlite3.connect(":memory:")))
        saved.execute("CREATE TABLE fixture(id INTEGER PRIMARY KEY)")
        payload = Update.model_validate(
            {
                "update_id": 77,
                "business_message": {
                    "message_id": 15,
                    "date": 100000,
                    "business_connection_id": "fixture",
                    "chat": {"id": 44, "type": "private"},
                    "from": {"id": 44, "is_bot": False, "first_name": "Fixture"},
                    "text": "test",
                },
            }
        )
        offsets, deliveries, dispatchers = [], [], []
        acknowledged = asyncio.Event()

        class Telegram(Bot):
            async def __call__(self, request, **kwargs):
                if isinstance(request, GetMe):
                    return User(id=9, is_bot=True, first_name="Fixture", username="test_bot")
                if isinstance(request, GetWebhookInfo):
                    return SimpleNamespace(url="")
                if not isinstance(request, GetUpdates):
                    raise AssertionError(type(request).__name__)
                offsets.append(request.offset)
                if request.offset is None or request.offset <= payload.update_id:
                    return [payload]
                acknowledged.set()
                await asyncio.Future()

        class TestDispatcher(Dispatcher):
            def include_routers(self, *routers):
                @self.business_message()
                async def handle(_, event_update):
                    deliveries.append(event_update.update_id)
                    if len(deliveries) == 1:
                        raise ArchiveCaptureInterrupted("Temporary fixture write failure")
                    with saved:
                        saved.execute("INSERT INTO fixture VALUES(?)", (event_update.update_id,))

            async def start_polling(self, *args, **kwargs):
                # Test loop does not install process signal handlers.
                return await super().start_polling(*args, handle_signals=False, **kwargs)

        def dispatcher(**kwargs):
            result = TestDispatcher(**kwargs)
            dispatchers.append(result)
            return result

        def app(*args, **kwargs):
            application = Mock(chat_tools=None)
            application.telegram_language.return_value = "en"
            application.archive.config.live_history_transfer = False
            application.archive.task = asyncio.get_running_loop().create_future()
            application.archive.close = AsyncMock()
            application.inline_videos.close = AsyncMock()
            application.queue.tasks = []
            application.queue.close = AsyncMock()
            return application

        settings = SimpleNamespace(
            token=token,
            data_dir=directory,
            media_disk_spool=None,
            network_processes=1,
            compute_processes=1,
            api_base=None,
            expected_bot_username="",
            media_mode="isolated",
            workers=1,
        )
        storage = Mock()
        storage.open_database.return_value.error_types = (sqlite3.Error,)
        for name, value in {
            "load_settings": Mock(return_value=settings),
            "validate_runtime": Mock(return_value=storage),
            "configure_logging": Mock(),
            "InstanceLock": Mock(return_value=nullcontext()),
            "process_limits": Mock(return_value=nullcontext()),
            "Bot": Telegram,
            "Application": app,
            "Dispatcher": dispatcher,
            "configure_telegram": AsyncMock(),
            "start_web_server": AsyncMock(return_value=SimpleNamespace(cleanup=AsyncMock())),
        }.items():
            self.enterContext(patch.object(main, name, value))
        self.enterContext(patch("archive.vault_runtime.VaultRuntime"))
        tasks_before = asyncio.all_tasks()
        with self.assertRaisesRegex(RuntimeError, "before acknowledging"):
            await asyncio.wait_for(main.main(), 10)
        self.assertFalse(asyncio.all_tasks() - tasks_before, "Emergency intake pause leaked a polling task")
        self.assertEqual(offsets, [None])
        self.assertEqual(list(saved.execute("SELECT id FROM fixture")), [])

        replay = asyncio.create_task(main.main())
        try:
            await asyncio.wait_for(acknowledged.wait(), 10)
            await dispatchers[-1].stop_polling()
            await asyncio.wait_for(replay, 10)
        finally:
            replay.cancel()
            await asyncio.gather(replay, return_exceptions=True)
        self.assertEqual(offsets, [None, None, 78])
        self.assertEqual(deliveries, [77, 77])
        self.assertEqual(list(saved.execute("SELECT id FROM fixture")), [(77,)])
