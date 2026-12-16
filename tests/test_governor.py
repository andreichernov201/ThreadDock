import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.models import CacheScope, Destination
from core.scheduling import Candidate, Estimate
from services.resources import Governor, Pressure, metrics, sample
from tests.support import DatabaseFixture
from worker.settings import load_worker


class SchedulingTests(DatabaseFixture, unittest.TestCase):
    def test_scoped_hit_bypasses_cold_then_delivery_waits(self):
        self.database.enqueue(
            [(key, "https://youtu.be/" + key, key) for key in ("first", "other", "hit")],
            Destination(7, 1, 7),
            "video",
            10,
        )
        for owner, key in ((8, "other"), (7, "hit")):
            self.database.connection.execute(
                "INSERT INTO telegram_cache VALUES (?,?,0)", (CacheScope.user(owner).key(key), "{}")
            )
        self.database.connection.commit()
        job = self.database.claim(parallel=True)
        self.assertEqual(job.media_key, "hit")
        self.database.status(job.id, "ready")
        self.assertIsNone(self.database.claim_ready())
        self.assertEqual(self.database.claim(parallel=True).media_key, "first")

    def test_aging_and_deadline(self):
        hour = Estimate(duration=3600, transcode=True, codec="av1")
        self.assertEqual(hour.category, "heavy")
        hit = Candidate(2, 0, Estimate(duration=3600, cached=True))
        heavy = Candidate(1, 1, hour)
        self.assertLess(hit.rank(), heavy.rank())
        urgent = Candidate(3, 0, Estimate(), 2)
        self.assertLess(urgent.rank(), hit.rank())
        self.assertLess(Candidate(1, 15, hour).rank(), urgent.rank())


class GovernorTests(unittest.TestCase):
    def test_profiles_and_cooldown(self):
        for slots in (1, 2, 8):
            gov = Governor(slots)
            normal = Pressure(10**9)
            self.assertEqual(gov.update(normal, 0), slots)
            self.assertEqual(gov.update(Pressure(10**9, 90, 100), 1), 1)
            self.assertEqual(gov.update(normal, 3), 1)
            self.assertEqual(gov.update(normal, 7), min(slots, 2))
            self.assertEqual(gov.update(Pressure(0), 9), 0)
            self.assertEqual(gov.update(Pressure(10**9, 90, 100), 10), 0)
            self.assertEqual(gov.update(normal, 12), 1)
            self.assertEqual(gov.update(Pressure(10**9, ram=30), 13), 0)

    def test_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, value in {
                "memory.max": "max",
                "memory.high": "200",
                "memory.current": "150",
                "cpu.pressure": "some avg10=63.05 avg60=2",
                "memory.events": "oom 2\noom_kill 1",
            }.items():
                (root / name).write_text(value)
            state = sample(root, root)
            self.assertEqual(state.fraction, 0.75)
            self.assertEqual(state.cpu, 63.05)
            (root / "memory.stat").write_text("file 120\nshmem 100\ninactive_file 110")
            self.assertEqual(sample(root, root).fraction, 0.65)
            self.assertIn("threaddock_oom_kill_total 1", metrics(root, root))

    def test_invalid_budget(self):
        with patch.dict(os.environ, {"MEDIA_SLOTS": "2", "MEDIA_COMPUTE_PROCESSES": "3"}, clear=True):
            with self.assertRaises(ValueError):
                load_worker(False)
