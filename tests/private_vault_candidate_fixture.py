"""Loopback composition of the actual candidate, with two signed synthetic accounts."""

import asyncio
import hashlib
import hmac
import json
import socket
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode

from aiohttp import web

from archive import telegram_identity as telegram
from archive.auth import hash_pin
from archive.private_vault_candidate import CandidateAssets, PrivateVaultCandidateWeb
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.web import create_web_app
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from tests.private_vault_attachment_fixture import AttachmentReadFixture
from tests.private_vault_read_fixture import record_id

OWNERS = {41, 42}
ERASED_AUTHOR = 314
AUDIO_RECORD = 7
TEXT_MARKER = "Synthetic candidate visible history"
ERASE_MARKER = "Synthetic candidate erased history"


def launch(fixture: AttachmentReadFixture, owner_id: int, *, age: int = 0, legacy_only: bool = False) -> str:
    fields = dict(parse_qsl(fixture.assertion(owner_id, age=age)))
    if legacy_only:
        fields.pop("signature")
    signed = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", fixture.service.settings.token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, signed.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


async def operation(fixture: AttachmentReadFixture, body: dict) -> dict:
    owner = body["owner"]
    if owner not in OWNERS:
        raise ValueError("Invalid fixture account")
    action = body["op"]
    if action == "launch":
        return {"assertion": launch(fixture, owner, age=body.get("age", 0), legacy_only=body.get("legacy_only", False))}
    if action == "capture":
        now = int(time.time())
        state = fixture.vault.paired_status(owner)
        while now <= state.capture_after:
            await asyncio.sleep(0.1)
            now = int(time.time())
        fixture.add(owner, record_id(1), TEXT_MARKER, born=now, live=True, edited=True)
        fixture.add(owner, record_id(2), ERASE_MARKER, born=now + 1, live=True, author=ERASED_AUTHOR)
        await fixture.add_attachment(owner, AUDIO_RECORD, born=now + 92, edited=True)
    elif action == "inline-media":
        import subprocess

        from archive.private_vault import PrivateVaultWriter
        from prototypes.private_vault.timeline_rehearsal import capture

        now = int(time.time())
        while now <= fixture.vault.paired_status(owner).capture_after:
            await asyncio.sleep(0.1)
            now = int(time.time())
        for index, (kind, mime, options) in enumerate(
            (
                ("voice", "audio/ogg", ["-t", "1", "-c:a", "libopus", "-f", "ogg"]),
                ("photo", "image/png", ["-frames:v", "1", "-c:v", "png", "-f", "image2pipe"]),
                ("video", "video/webm", ["-t", "1", "-c:v", "libvpx", "-f", "webm"]),
            )
        ):
            source = "anullsrc=r=48000:cl=mono" if kind == "voice" else "testsrc2=s=160x96:r=5"
            data = subprocess.check_output(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, *options, "pipe:1"],
                timeout=10,
            )
            await fixture.add_attachment(
                owner,
                20 + index,
                born=now + 91 + index,
                edited=False,
                sample=(kind, "sample." + mime.split("/")[1], mime, data),
            )
            # A deletion marker carries no bytes. The browser may show only
            # the preceding version of that message, while it remains available.
            recipient = fixture.vault.paired_recipients_for_capture(owner).record
            writer = PrivateVaultWriter(fixture.sealer, fixture.vault.paired_writes())
            value = capture(owner, "", 30 + index, message_id=20 + index, fixture_time=now + 91 + index)
            value.update(title="Саша Волков", username="s_volkov", deleted_update=True, changed_at=now + 5 + index * 60)
            value["payload"]["media"] = []
            ref = recipient.record_ref(
                record_id(30 + index), now + fixture.vault.paired_status(owner).retention_seconds
            )
            permit = fixture.vault.prepare_author(ref, owner, now)
            writer.publish(writer.prepare(recipient, ref, value, now=now), now=now, author=permit)
    elif action == "historical":
        from archive.private_vault import PrivateVaultWriter
        from prototypes.private_vault.migration_source import LegacyArchive

        now = int(time.time())
        state = fixture.vault.paired_status(owner)
        while now <= state.capture_after:
            await asyncio.sleep(0.1)
            now = int(time.time())
        repository = fixture.service.repository
        # The actual legacy writers produce the only allowed event shapes.
        repository.update_owner(owner, {"enabled": True})
        peer = 9123
        repository.save_connection("historical-fixture", owner, False, {}, connected_at=now)
        with repository.db:
            chat = repository._capture_chat(owner, "historical-fixture", peer, "Before", "before", now)
            repository._update_chat_profile(chat, "After", "after", now, None)
        with patch("archive.repository.time.time", return_value=now):
            repository.delete_messages(owner, "historical-fixture", peer, [701], "After", "after")
        with repository.db:
            message = repository.db.execute(
                "SELECT id FROM archive_messages WHERE owner_id=? AND telegram_id=?", (owner, 701)
            ).fetchone()[0]
            repository.favorite(owner, message, True)
            repository.db.execute("UPDATE archive_tasks SET status='done'")
        events = LegacyArchive(repository.db, shared_owner_state=True, historical_events=True)
        recipient = fixture.vault.paired_recipients_for_capture(owner).record
        writer = PrivateVaultWriter(fixture.sealer, fixture.vault.paired_writes())
        for event in events.standalone_events(owner, retention_seconds=state.retention_seconds, now=now):
            ref = recipient.record_ref(record_id(event.source_id + 100), event.expires_at)
            permit = fixture.vault.prepare_author(ref, event.policy_subject, now)
            writer.publish(writer.prepare(recipient, ref, event.capture, now=now), now=now, author=permit)
    elif action == "feed-style":
        from archive.private_vault import PrivateVaultWriter
        from prototypes.private_vault.timeline_rehearsal import capture

        now = int(time.time())
        while now <= fixture.vault.paired_status(owner).capture_after:
            await asyncio.sleep(0.1)
            now = int(time.time())
        recipient = fixture.vault.paired_recipients_for_capture(owner).record
        retention = fixture.vault.paired_status(owner).retention_seconds
        writer = PrivateVaultWriter(fixture.sealer, fixture.vault.paired_writes())
        for index, (title, username, before, after) in enumerate(
            (
                ("Анна Смирнова", "anna_sm", "Я у входа", "Я у главного входа"),
                ("Олег Миронов", "oleg_m", "Скину адрес чуть позже", None),
                ("Даша Лебедева", "dasha_l", "Встречаемся в шесть?", "Встречаемся в половине седьмого?"),
                ("Илья Соколов", "ilya_s", "Уже выехал", None),
                ("Мария Орлова", "m_orlova", "Забронировала на пятницу", "Забронировала столик на субботу"),
            )
        ):
            for step in (0, 1):
                update = 2 * index + step + 1
                value = capture(
                    owner,
                    (after if step else before) or "",
                    update,
                    edited=bool(step and after),
                    chat_id=200 + index,
                    message_id=100 + index,
                    fixture_time=now + 90 + index * 120,
                )
                value.update(
                    title=title,
                    username=username,
                    changed_at=now + index * 120 + step * 60,
                    deleted_update=bool(step and not after),
                )
                value["payload"]["media"] = []
                ref = recipient.record_ref(record_id(update), now + retention)
                permit = fixture.vault.prepare_author(ref, owner, now)
                writer.publish(writer.prepare(recipient, ref, value, now=now), now=now, author=permit)
    elif action == "multi-page-history":
        from archive.private_vault import PrivateVaultWriter
        from prototypes.private_vault.timeline_rehearsal import capture

        now = int(time.time())
        while now <= fixture.vault.paired_status(owner).capture_after:
            await asyncio.sleep(0.1)
            now = int(time.time())
        count = body.get("records", 275)
        if count not in {275, 788}:
            raise ValueError("Invalid fixture history count")
        # Opaque cursor keys are independent of event chronology; in this one
        # real message group the original is on page one and its edit is last.
        ranks = [(index * 73) % count for index in range(count)]
        last = ranks.index(count - 1)
        ranks[-1], ranks[last] = ranks[last], ranks[-1]
        recipient = fixture.vault.paired_recipients_for_capture(owner).record
        retention = fixture.vault.paired_status(owner).retention_seconds
        writer = PrivateVaultWriter(fixture.sealer, fixture.vault.paired_writes())
        for index, rank in enumerate(ranks):
            marker = f"Scoped history {rank:03}"
            identifier = record_id(1000 + index)
            if rank not in {0, count - 1}:
                fixture.add(owner, identifier, marker, born=now + rank, live=True)
                continue
            edited = rank == count - 1
            value = capture(owner, marker, index + 1, edited=edited, fixture_time=now + 90)
            value["changed_at"] = now + rank
            ref = recipient.record_ref(identifier, now + retention)
            permit = fixture.vault.prepare_author(ref, owner, now)
            writer.publish(writer.prepare(recipient, ref, value, now=now), now=now, author=permit)
    elif action == "erase-author":
        fixture.erase_author(ERASED_AUTHOR)
    elif action == "revoke":
        fixture.archive_db.connection.execute("DELETE FROM archive_sessions WHERE owner_id=?", (owner,))
        fixture.archive_db.connection.commit()
    else:
        raise ValueError("Unknown fixture operation")
    return {"ok": True}


