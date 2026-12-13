"""No Docker or host mutations. Exercise the launch plan, bounds and cleanup with fakes."""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import staging_local as local
from scripts import staging_probe as probe

IMAGE = "sha256:" + "a" * 64


def result(value):
    return subprocess.CompletedProcess([], 0, stdout=value)


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("platform.system", return_value="Linux"))
        self.enterContext(patch("os.geteuid", create=True, return_value=1000))
        self.info = self.enterContext(patch("platform.freedesktop_os_release", return_value={"ID": "cachyos"}))
        self.docker = self.enterContext(patch.object(local, "docker"))

    def test_plan_and_other_hosts_never_call_docker(self):
        stream = io.StringIO()
        with patch("sys.argv", ["stand"]), redirect_stdout(stream):
            local.main()
        rows = [json.loads(row) for row in stream.getvalue().splitlines()]
        self.assertEqual([(row["cores"], row["ram_mib"]) for row in rows], [(1, 2048), (2, 4096), (8, 16384)])
        self.info.return_value = {"ID": "other"}
        with self.assertRaises(RuntimeError):
            local.launch("small", IMAGE, False)
        self.docker.assert_not_called()

    def test_hosted_ci_requires_the_runner_and_limits_resources_and_gpu(self):
        for env in ({}, {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"}):
            with patch.dict(local.os.environ, env, clear=True), self.assertRaises(RuntimeError):
                local.launch("small", IMAGE, False, hosted_ci=True)
        for profile, nvenc in (("nas", False), ("medium", True)):
            with self.assertRaises(ValueError):
                local.launch(profile, IMAGE, nvenc, hosted_ci=True)
        self.docker.assert_not_called()
        self.info.return_value = {"ID": "ubuntu"}
        self.docker.side_effect = [
            result("null"),
            result(json.dumps({"profile": "small", "nvenc": False})),
            result(""),
        ]
        with patch.dict(
            local.os.environ, {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}, clear=True
        ):
            self.assertEqual(local.launch("small", IMAGE, False, hosted_ci=True)["profile"], "small")
        args = self.docker.call_args_list[1].args
        self.assertIn("--network=none", args)
        self.assertIn("--memory=2048m", args)
        self.assertNotIn("--gpus=device=0", args)

    def test_isolated_no_pull_no_mount_and_explicit_gpu_only(self):
        compile(local.BOOT, "bootstrap", "exec")
        for nvenc in (False, True):
            self.docker.reset_mock()
            self.docker.side_effect = [
                result("null"),
                result(json.dumps({"profile": "medium", "nvenc": nvenc})),
                result(""),
            ]
            local.launch("medium", IMAGE, nvenc)
            run = self.docker.call_args_list[1]
            self.assertTrue(
                {
                    "--network=none",
                    "--read-only",
                    "--rm",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--pull=never",
                    "--user=10001:10001",
                    "--cpus=2",
                    "--memory=4096m",
                    "--memory-swap=4096m",
                    IMAGE,
                }.issubset(run.args)
            )
            self.assertEqual("--gpus=device=0" in run.args, nvenc)
            self.assertFalse(
                any(arg.startswith(("--mount", "--volume", "--privileged", "--device")) for arg in run.args)
            )
            data = json.loads(run.kwargs["input"])
            self.assertEqual(set(data["worker"]), set(local.WORKER))
            self.assertEqual(set(data["check"]), set(local.CHECK))
            compile(data["probe"], "probe", "exec")

    def test_cleanup_removes_only_single_labeled_container_on_timeout(self):
        identifier = "c" * 64
        self.docker.side_effect = [
            result("{}"),
            subprocess.TimeoutExpired("docker", 180),
            result(identifier),
            result(""),
        ]
        with self.assertRaises(subprocess.TimeoutExpired):
            local.launch("small", IMAGE, False)
        _, run, lookup, cleanup = self.docker.call_args_list
        token = run.args[run.args.index("--name") + 1]
        self.assertIn(f"name=^/{token}$", lookup.args)
        self.assertIn(f"label=org.threaddock.staging={token}", lookup.args)
        self.assertEqual(cleanup.args, ("container", "rm", "--force", identifier))
        self.docker.reset_mock()
        self.docker.side_effect = [result("{}"), result("{}"), result(identifier + "\n" + "d" * 64)]
        with self.assertRaisesRegex(RuntimeError, "cleanup"):
            local.launch("small", IMAGE, False)
        self.assertEqual(self.docker.call_count, 3)

    def test_reject_automatic_volumes_or_mutable_tags(self):
        with self.assertRaises(ValueError):
            local.launch("nas", "latest", False)
        self.docker.return_value = result('{"/data": {}}')
        with self.assertRaises(RuntimeError):
            local.launch("nas", IMAGE, False)
        self.assertEqual(self.docker.call_count, 1)

    def test_exact_minimal_image_requires_a_completed_hardware_encode(self):
        self.docker.side_effect = [result("null"), result("frame=24\nprogress=end\n"), result("")]
        report = local.nvenc_worker(IMAGE, 2)
        self.assertEqual(report, {"gpu_index": 2, "frames": 24, "encoder": "h264_nvenc", "image_id": IMAGE})
        _, command, lookup = self.docker.call_args_list
        for flag in ("--pull=never", "--network=none", "--read-only", "--gpus=device=2", IMAGE, "h264_nvenc"):
            self.assertIn(flag, command.args)
        self.assertFalse(any(arg.startswith(("--mount", "--volume", "--privileged")) for arg in command.args))
        self.assertIn(f"name=^/{command.args[command.args.index('--name') + 1]}$", lookup.args)
        with self.assertRaises(ValueError):
            local.nvenc_worker(IMAGE, -1)
        self.docker.side_effect = [result("null"), result("frame=23\nprogress=end\n"), result("")]
        with self.assertRaisesRegex(RuntimeError, "24 synthetic frames"):
            local.nvenc_worker(IMAGE, 0)

    def test_actual_budget_required_no_oom(self):
        with tempfile.TemporaryDirectory() as tmp, patch("os.sched_getaffinity", create=True, return_value={0}):
            root = Path(tmp)
            for key, value in {
                "cpu.max": "100000 100000",
                "memory.max": str(2048 * 1024**2),
                "memory.swap.max": "0",
                "memory.events": "oom 0\noom_kill 0",
                "memory.peak": "123456",
            }.items():
                (root / key).write_text(value)
            with patch.object(probe, "GROUP", root):
                self.assertEqual(probe.budget(local.PROFILES["small"]), 123456)
                with self.assertRaises(RuntimeError):
                    probe.budget(local.PROFILES["medium"])
                (root / "memory.events").write_text("oom 1\noom_kill 0")
                with self.assertRaises(RuntimeError):
                    probe.budget(local.PROFILES["small"])
