"""Exercise Docker readiness using a fake subprocess, without Docker or secrets."""

import json
import subprocess
import unittest
from unittest.mock import patch

from scripts import protected_writer_readiness as readiness

OLD = "a" * 64
OTHER = "b" * 64
IMAGE = "sha256:" + "c" * 64
SOURCE = "threaddock_threaddock-data"
CANDIDATE = "threaddock-protected-generation1"
ROOT = "/var/lib/docker"


def mountpoint(name):
    return f"{ROOT}/volumes/{name}/_data"


def volume_mount(name):
    return {"Type": "volume", "Name": name, "Source": mountpoint(name), "Destination": "/app/data", "RW": True}


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.inspections = {
            OLD: [
                OLD,
                IMAGE,
                "threaddock",
                "bot",
                "exited",
                False,
                False,
                0,
                {"Name": "no", "MaximumRetryCount": 0},
                False,
                "",
                [volume_mount(SOURCE)],
            ],
            OTHER: [
                OTHER,
                "sha256:" + "d" * 64,
                "threaddock",
                "caddy",
                "running",
                True,
                False,
                17,
                {"Name": "unless-stopped", "MaximumRetryCount": 0},
                False,
                "",
                [],
            ],
        }
        self.calls = []
        self.inventory_changed = False
        self.candidate_options = None
        self.before = 0

    def fake_run(self, command, **options):
        self.calls.append(command)
        self.assertEqual(command[:3], ["docker", "--host", "unix:///var/run/docker.sock"])
        self.assertNotIn("DOCKER_CONTEXT", options["env"])
        self.assertNotIn(".Config.Env", " ".join(command))
        self.assertTrue(options["capture_output"])
        args = command[3:]
        if args == ["info", "--format", "{{json .DockerRootDir}}"]:
            data = ROOT
        elif args == ["volume", "ls", "--quiet"]:
            return subprocess.CompletedProcess(command, 0, stdout=SOURCE + "\n")
        elif args[:3] == ["volume", "inspect", "--format"]:
            name = args[-1]
            data = [name, "local", "local", (self.candidate_options if name == CANDIDATE else None), mountpoint(name)]
        elif args[:3] == ["container", "inspect", "--format"]:
            data = self.inspections[args[-1]]
        elif args == ["container", "ls", "--all", "--quiet", "--no-trunc"]:
            self.before += 1
            rows = set(self.inspections)
            if self.inventory_changed and self.before > 1:
                rows.remove(OTHER)
            return subprocess.CompletedProcess(command, 0, stdout="\n".join(sorted(rows)) + "\n")
        else:
            self.fail(f"unexpected Docker command: {args[:2]}")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(data))

    def verify(self, **overrides):
        pins = dict(old_container_id=OLD, old_image_id=IMAGE, source_volume=SOURCE, candidate_volume=CANDIDATE)
        with patch.object(readiness.subprocess, "run", side_effect=self.fake_run):
            readiness.verify_cutover_readiness(**(pins | overrides))

    def test_pinned_stopped_writer_allows_expected_read_only_cookie_bind(self):
        self.inspections[OLD][-1].append(
            {
                "Type": "bind",
                "Source": "/private/cookie-fixture",
                "Destination": "/run/secrets/cookies.txt",
                "RW": False,
            }
        )
        self.assertIsNone(self.verify())
        self.assertEqual(len(self.calls), 7)

    def test_wrong_state_identity_restart_or_mount_refuses(self):
        old = self.inspections[OLD]
        for field, value in (
            (1, "sha256:" + "f" * 64),
            (2, "another-project"),
            (3, "not-bot"),
            (4, "running"),
            (5, True),
            (6, True),
            (7, 17),
            (8, {"Name": "always", "MaximumRetryCount": 0}),
            (11, [volume_mount(SOURCE) | {"Destination": "/wrong-directory"}]),
            (11, [volume_mount(SOURCE) | {"RW": False}]),
            (11, [volume_mount(SOURCE), {"Type": "bind", "Source": "/other", "Destination": "/app", "RW": True}]),
        ):
            with self.subTest(field=field):
                before, old[field] = old[field], value
                with self.assertRaises(ValueError):
                    self.verify()
                old[field] = before

    def test_refuses_candidate_holder_even_if_stopped(self):
        other = self.inspections[OTHER]
        other[4:8] = ["exited", False, False, 0]
        other[-1] = [volume_mount(CANDIDATE)]
        with self.assertRaisesRegex(ValueError, "Candidate volume in use"):
            self.verify()

    def test_refuses_bind_mount_of_relevant_parent_or_child(self):
        for path in (f"{ROOT}/volumes", f"{mountpoint(SOURCE)}/archive", f"{mountpoint(CANDIDATE)}/archive"):
            with self.subTest(path=path):
                self.inspections[OTHER][-1] = [
                    {"Type": "bind", "Source": path, "Destination": "/elsewhere", "RW": False}
                ]
                with self.assertRaisesRegex(ValueError, "volume in use"):
                    self.verify()

    def test_refuses_driver_alias_churn_and_invalid_pins(self):
        with self.assertRaisesRegex(ValueError, "Invalid prior container pin"):
            self.verify(old_container_id=OLD[:12])
        self.assertFalse(self.calls)
        self.candidate_options = {"type": "none", "o": "bind", "device": mountpoint(SOURCE)}
        with self.assertRaisesRegex(ValueError, "Unexpected volume driver"):
            self.verify()
        self.candidate_options = None
        self.inventory_changed = True
        self.before = 0
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            self.verify()

    def test_pre_migration_mode_requires_candidate_absence(self):
        self.assertIsNone(self.verify(candidate_created=False))
        self.assertNotIn(CANDIDATE, [command[-1] for command in self.calls])
        original = self.fake_run

        def occupied(command, **options):
            result = original(command, **options)
            if command[-3:] == ["volume", "ls", "--quiet"]:
                result.stdout += CANDIDATE + "\n"
            return result

        self.fake_run = occupied
        with self.assertRaisesRegex(ValueError, "Reserved candidate volume already exists"):
            self.verify(candidate_created=False)

    def test_command_error_does_not_emit_stderr_or_assume_volume_is_unused(self):
        failure = subprocess.CalledProcessError(1, ["docker"], stderr="do-not-forward-fixture")
        with patch.object(readiness.subprocess, "run", side_effect=failure):
            with self.assertRaisesRegex(ValueError, "^Docker readiness observation failed$"):
                readiness.verify_cutover_readiness(
                    old_container_id=OLD, old_image_id=IMAGE, source_volume=SOURCE, candidate_volume=CANDIDATE
                )
