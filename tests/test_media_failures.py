import json
import os
import unittest
from pathlib import Path

from services.media_failures import list_failed, public_sample, save_sample
from tests.support import DatabaseFixture


class MediaFailuresTests(DatabaseFixture, unittest.TestCase):
    def failed(self, job_id, url, *, business="", chat_id=101):
        self.database.connection.execute(
            """INSERT INTO jobs(id,request_key,url,cache_key,chat_id,message_id,requester_id,
            business_id,mode,status,attempts,error_code,created_at,updated_at)
            VALUES(?,?,?,?,?,99,101,?,'video','failed',3,'source_temporary',1,2)""",
            (job_id, str(job_id), url, str(job_id), chat_id, business),
        )

    def test_listing_reports_job_and_platform_without_the_url_or_identity(self):
        self.failed(42, "https://www.instagram.com/reel/ABC123/?token=private-fixture")
        report = list_failed(self.database.connection)
        self.assertEqual(report[0]["job"], 42)
        self.assertEqual(report[0]["platform"], "Instagram")
        self.assertEqual(report[0]["attempts"], 3)
        self.assertNotIn("private-fixture", json.dumps(report))
        self.assertNotIn("ABC123", json.dumps(report))
        self.assertNotIn("101", json.dumps(report))

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_operator_saves_one_clean_case_without_overwrite(self):
        self.failed(42, "https://www.instagram.com/reel/ABC123/")
        directory = Path(self.root) / "cases"
        save_sample(self.database.connection, 42, directory)
        path = directory / "case-42.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            json.loads(path.read_text()), {"url": "https://www.instagram.com/reel/ABC123/", "mode": "video"}
        )
        with self.assertRaises(FileExistsError):
            save_sample(self.database.connection, 42, directory)

    def test_group_and_business_samples_are_rejected(self):
        self.failed(42, "https://www.instagram.com/reel/ABC123/", business="fixture")
        self.failed(43, "https://www.instagram.com/reel/ABC123/", chat_id=-101)
        directory = Path(self.root) / "cases"
        for job in (42, 43):
            with self.assertRaises(ValueError):
                save_sample(self.database.connection, job, directory)
        self.assertFalse(directory.exists())

    def test_export_rejects_credentials_tokens_stories_and_arbitrary_hosts(self):
        for url in (
            "https://www.instagram.com/reel/ABC123/?signature=secret",
            "https://person:pass@www.instagram.com/reel/ABC123/",
            "https://www.instagram.com/stories/fixture/123/",
            "https://example.org/reel/ABC123/",
            "https://vt.tiktok.com/abc123/#secret",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                public_sample(url)

    def test_two_supported_tiktok_shapes_keep_the_publication(self):
        self.assertEqual(public_sample("https://vt.tiktok.com/example/"), "https://vt.tiktok.com/example/")
        url = "https://www.tiktok.com/@fixture/video/719000000000"
        self.assertEqual(public_sample(url), url)
