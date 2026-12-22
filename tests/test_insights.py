import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from archive.analytics import statistics_for
from archive.dashboard import dashboard_for
from archive.reporting import ReportPeriod, ReportScope, StatisticsReader
from archive.schema import migrate
from archive.timezones import date_bounds
from tests.test_archive import ArchiveFixture


class InsightTests(ArchiveFixture, unittest.TestCase):
    def test_reports_read_without_a_connection_on_the_calling_repository(self):
        owner = self.repo.update_owner(10, {"timezone_name": "America/Los_Angeles"})
        dates = ("2026-03-08", "2026-03-08")
        start, end = date_bounds(owner, *dates)
        first = self.ingest(telegram_id=2, at=start + 100)
        self.ingest(telegram_id=3, at=start + 160, outgoing=True, sender_id=10)
        self.ingest(telegram_id=4, at=start + 280)
        self.ingest(owner=20, at=start + 110, body="Other owner")
        chat = self.repo.message(10, first)["chat_id"]
        reader = Mock(spec_set=StatisticsReader, wraps=self.repo.reports)
        source = SimpleNamespace(
            reports=reader, owner=self.repo.owner, chat=self.repo.chat, chat_id_for=self.repo.chat_id_for
        )
        before = self.repo.db.total_changes
        overview = statistics_for(source, 10, start=start, end=end, chat_id=chat)
        dashboard = dashboard_for(source, owner, dates=dates, chat_id=chat, group="hour")

        scope = ReportScope(10, chat, "America/Los_Angeles", 0)
        reader.overview.assert_called_once_with(scope, ReportPeriod(start, end, start - (end - start)))
        reader.dashboard.assert_called_once_with(scope, ReportPeriod(start, end, start - 86400), hourly=True)
        self.assertEqual(self.repo.db.total_changes, before)
        self.assertEqual(overview["totals"]["messages"], 3)
        self.assertEqual(overview["reply_sample"], 2)
        self.assertEqual(overview["reply_median_seconds"], 90)
        self.assertEqual(overview["insights"]["responses"]["incoming"]["median_seconds"], 120)
        self.assertEqual(overview["insights"]["responses"]["outgoing"]["median_seconds"], 60)
        self.assertEqual(dashboard["messages"]["current"]["total"], 3)
        self.assertEqual(len(dashboard["series"]), 23)

    def test_dashboard_groups_keep_calendar_and_event_totals_across_dst(self):
        owner = self.repo.update_owner(10, {"timezone_name": "America/Los_Angeles"})
        first = "2026-03-08"
        start, end = date_bounds(owner, first, first)
        previous, _ = date_bounds(owner, "2026-03-07", "2026-03-07")
        self.ingest(telegram_id=1, at=previous + 600)
        self.ingest(telegram_id=2, at=start, outgoing=True, sender_id=10)
        self.ingest(telegram_id=3, at=start + 7200)
        self.ingest(owner=20, at=start + 3, body="Other owner")
        foreign = self.repo.chats(20)[0]["id"]
        self.ingest(telegram_id=4, at=end)
        self.ingest(telegram_id=3, at=start + 7200, changed=start + 7500, body="Edited during the window")
        with patch("archive.repository.time.time", return_value=start + 7600):
            self.repo.delete_messages(10, "connection-10", 30, [1, 5], "Test chat")
        data = {}
        for group in ("hour", "day", "week"):
            result = dashboard_for(self.repo, owner, dates=(first, first), group=group)
            data[group] = result
            self.assertEqual(result["period"]["previous_start"], previous)
            self.assertEqual(result["messages"]["current"], {"total": 2, "incoming": 1, "outgoing": 1, "chats": 1})
            self.assertEqual(result["messages"]["previous"]["total"], 1)
            self.assertEqual(result["calendar"], {first: 2})
            self.assertEqual([sum(row[i] for row in result["series"]) for i in (1, 2, 3)], [1, 1, 3])
            self.assertEqual(result["archive"]["total"], 3)
            self.assertEqual(result["archive"]["counts"][0], {"kind": "deleted", "current": 2, "previous": 0})
            self.assertEqual(result["chats"][0]["total"], 2)
        wall_hours = [row[0] for row in data["hour"]["series"]]
        self.assertEqual(len(wall_hours), 23)
        self.assertNotIn(first + "T02:00", wall_hours)
        self.assertEqual(data["week"]["series"][0][0], "2026-03-02")
        with self.assertRaises(LookupError):
            dashboard_for(self.repo, owner, chat_id=foreign, dates=(first, first))
        self.repo.clear_history(10)
        self.assertEqual(dashboard_for(self.repo, owner, dates=(first, first), group="day"), data["day"])

    def test_activity_counts_received_messages_once_at_daylight_saving_date_bounds(self):
        owner = self.repo.update_owner(10, {"timezone_name": "America/Los_Angeles"})
        start, end = date_bounds(owner, "2026-03-08", "2026-03-08")
        self.assertEqual(end - start, 23 * 3600)
        self.ingest(telegram_id=1, at=start - 1)
        self.ingest(telegram_id=2, at=start)
        self.ingest(telegram_id=3, at=start + 7200, outgoing=True, sender_id=10)
        self.ingest(telegram_id=4, at=end)
        self.ingest(owner=20, at=start)
        for _ in range(2):
            self.ingest(telegram_id=2, at=start, changed=start + 1, body="Edited", update_id=501)
            with patch("archive.repository.time.time", return_value=start + 7201):
                self.repo.delete_messages(10, "connection-10", 30, [2, 5], "Test chat")
        before = statistics_for(self.repo, 10, start=start, end=end)
        self.assertEqual([before["totals"][key] for key in ("messages", "incoming", "outgoing")], [2, 1, 1])
        self.assertEqual(before["activity"], [{"day": "2026-03-08", "messages": 2, "deleted": 1}])
        self.assertEqual(before["heatmap"][6][0], 1)
        self.assertEqual(before["heatmap"][6][3], 1)
        self.assertEqual(
            before["insights"]["event_counts"], [{"kind": "deleted", "count": 2}, {"kind": "edited", "count": 1}]
        )
        self.repo.clear_history(10)
        after = statistics_for(self.repo, 10, start=start, end=end)
        self.assertEqual(after["totals"], before["totals"])
        self.assertEqual(after["insights"]["event_counts"], before["insights"]["event_counts"])
        self.assertEqual(statistics_for(self.repo, 20, start=start, end=end)["totals"]["messages"], 1)

    def test_event_categories_share_filters_and_totals(self):
        now = time.time()
        identifier = self.ingest(ephemeral=True, body="Temporary example")
        self.ingest(ephemeral=True, temporary_kind="view_once", body="Temporary example", captured_from_reply=True)
        self.ingest(telegram_id=2, ephemeral=True)
        self.ingest(telegram_id=3, protected=True, media=[self.photo()])
        feed = self.repo.events(10)
        self.assertEqual(feed["counts"], {"deleted": 0, "view_once": 1, "disappearing": 1, "attachment": 1})
        self.assertEqual(self.repo.events(10, kind="view_once")["items"][0]["message_id"], identifier)
        self.assertEqual(self.repo.message(10, identifier)["category"], "view_once")
        self.assertEqual(self.repo.search(10, "Temporary", mode="view_once")["items"][0]["id"], identifier)
        self.assertEqual(self.repo.events(20, kind="view_once")["items"], [])
        before = statistics_for(self.repo, 10, end=now + 10)
        self.assertEqual(before["totals"]["messages"], 3)
        self.assertEqual(
            {row["kind"]: row["count"] for row in before["insights"]["event_counts"]},
            {"view_once": 1, "disappearing": 1, "attachment": 1},
        )
        self.repo.clear_history(10)
        self.assertEqual(
            statistics_for(self.repo, 10, end=now + 10)["insights"]["event_counts"], before["insights"]["event_counts"]
        )

    def test_upgrade_preserves_deletion_only_rows_and_late_message_metadata(self):
        now = time.time()
        self.ingest(telegram_id=1, at=now - 100)
        self.repo.delete_messages(10, "connection-10", 30, [2], "Test chat")
        self.repo.clear_history(10)
        db = self.repo.db
        with db:
            db.execute("DROP VIEW archive_message_statistics")
            db.execute("DROP VIEW archive_event_statistics")
            db.execute("ALTER TABLE archive_stat_messages DROP COLUMN received")
            db.execute("DELETE FROM state WHERE key='archive_received_statistics_v1'")
        migrate(db)
        migrate(db)
        options = {"start": now - 200, "end": now + 60}
        before = statistics_for(self.repo, 10, **options)
        self.assertEqual(before["totals"]["messages"], 1)
        self.assertEqual(before["insights"]["event_counts"], [{"kind": "deleted", "count": 1}])
        for _ in range(2):
            self.assertIsNone(self.ingest(telegram_id=2, at=now - 50, sender_id=10, outgoing=True))
        after = statistics_for(self.repo, 10, **options)
        self.assertEqual([after["totals"][key] for key in ("messages", "incoming", "outgoing")], [2, 1, 1])
        self.assertEqual(after["insights"]["event_counts"], before["insights"]["event_counts"])
        self.assertEqual(self.repo.events(10)["items"], [])

    def test_all_aggregates_exclude_foreign_owner_and_chat(self):
        now = time.time()
        self.ingest(owner=10, body="our text", media=[self.photo()], archived=True)
        foreign = self.ingest(owner=20, body="FOREIGNSECRET", media=[self.photo()], archived=True)
        data = statistics_for(self.repo, 10, start=now - 1000, end=now + 1)
        self.assertEqual(data["totals"]["messages"], 1)
        self.assertEqual(data["insights"]["content"]["characters"], len("our text"))
        self.assertEqual(data["insights"]["media_types"][0]["files"], 1)
        self.assertEqual(sum(x["messages"] for x in data["insights"]["hourly"]), 1)
        self.assertEqual(data["insights"]["event_counts"], [{"kind": "deleted", "count": 1}])
        chat = self.repo.message(20, foreign)["chat_id"]
        with self.assertRaises(LookupError):
            statistics_for(self.repo, 10, chat_id=chat)

    def test_empty_period_has_no_made_up_response_time(self):
        data = statistics_for(self.repo, 10)
        self.assertEqual(data["insights"]["top_chats"], [])
        self.assertIsNone(data["insights"]["responses"]["incoming"]["median_seconds"])

    def test_event_period_is_distinct_from_send_period(self):
        now = time.time()
        self.ingest(at=now - 86400 * 40, archived=True)
        data = statistics_for(self.repo, 10, days=7)
        self.assertEqual(data["totals"]["messages"], 0)
        self.assertEqual(data["insights"]["event_counts"], [{"kind": "deleted", "count": 1}])

    def test_retention_keeps_period_counts_and_media_types_without_text(self):
        now = time.time()
        sent = now - 40 * 86400
        identifier = self.ingest(at=sent, body="старый текст", media=[self.photo()])
        self.ingest(
            at=sent, changed=sent + 1, body="редкий текст https://example.org", media=[self.photo()], archived=True
        )
        chat = self.repo.message(10, identifier)["chat_id"]
        self.ingest(owner=20, at=sent, body="other owner", media=[self.photo()])
        options = {"chat_id": chat, "start": sent - 60, "end": now + 60}
        before = statistics_for(self.repo, 10, **options)
        self.repo.update_owner(10, {"retention_days": 30})
        self.service.maintain()
        self.service.maintain()
        after = statistics_for(self.repo, 10, **options)
        for key in ("totals", "previous", "activity", "heatmap", "deletion_delays", "insights"):
            self.assertEqual(after[key], before[key], key)
        self.assertTrue(before["frequent_deleted_words"])
        self.assertEqual(after["frequent_deleted_words"], [])
        self.assertIsNone(self.repo.message(10, identifier))
        self.assertEqual(self.repo.events(10)["items"], [])
        self.assertEqual(self.repo.gallery(10)["items"], [])
        self.assertEqual(self.repo.search(10, "редкий")["items"], [])
        self.assertEqual(statistics_for(self.repo, 20, days=50)["totals"]["messages"], 1)

    def test_optout_and_full_owner_deletion_remove_retained_statistics(self):
        self.ingest(owner=10, media=[self.photo()], archived=True)
        self.ingest(owner=20, archived=True)
        self.repo.clear_history(10)
        self.repo.clear_history(20)
        self.assertEqual(statistics_for(self.repo, 10)["totals"]["messages"], 1)
        self.repo.purge_owner(20)
        self.assertEqual(statistics_for(self.repo, 20)["totals"]["messages"], 0)
        self.repo.set_author_optout(30, True)
        self.assertEqual(statistics_for(self.repo, 10)["totals"]["messages"], 0)
        self.assertEqual(statistics_for(self.repo, 10)["insights"]["media_types"], [])

    def test_statistics_reset_counts_only_new_messages_even_after_clearing_history(self):
        now = time.time()
        self.ingest(telegram_id=1, at=now - 100, media=[self.photo("gone")])
        self.repo.clear_history(10)
        saved = self.ingest(telegram_id=2, at=now - 80, media=[self.photo("saved")])
        self.repo.reset_statistics(10)
        self.ingest(telegram_id=3, at=now + 1, media=[self.photo("new")])
        window = {"start": now - 200, "end": now + 10}
        self.assertIsNotNone(self.repo.message(10, saved))
        self.assertEqual(statistics_for(self.repo, 10, **window)["totals"]["messages"], 1)
        self.repo.clear_history(10)
        result = statistics_for(self.repo, 10, **window)
        self.assertEqual(result["totals"]["messages"], 1)
        self.assertEqual(result["insights"]["media_types"][0]["files"], 1)

    def test_late_delete_updates_cleared_message_statistics_without_restoring_history(self):
        identifier = self.ingest(media=[self.photo()])
        self.repo.purge_message(10, identifier)
        self.assertEqual(self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat"), 1)
        self.assertEqual(self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat"), 0)
        self.assertIsNone(self.ingest(body="late reply copy", captured_from_reply=True))
        self.assertEqual(self.repo.events(10)["items"], [])
        self.assertEqual(statistics_for(self.repo, 10)["totals"]["messages"], 1)
        self.assertEqual(statistics_for(self.repo, 10)["totals"]["deleted"], 1)
