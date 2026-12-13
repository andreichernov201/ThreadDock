"""Synthetic cgroup files only. No privileges, Docker, real counters or memory load."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import observe_shared_media as observer
from tests.test_deployment_profiles import small_slices


class ObservationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.object(observer.profiles, "CGROUP", root))
        small_slices(root)
        self.ids = {"bot": "a" * 64, "media": "b" * 64, "media-auth": "c" * 64}
        self.paths = observer.groups(self.ids)
        self.cpu = dict.fromkeys(self.ids, 0)
        self.step = 0
        for role, path in self.paths.items():
            path.mkdir(exist_ok=True)
            (path / "cgroup.events").write_text("populated 1\n")
            (path / "memory.events").write_text("oom 0\noom_kill 0\n")
            if role in self.ids:
                (path / "memory.swap.max").write_text("0")
                (path / "memory.max").write_text(str(observer.CAPS[role] * observer.MIB))
        self.usage(100, 100, set())

    def usage(self, public, auth, active):
        current = {"media": public, "media-auth": auth, "pool": public + auth, "bot": 100, "core": 100}
        current["root"] = current["pool"] + 100
        for role, value in current.items():
            path = self.paths[role]
            (path / "memory.current").write_text(str(value * observer.MIB))
            if role in self.ids:
                self.cpu[role] += 20000 if role in active else 0
                (path / "cpu.stat").write_text(f"usage_usec {self.cpu[role]}\n")
                (path / "memory.stat").write_text(f"anon {value * observer.MIB}\n")

    def phases(self, _):
        self.step += 1
        if self.step <= 4:
            self.usage(440, 100, {"media"})
        elif self.step <= 8:
            self.usage(100, 450, {"media-auth"})
        else:
            self.usage(250, 250, set(self.ids))

    def test_synthetic_cli_requires_both_directions_and_overlap(self):
        argv = ["observe", "--seconds", "3"]
        for role, identifier in self.ids.items():
            argv += ["--" + role, identifier]
        output = io.StringIO()
        with patch("sys.argv", argv), redirect_stdout(output), patch.object(observer.time, "sleep", self.phases):
            self.assertEqual(observer.main(), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["longest_consecutive_intervals"], {"media": 4, "media-auth": 4, "overlap": 4})
        self.assertEqual(report["sampled_peak_bytes"]["pool"], 550 * observer.MIB)
        self.assertTrue(all(identifier not in output.getvalue() for identifier in self.ids.values()))

    def test_no_acceptance_for_idle_or_file_cache_alone(self):
        def cache_only(delay):
            self.phases(delay)
            (self.paths["media"] / "memory.stat").write_text("anon 1024\n")

        with patch.object(observer.time, "sleep", cache_only):
            report = observer.observe(self.paths, 3)
        self.assertFalse(report["all_signals_observed"])
        self.assertEqual(report["longest_consecutive_intervals"]["media"], 0)

    def test_reject_empty_unbounded_changed_and_oom_groups(self):
        for role, name, changed in (
            ("core", "cgroup.events", "populated 0"),
            ("media", "memory.max", "max"),
            ("pool", "memory.current", str(850 * observer.MIB)),
            ("bot", "memory.events", "oom 1\noom_kill 1"),
        ):
            target = self.paths[role] / name
            original = target.read_text()
            with self.subTest(role=role), patch.object(observer.time, "sleep", lambda _: target.write_text(changed)):
                with self.assertRaises(ValueError):
                    observer.observe(self.paths, 1)
            target.write_text(original)
        (self.paths["pool"] / "extra.scope").mkdir()
        with self.assertRaises(ValueError):
            observer.sample(self.paths)

    def test_reject_ambiguous_or_abbreviated_ids(self):
        for identifier in ("a" * 64, "1234", "z" * 64):
            with self.assertRaises(ValueError):
                observer.groups(self.ids | {"media": identifier})
