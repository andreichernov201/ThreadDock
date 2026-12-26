"""Seal synthetic record and attachment fixtures using only public recipients."""

import argparse
import asyncio
import base64
import io
import shutil
import sqlite3
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from archive.intake import CapturedMessage, captured_messages
from archive.private_vault import PrivateVaultWriter, VaultRecipient
from archive.private_vault_media import Attachment, attachment_header, attachment_plaintext
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.rehearsal import NOW, RETAIN_SECONDS, fixture, receive, require, send
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore


async def seal_attachment(recipient: VaultRecipient, parent_id: str, age: Path) -> dict:
    data = b"Synthetic text attachment from the same vault."
    ref = recipient.record_ref(uuid4().hex, NOW + RETAIN_SECONDS)
    media = Attachment(recipient.owner_id, parent_id, "fixture.txt", "text/plain", len(data))
    header = attachment_header(recipient, ref, media, max_bytes=len(data), now=NOW)

    async def source():
        yield data

    with io.BytesIO() as output:
        await AgeSealer(age).seal_stream(
            recipient.public_key,
            attachment_plaintext(header, source(), len(data)),
            output,
            output_limit=16 * 1024,
            timeout=10,
        )
        return {"ref": asdict(ref), "ciphertext": base64.b64encode(output.getvalue()).decode("ascii")}


def seal_records(recipient: VaultRecipient, captures: list[CapturedMessage]) -> list[dict]:
    records = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(EXPERIMENT_SCHEMA)
        # As in a verified account, this temporary slot already has a record recipient.
        db.execute(
            """INSERT INTO private_vaults(owner_id,vault_id,public_key,key_epoch,consent_epoch,
                   capture_enabled,retention_seconds) VALUES(?,?,?,?,?,1,?)""",
            (
                recipient.owner_id,
                recipient.vault_id,
                recipient.public_key,
                recipient.key_epoch,
                recipient.consent_epoch,
                RETAIN_SECONDS,
            ),
        )
        db.commit()
        writer = PrivateVaultWriter(HpkeSealer(), SQLiteVaultStore(db))
        for capture in captures:
            ref = recipient.record_ref(uuid4().hex, NOW + RETAIN_SECONDS)
            record = writer.prepare(recipient, ref, capture, now=NOW)
            require(writer.publish(record, now=NOW), "Cannot publish synthetic HPKE record")
            records.append({"ref": asdict(ref), "ciphertext": base64.b64encode(record.ciphertext).decode("ascii")})
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--age", default="age")
    executable = shutil.which(parser.parse_args().age)
    if executable is None:
        parser.error("Install official age 1.4 or set VAULT_AGE to its executable")
    request = receive()
    scope = request["scope"]
    recipients = request["recipients"]
    record_key = VaultRecipient(**scope, consent_epoch=1, public_key=recipients["record"])
    capture = list(
        captured_messages(
            fixture(record_key.owner_id),
            owner_id=record_key.owner_id,
            edited=False,
            update_id=51,
            author_excluded=lambda _: False,
        )
    )
    (record,) = seal_records(record_key, capture)
    attachment_key = VaultRecipient(**scope, consent_epoch=1, public_key=recipients["attachment"])
    # The browser checks the attachment independently; no dual-key store is active.
    attachment = asyncio.run(seal_attachment(attachment_key, record["ref"]["record_id"], Path(executable).resolve()))
    send("ciphertexts", {"record": record, "attachment": attachment})


if __name__ == "__main__":
    main()