async def serve(setup: dict, directory: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as local:
        local.bind(("127.0.0.1", 0))
        port = local.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        fx = AttachmentReadFixture(directory, web_origin=origin, age_path=Path(setup["age"]))
        try:
            for owner in OWNERS:
                fx.service.repository.ensure_owner(owner, "ru")
            secret, salt = hash_pin("463812")
            with fx.service.repository.db:
                fx.service.repository.db.execute(
                    "UPDATE archive_owners SET pin_hash=?,pin_salt=? WHERE owner_id=42",
                    (secret, salt),
                )
            managed = SQLiteManagedCiphertextHistory(
                fx.history, witness=fx.witness, expected_erasure=lambda: fx.erasure_checkpoint
            )
            assets = CandidateAssets.load(Path(setup["compiled"]), manifest_sha256=setup["manifest"])
            paired = PairedPrivateVaultWeb(fx.enrollment)
            default = create_web_app(fx.service)
            assert all(not resource.canonical.startswith("/private-vault") for resource in default.router.resources())
            if setup.get("account"):
                from types import SimpleNamespace

                from archive.vault_runtime import OwnerClear

                fx.service._ingress = SimpleNamespace(invalidate_vault_connection=lambda owner: None)
                fx.service.vault_runtime = SimpleNamespace(
                    service=fx.service,
                    db=fx.vault_db,
                    files=fx.files,
                    witness=fx.witness,
                    author_key=fx.author_key,
                    head=lambda: fx.erasure_checkpoint,
                    pin=lambda head: setattr(fx, "erasure_checkpoint", head),
                    account_wrap=lambda owner: hashlib.sha256(str(owner).encode()).hexdigest(),
                )
                fx.service.vault_runtime.clear = OwnerClear(fx.service.vault_runtime)
            app = create_web_app(
                fx.service,
                paired_vault=paired,
                vault_candidate=PrivateVaultCandidateWeb(assets, views=managed, attachments=fx.reader),
            )
            with patch.dict(telegram._PUBLIC_KEYS, fx.pin, clear=True):
                runner = web.AppRunner(app, access_log=None)
                await runner.setup()
                try:
                    await web.SockSite(runner, local).start()
                    print(json.dumps({"origin": origin}), flush=True)
                    while line := await asyncio.to_thread(sys.stdin.buffer.readline):
                        result = await operation(fx, json.loads(line))
                        print(json.dumps(result), flush=True)
                finally:
                    await runner.cleanup()
        finally:
            fx.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vault-candidate-app-") as work:
        asyncio.run(serve(json.loads(sys.stdin.buffer.readline(16_384)), Path(work)))
