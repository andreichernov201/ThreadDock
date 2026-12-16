"""The split CI launcher must fail closed before claiming a pressure measurement."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import split_pressure as subject
from scripts import split_probe as payload


def evidence():
    core = {
        "group": 10,
        "archive_writes": 110,
        "conversions": 18,
        "peak_bytes": 64,
        "max_commit_gap_ms": 71,
        "ingest_p95_ms": 1.5,
        "start": 2,
        "end": 8,
    }
    media = {
        "group": 11,
        "ballast_bytes": 460 * payload.MIB,
        "peak_bytes": 580 * payload.MIB,
        "samples": [[i / 5, i * 150_000, i, 560 * payload.MIB] for i in range(50)],
    }
    return core, media


class SplitTests(unittest.TestCase):
    def test_require_overlapping_pressure_in_another_cgroup(self):
        core, media = evidence()
        result = subject.validate(core, media, 832, 8)
        self.assertEqual(result["overlap_seconds"], 6)
        self.assertEqual(result["worker_throttled_periods"], 30)
        for override in (
            {"archive_writes": 59},
            {"conversions": 3},
            {"group": 11},
            {"start": 6},
            {"max_commit_gap_ms": 501},
        ):
            with self.subTest(override=override), self.assertRaises(RuntimeError):
                subject.validate(core | override, media, 832, 8)
        for column, value in ((1, 0), (2, 0), (3, 415 * payload.MIB)):
            samples = [row.copy() for row in media["samples"]]
            for sample in samples:
                if core["start"] <= sample[0] <= core["end"]:
                    sample[column] = value
            with self.subTest(column=column), self.assertRaises(RuntimeError):
                subject.validate(core, media | {"samples": samples}, 832, 8)

    def test_no_docker_on_wrong_host_or_unapproved_profile(self):
        with patch.object(subject.local, "docker") as docker:
            for runner, name in (("self-hosted", "small"), ("github-hosted", "nas")):
                with patch.dict(os.environ, GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT=runner):
                    with self.assertRaises(RuntimeError):
                        subject.launch(name)
            docker.assert_not_called()

    def test_refuse_mismatched_limits_or_oom(self):
        with tempfile.TemporaryDirectory() as work, patch.object(payload, "GROUP", Path(work)):
            self.enterContext(patch.object(os, "sched_getaffinity", create=True, return_value={0}))
            baseline = {
                "cpu.max": "80000 100000",
                "memory.max": str(832 * payload.MIB),
                "memory.swap.max": "0",
                "memory.events": "oom 0\noom_kill 0",
                "memory.peak": "42",
            }
            for name, value in baseline.items():
                (Path(work) / name).write_text(value)
            self.assertEqual(payload.verify_limits(832, 8, [0])["peak_bytes"], 42)
            for name, value in (
                ("cpu.max", "200000 100000"),
                ("memory.max", "max"),
                ("memory.swap.max", "100"),
                ("memory.events", "oom 1\noom_kill 0"),
                ("memory.events", "oom 0\noom_kill 1"),
            ):
                target = Path(work) / name
                target.write_text(value)
                with self.subTest(name=name), self.assertRaises((ValueError, RuntimeError)):
                    payload.verify_limits(832, 8, [0])
                target.write_text(baseline[name])

    def test_docker_plan_and_labeled_cleanup(self):
        project = "tdpressure" + "0" * 24
        core, media = evidence()
        images = {"core": "sha256:" + "a" * 64, "worker": "sha256:" + "b" * 64}
        worker_id = "c" * 64
        calls = []

        def fake(*args, **kwargs):
            calls.append(args)
            if args[:2] == ("volume", "create"):
                return args[-1]
            if args[:2] == ("volume", "inspect"):
                return project
            if args[0] == "run":
                return worker_id if "--detach" in args else json.dumps(core)
            return {"inspect": "0:false", "logs": json.dumps(media), "stop": worker_id, "volume": ""}[args[0]]

        with (
            patch.object(subject, "checked", side_effect=fake),
            patch.object(subject.local, "cleanup") as cleanup,
            patch.object(subject.secrets, "token_hex", return_value="0" * 24),
        ):
            data = subject.profile_run(subject.PROFILES["small"], [1], images)
        self.assertEqual(data["archive_writes"], 110)
        worker, bot = [args for args in calls if args[0] == "run"]
        for args in (worker, bot):
            self.assertTrue(
                {"--network=none", "--read-only", "--cap-drop=ALL", "--cpuset-cpus=1", "--pull=never"}.issubset(args)
            )
            self.assertFalse(
                any(value.startswith(("--privileged", "--device", "--gpus", "type=bind")) for value in args)
            )
        self.assertIn(images["worker"], worker)
        self.assertIn(images["core"], bot)
        self.assertIn("--user=10002:10001", worker)
        self.assertIn("--user=10001:10001", bot)
        self.assertIn("--memory=832m", worker)
        self.assertIn("--memory=384m", bot)
        self.assertEqual(worker.count("--mount"), 1)
        self.assertEqual(bot.count("--mount"), 3)
        self.assertIn(worker[worker.index("--mount") + 1] + ",readonly", bot)
        self.assertEqual(cleanup.call_count, 2)
        self.assertEqual(len([args for args in calls if args[:2] == ("volume", "rm")]), 3)

    def test_do_not_remove_volume_after_ownership_mismatch(self):
        with patch.object(
            subject.local, "docker", return_value=subprocess.CompletedProcess([], 0, "another")
        ) as docker:
            with self.assertRaises(RuntimeError):
                subject.remove_volume("sample", "mine")
            self.assertEqual(docker.call_count, 1)
