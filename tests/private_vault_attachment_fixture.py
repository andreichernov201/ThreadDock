"""Synthetic ordinary capture and scoped HTTP service for attachment checks."""

import asyncio
import hashlib
import io
import json
import secrets
import sys
import tempfile
import wave
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from aiohttp import web

from archive import telegram_identity as telegram
from archive.private_vault import AGE_MAGIC, PrivateVaultWriter
from archive.private_vault_attachment_http import private_vault_attachment_routes
from archive.private_vault_http_access import PRIVATE_VAULT_HTTP_ACCESS
from archive.private_vault_media import CHUNK_BYTES, Attachment, CiphertextFile
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_read_http import private_vault_managed_timeline_routes
from archive.web import create_web_app
from prototypes.private_vault.attachment_read_adapter import SQLiteCiphertextAttachments
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.erasure_authority import ErasureIntent, SQLiteErasureWitness
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from tests.private_vault_read_fixture import CiphertextReadFixture, record_id

MEDIA_FILENAME = "synthetic-private-placeholder.wav"
MEDIA_TYPE = "audio/wav"


class TransportFixtureSealer:
    """Policy tests use opaque dummy bytes; client interop uses actual age."""

    async def seal_stream(self, key, chunks, output, *, output_limit, timeout):
        digest = hashlib.sha256()
        size = len(AGE_MAGIC)
        output.write(AGE_MAGIC)
        async for part in chunks:
            digest.update(part)
            opaque = b"\0" * len(part)
            output.write(opaque)
            size += len(opaque)
        tag = digest.digest()
        output.write(tag)
        return CiphertextFile(
            size + len(tag), hashlib.sha256(AGE_MAGIC + b"\0" * (size - len(AGE_MAGIC)) + tag).hexdigest()
        )


def fixture_audio() -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(1)
        audio.setframerate(44_100)
        audio.writeframes(b"\x80" * 88_200)
    return output.getvalue()


