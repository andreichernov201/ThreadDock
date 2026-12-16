"""Docker command safety and migration receipts, with simulated containers only."""

import ast
import json
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import run_protected_migration as runner

BACKUP = "ghcr.io/andreichernov201/threaddock/backup@sha256:" + "a" * 64
IMAGE_ID = "sha256:" + "b" * 64
PINS = runner.MigrationPins("c" * 64, "threaddock-protected-generation1", 1, 5, 3)
COPY = runner.RestoredSource(Path("/private/restore"), PINS.snapshot_sha256, "d" * 64)
KEYS = Path("/private/keys")
TREE = "e" * 64
ROOT = "/var/lib/docker"


class HostPlatformTest(unittest.TestCase):
    def test_windows_host_refused_before_any_docker_command(self):
        with (
            patch.object(runner.sys, "platform", "win32"),
            patch.object(runner.subprocess, "run") as docker,
            self.assertRaisesRegex(runner.OfflineMigrationRefused, "only on Linux"),
        ):
            runner._docker("info")
        docker.assert_not_called()


@unittest.skipUnless(sys.platform == "linux", "Exercise real Linux host paths")
class OfflineMigrationTests(unittest.TestCase):
    def setUp(self):
        self.commands = []
        self.pending = False
        self.mode = ""
        self.nonce = ""
        self.existing = False
        self.holder = False
        self.result = {
            "source_sha256": COPY.source_sha256,
            "tree_sha256": TREE,
            "storage_generation": PINS.generation,
            "compared_rows": 6,
            "promoted": 0,
        }
        self.enterContext(patch.object(runner, "_private_path"))
        self.enterContext(patch.object(runner.subprocess, "run", side_effect=self.docker))

    def docker(self, argv, **kwargs):
        self.assertEqual(argv[:3], ["docker", "--host", "unix:///var/run/docker.sock"])
        self.assertTrue(kwargs["capture_output"])
        args = argv[3:]
        self.commands.append(args)
        response = b""
        if args[:2] == ["image", "inspect"]:
            self.assertEqual(args[-1], BACKUP)
            response = json.dumps([IMAGE_ID, [BACKUP]]).encode()
        elif args[0] == "info":
            response = json.dumps(ROOT).encode()
        elif args[:2] == ["volume", "ls"]:
            response = (PINS.candidate_volume + "\n").encode() if self.existing else b""
        elif args[:2] == ["volume", "create"]:
            self.nonce = args[-2].split("=", 1)[1]
            response = args[-1].encode() + b"\n"
            self.existing = True
        elif args[:2] == ["volume", "inspect"]:
            volume = PINS.candidate_volume
            response = json.dumps(
                [volume, "local", "local", None, f"{ROOT}/volumes/{volume}/_data", self.nonce]
            ).encode()
        elif args[:2] == ["container", "ls"]:
            response = b"holder" if self.holder else b""
        elif args[0] == "run":
            self.assertIn("--rm", args)
            self.assertIn("--read-only", args)
            self.assertEqual(args[args.index("--pull") + 1], "never")
            self.assertEqual(args[args.index("--network") + 1], "none")
            self.assertEqual(args[args.index("--log-driver") + 1], "none")
            self.assertEqual(args[args.index("--memory") + 1], args[args.index("--memory-swap") + 1])
            self.assertEqual(args[args.index("--entrypoint") + 1], "/usr/bin/timeout")
            self.assertIn(IMAGE_ID, args)
            self.assertNotIn("threaddock_threaddock-data", " ".join(args))
            mounts = [args[i + 1] for i, val in enumerate(args) if val == "--mount"]
            if runner.BOOTSTRAP in args:
                self.assertEqual(mounts, [runner._candidate(PINS)])
                self.assertEqual(args[args.index("--user") + 1], "0:0")
                self.assertEqual(args[args.index("--cap-add") + 1], "CHOWN")
                ast.parse(runner.BOOTSTRAP)
            else:
                self.assertEqual(args[args.index("--user") + 1], "10001:10001")
                self.assertNotIn("--cap-add", args)
                ast.parse(runner.OPERATE)
                self.mode = args[args.index(runner.OPERATE) + 1]
                if self.mode == "prepare":
                    self.assertEqual(
                        mounts,
                        [
                            runner._candidate(PINS),
                            f"type=bind,source={COPY.directory},target=/restored-source,readonly,bind-recursive=disabled",
                            runner._keys(KEYS),
                        ],
                    )
                    if self.pending:
                        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr=b"do-not-expose")
                    response = json.dumps(self.result).encode()
                else:
                    self.assertEqual(self.mode, "verify")
                    self.assertEqual(mounts, [runner._candidate(PINS, readonly=True), runner._keys(KEYS)])
                    response = json.dumps({"tree_sha256": TREE, "storage_generation": PINS.generation}).encode()
        else:
            self.fail(f"unexpected Docker command: {args[:2]}")
        return subprocess.CompletedProcess(argv, 0, stdout=response)

    def migrate(self, source=COPY):
        return runner.migrate_into_new_volume(source, PINS, keys=KEYS, verified_backup_image=BACKUP)

    def test_prepares_and_reopens_separate_volume_everything_readonly_except_target(self):
        receipt = self.migrate()
        self.assertEqual(receipt.source_sha256, COPY.source_sha256)
        self.assertEqual(receipt.tree_sha256, TREE)
        self.assertEqual(receipt.compared_rows, 6)
        self.assertEqual(receipt.attempt, self.nonce)
        self.assertEqual(self.mode, "verify")
        self.assertTrue(runner.verify_migrated_volume(receipt, PINS, keys=KEYS, verified_backup_image=BACKUP))

    def test_wrong_snapshot_or_existing_name_refuses_without_container_creation(self):
        with self.assertRaisesRegex(runner.OfflineMigrationRefused, "approved snapshot"):
            self.migrate(replace(COPY, snapshot_sha256="0" * 64))
        self.assertEqual(self.commands, [])
        self.existing = True
        with self.assertRaisesRegex(runner.OfflineMigrationRefused, "Never reuse"):
            self.migrate()
        self.assertFalse(any(args[:2] == ["volume", "create"] for args in self.commands))

    def test_partial_or_wrong_generation_leaves_volume_quarantined_without_deleting_it(self):
        for timeout in (True, False):
            with self.subTest(timeout=timeout):
                self.commands.clear()
                self.existing = False
                self.pending = timeout
                self.result["storage_generation"] = 9
                with self.assertRaisesRegex(runner.OfflineMigrationRefused, "quarantine"):
                    self.migrate()
                self.assertEqual(self.mode, "prepare")
                self.assertTrue(self.existing)
                self.assertFalse(any("rm" in args for args in self.commands))

    def test_empty_or_mismatched_migration_receipt_refused(self):
        for field, value in (("compared_rows", 0), ("source_sha256", "0" * 64), ("tree_sha256", "")):
            with self.subTest(field=field):
                self.existing = False
                previous, self.result[field] = self.result[field], value
                with self.assertRaisesRegex(runner.OfflineMigrationRefused, "quarantine"):
                    self.migrate()
                self.result[field] = previous

    def test_readonly_gate_rejects_wrong_pins_and_active_holder(self):
        receipt = self.migrate()
        with self.assertRaisesRegex(runner.OfflineMigrationRefused, "trusted pins"):
            runner.verify_migrated_volume(receipt, replace(PINS, generation=2), keys=KEYS, verified_backup_image=BACKUP)
        self.holder = True
        with self.assertRaisesRegex(runner.OfflineMigrationRefused, "another Docker holder"):
            runner.verify_migrated_volume(receipt, PINS, keys=KEYS, verified_backup_image=BACKUP)
