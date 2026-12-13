import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from health import inspect


class MetricsTest(unittest.TestCase):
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
              INSERT INTO jobs VALUES(1,'queued',1),(2,'private_marker',2);
            """)
            self.assertFalse(inspect(path)[0])
            db.execute("UPDATE state SET value=?", (time.time(),))
            db.commit()
            db.close()
            ready, lines = inspect(path, True)
            self.assertTrue(ready)
            self.assertNotIn("private_marker", "".join(lines))
            self.assertIn('threaddock_jobs{queue="jobs",state="queued"} 1', lines)
