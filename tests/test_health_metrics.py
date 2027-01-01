import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from health import inspect
from services.phase_metrics import PhaseMetrics, render


class MetricsTest(unittest.TestCase):
    def test_metrics_use_only_known_labels_and_bounded_samples(self):
        metrics = PhaseMetrics()
        for value in range(300):
            metrics.observe(True, value)
        self.assertEqual(len(metrics.samples["prepare"]), 256)
        self.assertIn(
            'threaddock_phase_seconds{phase="prepare",quantile="0.95"} 287.000000', list(render(metrics.snapshot()))
        )
        for payload in ('{"secret":1,"retried":"private"}', "[]", "{"):
            self.assertEqual(list(render(payload)), [])

    def test_stale_missing_private_labels(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root).resolve() / "fixture.db"
            with self.assertRaises(sqlite3.Error):
                inspect(path)
            self.assertFalse(path.exists())
            db = sqlite3.connect(path)
            db.executescript("""
              CREATE TABLE state(key,value);
              INSERT INTO state VALUES('heartbeat',0);
              CREATE TABLE jobs(id,status,created_at);
              INSERT INTO jobs VALUES(1,'queued',1),(2,'private_marker',2),(3,'failed',3);
            """)
            self.assertFalse(inspect(path)[0])
            db.execute("UPDATE state SET value=?", (time.time(),))
            db.commit()
            db.close()
            ready, lines = inspect(path, True)
            self.assertTrue(ready)
            self.assertNotIn("private_marker", "".join(lines))
            self.assertIn('threaddock_jobs{queue="jobs",state="queued"} 1', lines)
            self.assertIn('threaddock_jobs{queue="jobs",state="failed"} 1', lines)

    def test_capacity_includes_cleanup_and_never_exposes_vaults_or_posts(self):
        from health import apify_metrics, archive_pressure

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "private-vault/archive/sealed.sqlite3"
            path.parent.mkdir(parents=True)
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            db.executescript("""
                CREATE TABLE private_vault_live_history(vault_id, objects, ciphertext_bytes, retained);
                CREATE TABLE private_vault_hidden_cleanup(vault_id, ciphertext_bytes);
                INSERT INTO private_vault_live_history VALUES('fixture',4095,4,0),('other',9,4,0),('other',8192,4,1);
                INSERT INTO private_vault_hidden_cleanup VALUES('fixture',1);
                CREATE TABLE state(key,value);
                INSERT INTO state VALUES('apify-cycle-v2',
                    '{"remaining_cents":42,"start":1,"end":9999999999,"posts":{"private":1}}');
            """)
            self.assertEqual(
                archive_pressure(Path(root)), ["threaddock_context_probe_ok 1", "threaddock_context_percent 50.000"]
            )
            self.assertEqual(
                apify_metrics(db), ["threaddock_apify_remaining_cents 42", "threaddock_apify_reserved_posts 1"]
            )
            db.executescript("""
                CREATE TABLE private_vault_media_retries(descriptor);
                INSERT INTO private_vault_media_retries VALUES('fixture-descriptor'),(NULL),(NULL);
            """)
            self.assertEqual(
                archive_pressure(Path(root))[-2:],
                ["threaddock_vault_pending_media 1", "threaddock_vault_unavailable_media 2"],
            )
            observed = int(time.time()) - 1
            db.execute(
                "UPDATE state SET value=?",
                (
                    json.dumps(
                        {
                            "remaining_cents": 42,
                            "available_cents": 9,
                            "start": 1,
                            "end": 9999999999,
                            "posts": {},
                            "account_usage_microusd": 4999000,
                            "observed_at": observed,
                        }
                    ),
                ),
            )
            self.assertEqual(
                apify_metrics(db),
                [
                    "threaddock_apify_remaining_cents 9",
                    "threaddock_apify_reserved_posts 0",
                    "threaddock_apify_account_usage_microusd 4999000",
                    f"threaddock_apify_observed_timestamp_seconds {observed}",
                ],
            )
            db.close()
