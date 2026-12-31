"""Populate a separate enrolled @flipperesp32_bot Vault with synthetic fixtures only."""

import argparse
import asyncio
import json
import sqlite3
import stat
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

from archive.config import ArchiveSettings
from archive.intake import CapturedDeletion, VaultCaptureResult
from archive.service import ArchiveService
from archive.vault_runtime import ConnectedOwners, VaultRuntime, _publish
from config import Settings
from core.models import Asset, CacheScope, Destination, MediaBundle
from prototypes.private_vault.pilot_composition import PairedVaultPilot
from storage.database import Database
from storage.lock import InstanceLock

BOT_ID = 8702806540  # @flipperesp32_bot, not a credential.
FORMAT = "threaddock.test-archive.v1"
MARKER = ".threaddock-test-fixture.json"
MANIFEST = "fixture-manifest.json"
CONNECTION = "td-fixture-archive-v1"
SCENARIOS = {
    "feed": ["original+edit", "same-second edit", "unchanged update", "deleted", "missing original"],
    "attachments": [
        "photo",
        "video",
        "video_note",
        "voice",
        "audio",
        "document",
        "animation",
        "sticker",
        "Live Photo",
        "same source caption edit",
        "protected label",
        "view-once label",
        "missing bytes",
        "pending",
        "retry",
    ],
    "scope": ["two synthetic chats", "outgoing/incoming", "excluded synthetic author", "author erasure witness"],
    "queues": ["queued", "running", "ready", "sending", "done", "failed", "cancelled"],
    "separate_regressions": [
        "multiple owners and foreign access",
        "legacy import and restart",
        "PIN and reading-mode switch",
        "physical media erasure and stale backup",
        "retention expiry",
        "reconnect, consent and pause",
        "cache/file_id and delivery recovery",
    ],
}


def target_path(path: Path) -> Path:
    path = path.expanduser().absolute()
    if (
        path.resolve() != path
        or not any("test" in piece.lower() or "fixture" in piece.lower() for piece in path.parts[1:])
        or any(path.is_relative_to(Path(p)) for p in ("/opt", "/srv", "/var/lib"))
    ):
        raise ValueError("Choose a separate newly created test-fixture directory")
    return path


def initialize(path: Path, owner: int):
    path = target_path(path)
    if type(owner) is not int or not 1 <= owner < 2**52:
        raise ValueError("A verified test account owner is required")
    path.mkdir(mode=0o700, exist_ok=False)
    _publish(path / MARKER, json.dumps({"format": FORMAT, "bot_id": BOT_ID, "owner": owner}).encode())
    return path


def read_marker(path, owner):
    path = target_path(path)
    info = path.lstat()
    marker = path / MARKER
    entry = marker.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_mode & 0o077
        or not stat.S_ISREG(entry.st_mode)
        or entry.st_mode & 0o077
        or entry.st_nlink != 1
        or marker.stat().st_size > 1024
        or json.loads(marker.read_text()) != {"format": FORMAT, "bot_id": BOT_ID, "owner": owner}
    ):
        raise ValueError("Not the authorized test fixture root")
    return path


def verify_core(root, owner, *, marked=True):
    root = read_marker(root, owner) if marked else target_path(root)
    if not root.is_dir() or root.stat().st_mode & 0o077:
        raise ValueError("The test root must be private")
    choices = [root / name for name in ("jobs.sqlite3", "threaddock.sqlite3") if (root / name).exists()]
    if len(choices) != 1:
        raise ValueError("Expected one initialized test Core SQLite")
    path = choices[0]
    control = root / "private-vault" / "control" / "bot"
    for file in (path, control):
        info = file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or file.resolve() != file:
            raise ValueError("Unexpected test archive identity path")
    if control.read_text() != str(BOT_ID):
        raise ValueError("Wrong Vault bot")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as core:
        if core.execute("SELECT value FROM state WHERE key='bot_id'").fetchone() != (str(BOT_ID),):
            raise ValueError("Wrong Core bot")
        if not core.execute("SELECT 1 FROM archive_owners WHERE owner_id=?", (owner,)).fetchone():
            raise ValueError("Open and enroll the test Mini App first")
        if core.execute("SELECT 1 FROM archive_owners WHERE owner_id!=? LIMIT 1", (owner,)).fetchone():
            raise ValueError("Test fixture requires an isolated owner archive")
    return path


