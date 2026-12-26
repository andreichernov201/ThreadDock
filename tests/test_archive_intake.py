from unittest import TestCase

from aiogram.types import Message

from archive.intake import captured_messages


class ArchiveIntakeTests(TestCase):
    def message(self, **overrides):
        return {
            "message_id": 11,
            "date": 1760000000,
            "chat": {"id": 20, "type": "private", "first_name": "Synthetic", "username": "fixture_peer"},
            "from": {"id": 20, "first_name": "Synthetic", "is_bot": False},
            "business_connection_id": "fixture-connection",
            "text": "synthetic note",
        } | overrides

    def capture(self, raw, *, excluded=()):
        return list(
            captured_messages(
                Message.model_validate(raw),
                owner_id=10,
                edited=False,
                update_id=30,
                author_excluded=lambda sender: sender in excluded,
            )
        )

    def test_primary_before_reply_with_distinct_update_contexts(self):
        reply = self.message(message_id=7, edit_date=1760000001, business_connection_id=None)
        head, nested = self.capture(self.message(reply_to_message=reply))
        self.assertEqual((head["telegram_id"], head["update_id"], head["title"]), (11, 30, "Synthetic"))
        self.assertFalse(head["edited_update"])
        self.assertFalse(head["captured_from_reply"])
        self.assertEqual((nested["telegram_id"], nested["update_id"], nested["changed_at"]), (7, None, 1760000001))
        self.assertTrue(nested["edited_update"])
        self.assertTrue(nested["captured_from_reply"])

    def test_opted_out_author_and_unrelated_reply_are_excluded(self):
        self.assertEqual(self.capture(self.message(), excluded=(20,)), [])
        for reply in (
            self.message(message_id=7, business_connection_id="unrelated"),
            self.message(message_id=7, chat={"id": 21, "type": "private"}),
            self.message(message_id=0),
        ):
            with self.subTest(reply=reply):
                self.assertEqual(
                    [item["telegram_id"] for item in self.capture(self.message(reply_to_message=reply))], [11]
                )

    def test_reply_does_not_restore_live_location_edits(self):
        reply = self.message(
            message_id=7,
            edit_date=1760000001,
            location={"longitude": 11.0, "latitude": 12.0},
            text=None,
        )
        self.assertEqual([item["telegram_id"] for item in self.capture(self.message(reply_to_message=reply))], [11])
