"""One loopback-only composition for the paired archive acceptance scenario."""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import wave
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from secrets import token_bytes
from socket import AF_INET, SOCK_STREAM, socket
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendVideo
from aiogram.types import FSInputFile, Message, Update
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from archive import telegram_identity as telegram
from archive.config import ArchiveSettings
from archive.private_vault_candidate import CandidateAssets
from archive.private_vault_default import VAULT_STARTED, initialize
from archive.private_vault_http_access import PRIVATE_VAULT_HTTP_ACCESS
from archive.private_vault_runtime import reconcile_author_exclusions_stopped
from archive.repository import ArchiveRepository
from archive.web import create_web_app
from config import Settings
from handlers import archive, business, links
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.backup import DATABASE, VaultBackupError, backup_stopped, restore_paused
from prototypes.private_vault.erasure_authority import ErasureIntent, SQLiteErasureWitness
from prototypes.private_vault.intake_adapter import VaultIntakeBinding
from prototypes.private_vault.pilot_composition import PairedVaultPilot, PilotCohort
from prototypes.private_vault.rehearsal import require
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from services.application import Application
from storage.database import Database
from tests.private_vault_pilot import PREPARE_READY, PREPARE_RECEIPT, SOURCE_URL, pilot_transport

OWNER = 20
LEGACY = 10
CHAT = 120
REMOVED_AUTHOR = 120
MEDIA_AUTHOR = 121
KEPT_AUTHOR = 122
MEDIA_FILE = "fixture-vault-only-file"
MEDIA_UNIQUE = "fixture-vault-only-unique"
MEDIA_NAME = "fixture-vault-only.wav"
MEDIA_BODY = "Acceptance audio: client decrypts this caption"
ORIGINAL_BODY = "Acceptance unedited private version"
EDIT_BODY = "Acceptance retained private edit"
KEPT_BODY = "Acceptance retained after backup"
DENIED_BODY = "Acceptance refused before consent"
LEGACY_BODY = "Acceptance ordinary legacy owner"
SYNTHETIC_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TTL = 60
PILOT_MESSAGE_ID = 101
PILOT_LEGACY_UPDATES = 48


class NoTelegramSession(BaseSession):
    """Unexpected outbound work fails the fixture instead of contacting Telegram."""

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        raise AssertionError(f"Unexpected Telegram call: {type(method).__name__}")

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        raise AssertionError("Unexpected Telegram media request")
        yield b""


class PilotTelegramSession(NoTelegramSession):
    def __init__(self):
        super().__init__()
        self.delivery = None

    async def make_request(self, bot, method, timeout=None):
        if not isinstance(method, SendVideo):
            return await super().make_request(bot, method, timeout)
        require(
            self.delivery is None
            and method.chat_id == LEGACY
            and method.reply_parameters.message_id == PILOT_MESSAGE_ID
            and isinstance(method.video, FSInputFile),
            "Unexpected pilot Telegram delivery",
        )
        size = 0
        async for part in method.video.read(bot):
            if not size:
                require(part[4:8] == b"ftyp", "Ordinary media did not produce an MP4")
            size += len(part)
        require(size > 0, "Empty ordinary media upload")
        self.delivery = (time.monotonic(), size)
        return Message.model_validate(
            {
                "message_id": 102,
                "date": int(time.time()),
                "chat": {"id": LEGACY, "type": "private"},
                "video": {
                    "file_id": "pilot-ordinary-delivery",
                    "file_unique_id": "pilot-ordinary-unique",
                    "width": method.width,
                    "height": method.height,
                    "duration": method.duration,
                    "file_size": size,
                },
            },
            context={"bot": bot},
        )


class FixtureMedia:
    def __init__(self, data: bytes, *, on_open=None):
        self.data = data
        self.on_open = on_open
        self.opens = 0

    async def stream(self, file_id, *, size):
        require(file_id == MEDIA_FILE and size == len(self.data), "Unexpected fixture media scope")
        self.opens += 1
        if self.on_open is not None:
            await self.on_open()
        for offset in range(0, size, 64 * 1024):
            yield self.data[offset : offset + 64 * 1024]