def mark_existing(root, owner):
    # Only the dedicated local test harness directory may be adopted. The
    # actual enrolled test bot and sole archive owner are checked read-only.
    root = target_path(root)
    if not root.is_dir() or not root.is_relative_to(Path.home() / ".config" / "threaddock-test"):
        raise ValueError("Existing test root must be under ~/.config/threaddock-test")
    if (root / MARKER).exists():
        return read_marker(root, owner)
    with InstanceLock(root / "app.lock"):
        verify_core(root, owner, marked=False)
        _publish(root / MARKER, json.dumps({"format": FORMAT, "bot_id": BOT_ID, "owner": owner}).encode())
    return root


class FixtureSource:
    def __init__(self, files):
        self.files = files
        self.interrupted = {"fixture-pending", "fixture-retry"}

    async def file_size(self, file_id):
        return len(self.files.get(file_id, b""))

    async def stream(self, file_id, *, size):
        if file_id in self.interrupted:
            raise ConnectionResetError("Synthetic interruption")
        data = self.files[file_id]
        if len(data) != size:
            raise ValueError("Fixture size changed")
        yield data


def media_samples(ffmpeg):
    # All media are color swatches, synthetic test patterns, silent sound or
    # literal test text. No external files, protected originals or downloads.
    with tempfile.TemporaryDirectory(prefix="threaddock-test-media-") as work:
        root = Path(work)

        def create(name, *args):
            target = root / name
            subprocess.run(
                [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1", *args, "-y", str(target)],
                check=True,
                timeout=60,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return target.read_bytes()

        still = create(
            "photo.jpg", "-f", "lavfi", "-i", "color=c=royalblue:s=320x240", "-frames:v", "1", "-c:v", "mjpeg"
        )
        thumb = create("thumb.jpg", "-f", "lavfi", "-i", "color=c=royalblue:s=96x72", "-frames:v", "1", "-c:v", "mjpeg")
        video = create(
            "clip.mp4",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=240x240:r=12:d=1",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
        )
        voice = create("voice.ogg", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "2", "-c:a", "libopus")
        audio = create("audio.m4a", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "2", "-c:a", "aac")
        gif = create("animation.gif", "-f", "lavfi", "-i", "testsrc2=s=96x96:r=3:d=1")
        sticker = create("sticker.webp", "-f", "lavfi", "-i", "color=c=yellow:s=96x96", "-frames:v", "1")
        return {
            "fixture-photo": still,
            "fixture-thumb": thumb,
            "fixture-video": video,
            "fixture-voice": voice,
            "fixture-audio": audio,
            "fixture-animation": gif,
            "fixture-sticker": sticker,
            "fixture-document": b"ThreadDock test document\n",
            "fixture-pending": voice,
            "fixture-retry": voice,
        }


def captured(
    owner, index, label, clock, *, edited=True, message_id=None, parts=(), protected=False, ephemeral=False, sender=None
):
    chat = 2**51 + 100 + index % 2
    return dict(
        owner_id=owner,
        connection_id=CONNECTION,
        source_chat_id=chat,
        title=f"Тестовый чат {1 + index % 2}",
        username="",
        telegram_id=message_id if message_id is not None else 900000 + index,
        sent_at=clock,
        changed_at=clock,
        outgoing=sender in (None, owner),
        sender_id=owner if sender is None else sender,
        media_group=None,
        payload=dict(
            body=label,
            media=list(parts),
            protected=protected,
            ephemeral=ephemeral,
            temporary_kind="view_once" if ephemeral else None,
            reply_to=None,
        ),
        captured_from_reply=False,
        edited_update=edited,
        update_id=2**40 + index,
    )


def part(source, key, kind, extension, mime, *, size=None):
    return dict(
        file_id=key,
        unique_id=key,
        kind=kind,
        filename=f"fixture-{kind}.{extension}",
        mime_type=mime,
        size=len(source.files.get(key, b"")) if size is None else size,
    )


async def populate(runtime, owner, age, ffmpeg="ffmpeg", stress=0):
    root = read_marker(runtime.service.settings.data_dir, owner)
    if runtime.service.bot.id != BOT_ID:
        raise ValueError("Wrong test bot")
    state = runtime.store.paired_status(owner)
    if not state or not state.capture_enabled or not state.key_pair:
        raise ValueError("Enable the enrolled test archive first")
    if runtime.db.execute("SELECT 1 FROM private_vaults WHERE owner_id!=? LIMIT 1", (owner,)).fetchone():
        raise ValueError("Another account is present in the fixture Vault")
    manifest = root / MANIFEST
    if manifest.exists():
        return json.loads(manifest.read_text())
    started = root / "fixture-seed-in-progress.json"
    if started.exists():
        raise ValueError("An interrupted seed exists; preserve it and create a fresh marked copy")
    if runtime.db.execute("SELECT 1 FROM private_vault_media_retries WHERE descriptor IS NOT NULL LIMIT 1").fetchone():
        raise ValueError("Finish pre-existing pending uploads before seeding")
    clock = int(time.time())
    if clock <= state.capture_after:
        raise ValueError("Wait one second after enabling capture")
    source = FixtureSource(media_samples(ffmpeg))
    route = (root / "private-vault" / "control" / "routing.bin").read_bytes()
    if len(route) != 112:
        raise ValueError("Wrong test routing material")
    pilot = PairedVaultPilot(
        cohort=ConnectedOwners(runtime.service.database),
        database=runtime.db,
        files=runtime.files,
        witness=runtime.witness,
        checkpoint=runtime.checkpoint,
        author_key=runtime.author_key,
        routing_key=route[64:96],
        age=age,
        source=source,
        max_bytes=20_000_000,
        quota_bytes=20 * 1024**3,
        permits=lambda principal, conn, chat: principal == owner and conn == CONNECTION,
        clock=lambda: clock,
    )
    _publish(started, json.dumps({"format": FORMAT, "started": clock, "stress": stress}).encode())
    outcomes = {}

    def authorize(*args):
        current = runtime.store.paired_status(owner)
        if current != state:
            raise ValueError("Test capture scope changed")

    async def write(label, item):
        fn = pilot.ingress.write_vault_media if item["payload"]["media"] else pilot.ingress.write_vault
        result = await fn(item, authorize)
        outcomes[label] = result.value
        return result

    # A stable synthetic route, same message ID, and same-second edits.
    original = captured(owner, 2, "Тест: исходный текст", clock, edited=False)
    await write("original", original)
    edit = original | {
        "payload": original["payload"] | {"body": "Тест: текст после правки"},
        "edited_update": True,
        "update_id": 2**40 + 3,
    }
    await write("edit", edit)
    await write(
        "same_second", edit | {"payload": edit["payload"] | {"body": "Тест: вторая правка"}, "update_id": 2**40 + 4}
    )
    await write(
        "unchanged", edit | {"payload": edit["payload"] | {"body": "Тест: вторая правка"}, "update_id": 2**40 + 5}
    )
    deletion = CapturedDeletion(
        owner, CONNECTION, original["source_chat_id"], original["telegram_id"], original["title"], "", 2**40 + 6
    )
    outcomes["deleted"] = (await pilot.ingress.delete_vault(deletion, authorize)).value
    await write("missing_original", captured(owner, 10, "Тест: исходная версия не получена", clock))

    cases = [
        ("photo", "fixture-photo", "photo", "jpg", "image/jpeg"),
        ("video", "fixture-video", "video", "mp4", "video/mp4"),
        ("circle", "fixture-video", "video_note", "mp4", "video/mp4"),
        ("voice", "fixture-voice", "voice", "ogg", "audio/ogg"),
        ("audio", "fixture-audio", "audio", "m4a", "audio/mp4"),
        ("document", "fixture-document", "document", "txt", "text/plain"),
        ("animation", "fixture-animation", "animation", "gif", "image/gif"),
        ("sticker", "fixture-sticker", "sticker", "webp", "image/webp"),
    ]
    for i, (label, key, kind, ext, mime) in enumerate(cases, 20):
        item = captured(owner, i, f"Тестовое вложение: {label}", clock, parts=[part(source, key, kind, ext, mime)])
        if kind in {"photo", "video"}:
            item["_thumbnail_source"] = {"file_id": "fixture-thumb", "size": len(source.files["fixture-thumb"])}
        await write(label, item)
    live = [
        part(source, "fixture-photo", "photo", "jpg", "image/jpeg"),
        part(source, "fixture-video", "live_photo", "mp4", "video/mp4"),
    ]
    await write("live_photo", captured(owner, 40, "Тест: Live Photo", clock, parts=live))
    photo = part(source, "fixture-photo", "photo", "jpg", "image/jpeg")
    caption = captured(owner, 42, "Тест: первая подпись", clock, edited=False, parts=[photo])
    await write("caption_original", caption)
    await write(
        "caption_edit",
        caption
        | {
            "edited_update": True,
            "update_id": 2**40 + 43,
            "payload": caption["payload"] | {"body": "Тест: новый текст той же фотографии"},
        },
    )
    await write(
        "protected",
        captured(owner, 44, "Тестовая метка: защищённое", clock, edited=False, parts=[photo], protected=True),
    )
    await write(
        "ephemeral",
        captured(owner, 45, "Тестовая метка: одноразовое", clock, edited=False, parts=[photo], ephemeral=True),
    )
    await write(
        "unavailable",
        captured(
            owner,
            46,
            "Тест: файла нет",
            clock,
            parts=[part(source, "fixture-missing", "document", "txt", "text/plain")],
        ),
    )
    for i, label in ((48, "pending"), (49, "retry")):
        await write(
            label,
            captured(
                owner, i, f"Тест: {label}", clock, parts=[part(source, "fixture-" + label, "voice", "ogg", "audio/ogg")]
            ),
        )
    # Park the pending sample, so the real bot never requests its fake ID.
    rows = runtime.db.execute(
        "SELECT parent_id FROM private_vault_media_retries WHERE descriptor IS NOT NULL ORDER BY due_at,parent_id"
    ).fetchall()
    from prototypes.private_vault.deferred_media import RetryQueue

    queue = RetryQueue(runtime.store, route[64:96])
    for (parent,) in rows:
        record = runtime.store.get(owner, parent, now=clock)
        job = queue.lookup(record.ref)
        key = queue.decode(job)["parts"][0]["file_id"]
        with runtime.db:
            runtime.db.execute(
                "UPDATE private_vault_media_retries SET due_at=? WHERE parent_id=?",
                (job.valid_until if key == "fixture-pending" else clock, parent),
            )
    source.interrupted.discard("fixture-retry")

    @contextmanager
    def allowed(principal, conn):
        if principal != owner or conn != CONNECTION:
            raise ValueError("Wrong fixture attempt")
        yield authorize

    recovered = await pilot.resume_media(allowed)
    outcomes["retry_recovered"] = recovered.value if recovered else "none"

    other = 2**51 + 201 if owner != 2**51 + 201 else 2**51 + 202
    await write("erasure_target", captured(owner, 50, "Тест: запись исключённого автора", clock, sender=other))
    runtime.author_policy(other, True)
    outcomes["erasure_witness"] = "applied"
    # Optional large history is generated through the same sealed writer, not a
    # mass plaintext snapshot; counts/timestamps are stable within this seed.
    for i in range(stress):
        item = captured(owner, 1000 + i, f"Синтетическое событие {i:06}", clock)
        result = await pilot.ingress.write_vault(item, authorize)
        if result is not VaultCaptureResult.STORED:
            raise RuntimeError("Stress fixture write failed")
    outcome = {
        "format": FORMAT,
        "scenarios": SCENARIOS,
        "outcomes": outcomes,
        "stress_records": stress,
        "expected_pending": 1,
        "expected_unavailable": 1,
        "seeded_at": clock,
    }
    _publish(manifest, json.dumps(outcome, ensure_ascii=False, indent=2).encode())
    started.unlink()
    return outcome


def queue_fixtures(root, owner, ffmpeg=None):
    # Intentionally separate: no running bot opens this queue or delivers the
    # synthetic jobs/Telegram IDs. Use it for offline queue/cache assertions.
    offline = root / "fixture-offline"
    offline.mkdir(mode=0o700, exist_ok=True)
    path = offline / "fixture-jobs.sqlite3"
    if path.exists():
        return
    db = Database(path, offline)
    try:
        db.bind_bot(BOT_ID)
        for i, status in enumerate(SCENARIOS["queues"]):
            url = f"https://example.invalid/threaddock-fixture/{status}"
            db.enqueue([(f"fixture-{i}", url, f"fixture-key-{i}")], Destination(owner, 990000 + i, owner), "video", 32)
            row = db.connection.execute("SELECT max(id) FROM jobs").fetchone()
            db.status(row[0], status, code="extractor_failed" if status == "failed" else None)
        scope = CacheScope.user(owner)
        key = scope.key("fixture-cache-generation")
        directory = offline / "cache" / key
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if ffmpeg is not None:
            (directory / "video.mp4").write_bytes(media_samples(ffmpeg)["fixture-video"])
        else:
            (directory / "video.mp4").write_bytes(b"synthetic offline file-id fixture")
        bundle = MediaBundle(directory, "", "YouTube", "Test video", Asset("video.mp4", "video", 1, 240, 240))
        db.put_cache(key, bundle, 72 * 3600, scope=scope)
        db.remember_delivery(key, bundle)
        db.save_file_id(BOT_ID, key, "video.mp4", "video", "fixture-not-a-telegram-id", generation=directory.name)
    finally:
        db.close()


async def seed(root, owner, age, assets, ffmpeg, stress):
    root = read_marker(root, owner)
    with InstanceLock(root / "app.lock"):
        path = verify_core(root, owner)
        db = Database(path, root)
        runtime = None
        try:
            service = ArchiveService(
                Settings(token="test", data_dir=root, business_enabled=True),
                db,
                SimpleNamespace(id=BOT_ID),
                ArchiveSettings(),
            )
            runtime = VaultRuntime(service, age=age, assets=assets)
            service.use_vault(runtime)
            result = await populate(runtime, owner, age, ffmpeg, stress)
            queue_fixtures(root, owner, ffmpeg)
            return result
        finally:
            if runtime is not None:
                runtime.db.close()
            db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "mark-existing", "seed"))
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("--owner", type=int, required=True)
    parser.add_argument("--age", type=Path)
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--stress", type=int, choices=(0, 32000, 100000), default=0)
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            initialize(args.data_dir, args.owner)
            print("test-fixture-root-ready")
        elif args.command == "mark-existing":
            mark_existing(args.data_dir, args.owner)
            print("test-fixture-root-ready")
        else:
            if args.age is None or args.assets is None:
                parser.error("seed requires --age and --assets")
            result = asyncio.run(
                seed(args.data_dir, args.owner, args.age.resolve(), args.assets.resolve(), args.ffmpeg, args.stress)
            )
            print(
                json.dumps(
                    {"outcomes": result["outcomes"], "stress_records": result["stress_records"]}, ensure_ascii=False
                )
            )
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"Test fixture stopped: {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
