"""Actual FFmpeg and scoped fake Bot API/IPC; no Telegram token or live chat."""

import asyncio
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.types import Chat, File, Message, User, Video

from config import Settings
from core.errors import MediaError
from core.models import Destination
from services import media_wire as wire
from services.chat_tools.conversion import ConversionRequest, Output
from services.chat_tools.conversion_wire import decode_request
from services.chat_tools.media import MediaCommands
from services.chat_tools.media_input import temporary_input
from services.chat_tools.media_processor import ChatMediaProcessor
from services.chat_tools.models import ChatToolError, ChatToolRequest
from worker.server import Server
from worker.settings import WorkerSettings

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
MiB = 1024**2


class _MemoryWriter:
    """Transport seam only; all framing, handshakes, streaming and cancellation are real."""

    def __init__(self, peer: asyncio.StreamReader):
        self.peer = peer
        self.transport = self
        self.closed = False

    def write(self, data: bytes):
        if self.closed:
            raise ConnectionError
        self.peer.feed_data(data)

    async def drain(self):
        await asyncio.sleep(0)

    def is_closing(self):
        return self.closed

    def close(self):
        if not self.closed:
            self.closed = True
            self.peer.feed_eof()

    abort = close


def _clip(target: Path, source: str, duration: float):
    subprocess.run(
        [
            FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            source,
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            str(duration),
            "-c:v",
            "libx264",
            "-threads:v",
            "1",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(target),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=True,
        timeout=30,
    )


class ChatConversionContractTests(unittest.TestCase):
    def test_explicit_types_and_no_free_form_arguments(self):
        self.assertEqual(ConversionRequest.parse("round", "0:05 0:55").end, 55)
        self.assertEqual(ConversionRequest.parse("trim", "1:03.250 1:04").start, 63.25)
        self.assertEqual(ConversionRequest.parse("compress", "12,5 mb").target_bytes, 12_500_000)
        self.assertEqual(ConversionRequest.parse("compress", "high").quality, "high")
        self.assertEqual(ConversionRequest.parse("volume", "150%").factor, 1.5)
        self.assertEqual(ConversionRequest.parse("speed", "0.5x").factor, 0.5)
        self.assertEqual(ConversionRequest.parse("convert", "jpeg").output, Output.JPG)
        for command, args in (
            ("reverse", "-vf negate"),
            ("trim", "5 2"),
            ("round", "5"),
            ("frame", "00:60"),
            ("convert", "dir/jpg"),
            ("compress", "1 k"),
            ("volume", "150"),
            ("speed", "nan"),
        ):
            with self.subTest(command=command, args=args), self.assertRaises(ValueError):
                ConversionRequest.parse(command, args)
        for body in (
            {"name": "compress", "target_bytes": True},
            {"name": "frame", "start": float("inf")},
            {"name": "trim", "start": 2, "end": 1},
            {"name": "reverse", "params": []},
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                decode_request(body)


class _AppFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.settings = SimpleNamespace(
            **(
                asdict(Settings(token="1:fake"))
                | {
                    "chat_tools_socket": str(self.root / "chat.sock"),
                    "max_download_bytes": 4 * MiB,
                    "storage_mode": "sqlcipher",
                    "storage_media_scratch": self.work,
                    "effective_media_min_free_bytes": 1024**2,
                }
            )
        )
        self.blob = b"synthetic"
        self.bot = SimpleNamespace(
            get_file=AsyncMock(return_value=File(file_id="file", file_unique_id="unique", file_path="video/test")),
            download_file=AsyncMock(side_effect=self.download),
            send_video=AsyncMock(return_value=SimpleNamespace(message_id=7)),
            send_animation=AsyncMock(return_value=SimpleNamespace(message_id=8)),
            send_video_note=AsyncMock(return_value=SimpleNamespace(message_id=9)),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
        )
        self.app = SimpleNamespace(
            settings=self.settings,
            bot=self.bot,
            pipeline=SimpleNamespace(media_root=self.root, admission=asyncio.BoundedSemaphore(1)),
            submit=Mock(return_value=(1, [])),
        )
        self.allowed = True
        self.requests = []

    async def download(self, path, writer, **kwargs):
        self.assertEqual(path, "video/test")
        for start in range(0, len(self.blob), 127):
            writer.write(self.blob[start : start + 127])
            await asyncio.sleep(0)

    def request(self, name="video", arguments="", *, source_patch=None, command_patch=None):
        chat = Chat(id=20, type="private")
        now = datetime.now(UTC)
        media = Video(file_id="file", file_unique_id="unique", width=128, height=96, duration=2)
        source = Message(
            message_id=1,
            date=now,
            chat=chat,
            from_user=User(id=20, first_name="Synthetic", is_bot=False),
            video=media,
        ).model_copy(update=source_patch or {})
        command = Message(
            message_id=2,
            date=now,
            chat=chat,
            from_user=User(id=10, first_name="Owner", is_bot=False),
            business_connection_id="conn",
            text=f".{name} {arguments}",
            reply_to_message=source,
        ).model_copy(update=command_patch or {})
        return ChatToolRequest(
            name, arguments, command, source, Destination(20, 2, 10, business_id="conn"), lambda: self.allowed
        )

    async def connect(self, socket, *args, **kwargs):
        self.requests.append(socket)
        client, server = asyncio.StreamReader(), asyncio.StreamReader()
        task = asyncio.create_task(self.worker.handle(server, _MemoryWriter(client)))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return client, _MemoryWriter(server)

    async def worker_ready(self, profile=wire.OFFLINE_CHAT):
        self.worker = Server(WorkerSettings(profile=profile, request_timeout=30))
        self.tasks = set()
        self.addAsyncCleanup(self.worker.shutdown)
        p = patch("services.media_ipc.asyncio.open_unix_connection", new=self.connect, create=True)
        p.start()
        self.addCleanup(p.stop)


class ChatMediaAdapterTests(_AppFixture):
    async def test_source_privacy_and_route_checks_before_telegram(self):
        for changed in (
            {"has_protected_content": True},
            {"ephemeral_message_id": "once"},
            {"receiver_user": SimpleNamespace(id=10)},
            {"message_id": 0},
            {"chat": Chat(id=99, type="private")},
            {"business_connection_id": "different"},
            {"message_thread_id": 9},
        ):
            with self.subTest(changed=changed), self.assertRaises(MediaError):
                async with temporary_input(self.app, self.request(source_patch=changed)):
                    self.fail("restricted source entered")
        with self.assertRaises(MediaError):
            async with temporary_input(self.app, self.request(command_patch={"external_reply": object()})):
                self.fail("external reply entered")
        self.bot.get_file.assert_not_awaited()

    async def test_selected_owner_scoped_attachment_and_no_residual_file(self):
        request = self.request(source_patch={"forward_origin": object()})
        async with temporary_input(self.app, request) as (source, directory):
            self.assertEqual(source.read_bytes(), self.blob)
            self.assertEqual(directory.parent, self.work)
        self.assertEqual(list(self.work.iterdir()), [])
        self.bot.get_file.assert_awaited_once_with("file")

    async def test_local_mode_uses_system_temp_not_persistent_work(self):
        self.settings.storage_mode = "sqlite"
        with patch("services.chat_tools.media_input.tempfile.gettempdir", return_value=str(self.root)):
            async with temporary_input(self.app, self.request()) as (_, directory):
                self.assertEqual(directory.parent, self.root)
                self.assertNotEqual(directory.parent, self.work)
        self.assertFalse(directory.exists())

    async def test_unannounced_size_overshoot_and_cancel_clean_scratch(self):
        self.settings.max_download_bytes = 128
        self.blob = b"e" * 160
        with self.assertRaises(MediaError) as caught:
            async with temporary_input(self.app, self.request()):
                self.fail("larger than cap")
        self.assertEqual(caught.exception.code, "input_file_too_large")
        self.assertEqual(list(self.work.iterdir()), [])
        entered = asyncio.Event()

        async def hold(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        self.bot.download_file.side_effect = hold

        async def receive():
            async with temporary_input(self.app, self.request()):
                self.fail("cancelled")

        task = asyncio.create_task(receive())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.work.iterdir()), [])

    async def test_download_routes_to_existing_public_queue_once(self):
        handler = MediaCommands(self.app)
        request = self.request("download", "https://youtu.be/abcde12345")
        self.assertIsNone(await handler.run(request))
        self.app.submit.assert_called_once_with(
            request.destination,
            "https://www.youtube.com/watch?v=abcde12345",
            direct=False,
            from_chat_tool=True,
        )
        self.bot.get_file.assert_not_awaited()
        self.allowed = False
        await handler.run(request)
        self.app.submit.assert_called_once()

    async def test_existing_preview_profile_cannot_accept_chat_input(self):
        await self.worker_ready(wire.OFFLINE)
        handler = MediaCommands(self.app)
        with self.assertRaises(ChatToolError) as caught:
            await handler.run(self.request())
        self.assertEqual(caught.exception.key, "CHAT_MEDIA_WORKER")
        self.bot.send_video.assert_not_awaited()
        self.assertEqual(self.requests, [self.settings.chat_tools_socket])

    async def test_worker_limit_smaller_than_core_is_explicit(self):
        await self.worker_ready()
        self.worker.settings = replace(self.worker.settings, max_download_bytes=2)
        with self.assertRaises(ChatToolError) as caught:
            await MediaCommands(self.app).run(self.request())
        self.assertEqual(caught.exception.key, "CHAT_MEDIA_INPUT_LIMIT")
        self.bot.send_video.assert_not_awaited()

    async def test_cancel_disconnects_worker_and_removes_private_scratch(self):
        await self.worker_ready()
        started, stopped = asyncio.Event(), asyncio.Event()
        directories = []

        async def hold(_worker, _request, source, directory):
            self.assertEqual(source.read_bytes(), self.blob)
            directories.append(directory)
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        with patch.object(ChatMediaProcessor, "process", new=hold):
            handler = MediaCommands(self.app)
            task = asyncio.create_task(handler.run(self.request("video")))
            self.addCleanup(task.cancel)
            await asyncio.wait_for(started.wait(), 4)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(stopped.wait(), 4)
            await asyncio.gather(*self.tasks)
        self.assertEqual(self.requests, [self.settings.chat_tools_socket])
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertTrue(all(not path.exists() for path in directories))
        self.bot.send_video.assert_not_awaited()


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg integration tools not installed")
class ChatMediaProcessorTests(_AppFixture):
    @classmethod
    def setUpClass(cls):
        cls.fixture_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixture_dir.cleanup)
        cls.fixture = Path(cls.fixture_dir.name) / "clip.mp4"
        _clip(cls.fixture, "testsrc2=size=128x96:rate=15", 2)

    async def test_native_round_voice_audio_gif_trim_and_formats(self):
        for name, args, output in (
            ("round", "", Output.CIRCLE),
            ("mp3", "", Output.MP3),
            ("voice", "", Output.VOICE),
            ("gif", "", Output.GIF),
            ("trim", "0.5 1.5", Output.MP4),
            ("compress", "0.128mb", Output.MP4),
            ("speed", "0.5", Output.MP4),
            ("volume", "150%", Output.MP4),
            ("frame", "1", Output.PNG),
            ("convert", "webp", Output.WEBP),
            ("convert", "webm", Output.WEBM),
            ("convert", "wav", Output.WAV),
            ("convert", "flac", Output.FLAC),
        ):
            with self.subTest(name=name, args=args), tempfile.TemporaryDirectory(dir=self.work) as folder:
                work = Path(folder)
                source = work / "input"
                shutil.copyfile(self.fixture, source)
                processor = ChatMediaProcessor(WorkerSettings(process_timeout=25, threads=1))
                result = await processor.process(ConversionRequest.parse(name, args), source, work)
                self.assertEqual(result.output, output)
                self.assertGreater(result.details.size, 16)
                if name == "round":
                    self.assertEqual((result.details.width, result.details.height), (96, 96))
                if name == "voice":
                    self.assertEqual((result.details.audio, result.details.video), ("opus", ""))
                if name == "compress":
                    self.assertLessEqual(result.details.size, 128000)
                if name == "trim":
                    self.assertAlmostEqual(result.details.duration, 1, delta=0.15)
                if name == "speed":
                    self.assertAlmostEqual(result.details.duration, 4, delta=0.15)

    async def test_media_over_minute_respects_actual_round_limit_only(self):
        source = self.root / "long"
        work = self.work
        fixture = self.root / "long.mp4"
        await asyncio.to_thread(_clip, fixture, "color=black:size=96x64:rate=10", 65)
        fixture.rename(source)
        processor = ChatMediaProcessor(WorkerSettings(process_timeout=30, threads=1))
        with self.assertRaises(MediaError) as caught:
            await processor.process(ConversionRequest("round"), source, work)
        self.assertEqual(caught.exception.code, "round_duration")
        result = await processor.process(ConversionRequest("video"), source, work)
        self.assertAlmostEqual(result.details.duration, 65, delta=0.1)
        result.path.unlink()
        result = await processor.process(ConversionRequest.parse("round", "0:05 1:00"), source, work)
        self.assertAlmostEqual(result.details.duration, 55, delta=0.12)

    async def test_reverse_chunks_really_reorders_frames_and_keeps_audio(self):
        source = self.work / "colored.mp4"
        await asyncio.to_thread(
            _clip,
            source,
            "color=red:size=256x192:rate=15,drawbox=0:0:iw:ih:blue:t=fill:enable='gte(t,4)'",
            8,
        )
        processor = ChatMediaProcessor(WorkerSettings(process_timeout=25, threads=1))
        with patch.object(processor, "_memory", return_value=54 * MiB):
            result = await processor.process(ConversionRequest("reverse"), source, self.work)
        self.assertGreater(len(list(self.work.glob("chunk-*.mkv"))), 1)
        self.assertEqual(result.details.audio, "aac")
        self.assertAlmostEqual(result.details.duration, 8, delta=0.4)

        def first_pixel(path):
            return subprocess.check_output(
                [
                    FFMPEG,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(path),
                    "-vf",
                    "scale=1:1,format=rgb24",
                    "-frames:v",
                    "1",
                    "-threads:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-",
                ],
                stderr=subprocess.PIPE,
                timeout=15,
            )

        original, output = await asyncio.gather(
            asyncio.to_thread(first_pixel, source), asyncio.to_thread(first_pixel, result.path)
        )
        self.assertGreater(original[0], original[2] + 100)
        self.assertGreater(output[2], output[0] + 100)

    async def test_worker_ipc_with_real_ffmpeg_then_telegram_method(self):
        await self.worker_ready()
        self.blob = self.fixture.read_bytes()
        handler = MediaCommands(self.app)
        self.assertEqual(await handler.run(self.request("round")), (9,))
        self.assertEqual(self.requests, [self.settings.chat_tools_socket])
        self.assertEqual(self.bot.send_video_note.await_args.kwargs["length"], 96)
        self.assertEqual(self.bot.send_video_note.await_args.kwargs["business_connection_id"], "conn")
        self.assertEqual(list(self.work.iterdir()), [])
        self.bot.send_video_note.reset_mock()
        real = handler.remote.chat_transform

        async def revoke(*args, **kwargs):
            result = await real(*args, **kwargs)
            self.allowed = False
            return result

        handler.remote.chat_transform = revoke
        self.assertIsNone(await handler.run(self.request("round")))
        self.bot.send_video_note.assert_not_awaited()
        self.assertEqual(list(self.work.iterdir()), [])
