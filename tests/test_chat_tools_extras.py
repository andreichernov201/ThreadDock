import asyncio
import shutil
import sqlite3
import time
import unittest
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from importlib.util import find_spec
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerInlineQuery,
    GetFile,
    GetUserProfilePhotos,
    SendDocument,
    SendMessage,
    SendSticker,
    SendVoice,
)
from aiogram.types import File, Message, Update

from handlers import chat_tools, inline_video
from services.application import Application
from services.chat_tools.extra_wire import ExtraResult
from services.chat_tools.models import ChatScope
from services.telegram_setup import localize_update
from storage.chat_sounds import Sound, SoundLibrary
from tests.support import DatabaseFixture

_OWNER, _OTHER, _PEER = 10, 20, 100


def _user(identifier):
    return {"id": identifier, "first_name": "Test", "is_bot": False, "language_code": "en"}


class ExtrasEntryTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot(self.settings.token)
        self.addAsyncCleanup(self.bot.session.close)
        settings = replace(self.settings, chat_tools_enabled=True, chat_tools_owner_ids=frozenset({_OWNER, _OTHER}))
        self.app = Application(settings, self.database, self.bot, None)
        self.addAsyncCleanup(self.app.chat_tools.close)
        self.extra = self.app.chat_tools.extras
        self.dispatcher = Dispatcher(app=self.app)
        self.dispatcher.update.outer_middleware(localize_update)
        self.dispatcher.include_routers(deepcopy(chat_tools.router), deepcopy(inline_video.router))
        self.now = int(time.time()) + 1  # Telegram update comes after this worker booted.
        self.database.save_connection("business", _OWNER, True, True)
        self.database.touch_business_chat("business", _PEER, self.now)
        self.calls = []
        self.work = []
        self.update_number = 0
        self.ocr_result = "I found <plain text> and https://example.invalid/fixture"
        self.enterContext(patch.object(Bot, "__call__", autospec=True, side_effect=self._telegram))
        self.enterContext(patch.object(Bot, "download_file", autospec=True, side_effect=self._download))
        self.enterContext(patch.object(self.extra.remote, "extra", side_effect=self._worker))

    async def _telegram(self, bot, method, request_timeout=None):
        self.calls.append(method)
        if isinstance(method, GetUserProfilePhotos):
            raise TelegramBadRequest(method=method, message="Synthetic photo unavailable")
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id="fixture", file_size=3, file_path="fixture")
        if isinstance(method, AnswerInlineQuery):
            return True
        if isinstance(method, SendVoice):
            voice = {"file_id": "new-private-voice", "file_unique_id": "fixed-voice", "duration": 3}
        else:
            voice = None
        if not isinstance(method, (SendDocument, SendMessage, SendSticker, SendVoice)):
            raise AssertionError(type(method).__name__)
        return Message(
            message_id=500 + len(self.calls), chat={"id": method.chat_id, "type": "private"}, date=self.now, voice=voice
        )

    @staticmethod
    async def _download(bot, path, destination, **kwargs):
        if path != "fixture":
            raise AssertionError("Unexpected Bot API file path")
        destination.write(b"ABC")

    async def _worker(self, operation, directory, source=None):
        self.work.append((operation, source.read_bytes() if source else None, directory))
        if operation.operation == "ocr":
            return ExtraResult(text=self.ocr_result)
        output = operation.path(directory)
        output.write_bytes(
            {".webp": b"RIFF1234WEBP", ".webm": b"\x1aE\xdf\xa3fixture", ".ogg": b"OggSfixture"}[output.suffix]
        )
        return ExtraResult(path=output, size=output.stat().st_size)

    def _message(self, identifier, **fields):
        return {
            "from": _user(identifier),
            "chat": {"id": _PEER, "type": "private"},
            "date": self.now,
            "business_connection_id": "business",
            **fields,
        }

    async def _business(self, command, *, source=None, sender=_OWNER):
        self.update_number += 1
        await self.dispatcher.feed_update(
            self.bot,
            Update.model_validate(
                {
                    "update_id": self.update_number,
                    "business_message": self._message(
                        sender,
                        message_id=self.update_number + 10,
                        text=command,
                        reply_to_message=source,
                    ),
                }
            ),
        )
        async with asyncio.timeout(4):
            while any(self.app.chat_tools.jobs.counts(ChatScope(_OWNER, _PEER, "business"))):
                await asyncio.sleep(0.01)

    async def _inline(self, owner, text, *, offset=""):
        self.update_number += 1
        await self.dispatcher.feed_update(
            self.bot,
            Update.model_validate(
                {
                    "update_id": self.update_number,
                    "inline_query": {"id": "fixture", "from": _user(owner), "query": text, "offset": offset},
                }
            ),
        )
        answer = self.calls[-1]
        self.assertIsInstance(answer, AnswerInlineQuery)
        self.assertTrue(answer.is_personal)
        self.assertEqual(answer.cache_time, 0)
        return answer

    async def test_real_business_route_quote_when_avatar_is_unavailable(self):
        await self._business(".q", source=self._message(_PEER, message_id=1, text="Обычная цитата"))
        self.assertIsInstance(self.calls[0], GetUserProfilePhotos)
        self.assertEqual(self.calls[0].user_id, _PEER)
        self.assertIsInstance(self.calls[1], SendSticker)
        self.assertEqual(self.calls[1].business_connection_id, "business")
        self.assertEqual(self.calls[1].chat_id, _PEER)
        request, source, directory = self.work[0]
        self.assertEqual((request.operation, request.text, request.author), ("quote", "Обычная цитата", "Test"))
        self.assertIsNone(source)
        self.assertFalse(directory.exists())
        self.assertIsNone(self.app.archive.repository.owner(_OWNER))

    async def test_ocr_plain_text_without_url_preview_and_large_result_as_file(self):
        photo = self._message(
            _PEER, message_id=1, photo=[{"file_id": "image", "file_unique_id": "test", "width": 400, "height": 300}]
        )
        await self._business(".ocr en", source=photo)
        self.assertIsInstance(self.calls[-1], SendMessage)
        self.assertEqual(self.calls[-1].text, "Recognized text:\n" + self.ocr_result)
        self.assertIsNone(self.calls[-1].parse_mode)
        self.assertTrue(self.calls[-1].link_preview_options.is_disabled)
        self.ocr_result = "Т" * 5000
        await self._business(".ocr ru", source=photo)
        self.assertIsInstance(self.calls[-1], SendDocument)
        self.assertEqual(self.calls[-1].document.filename, "ocr.txt")
        self.assertEqual(self.calls[-1].document.data.decode(), self.ocr_result)
        self.assertEqual([x[0].language for x in self.work], ["en", "ru"])
        self.assertTrue(all(not path.exists() for _, _, path in self.work))

    async def test_protected_ephemeral_wrong_peer_and_foreign_owner_never_get_file(self):
        photo = {"file_id": "private-reference", "file_unique_id": "test", "width": 400, "height": 300}
        for fields in (
            {"has_protected_content": True},
            {"is_view_once": True},
            {"chat": {"id": _PEER + 1, "type": "private"}},
            {"business_connection_id": "other"},
        ):
            await self._business(".ocr", source=self._message(_PEER, message_id=1, photo=[photo], **fields))
        await self._business(".ocr", sender=_PEER, source=self._message(_PEER, message_id=1, photo=[photo]))
        self.assertFalse(self.work)
        self.assertFalse(
            any(isinstance(method, (GetFile, GetUserProfilePhotos, SendDocument)) for method in self.calls)
        )

    async def test_tts_and_sticker_use_command_and_normal_telegram_routes(self):
        await self._business(".tts ru: Обычный текст")
        self.assertIsInstance(self.calls[-1], SendVoice)
        self.assertEqual(self.calls[-1].business_connection_id, "business")
        video = self._message(
            _PEER,
            message_id=1,
            video={"file_id": "test", "file_unique_id": "v", "width": 512, "height": 512, "duration": 4},
        )
        await self._business(".sticker", source=video)
        self.assertIsInstance(self.calls[-1], SendSticker)
        self.assertEqual(self.work[0][0].language, "ru")
        self.assertEqual(self.work[0][0].text, "Обычный текст")
        self.assertEqual(self.work[1][0].operation, "sticker_video")

    async def test_sound_collection_is_opt_in_private_and_delete_is_owner_scoped(self):
        voice = {"file_id": "input-voice", "file_unique_id": "fixture", "duration": 4}
        self.assertIsNone(self.extra.sounds)  # legacy database never enables durable sound storage
        await self._business(".sound Title", source=self._message(_OWNER, message_id=1, voice=voice))
        self.assertFalse(self.work)
        # Only the test substitutes a temporary store; production requires SQLCipher.
        self.extra.sounds = SoundLibrary(self.database.connection, self.bot.id)
        await self._business(".sound delete not-an-id", source=self._message(_OWNER, message_id=1, voice=voice))
        self.assertIn("clip ID", self.calls[-1].text)
        self.assertFalse(self.work)
        await self._business(".sound Title", source=self._message(_PEER, message_id=1, voice=voice))
        self.assertFalse(self.work)
        await self._business(".sound Тестовый звук", source=self._message(_OWNER, message_id=2, voice=voice))
        sends = [method for method in self.calls if isinstance(method, SendVoice)]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].chat_id, _OWNER)
        self.assertIsNone(sends[0].business_connection_id)
        own = await self._inline(_OWNER, "sounds ЗВУК")
        other = await self._inline(_OTHER, "sounds")
        self.assertEqual([item.voice_file_id for item in own.results], ["new-private-voice"])
        self.assertEqual(other.results, [])
        self.assertTrue((await self._inline(_OWNER, "soundscape")).button.start_parameter.startswith("inline_help"))
        entry = self.extra.sounds.search(_OWNER)[0]
        self.assertFalse(self.extra.sounds.delete(_OTHER, entry.id))
        await self._business(".sound delete " + entry.id)
        self.assertEqual((await self._inline(_OWNER, "sounds")).results, [])
        self.assertEqual(len([method for method in self.calls if isinstance(method, SendVoice)]), 1)

    async def test_sound_pages_keep_owner_and_bot_scope(self):
        self.extra.sounds = SoundLibrary(self.database.connection, self.bot.id)
        for number in range(45):
            self.assertTrue(self.extra.sounds.save(_OWNER, Sound(f"{number:020x}", "Fixture", f"own-{number}")))
        self.assertTrue(self.extra.sounds.save(_OTHER, Sound("a" * 20, "Fixture", "other-owner")))
        other_bot = SoundLibrary(self.database.connection, self.bot.id + 1)
        self.assertTrue(other_bot.save(_OWNER, Sound("b" * 20, "Fixture", "other-bot")))
        first = await self._inline(_OWNER, "sounds fixture")
        second = await self._inline(_OWNER, "sounds fixture", offset=first.next_offset)
        last = await self._inline(_OWNER, "sounds fixture", offset=second.next_offset)
        self.assertEqual([len(answer.results) for answer in (first, second, last)], [20, 20, 5])
        self.assertEqual([answer.next_offset for answer in (first, second, last)], ["20", "40", ""])
        found = [result.voice_file_id for answer in (first, second, last) for result in answer.results]
        self.assertEqual(found, [f"own-{number}" for number in reversed(range(45))])
        self.assertEqual((await self._inline(_OTHER, "sounds fixture", offset="20")).results, [])
        for bad in ("invalid", "１", "15", "2000", "-20"):
            answer = await self._inline(_OWNER, "sounds fixture", offset=bad)
            self.assertEqual((answer.results, answer.next_offset), ([], ""))


