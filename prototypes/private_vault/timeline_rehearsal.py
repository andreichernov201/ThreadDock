"""Produce synthetic timeline ciphertext. The fixture accepts no private key."""

import base64
import json
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import uuid4

from archive.intake import CapturedMessage, captured_messages
from archive.private_vault import RECORD_FORMAT, VaultRecipient
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.recovery_rehearsal import seal_records
from prototypes.private_vault.rehearsal import NOW, RETAIN_SECONDS, fixture, receive, send


def capture(
    owner_id: int,
    body: str,
    update_id: int,
    *,
    edited: bool = False,
    connection: str = "fixture-route",
    chat_id: int = 102,
    message_id: int = 5,
    temporary: bool = False,
    fixture_time: int = NOW,
) -> CapturedMessage:
    sample = fixture(owner_id)
    update = {
        "message_id": message_id,
        "caption": body,
        "chat": sample.chat.model_copy(update={"id": chat_id}),
        "date": datetime.fromtimestamp(fixture_time - 90, UTC),
        "edit_date": datetime.fromtimestamp(fixture_time - 60, UTC) if edited else None,
        "business_connection_id": connection,
    }
    if temporary:
        update.update(has_protected_content=True, ttl_seconds=20)
    (value,) = captured_messages(
        sample.model_copy(update=update),
        owner_id=owner_id,
        edited=edited,
        update_id=update_id,
        author_excluded=lambda _: False,
    )
    return value


def rejection_record(recipient: VaultRecipient, public_key: str, kind: str, value: CapturedMessage) -> dict:
    """A valid envelope with an unsupported event kind or the other fixture's public key."""
    ref = recipient.record_ref(uuid4().hex, NOW + RETAIN_SECONDS)
    wire_ref = asdict(ref)
    plaintext = json.dumps(
        {"format": RECORD_FORMAT, "kind": kind, "ref": wire_ref, "capture": value}, ensure_ascii=False
    ).encode()
    encrypted = HpkeSealer().seal(public_key, plaintext, info=ref.seal_info(recipient.owner_id))
    return {"ref": wire_ref, "ciphertext": base64.b64encode(encrypted).decode("ascii")}


def main() -> None:
    first, second = [
        VaultRecipient(**item["scope"], consent_epoch=1, public_key=item["recipient"]) for item in receive()
    ]
    owner = first.owner_id
    original = capture(owner, "Исходный текст альфа", 40)
    earlier = capture(owner, "Прежняя правка гамма", 41, edited=True)
    latest = capture(owner, "Правка бета <img src=https://fixture.invalid/no>", 42, edited=True, temporary=True)
    another_route = capture(owner, "Другое подключение", 43, connection="fixture-other-route")
    another_chat = capture(owner, "Другой чат", 44, chat_id=103)
    missing_original = capture(owner, "Правка без исходного сообщения", 45, edited=True, message_id=6)
    message = capture(owner, "Эта строка не должна появиться", 46, message_id=7)
    indexed = seal_records(first, [original, earlier, latest, another_route, another_chat, missing_original, message])
    first_records = dict(
        zip(("original", "earlier", "latest", "route", "chat", "edit_only", "tampered"), indexed, strict=True)
    )
    (other,) = seal_records(second, [capture(second.owner_id, "Запись второго владельца", 40)])
    send(
        "timeline",
        {
            **first_records,
            "other": other,
            "wrong_key": rejection_record(first, second.public_key, "message", message),
            "unsupported": rejection_record(first, first.public_key, "deleted", message),
        },
    )


if __name__ == "__main__":
    main()
