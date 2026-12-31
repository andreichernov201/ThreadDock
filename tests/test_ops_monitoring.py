import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from health import STATES
from ops import collect_metrics as monitor


class HealthContractTest(unittest.TestCase):
    def test_allowed_queue_labels_match_core(self):
        for queue, states in STATES.items():
            for state in states:
                self.assertIn(f'threaddock_jobs{{queue="{queue}",state="{state}"}}', monitor.CORE_SERIES)

    def test_only_fixed_numeric_samples_pass(self):
        self.assertEqual(
            monitor.health_samples(
                0,
                "\n".join(
                    (
                        "threaddock_ready 1",
                        'threaddock_jobs{queue="jobs",state="failed"} 5',
                        'threaddock_phase_seconds{phase="deliver",quantile="0.95"} 1.250000',
                        'threaddock_jobs{owner="private",state="failed"} 8',
                        "threaddock_unknown https://example.invalid/private",
                    )
                ),
            ),
            {
                "threaddock_ready": "1",
                'threaddock_jobs{queue="jobs",state="failed"}': "5",
                'threaddock_phase_seconds{phase="deliver",quantile="0.95"}': "1.250000",
            },
        )
        self.assertEqual(monitor.health_samples(1, "threaddock_ready 0\n"), {"threaddock_ready": "0"})
        for status, output in (
            (1, "threaddock_ready 1"),
            (0, "threaddock_ready 0"),
            (125, "threaddock_ready 0"),
            (0, "threaddock_ready 1\nthreaddock_ready 1"),
            (0, 'threaddock_ready{user="private"} 1'),
            (0, "threaddock_ready 01"),
            (0, "threaddock_ready 1\nthreaddock_disk_free_bytes NaN"),
            (0, "threaddock_ready 1\nthreaddock_disk_free_bytes 1 12456789"),
        ):
            with self.subTest(status=status, output=output), self.assertRaises(ValueError):
                monitor.health_samples(status, output)


class CollectionTest(unittest.TestCase):
    @patch.object(monitor, "host_memory", return_value={})
    @patch.object(monitor, "docker")
    def test_probes_one_compose_core_and_the_requested_workers(self, docker, _memory):
        core, worker, oneoff = "a" * 64, "b" * 64, "c" * 64
        docker.side_effect = [
            (0, f"{core}\tbot\tFalse\n{oneoff}\tbot\tTrue\n{worker}\tmedia\tFalse\n"),
            (0, "healthy\n"),
            (0, 'threaddock_ready 1\nthreaddock_jobs{queue="jobs",state="failed"} 4\n'),
        ]
        snapshot = monitor.collect("threaddock-test", ("media",), None, 100)
        self.assertEqual(snapshot["threaddock_monitor_probe_ok"], 1)
        self.assertEqual(snapshot["threaddock_monitor_workers_ready"], 1)
        self.assertEqual(snapshot["threaddock_ready"], "1")
        self.assertEqual(snapshot['threaddock_jobs{queue="jobs",state="failed"}'], "4")
        self.assertNotIn("threaddock_monitor_backup_snapshot_timestamp_seconds", snapshot)
        self.assertNotIn(core, str(snapshot))
        self.assertIn("label=com.docker.compose.project=threaddock-test", docker.call_args_list[0].args)
        self.assertEqual(
            docker.call_args_list[2].args, ("exec", "--workdir", "/app", core, "python", "-B", "health.py", "--metrics")
        )

    @patch.object(monitor, "docker")
    def test_duplicate_core_and_missing_worker_are_not_healthy(self, docker):
        docker.return_value = (0, f"{'a' * 64}\tbot\tFalse\n{'b' * 64}\tbot\tFalse\n")
        snapshot = monitor.collect("threaddock", ("media",), None, 100)
        self.assertEqual(snapshot["threaddock_ready"], 0)
        self.assertEqual(snapshot["threaddock_monitor_probe_ok"], 0)
        self.assertEqual(snapshot["threaddock_monitor_workers_ready"], 0)
        self.assertEqual(docker.call_count, 1)

    @patch.object(monitor, "docker", side_effect=TimeoutError)
    def test_failed_probe_publishes_zero_not_stale_success(self, _docker):
        snapshot = monitor.collect("threaddock", (), None, 100)
        self.assertEqual(snapshot["threaddock_monitor_collected_timestamp_seconds"], 100)
        self.assertEqual(snapshot["threaddock_ready"], 0)
        self.assertEqual(snapshot["threaddock_monitor_probe_ok"], 0)


