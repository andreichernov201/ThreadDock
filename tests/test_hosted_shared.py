"""Synthetic counters, Docker shims and allocation acknowledgements. No host configuration."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import shared_probe as probe
from scripts import split_pressure as launch

MIB = probe.MIB


def fixture():
    core = {
        "start": 0,
        "end": 21,
        "group": 10,
        "peak_bytes": 110 * MIB,
        "max_commit_gap_ms": 84.1,
        "archive_writes": 333,
        "ingest_p95_ms": 2.4,
        "conversions": 82,
        "phases": {},
    }
    pool = {"group": 20, "peak_bytes": 675 * MIB, "samples": []}
    cpu = [0, 0]
    for phase, sizes in probe.PHASES.items():
        start = 7 * len(core["phases"])
        core["phases"][phase] = {"start": start, "end": start + 6, "jobs": 28 if phase != "A" else 26, "writes": 110}
        for tick in range(1, 24):
            work = []
            for n, size in enumerate(sizes):
                if size:
                    cpu[n] += 95_000 if phase == "B" else 190_000
                work.append([cpu[n], (size + 50) * MIB])
            j = len(pool["samples"])
            pool["samples"].append([phase, start + tick / 4, j * 190_000, j, (sum(sizes) + 100) * MIB, *work])
    return core, pool


class HostedPoolTests(unittest.TestCase):
    def test_require_both_directions_and_paired_work(self):
        core, pool = fixture()
        result = launch.validate_shared(core, pool)
        self.assertEqual(result["scope"], "two-processes-one-worker-cgroup")
        self.assertEqual(result["sampled_phases"]["A"]["authorized"]["min_anon_bytes"], 470 * MIB)
        for phase, role, size in (("P", 5, 0), ("A", 6, 416), ("A", 5, 420), ("B", 5, 430), ("B", 6, 50)):
            core, pool = fixture()
            for row in pool["samples"]:
                if row[0] == phase:
                    row[role][1] = size * MIB
            with self.subTest(phase=phase, role=role), self.assertRaises(RuntimeError):
                launch.validate_shared(core, pool)

    def test_refuse_missing_charge_throttling_freshness_or_isolation(self):
        for fault in (
            "cache",
            "unthrottled",
            "stale",
            "cpu",
            "dropped",
            "overcap",
            "stalled",
            "no_tasks",
            "same_group",
        ):
            core, pool = fixture()
            for row in pool["samples"]:
                if fault == "cache":
                    row[4] = 416 * MIB
                elif fault == "unthrottled":
                    row[3] = 0
                elif fault == "stale":
                    row[1] += 60
                elif fault == "cpu" and row[0] == "B":
                    row[6][0] = 0
            if fault == "dropped":
                del pool["samples"][3:10]
            if fault == "overcap":
                pool["peak_bytes"] = 832 * MIB + 1
            if fault == "stalled":
                core["max_commit_gap_ms"] = 501
            if fault == "no_tasks":
                core["phases"]["B"]["jobs"] = 0
            if fault == "same_group":
                core["group"] = pool["group"]
            with self.subTest(fault=fault), self.assertRaises(RuntimeError):
                launch.validate_shared(core, pool)

    def test_release_both_before_allocating_and_reserve_headroom(self):
        actions = []

        class Pipe:
            def __init__(self, role):
                self.role = role

            def send_bytes(self, cmd):
                actions.append((self.role, cmd))

            def poll(self, _):
                return True

            def recv_bytes(self, _):
                return actions[-1][1]

        pipes = [Pipe("P"), Pipe("A")]
        with tempfile.TemporaryDirectory() as work, patch.object(probe, "GROUP", Path(work)):
            current = Path(work) / "memory.current"
            current.write_text(str(100 * MIB))
            probe.adjust(pipes, (0, 420))
            self.assertEqual(actions, [("P", b"-"), ("A", b"-"), ("A", b"+")])
            current.write_text(str(330 * MIB))
            actions.clear()
            with self.assertRaises(RuntimeError):
                probe.adjust(pipes, (420, 0))
            self.assertEqual(actions, [("P", b"-"), ("A", b"-")])

    def test_small_hosted_only(self):
        with patch.object(launch.local, "docker") as docker:
            for runner, name in (("self-hosted", "small"), ("github-hosted", "medium"), ("github-hosted", "nas")):
                with patch.dict(os.environ, GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT=runner):
                    with self.assertRaises(RuntimeError):
                        launch.launch(name, shared_pool=True)
            docker.assert_not_called()

    def test_two_containers_without_mounting_controller_or_host(self):
        core, pool = fixture()
        images = {"core": "sha256:" + "a" * 64, "worker": "sha256:" + "b" * 64}
        project = "tdpressure" + "0" * 24
        calls = []

        def docker(*args, **kwargs):
            calls.append(args)
            if args[:2] == ("volume", "create"):
                return args[-1]
            if args[:2] == ("volume", "inspect"):
                return project
            if args[0] == "run":
                return "c" * 64 if "--detach" in args else json.dumps(core)
            return {"inspect": "0:false", "wait": "0", "logs": json.dumps(pool), "volume": ""}[args[0]]

        with (
            patch.object(launch.secrets, "token_hex", return_value="0" * 24),
            patch.object(launch, "checked", side_effect=docker),
            patch.object(launch.local, "cleanup") as cleanup,
        ):
            result = launch.profile_run(launch.PROFILES["small"], [0], images, shared_pool=True)
        self.assertEqual(result["worker_limit_mib"], 832)
        worker, bot = [args for args in calls if args[0] == "run"]
        self.assertIn("--env=TD_CI_SHARED_POOL=1", bot)
        self.assertIn("--memory=832m", worker)
        self.assertIn("--memory-swap=832m", worker)
        self.assertIn("--memory=384m", bot)
        self.assertEqual(worker.count("--mount"), 1)
        self.assertIn(worker[worker.index("--mount") + 1] + ",readonly", bot)
        for args in (worker, bot):
            self.assertTrue({"--cap-drop=ALL", "--network=none", "--cgroupns=private", "--read-only"}.issubset(args))
            self.assertFalse(
                any(
                    arg.startswith(("--privileged", "--cap-add", "--gpus", "type=bind", "--cgroup-parent"))
                    for arg in args
                )
            )
            compile(args[args.index("-c") + 1], "payload", "exec")
        self.assertEqual(cleanup.call_count, 2)