class SoundLibraryTests(unittest.TestCase):
    def test_limit_two_owners_two_bot_identities_and_lazy_schema(self):
        with closing(sqlite3.connect(":memory:")) as db:
            store = SoundLibrary(db, 100)
            self.assertEqual(store.search(1), ())
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_tool_sounds'").fetchone())
            for i in range(50):
                self.assertTrue(store.save(1, Sound(f"{i:020x}", f"Звук {i}", f"id-{i}")))
            self.assertFalse(store.has_space(1))
            self.assertFalse(store.save(1, Sound("a" * 20, "overflow", "none")))
            self.assertTrue(store.save(2, Sound("a" * 20, "Другой звук", "other")))
            self.assertEqual([item.file_id for item in store.search(2, "ЗВУК")], ["other"])
            self.assertEqual(SoundLibrary(db, 101).search(2), ())
            self.assertFalse(store.delete(1, "a" * 20))
            self.assertTrue(store.delete(2, "a" * 20))

    @unittest.skipUnless(find_spec("sqlcipher3"), "requires locked SQLCipher runtime")
    def test_protected_database_copy_restores_only_owner_metadata(self):
        import tempfile
        from pathlib import Path

        import sqlcipher3

        from storage.cipher import SqlCipher

        with tempfile.TemporaryDirectory() as temporary:
            source, copy = (Path(temporary) / name for name in ("source", "backup-copy"))
            key = SqlCipher(bytes(range(32)))  # synthetic fixture key only
            with closing(sqlcipher3.connect(source)) as db:
                db.set_key(key.key.hex())
                db.executescript("CREATE TABLE state (key TEXT, value TEXT); CREATE TABLE jobs (id INTEGER);")
                self.assertTrue(
                    SoundLibrary(db, 100).save(1, Sound("1" * 20, "private-title-fixture", "private-id-fixture"))
                )
                self.assertTrue(
                    SoundLibrary(db, 100).save(2, Sound("2" * 20, "another-title-fixture", "another-id-fixture"))
                )
            shutil.copyfile(source, copy)  # stopped database pages that go into the protected backup
            data = copy.read_bytes()
            self.assertNotIn(b"private-title-fixture", data)
            self.assertNotIn(b"private-id-fixture", data)
            with closing(key.open_existing(copy)) as restored:
                store = SoundLibrary(restored, 100)
                self.assertEqual([item.file_id for item in store.search(1)], ["private-id-fixture"])
                self.assertEqual([item.file_id for item in store.search(2)], ["another-id-fixture"])
                self.assertEqual(store.search(3), ())
                self.assertFalse(store.delete(1, "2" * 20))