@unittest.skipUnless(sys.platform == "linux", "The host collector is Linux-only")
class LinuxHostOpsTest(unittest.TestCase):
    def test_offsite_and_restore_receipts_are_distinct_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            receipts = Path(temporary)
            backup, restore = receipts / "backup_snapshot", receipts / "restore_verified"
            backup.write_text("100\n", encoding="ascii")
            backup.chmod(0o600)
            restore.symlink_to(backup)
            with patch.object(monitor, "docker", side_effect=FileNotFoundError):
                snapshot = monitor.collect("threaddock", (), receipts, 200)
                self.assertEqual(snapshot["threaddock_monitor_backup_snapshot_timestamp_seconds"], 100)
                self.assertEqual(snapshot["threaddock_monitor_restore_verified_timestamp_seconds"], 0)
            restore.unlink()
            for payload, permissions in (("100\n", 0o666), ("201\n", 0o600), ("100 metadata\n", 0o600)):
                restore.write_text(payload, encoding="ascii")
                restore.chmod(permissions)
                self.assertEqual(monitor.timestamp_receipt(restore, 200), 0)
            restore.unlink()
            os.mkfifo(restore, mode=0o600)
            self.assertEqual(monitor.timestamp_receipt(restore, 200), 0)

    def test_snapshots_replace_instead_of_appending_and_hide_partial_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "threaddock.prom"
            monitor.write_snapshot(path, {"threaddock_ready": 1, "threaddock_oldest_queued_seconds": "12.5"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            with patch.object(monitor.os, "replace", side_effect=OSError), self.assertRaises(OSError):
                monitor.write_snapshot(path, {"threaddock_ready": 0})
            self.assertIn("threaddock_ready 1", path.read_text())
            self.assertEqual(list(path.parent.iterdir()), [path])
            monitor.write_snapshot(path, {"threaddock_ready": 0})
            self.assertEqual(path.read_text(), "threaddock_ready 0\n")

    def test_process_output_limit_and_unready_status(self):
        with patch.object(monitor, "DOCKER", (sys.executable, "-B", "-c", "print('x' * 8193)")):
            with self.assertRaisesRegex(ValueError, "too large"):
                monitor.docker()
        command = (
            sys.executable,
            "-B",
            "-c",
            "import sys; print('threaddock_ready 0'); print('private', file=sys.stderr); sys.exit(1)",
        )
        with patch.object(monitor, "DOCKER", command):
            self.assertEqual(monitor.docker(), (1, "threaddock_ready 0\n"))


class PanelTests(unittest.TestCase):
    def test_only_fresh_known_numeric_fields_are_rendered(self):
        from ops.panel import report

        snapshot = """threaddock_monitor_collected_timestamp_seconds 100
threaddock_ready 1
threaddock_apify_remaining_cents 123
threaddock_context_percent 90
threaddock_jobs{queue="jobs",state="queued"} 3
threaddock_unknown private_marker
"""
        view = report(snapshot, 150)
        self.assertIn("1.23 USD", view)
        self.assertIn("90%", view)
        self.assertNotIn("private_marker", view)
        self.assertNotIn("Core OK", report(snapshot, 281))
        with self.assertRaises(ValueError):
            report(snapshot + "threaddock_ready 0", 150)

    def test_worker_load_and_control_have_fixed_targets(self):
        from ops import panel

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ident = "a" * 64
            group = root / "system.slice" / f"docker-{ident}.scope"
            group.mkdir(parents=True)
            (group / "memory.current").write_text("1048576")
            (group / "cpu.pressure").write_text("some avg10=2.50 avg60=0.01 total=100")
            self.assertEqual(monitor.worker_load([ident], root), {"memory_bytes": 1048576, "cpu_psi_percent": "2.50"})
            self.assertEqual(monitor.worker_load([ident, ident], root), {})
        with (
            patch.object(sys, "argv", ["panel", "--local-node", "pause"]),
            patch.object(panel.subprocess, "run") as run,
        ):
            with self.assertRaises(SystemExit):
                panel.main()
            run.assert_called_once_with(["/usr/bin/systemctl", "stop", "threaddock-render-node.service"], check=False)


class WorkerDetailsTest(unittest.TestCase):
    def test_sanitized_rolling_stage_metrics_and_client_activity(self):
        import json
        import logging
        from types import SimpleNamespace

        from ops.panel import report
        from services import worker_metrics

        self.assertEqual(worker_metrics.STAGES, set(monitor._DETAIL_STAGES))
        self.assertEqual(worker_metrics.REASONS, set(monitor._DETAIL_REASONS))
        stats = worker_metrics.WorkerMetrics()
        for index in range(129):
            stats.emit(
                logging.makeLogRecord(
                    {
                        "msg": f"media_stage stage=transcode outcome=ok elapsed_ms={index} "
                        "url=https://example.invalid/private-source",
                    }
                )
            )
        stats.emit(logging.makeLogRecord({"msg": "media_stage stage=node_fetch outcome=slower"}))
        stats.emit(logging.makeLogRecord({"msg": "media_stage stage=private_label outcome=ok elapsed_ms=8"}))
        with patch.object(worker_metrics.time, "time", return_value=100):
            blob = json.dumps(stats.snapshot(SimpleNamespace(idle=[], active=1)))
        self.assertNotIn("private", blob)
        values = monitor.worker_samples(blob, 101)
        self.assertEqual(values['threaddock_monitor_stage_samples{stage="transcode",outcome="ok"}'], 128)
        self.assertEqual(values['threaddock_monitor_pc_routes{stage="node_fetch",reason="slower"}'], 1)
        self.assertEqual(values["threaddock_monitor_pc_active"], 1)
        values["threaddock_monitor_collected_timestamp_seconds"] = 101
        values[f'threaddock_monitor_release_info{{commit="{"a" * 40}"}}'] = 1
        rendered = report("\n".join(f"{key} {value}" for key, value in values.items()), 101)
        self.assertIn("ThreadDock aaaaaaaaaaaa", rendered)
        self.assertIn("ПК   Готовых каналов 0   Задач 1", rendered)
        self.assertIn("дольше VPS: 1", rendered)
        self.assertIn("Перекодирование", rendered)
        self.assertEqual(monitor.worker_samples(blob, 200), {})
        with self.assertRaises(ValueError):
            monitor.worker_samples(blob.replace("transcode", "private_source"), 101)

    @patch.object(monitor, "host_memory", return_value={})
    @patch.object(monitor, "docker")
    def test_missing_optional_worker_metrics_do_not_falsely_report_offline(self, docker, _memory):
        docker.side_effect = [
            (0, f"{'a' * 64}\tbot\tFalse\n{'b' * 64}\tmedia\tFalse\n"),
            (0, "threaddock_ready 1\n"),
            (0, "unexpected container label"),
            (1, ""),
        ]
        snapshot = monitor.collect("threaddock-test", (), None, 100, details=True)
        self.assertEqual(snapshot["threaddock_ready"], "1")
        self.assertNotIn("threaddock_monitor_pc_idle", snapshot)
        self.assertFalse(any(key.startswith("threaddock_monitor_release_info") for key in snapshot))