def accepted_sample(reference: bytes, seconds: int) -> bytes:
    require(type(seconds) is int and 2 <= seconds <= 120, "Unexpected fixture duration")
    if seconds == 2:
        return reference
    with wave.open(io.BytesIO(reference), "rb") as wav:
        params = wav.getparams()
        frames = wav.readframes(wav.getnframes())
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setparams(params)
        for _ in range(seconds // 2):
            target.writeframes(frames)
        if seconds % 2:
            target.writeframes(frames[: len(frames) // 2])
    return output.getvalue()


def resource_receipt(root: Path) -> dict:
    import resource

    return {
        "affinity_cpus": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
        "python_ru_maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "file_bytes": sum(file.stat().st_size for file in root.rglob("*") if file.is_file()),
    }


class OwnerAcceptance:
    def __init__(
        self,
        root: Path,
        origin: str,
        age: Path,
        *,
        attachment_routes: bool = False,
        audio_seconds: int = 2,
        retention: int = TTL,
        pilot_root: Path | None = None,
        scoped: bool = False,
    ):
        self.root, self.origin = root, origin
        self.scoped = scoped
        self.with_attachments = attachment_routes
        self.retention = retention
        self.identity = Ed25519PrivateKey.generate()
        self.pin = {telegram.TelegramEnvironment.PRODUCTION: self.identity.public_key().public_bytes_raw()}
        self.author_key = token_bytes(32)
        self.pilot_root = pilot_root
        self.pilot_telegram = PilotTelegramSession() if pilot_root is not None else None
        self.bot = Bot(SYNTHETIC_TOKEN, session=self.pilot_telegram or NoTelegramSession())
        self.pilot_times = {}
        legacy, restorable, authority = (root / name for name in ("legacy", "vault", "authority"))
        for path in (legacy, restorable, authority):
            path.mkdir(mode=0o700)
        self.archive_db = Database(legacy / "archive.sqlite3", legacy)
        scope_repo = None
        if scoped:
            scope_repo = ArchiveRepository(self.archive_db)
            scope_repo.ensure_owner(LEGACY)
            scope_repo.update_owner(LEGACY, {"enabled": True})
            initialize(scope_repo.db)
            self.archive_db.set_state(VAULT_STARTED, "synthetic")
        self.vault_path = restorable / DATABASE
        self.vault_path.touch(mode=0o600, exist_ok=False)
        self.vault_db = sqlite3.connect(self.vault_path)
        self.vault_db.executescript(EXPERIMENT_SCHEMA)
        self.vault = SQLiteVaultStore(self.vault_db, author_key=self.author_key)
        self.vault.initialize_author_policy()
        self.files = CiphertextFiles(restorable / "objects")
        self.witness = SQLiteErasureWitness(authority, restorable, lineage=uuid4().hex, authority_key=token_bytes(32))
        self.witness.bootstrap_stopped(self.vault_db, author_key=self.author_key)
        checkpoints = root / "operator-checkpoints"
        checkpoints.mkdir(mode=0o700)
        self.checkpoint = checkpoints / "latest.json"
        with self.witness.fence() as genesis:
            self.pin_head(genesis.checkpoint)
        data = b""
        if self.with_attachments:
            from tests.private_vault_attachment_fixture import fixture_audio

            data = accepted_sample(fixture_audio(), audio_seconds)
        self.media = FixtureMedia(data, on_open=self.pilot_legacy if pilot_root else None)
        self.now = int(time.time())
        self.pilot = PairedVaultPilot(
            cohort=PilotCohort(
                {
                    OWNER: VaultIntakeBinding(
                        f"acceptance-{OWNER}", frozenset({CHAT, MEDIA_AUTHOR, KEPT_AUTHOR}), None if scoped else 1
                    )
                },
                legacy=frozenset({LEGACY}),
                scope_review=scoped,
            ),
            database=self.vault_db,
            files=self.files,
            witness=self.witness,
            checkpoint=self.checkpoint,
            author_key=self.author_key,
            routing_key=token_bytes(32),
            age=age,
            source=self.media,
            max_bytes=6 * 1024**2,
            quota_bytes=8 * 1024**2,
            clock=lambda: self.now,
            scope_repository=scope_repo,
        )
        media_settings = (
            {
                "media_mode": "isolated",
                "media_socket": str(pilot_root / "media.sock"),
                "workers": 1,
                "media_shared_slots": 1,
                "max_download_bytes": 64 * 1024**2,
                "retries": 0,
                "shutdown_timeout": 2,
            }
            if pilot_root is not None
            else {}
        )
        settings = Settings(token=SYNTHETIC_TOKEN, data_dir=legacy, **media_settings)
        with patch.object(ArchiveSettings, "from_environment", return_value=ArchiveSettings(public_url=origin)):
            application = Application(
                settings,
                self.archive_db,
                self.bot,
                None,
                archive_ingress=self.pilot.ingress,
            )
        self.archive = application.archive
        self.queue = application.queue
        self.dispatcher = Dispatcher(app=application)
        self.dispatcher.include_routers(archive.router, business.router, links.router)
        for owner in (OWNER, LEGACY):
            repo = self.archive.repository
            repo.ensure_owner(owner)
            if not scoped or owner == LEGACY:
                repo.update_owner(owner, {"enabled": True, "paused": False})
        self.baseline = None
        self.initial = None
        self.media_ref = None
        self.parent_ref = None
        self.old_backup = None
        self.updates = 0

    async def close(self):
        await self.queue.close()
        self.vault_db.close()
        self.archive_db.close()
        await self.bot.session.close()

    @contextmanager
    def pinned_witness(self):
        with self.witness.fence(expected=self.head) as head:
            yield head

    def pin_head(self, checkpoint):
        # The synthetic test operator publishes the independently verified
        # result only after the stopped maintenance transaction finishes.
        pending = self.checkpoint.with_suffix(".pending")
        with open(os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(json.dumps(asdict(checkpoint)).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(self.checkpoint)
        self.head = checkpoint

    def web_app(self, candidate=None) -> web.Application:
        if candidate:
            require(self.with_attachments, "The browser case needs the complete witnessed ciphertext routes")
            assets = CandidateAssets.load(Path(candidate["directory"]), manifest_sha256=candidate["manifest_sha256"])
            return self.pilot.web_app(self.archive, assets=assets)
        # Protocol-only fixtures skip the browser bundle, not its privacy policy.
        from archive.private_vault_attachment_http import private_vault_attachment_routes
        from archive.private_vault_read_http import private_vault_managed_timeline_routes

        app = create_web_app(self.archive, paired_vault=self.pilot.pairing)
        access = app[PRIVATE_VAULT_HTTP_ACCESS]
        app.add_routes(private_vault_managed_timeline_routes(access, self.pilot.views))
        if self.with_attachments:
            app.add_routes(private_vault_attachment_routes(access, self.pilot.attachments))
        return app

    def assertion(self, owner: int) -> str:
        # The fixture has its own signing key and non-networked Bot. The
        # actual legacy login verifies HMAC and Vault operations separately
        # verify Ed25519 while bound to that same archive session.
        fields = {
            "user": json.dumps({"id": owner, "first_name": "Synthetic acceptance"}),
            "auth_date": str(int(time.time())),
        }
        check = f"{self.bot.id}:WebAppData\n" + "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        fields["signature"] = base64.urlsafe_b64encode(self.identity.sign(check.encode())).decode().rstrip("=")
        payload = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", SYNTHETIC_TOKEN.encode(), "sha256")
        fields["hash"] = hmac.digest(secret, payload.encode(), "sha256").hex()
        return urlencode(fields)

    async def feed(self, kind, value, *, update_id: int | None = None):
        if update_id is None:
            self.updates += 1
            update_id = self.updates
        update = Update.model_validate({"update_id": update_id, kind: value}, context={"bot": self.bot})
        await self.dispatcher.feed_update(self.bot, update)
        return update_id

    async def connect(self, owner: int):
        await self.feed(
            "business_connection",
            {
                "id": f"acceptance-{owner}",
                "user": {"id": owner, "first_name": "Synthetic acceptance", "is_bot": False},
                "user_chat_id": owner,
                "date": self.now,
                "is_enabled": True,
                "rights": {"can_reply": True},
            },
        )

    def message(self, owner, identifier, sender, text, *, sent=None):
        return {
            "message_id": identifier,
            "business_connection_id": f"acceptance-{owner}",
            "date": self.now if sent is None else sent,
            "chat": {"id": sender, "type": "private", "first_name": "Synthetic chat"},
            "from": {"id": sender, "first_name": "Synthetic author", "is_bot": False},
            "text": text,
        }

    def counts(self) -> tuple[int, int]:
        return tuple(
            self.vault_db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in (
                "private_vault_records_v2",
                "private_vault_attachments",
            )
        )

    def legacy_rows(self) -> tuple[tuple, ...]:
        sql = "SELECT owner_id,body FROM archive_search ORDER BY rowid"
        return tuple(tuple(row) for row in self.archive_db.connection.execute(sql))

    def no_legacy_fallback(self):
        legacy = self.archive_db.connection
        for table in (
            "archive_chats",
            "archive_messages",
            "archive_versions",
            "archive_search",
            "archive_media",
            "archive_events",
            "archive_tasks",
            "archive_connection_details",
            "archive_current_connections",
        ):
            require(
                legacy.execute(f"SELECT 1 FROM {table} WHERE owner_id=? LIMIT 1", (OWNER,)).fetchone() is None,
                "Private item entered a legacy archive path",
            )
        require(self.legacy_rows() == self.baseline, "Legacy indexing changed")
        markers = (ORIGINAL_BODY, EDIT_BODY, KEPT_BODY, MEDIA_BODY, MEDIA_NAME, MEDIA_FILE, MEDIA_UNIQUE, DENIED_BODY)
        for database in (legacy, self.vault_db):
            sql = "\n".join(database.iterdump())
            require(all(marker not in sql for marker in markers), "Private marker outside an envelope")
        for path in self.files.root.iterdir():
            require(path.suffix == ".age", "Uncommitted Vault file")
            payload = path.read_bytes()
            require(all(marker.encode() not in payload for marker in markers), "Private marker in ciphertext files")

    async def before_consent(self):
        status = self.vault.paired_status(OWNER)
        require(
            status is not None and status.key_pair is not None and not status.capture_enabled,
            "Need genuine paired proof without consent",
        )
        await self.connect(LEGACY)
        if not self.scoped:
            await self.connect(OWNER)
        await self.feed("business_message", self.message(LEGACY, 1, 110, LEGACY_BODY))
        self.baseline = self.legacy_rows()
        require(self.baseline == ((LEGACY, LEGACY_BODY + " "),), "Legacy fixture was not indexed")
        await self.feed("business_message", self.message(OWNER, 1, REMOVED_AUTHOR, DENIED_BODY))
        require(self.counts() == (0, 0), "Capture before consent")
        self.no_legacy_fallback()
        return {"paused": True, "legacy_rows": len(self.baseline)}

    async def initial_context(self):
        require(self.initial is None, "The fixture initial update was already submitted")
        state = self.vault.paired_status(OWNER)
        require(
            state is not None
            and state.capture_enabled
            and state.retention_seconds == self.retention
            and state.consent_epoch == 1,
            "Need separate confirmed consent with expected retention",
        )
        self.now = state.capture_after + 1
        self.initial = self.message(OWNER, 2, REMOVED_AUTHOR, ORIGINAL_BODY)
        await self.feed("business_message", self.initial)
        require(self.counts() == (1, 0), "Initial context is not bounded to one version")
        self.no_legacy_fallback()
        return {"retained_policy": True}

    async def pilot_start(self):
        require(self.pilot_root is not None and not self.pilot_times, "Invalid pilot start")
        value = self.message(LEGACY, PILOT_MESSAGE_ID, LEGACY, SOURCE_URL)
        del value["business_connection_id"]
        self.pilot_times["submitted"] = time.monotonic()
        await self.feed("message", value)
        marker = self.pilot_root / PREPARE_READY
        async with asyncio.timeout(15):
            while not marker.is_file():
                await asyncio.sleep(0.02)
        self.pilot_times["capture_started"] = time.monotonic()

    async def pilot_legacy(self):
        # The real Vault media intake has opened its source and is waiting
        # for bytes. Exercise the other owner's Business handlers in that window.
        require(self.pilot_times["capture_started"] > 0, "Pilot did not start its ordinary job")
        self.pilot_times["legacy_started"] = time.monotonic()
        expected, updates = [], []
        for index in range(PILOT_LEGACY_UPDATES):
            body = f"Synthetic legacy pilot update {index} " + "sample " * 64
            expected.append((LEGACY, body.rstrip() + " "))
            started = time.monotonic()
            await self.feed("business_message", self.message(LEGACY, 200 + index, 110, body.rstrip()))
            updates.append(time.monotonic() - started)
        self.baseline += tuple(expected)
        self.pilot_times["legacy_finished"] = time.monotonic()
        self.pilot_times["legacy_p95"] = sorted(updates)[(95 * len(updates) + 99) // 100 - 1]
        require(self.legacy_rows() == self.baseline, "Ordinary archive indexing changed under load")

    async def pilot_result(self):
        require(self.pilot_telegram is not None, "No pilot is running")
        async with asyncio.timeout(70):
            while True:
                (job,) = self.archive_db.connection.execute("SELECT status,attempts,progress FROM jobs")
                status, attempts, progress = job
                require(status not in {"failed", "cancelled", "uncertain"}, "Ordinary media job did not finish")
                if status == "done":
                    break
                await asyncio.sleep(0.03)
        sent_at, sent_bytes = self.pilot_telegram.delivery
        require(attempts == progress == 1, "Pilot media was not delivered exactly once")
        times = self.pilot_times
        prepare, prepared = json.loads((self.pilot_root / PREPARE_RECEIPT).read_text(encoding="ascii"))
        require(
            prepare
            <= times["capture_started"]
            <= times["legacy_started"]
            < times["legacy_finished"]
            < prepared
            <= sent_at,
            "No measured overlap of Vault capture, legacy updates and real media preparation",
        )
        return {
            "ordinary_output_bytes": sent_bytes,
            "ordinary_prepare_ms": round(1000 * (prepared - prepare)),
            "ordinary_delivery_ms": round(1000 * (sent_at - times["submitted"])),
            "vault_capture_ms": round(1000 * (times["capture_finished"] - times["capture_started"])),
            "legacy_updates": PILOT_LEGACY_UPDATES,
            "legacy_update_p95_ms": round(1000 * times["legacy_p95"], 2),
            "legacy_while_media_active_ms": round(1000 * (times["legacy_finished"] - times["legacy_started"])),
        }

    async def capture(self):
        require(self.initial is not None, "Start with an actual initial context update")
        if self.pilot_root is not None:
            await self.pilot_start()
        self.now += 1
        await self.feed("edited_business_message", self.initial | {"edit_date": self.now})
        require(self.counts() == (1, 0), "An unchanged edit appeared as a new event")
        self.now += 1
        await self.feed("edited_business_message", self.initial | {"text": EDIT_BODY, "edit_date": self.now})
        if self.with_attachments:
            media = self.message(OWNER, 3, MEDIA_AUTHOR, MEDIA_BODY)
            del media["text"]
            example = media | {
                "caption": MEDIA_BODY,
                "audio": {
                    "file_id": MEDIA_FILE,
                    "file_unique_id": MEDIA_UNIQUE,
                    "file_name": MEDIA_NAME,
                    "mime_type": "audio/wav",
                    "duration": len(self.media.data) // 44_100,
                    "file_size": len(self.media.data),
                },
            }
            await self.feed("business_message", example | {"has_protected_content": True})
            require(self.media.opens == 0, "A protected update opened the ordinary file source")
            update_id = await self.feed("business_message", example)
            await self.feed("business_message", example, update_id=update_id)
            self.now += 1
            await self.feed(
                "deleted_business_messages",
                {
                    "business_connection_id": example["business_connection_id"],
                    "chat": example["chat"],
                    "message_ids": [example["message_id"]],
                },
            )
            (child_id,) = self.vault_db.execute("SELECT record_id FROM private_vault_attachments").fetchone()
            media_ref = self.vault.get_attachment(OWNER, child_id, now=self.now)
            self.media_ref = media_ref.ref
            self.parent_ref = self.vault.get(OWNER, media_ref.parent_id, now=self.now).ref
            require(self.media.opens == 1, "The fixture media was fetched more than once")
        self.now += 2
        later = self.message(OWNER, 4, KEPT_AUTHOR, KEPT_BODY)
        await self.feed("business_message", later | {"text": "Acceptance earlier survivor"})
        self.now += 1
        await self.feed("edited_business_message", later | {"edit_date": self.now})
        expected = 4 + 2 * self.with_attachments
        require(
            self.counts() == (expected, int(self.with_attachments)),
            "Dispatcher did not produce the supported vault events",
        )
        self.no_legacy_fallback()
        self.old_backup = self.backup("before-erasure")
        if self.pilot_root is not None:
            self.pilot_times["capture_finished"] = time.monotonic()
        return {
            "records": self.counts()[0],
            "parent": asdict(self.parent_ref) if self.parent_ref else None,
            "attachment": asdict(self.media_ref) if self.media_ref else None,
            "sha256": hashlib.sha256(self.media.data).hexdigest(),
            "media_bytes": len(self.media.data),
        }

    def backup(self, name):
        target = self.root / name
        digest = backup_stopped(
            self.vault_db,
            self.files,
            target,
            applied_erasure=self.head,
            erasure_fence=self.pinned_witness,
            author_key=self.author_key,
        )
        return target, digest

    def erase_author(self):
        if self.scoped:
            self.archive.repository.set_author_optout(REMOVED_AUTHOR, True)
            require(self.archive.repository.private_erasure_pending(), "Author intent was not fenced")
        with self.pinned_witness() as before:
            scope = AuthorLedger(self.vault_db, self.author_key).exclusion(REMOVED_AUTHOR)
            intent = ErasureIntent(
                uuid4().hex,
                before.checkpoint.sequence,
                "author-optout",
                self.now,
                scope,
                self.vault.author_status(REMOVED_AUTHOR).revision,
            )
        erase = self.witness.apply_stopped(
            self.witness.sign(intent),
            self.vault_db,
            self.files,
            author_key=self.author_key,
            now=self.now,
        )
        self.pin_head(erase.checkpoint)
        if self.scoped:
            reconcile_author_exclusions_stopped(
                self.archive.repository, self.vault_db, self.author_key, self.witness, self.checkpoint
            )
        self.pilot.ingress.invalidate_vault_author(REMOVED_AUTHOR)
        survivors = 2 + 2 * self.with_attachments
        require(self.counts() == (survivors, int(self.with_attachments)), "Author erasure changed another author")
        return {"records": self.counts()[0]}

    def expiry(self):
        if self.media_ref is None:
            return {"supported": False}
        self.now = self.media_ref.expires_at
        intent = ErasureIntent(uuid4().hex, self.head.sequence, "expiry-through", self.now)
        erase = self.witness.apply_stopped(
            self.witness.sign(intent),
            self.vault_db,
            self.files,
            author_key=self.author_key,
            now=self.now,
        )
        self.pin_head(erase.checkpoint)
        require(self.counts() == (2, 0), "Expiry removed unrelated records or retained media")
        require(not tuple(self.files.root.iterdir()), "Expired ciphertext file not swept")
        return {"supported": True, "records": self.counts()[0]}

    def restore(self):
        source, digest = self.old_backup
        try:
            restore_paused(
                source,
                self.root / "stale",
                trusted_digest=digest,
                erasure_fence=self.pinned_witness,
                author_key=self.author_key,
            )
        except VaultBackupError:
            require(not (self.root / "stale").exists(), "An obsolete restore was published")
        else:
            raise AssertionError("Obsolete backup was accepted")
        source, digest = self.backup("after-erasure")
        restored = self.root / "restored"
        inventory = restore_paused(
            source,
            restored,
            trusted_digest=digest,
            erasure_fence=self.pinned_witness,
            author_key=self.author_key,
        )
        with closing(sqlite3.connect(restored / DATABASE)) as db:
            vault = SQLiteVaultStore(db, author_key=self.author_key)
            with self.pinned_witness() as head:
                head.require_applied(db, self.author_key)
            require(vault.paired_recipients_for_capture(OWNER) is None, "A restore resumed capture")
            require(
                db.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0] == 0, "Proof survived restore"
            )
            survivors = []
            identifiers = (row[0] for row in db.execute("SELECT record_id FROM private_vault_records_v2"))
            for identifier in identifiers:
                kept = vault.get(OWNER, identifier, now=self.now)
                require(
                    kept is not None and vault.get(LEGACY, identifier, now=self.now) is None,
                    "Restored history is outside owner scope",
                )
                survivors.append(
                    {"ref": asdict(kept.ref), "ciphertext": base64.b64encode(kept.ciphertext).decode("ascii")}
                )
        self.no_legacy_fallback()
        return {
            "paused": True,
            "obsolete_backup_refused": True,
            "survivors": survivors,
            "records": sum(records for _, records, _ in inventory.counts),
            "resources": resource_receipt(self.root),
        }


async def serve(setup: dict, root: Path):
    with socket(AF_INET, SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        candidate = setup.get("candidate")
        pilot = setup.get("pilot") is True
        pilot_root = Path(os.environ["VAULT_PILOT_PEER"]).resolve(strict=True) if pilot else None
        if pilot:
            require(candidate and setup.get("attachments") is True and pilot_root.is_dir(), "Need the local pilot peer")
        app = OwnerAcceptance(
            root,
            f"http://127.0.0.1:{port}",
            Path(os.environ["VAULT_AGE"]).resolve(strict=True),
            attachment_routes=setup.get("attachments") is True,
            audio_seconds=setup.get("audio_seconds", 2),
            retention=3600 if candidate else TTL,
            pilot_root=pilot_root,
            scoped=setup.get("scoped") is True,
        )
        if app.scoped:
            await app.connect(OWNER)
            for i, chat in enumerate((CHAT, MEDIA_AUTHOR, KEPT_AUTHOR), 50):
                await app.feed("business_message", app.message(OWNER, i, chat, DENIED_BODY))
            require(app.counts() == (0, 0), "No capture before review")
        supported = {
            "before-consent": app.before_consent,
            "initial-context": app.initial_context,
            "capture": app.capture,
            "erase-author": app.erase_author,
            "expire": app.expiry,
            "restore": app.restore,
        }
        try:
            with (
                patch.dict(telegram._PUBLIC_KEYS, app.pin, clear=True),
                pilot_transport(pilot_root) if pilot else nullcontext(),
            ):
                if pilot:
                    app.queue.start()
                    supported["pilot-result"] = app.pilot_result
                runner = web.AppRunner(app.web_app(candidate), access_log=None)
                await runner.setup()
                try:
                    await web.SockSite(runner, listener).start()
                    print(
                        json.dumps(
                            {
                                "origin": app.origin,
                                "owner": app.assertion(OWNER),
                                "legacy": app.assertion(LEGACY),
                                "owner_id": OWNER,
                                "legacy_id": LEGACY,
                                "retention": app.retention,
                            }
                        ),
                        flush=True,
                    )
                    while line := await asyncio.to_thread(sys.stdin.buffer.readline, 8192):
                        values = json.loads(line)
                        require(isinstance(values, dict) and set(values) == {"step"}, "Unsupported fixture command")
                        callback = supported[values["step"]]
                        result = callback()
                        if asyncio.iscoroutine(result):
                            result = await result
                        print(json.dumps(result), flush=True)
                finally:
                    await runner.cleanup()
        finally:
            await app.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vault-owner-acceptance-") as work:
        asyncio.run(serve(json.loads(sys.stdin.buffer.readline(8192)), Path(work).resolve()))
