import json
import uuid
from dataclasses import asdict, replace
from unittest import TestCase
from unittest.mock import Mock

from archive.intake import CapturedMessage
from archive.private_vault import (
    MAX_RECORD_BYTES,
    RECORD_FORMAT,
    CiphertextWriter,
    MissingVaultRecipient,
    PrivateVaultWriter,
    RecordSealer,
    VaultRecipient,
)


class PrivateVaultWriterTests(TestCase):
    def setUp(self):
        vault = uuid.uuid4().hex
        self.recipient = VaultRecipient(17, vault, 1, 1, "test-adapter-public-recipient")
        self.ref = self.recipient.record_ref(uuid.uuid4().hex, 200)
        self.capture = CapturedMessage(
            owner_id=17,
            connection_id="fixture-route",
            source_chat_id=19,
            title="Fixture owner",
            username="fixture",
            telegram_id=23,
            sent_at=100,
            changed_at=100,
            outgoing=False,
            sender_id=19,
            media_group=None,
            payload={"body": "synthetic note", "media": []},
            captured_from_reply=False,
            edited_update=False,
            update_id=1,
        )
        self.sealer = Mock(spec_set=RecordSealer)
        self.sealer.seal.return_value = b"sealed-fixture"
        self.store = Mock(spec_set=CiphertextWriter)
        self.writer = PrivateVaultWriter(self.sealer, self.store)

    def test_prepare_seals_every_field_and_retry_reuses_one_envelope(self):
        record = self.writer.prepare(self.recipient, self.ref, self.capture, now=101)
        recipient, plaintext = self.sealer.seal.call_args.args
        self.assertEqual(self.sealer.seal.call_args.kwargs, {"info": self.ref.seal_info(self.recipient.owner_id)})
        self.assertEqual(recipient, self.recipient.public_key)
        self.assertEqual(
            json.loads(plaintext),
            {"format": RECORD_FORMAT, "kind": "message", "ref": asdict(self.ref), "capture": self.capture},
        )
        self.store.append.assert_not_called()
        self.assertNotIn("sealed-fixture", repr(record))
        self.store.append.side_effect = [ConnectionError("fixture"), True]
        with self.assertRaises(ConnectionError):
            self.writer.publish(record, now=102)
        self.assertTrue(self.writer.publish(record, now=103))
        self.assertEqual(self.sealer.seal.call_count, 1)
        self.assertEqual([call.args for call in self.store.append.call_args_list], [(record,), (record,)])

    def test_missing_or_mismatched_recipient_never_selects_another_writer(self):
        attempts = [
            (None, MissingVaultRecipient),
            (replace(self.recipient, owner_id=18), ValueError),
            (replace(self.recipient, vault_id=uuid.uuid4().hex), ValueError),
            (replace(self.recipient, key_epoch=2), ValueError),
            (replace(self.recipient, consent_epoch=2), ValueError),
            (replace(self.recipient, public_key="wrong-fixture-key"), ValueError),
        ]
        for recipient, error in attempts:
            with self.subTest(recipient=recipient), self.assertRaises(error):
                self.writer.prepare(recipient, self.ref, self.capture, now=101)
        self.sealer.seal.assert_not_called()
        self.store.append.assert_not_called()

    def test_expired_or_oversize_record_is_refused_before_encryption(self):
        with self.assertRaisesRegex(ValueError, "expired"):
            self.writer.prepare(self.recipient, self.ref, self.capture, now=200)
        self.capture["payload"]["body"] = "x" * MAX_RECORD_BYTES
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.writer.prepare(self.recipient, self.ref, self.capture, now=101)
        self.sealer.seal.assert_not_called()
        self.store.append.assert_not_called()

    def test_failed_encryption_cannot_write_plaintext(self):
        self.sealer.seal.side_effect = OSError("fixture sealing error")
        with self.assertRaises(OSError):
            self.writer.prepare(self.recipient, self.ref, self.capture, now=101)
        with self.assertRaises(TypeError):
            self.writer.publish(self.capture, now=101)
        self.store.append.assert_not_called()
