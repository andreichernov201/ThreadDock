"""A stopped synthetic archive must never turn missing content into a message."""

import json
import sqlite3
from types import SimpleNamespace
from unittest import TestCase

from archive.repository import ArchiveRepository
from prototypes.private_vault.migration_source import LegacyArchive, MigrationRefused, ScopeCounts
from storage.database import SCHEMA


class HistoricalEventTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.repo = ArchiveRepository(SimpleNamespace(connection=self.db))
        for owner in (41, 42):
            self.repo.ensure_owner(owner)
            self.repo.update_owner(owner, {"enabled": True})
        now = 100
        self.repo.save_connection("fixture", 41, True, {}, connected_at=now)
        self.repo.save_connection("fixture2", 42, False, {}, connected_at=now)
        # Proven source paths, not ad-hoc hand-labelled rows.
        with self.db:
            self.chat = self.repo._capture_chat(41, "fixture", 91, "Before", "before", now)
            self.repo._update_chat_profile(self.chat, "After", "after", now + 1, None)
        from unittest.mock import patch

        with patch("archive.repository.time.time", return_value=now + 2):
            self.repo.delete_messages(41, "fixture", 91, [777], "After", "after")
            self.repo.delete_messages(42, "fixture2", 92, [888], "Other", "other")
        with self.db:
            self.db.execute("UPDATE archive_tasks SET status='done'")
        self.legacy = LegacyArchive(self.db, shared_owner_state=True, historical_events=True)

    def test_exact_metadata_and_inventory(self):
        self.assertEqual(self.legacy.historical_inventory(41), ScopeCounts(messages=1, events=2))
        self.assertEqual(self.legacy.inventory(41).retained, ScopeCounts())
        self.assertEqual(self.legacy.inventory(41).excluded_unretained, ScopeCounts())
        rows = list(self.legacy.standalone_events(41, retention_seconds=300, now=110))
        profile, unknown = rows
        self.assertEqual((profile.policy_subject, unknown.policy_subject), (91, 91))
        self.assertEqual((profile.expires_at, unknown.expires_at), (401, 402))
        self.assertNotIn("sender_id", unknown.capture)
        data = unknown.capture["historical_event"]
        self.assertEqual(data["telegram_id"], 777)
        self.assertEqual(data["occurred_at"], 102)
        self.assertIsNone(data["profile"])
        profile = profile.capture["historical_event"]
        self.assertIsNone(profile["telegram_id"])
        self.assertEqual(
            profile["profile"],
            {
                "before": {"title": "Before", "username": "before"},
                "after": {"title": "After", "username": "after"},
            },
        )
        self.assertNotEqual(data["source_event_id"], profile["source_event_id"])
        self.assertEqual(self.legacy.historical_inventory(42), ScopeCounts(messages=1, events=1))
        self.assertEqual(list(self.legacy.versions(41, retention_seconds=300, now=110)), [])
        with self.assertRaises(MigrationRefused):
            LegacyArchive(self.db, shared_owner_state=True).inventory(41)

    def test_no_revival_of_excluded_source(self):
        with self.db:
            self.db.execute("INSERT INTO archive_author_optouts VALUES (91, 103)")
        with self.assertRaises(MigrationRefused):
            self.legacy.historical_inventory(41)
        self.assertEqual(self.legacy.historical_inventory(42).events, 1)
        with self.db:
            self.db.execute("DELETE FROM archive_author_optouts")
        with self.assertRaisesRegex(MigrationRefused, "past its allowed retention"):
            list(self.legacy.standalone_events(41, retention_seconds=3, now=110))

    def test_rejects_mislabeled_message_and_profile(self):
        with self.db:
            self.db.execute("UPDATE archive_messages SET body='fabricated body' WHERE owner_id=41")
        with self.assertRaisesRegex(MigrationRefused, "unknown-deletion shape"):
            self.legacy.inventory(41)
        with self.db:
            self.db.execute("UPDATE archive_messages SET body='' WHERE owner_id=41")
            self.db.execute(
                "UPDATE archive_events SET payload=? WHERE kind='profile' AND owner_id=41",
                (
                    json.dumps(
                        {
                            "before": {"title": "Before", "username": "before"},
                            "after": {"title": "Tampered", "username": "after"},
                        }
                    ),
                ),
            )
        with self.assertRaisesRegex(MigrationRefused, "profile event provenance"):
            self.legacy.historical_inventory(41)

    def test_connection_must_belong_to_owner_but_may_be_retired(self):
        self.assertEqual(self.legacy.historical_inventory(42).events, 1)
        with self.db:
            self.db.execute("UPDATE archive_connection_details SET owner_id=42 WHERE connection_id='fixture'")
        with self.assertRaisesRegex(MigrationRefused, "scope"):
            self.legacy.historical_inventory(41)
