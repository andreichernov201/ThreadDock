import unittest
from datetime import datetime

from archive.repository import ArchiveRepository
from archive.service import quiet_delay
from archive.timezones import date_bounds, local_timestamp
from tests.support import DatabaseFixture


def stamp(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


class ArchiveTimezoneTests(DatabaseFixture, unittest.TestCase):
    def test_existing_owner_keeps_fixed_offset_and_quiet_hours(self):
        repo = ArchiveRepository(self.database)
        repo.ensure_owner(10)
        repo.update_owner(10, {"utc_offset": 345, "quiet_start": 1320, "quiet_end": 420})
        for column in ("timezone_name", "timezone_auto"):
            repo.db.execute(f"ALTER TABLE archive_owners DROP COLUMN {column}")
        repo = ArchiveRepository(self.database)
        owner = repo.public_owner(10)
        self.assertEqual((owner["utc_offset"], owner["quiet_start"], owner["quiet_end"]), (345, 1320, 420))
        self.assertEqual((owner["timezone_auto"], owner["timezone_name"]), (0, ""))
        self.assertEqual(repo.ensure_owner(20)["timezone_auto"], 1)
        with self.assertRaises(ValueError):
            repo.update_owner(10, {"timezone_name": "Invalid/Zone"})
        self.assertEqual(repo.public_owner(10), owner)

    def test_calendar_date_lengths_match_daylight_saving_changes(self):
        for name, spring, autumn in (
            ("America/New_York", "2026-03-08", "2026-11-01"),
            ("Europe/Berlin", "2026-03-29", "2026-10-25"),
            ("Australia/Sydney", "2026-10-04", "2026-04-05"),
        ):
            with self.subTest(name=name):
                current = {"timezone_name": name}
                start, end = date_bounds(current, spring, spring)
                self.assertEqual(end - start, 23 * 3600)
                start, end = date_bounds(current, autumn, autumn)
                self.assertEqual(end - start, 25 * 3600)

    def test_quiet_hours_follow_wall_time_through_gaps_and_folds(self):
        owner = {"timezone_name": "America/New_York", "quiet_start": 22 * 60, "quiet_end": 7 * 60, "utc_offset": -300}
        self.assertEqual(quiet_delay(owner, stamp("2026-07-14T11:30:00+00:00")), 0)
        self.assertEqual(quiet_delay(owner, stamp("2026-01-14T11:30:00+00:00")), 1800)
        owner["quiet_end"] = 2 * 60 + 30
        self.assertEqual(quiet_delay(owner, stamp("2026-03-08T06:50:00+00:00")), 600)
        owner["quiet_end"] = 90
        for offset in ("05", "06"):
            self.assertEqual(quiet_delay(owner, stamp(f"2026-11-01T{offset}:15:00+00:00")), 900)

    def test_analytics_buckets_convert_each_timestamp(self):
        name = "America/New_York"
        for utc, local in (
            ("2026-01-14T04:30:00+00:00", "2026-01-13T23:30:00+00:00"),
            ("2026-07-14T04:30:00+00:00", "2026-07-14T00:30:00+00:00"),
        ):
            self.assertEqual(local_timestamp(stamp(utc), name), stamp(local))
