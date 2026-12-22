"""Shared synthetic setup for ciphertext HTTP tests and the local Chromium rehearsal."""

import asyncio
import base64
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from aiohttp import web

from archive import telegram_identity as telegram
from archive.config import ArchiveSettings
from archive.private_vault import PrivateVaultWriter
from archive.private_vault_http_access import PRIVATE_VAULT_HTTP_ACCESS
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_pairs import PairedVaultEnrollment
from archive.private_vault_read_http import private_vault_timeline_routes
from archive.service import ArchiveService
from archive.web import create_web_app
from config import Settings
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from storage.database import Database


class CiphertextReadFixture:
    def __init__(self, path: Path, *, web_origin: str = ""):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from prototypes.private_vault.age_sealer import AgeSealer
        from prototypes.private_vault.hpke_sealer import HpkeSealer
        from prototypes.private_vault.timeline_store import SQLiteCiphertextHistory

        self.key = Ed25519PrivateKey.generate()
        self.pin = {telegram.TelegramEnvironment.PRODUCTION: self.key.public_key().public_bytes_raw()}
        self.now = int(time.time())
        self.bot = SimpleNamespace(id=123456)
        settings = Settings(token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", data_dir=path)
        self.archive_db = Database(path / "synthetic-archive.sqlite3", path)
        self.service = ArchiveService(settings, self.archive_db, self.bot, ArchiveSettings(public_url=web_origin))
        self.vault_db = sqlite3.connect(path / "synthetic-vault.sqlite3", timeout=1)
        self.vault_db.executescript(EXPERIMENT_SCHEMA)
        self.author_key = secrets.token_bytes(32)
        self.vault = SQLiteVaultStore(self.vault_db, author_key=self.author_key)
        self.vault.initialize_author_policy()
        self.authority = self.vault.author_checkpoint()
        self.sealer = HpkeSealer()
        age = Path(os.environ.get("VAULT_AGE", "/usr/bin/age")).resolve()
        self.enrollment = PairedVaultEnrollment(self.vault, self.sealer, AgeSealer(age))
        self.history = SQLiteCiphertextHistory(
            self.vault_db, author_key=self.author_key, trusted_head=lambda: self.authority
        )

    def close(self):
        self.vault_db.close()
        self.archive_db.close()

    def app(self, *, mounted: bool = True, history=None) -> web.Application:
        if not mounted:
            return create_web_app(self.service)
        app = create_web_app(self.service, paired_vault=PairedPrivateVaultWeb(self.enrollment))
        app.add_routes(private_vault_timeline_routes(app[PRIVATE_VAULT_HTTP_ACCESS], history or self.history))
        return app

    def seed(self, scope: dict, record: str, attachment: str | None) -> None:
        owner = scope["owner_id"]
        self.service.repository.ensure_owner(owner)
        with self.vault_db:
            self.vault_db.execute(
                """INSERT INTO private_vaults(owner_id,vault_id,public_key,attachment_public_key,key_epoch,consent_epoch,
                   capture_enabled,retention_seconds,capture_after) VALUES(?,?,?,?,?,1,1,600,?)""",
                (owner, scope["vault_id"], record, attachment, scope["key_epoch"], self.now - 3600),
            )

    def add(
        self,
        owner: int,
        record_id: str,
        message: str,
        *,
        update_id: int = 1,
        edited: bool = False,
        born: int | None = None,
        live: bool = False,
        author: int | None = None,
    ):
        from prototypes.private_vault.timeline_rehearsal import capture

        now = self.now if born is None else born
        value = capture(owner, message, update_id, edited=edited, fixture_time=now + 90 if live else now)
        if author is not None:
            value["sender_id"] = author
            value["outgoing"] = author == owner
        recipient = self.vault.paired_recipients_for_capture(owner).record
        ref = recipient.record_ref(record_id, int(value["sent_at"]) + self.vault.paired_status(owner).retention_seconds)
        writer = PrivateVaultWriter(self.sealer, self.vault.paired_writes())
        sealed = writer.prepare(recipient, ref, value, now=now)
        permit = self.vault.prepare_author(ref, owner if author is None else author, int(value["sent_at"]))
        writer.publish(sealed, now=now, author=permit)
        return sealed

    def assertion(self, owner: int, *, age: int = 0) -> str:
        fields = {
            "user": json.dumps({"id": owner, "first_name": "Synthetic vault user"}),
            "auth_date": str(int(time.time()) - age),
        }
        check = f"{self.bot.id}:WebAppData\n" + "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        signature = base64.urlsafe_b64encode(self.key.sign(check.encode())).decode().rstrip("=")
        return urlencode({"signature": signature, **fields})

    def session(self, owner: int) -> dict:
        token, csrf = self.service.repository.create_session(owner, 600)
        return {"token": token, "csrf": csrf, "init_data": self.assertion(owner)}


def record_id(number: int) -> str:
    return f"{number:012x}40008000{number:012x}"


async def serve(setup: dict, root: Path) -> None:
    fx = CiphertextReadFixture(root, web_origin=setup["origin"])
    try:
        sessions = []
        client_session = setup.get("mode") == "client-session"
        for index, owner in enumerate(setup["owners"]):
            if client_session:
                owner_id = owner
                fx.service.repository.ensure_owner(owner_id)
            else:
                context = owner["scope"]
                owner_id = context["owner_id"]
                fx.seed(context, owner["recipients"]["record"], owner["recipients"]["attachment"])
                fx.add(owner_id, record_id(1), f"Архив владельца {index + 1}")
                fx.add(owner_id, record_id(2), f"Правка владельца {index + 1}", update_id=2, edited=True)
            sessions.append(fx.session(owner_id))
        with patch.dict(telegram._PUBLIC_KEYS, fx.pin, clear=True):
            runner = web.AppRunner(fx.app(), access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, "127.0.0.1", 0).start()
                print(json.dumps({"port": runner.addresses[0][1], "sessions": sessions}), flush=True)
                while line := await asyncio.to_thread(sys.stdin.buffer.readline):
                    command = json.loads(line)
                    owner_id = command["owner_id"]
                    if not client_session or owner_id not in setup["owners"]:
                        raise ValueError("Invalid browser fixture operation")
                    if command["op"] == "session":
                        result = {"session": fx.session(owner_id)}
                    elif command["op"] == "capture":
                        # Only the actual paired consent endpoint can enable this writer.
                        state = fx.vault.paired_status(owner_id)
                        while int(time.time()) <= state.capture_after:
                            await asyncio.sleep(0.2)
                        fx.add(owner_id, record_id(1), "Запись из парного сеанса", born=int(time.time()), live=True)
                        result = {"ok": True}
                    else:
                        raise ValueError("Invalid browser fixture operation")
                    print(json.dumps(result), flush=True)
            finally:
                await runner.cleanup()
    finally:
        fx.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vault-read-fixture-") as work:
        setup = json.loads(sys.stdin.buffer.readline(8192))
        asyncio.run(serve(setup, Path(work).resolve()))