class AttachmentReadFixture(CiphertextReadFixture):
    def __init__(self, path: Path, *, web_origin: str = "", age_path: Path | None = None):
        restorable, authority = path / "restorable", path / "authority"
        restorable.mkdir(mode=0o700)
        authority.mkdir(mode=0o700)
        super().__init__(restorable, web_origin=web_origin)
        self.files = CiphertextFiles(restorable / "objects")
        self.witness = SQLiteErasureWitness(
            authority, restorable, lineage=uuid4().hex, authority_key=secrets.token_bytes(32)
        )
        self.witness.bootstrap_stopped(self.vault_db, author_key=self.author_key)
        with self.witness.fence() as head:
            self.erasure_checkpoint = head.checkpoint
        self.reader = SQLiteCiphertextAttachments(
            self.history, self.files, witness=self.witness, expected_erasure=lambda: self.erasure_checkpoint
        )
        if age_path is None:
            self.media_sealer = TransportFixtureSealer()
        else:
            from prototypes.private_vault.age_sealer import AgeSealer

            self.media_sealer = AgeSealer(age_path.resolve(strict=True))

    def app(self, *, mounted: bool = True, reader=None):
        if not mounted:
            return super().app(mounted=False)
        app = create_web_app(self.service, paired_vault=PairedPrivateVaultWeb(self.enrollment))
        access = app[PRIVATE_VAULT_HTTP_ACCESS]
        timeline = SQLiteManagedCiphertextHistory(
            self.history, witness=self.witness, expected_erasure=lambda: self.erasure_checkpoint
        )
        app.add_routes(private_vault_managed_timeline_routes(access, timeline))
        app.add_routes(private_vault_attachment_routes(access, reader or self.reader))
        return app

    def erase_author(self, owner_id: int) -> None:
        with self.witness.fence() as head:
            intent = ErasureIntent(
                uuid4().hex,
                head.checkpoint.sequence,
                "author-optout",
                self.now,
                AuthorLedger(self.vault_db, self.author_key).exclusion(owner_id),
                head.author_checkpoint.revision,
            )
        receipt = self.witness.apply_stopped(
            self.witness.sign(intent), self.vault_db, self.files, author_key=self.author_key, now=self.now
        )
        self.erasure_checkpoint = receipt.checkpoint
        self.authority = self.vault.author_checkpoint()

    async def add_attachment(
        self, owner_id, number=1, *, ordinary=True, born=None, sample=None, edited=False, display_flags=None
    ):
        from prototypes.private_vault.timeline_rehearsal import capture

        now = self.now if born is None else born
        kind, filename, mime, data = sample or ("audio", MEDIA_FILENAME, MEDIA_TYPE, fixture_audio())
        writer_port = self.vault.paired_writes()
        peers = self.vault.paired_recipients_for_capture(owner_id)
        item = capture(owner_id, "Synthetic private attachment", number, edited=edited, fixture_time=now)
        if edited:
            item["original_missing"] = True
        if sample:
            item.update(title="Саша Волков", username="s_volkov", telegram_id=number)
            item["payload"]["body"] = "" if kind == "voice" else "Вид с набережной"
        retention = self.vault.paired_status(owner_id).retention_seconds
        parent = peers.record.record_ref(record_id(number), int(item["sent_at"]) + retention)
        child = peers.attachment.record_ref(record_id(number + 100), parent.expires_at)
        protected, temporary = display_flags if display_flags is not None else (not ordinary, None)
        if display_flags is not None:
            item["payload"].update(protected=protected, ephemeral=temporary is not None, temporary_kind=temporary)
        media = Attachment(
            owner_id, parent.record_id, filename, mime, len(data), protected=protected, ephemeral=temporary is not None
        )
        item["payload"]["media"] = [
            {
                "attachment_id": child.record_id,
                "kind": kind,
                "filename": media.filename,
                "mime_type": mime,
                "size": len(data),
            }
        ]
        writer = PrivateVaultWriter(self.sealer, writer_port)
        record = writer.prepare(peers.record, parent, item, now=now)
        permit = self.vault.prepare_author(parent, owner_id, int(item["sent_at"]))

        async def chunks():
            for offset in range(0, len(data), CHUNK_BYTES):
                yield data[offset : offset + CHUNK_BYTES]

        async with self.files.stage(
            peers.attachment, child, media, chunks(), self.media_sealer, now=now, max_bytes=len(data), timeout=5
        ) as staged:
            if ordinary:
                writer_port.append_capture(record, staged, self.files, now=now, author=permit, quota_bytes=1_000_000)
            else:
                writer.publish(record, now=now, author=permit)
                writer_port.append_attachment(staged, self.files, now=now)
        return parent, child


async def serve(setup: dict, root: Path) -> None:
    fx = AttachmentReadFixture(root, web_origin=setup["origin"], age_path=Path(setup["age"]))
    try:
        for account in setup["owners"]:
            fx.seed(account["scope"], account["recipients"]["record"], account["recipients"]["attachment"])
        owner_id = setup["owners"][0]["scope"]["owner_id"]
        parent, child = await fx.add_attachment(owner_id)
        blocked_parent, blocked_child = await fx.add_attachment(owner_id, 2, ordinary=False)
        sessions = [fx.session(account["scope"]["owner_id"]) for account in setup["owners"]]
        with patch.dict(telegram._PUBLIC_KEYS, fx.pin, clear=True):
            runner = web.AppRunner(fx.app(), access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, "127.0.0.1", 0).start()
                print(
                    json.dumps(
                        {
                            "port": runner.addresses[0][1],
                            "sessions": sessions,
                            "parentRef": asdict(parent),
                            "attachmentRef": asdict(child),
                            "blockedParentRef": asdict(blocked_parent),
                            "blockedAttachmentRef": asdict(blocked_child),
                        }
                    ),
                    flush=True,
                )
                await asyncio.to_thread(sys.stdin.buffer.readline)
            finally:
                await runner.cleanup()
    finally:
        fx.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vault-attachment-fixture-") as work:
        setup = json.loads(sys.stdin.buffer.readline(16_384))
        asyncio.run(serve(setup, Path(work).resolve()))
