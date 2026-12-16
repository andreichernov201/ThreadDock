"""Activation ordering and failure behavior with a fake local CLI."""

import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from scripts import activate_protected_production as activation
from scripts.protected_cutover_fence import CutoverPins


class ActivationTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.pins = CutoverPins("a" * 40, "legacy-data", "new-data", "b" * 64)
        self.release = self.base / "releases" / self.pins.commit
        self.release.mkdir(parents=True)
        self.domain = "archive.example.org"
        self.caddy = "docker.io/library/caddy@sha256:" + "f" * 64
        self.images = {role: f"ghcr.io/test/threaddock/{role}@sha256:{'c' * 64}" for role in activation.ROLES.values()}
        self.model = {
            "name": activation.PROJECT,
            "volumes": {"candidate-data": {"name": self.pins.candidate_volume}},
            "services": {
                name: {"image": self.images[role], "restart": "no", "pull_policy": "never"}
                for name, role in activation.ROLES.items()
            },
        }
        self.model["services"]["caddy"] = {
            "image": self.caddy,
            "environment": {"ARCHIVE_DOMAIN": self.domain},
            "restart": "no",
            "pull_policy": "never",
        }
        self.sha = activation.compose_sha256(self.model)
        self.id_to_role = {
            format(i + 1, "064x"): name for i, name in enumerate(self.model["services"]) if name != "backup"
        }
        self.active = set()
        self.calls = []
        self.restart = "no"
        self.admitted = False
        self.after_up = False
        self.healthy = True
        self.fail_https = False
        self.fail_up = False
        self.fail_stop = False
        self.fail_restart = False
        self.bad_identity = False
        self.old_caddy_fenced = True
        self.old_caddy = "e" * 64
        self.image_available = True
        self.enterContext(patch.object(activation, "_run", side_effect=self.fake_run))
        self.enterContext(patch.object(activation, "_paths"))
        self.enterContext(patch.object(activation, "authorize_first_start", side_effect=self.authorize))

    @contextmanager
    def authorize(self, base, pins, offsite, **kwargs):
        self.assertEqual((base, pins), (self.base, self.pins))
        self.assertTrue(kwargs["verify_migration"](pins))
        kwargs["before_admission"](pins)
        self.admitted = True
        self.calls.append("durably-admitted")
        try:
            yield "1" * 64
        finally:
            self.admitted = False

    def fake_run(self, args, *, cwd, timeout, data=None, read=True):
        self.assertLessEqual(timeout, 200)
        self.assertEqual(cwd, self.release)
        if args[0] != "docker":
            self.assertTrue(self.admitted)
            self.assertFalse(read)
            self.assertTrue(self.healthy)
            self.assertEqual(self.restart, "no")
            self.assertIn("from scripts.check_web import check_public_app", args[2])
            self.assertEqual(args[-1], "https://" + self.domain)
            self.calls.append("https")
            if self.fail_https:
                raise activation.ActivationRefused("do not disclose error body")
            return b""
        self.assertEqual(args[:3], ["docker", "--host", "unix:///var/run/docker.sock"])
        cmd = args[3:]
        if cmd[:2] == ["image", "inspect"]:
            reference = cmd[-1]
            return json.dumps(["sha256:" + "d" * 64, [reference] if self.image_available else []]).encode()
        if cmd[:2] == ["container", "ls"]:
            self.assertIn("--no-trunc", cmd)
            if cmd[-1].startswith("volume="):
                return (self.old_caddy + "\n").encode()
            return ("\n".join(sorted(self.id_to_role)) + "\n").encode() if self.after_up else b""
        if cmd[:2] == ["container", "inspect"]:
            template, container = cmd[-2:]
            self.assertNotIn(".Config.Env", template)
            self.assertNotIn(".State.Health.Log", template)
            if container == self.old_caddy:
                return json.dumps(
                    [
                        "exited" if self.old_caddy_fenced else "running",
                        {"Name": "no" if self.old_caddy_fenced else "unless-stopped", "MaximumRetryCount": 0},
                    ]
                ).encode()
            role = self.id_to_role[container]
            return json.dumps(
                [
                    container,
                    "sha256:" + "d" * 64,
                    self.model["services"][role]["image"],
                    activation.PROJECT,
                    role,
                    self.pins.commit if not (self.bad_identity and role == "bot") else "unexpected",
                    self.sha,
                    "running" if container in self.active else "exited",
                    {"Name": self.restart, "MaximumRetryCount": 0},
                    None if role == "caddy" else "healthy" if self.healthy else "unhealthy",
                ]
            ).encode()
        self.assertTrue(self.admitted)
        self.assertFalse(read)
        if cmd[0] == "compose":
            self.calls.append("first-start")
            self.assertIn("--no-build", cmd)
            self.assertEqual(cmd[cmd.index("--pull") + 1], "never")
            self.assertIn("--wait-timeout", cmd)
            self.assertNotIn("backup", cmd)
            self.assertEqual(set(cmd[-len(self.id_to_role) :]), set(self.id_to_role.values()))
            model = json.loads(data)
            self.assertEqual(model["volumes"], self.model["volumes"])
            for service in model["services"].values():
                self.assertEqual(service["restart"], "no")
                self.assertEqual(service["labels"][activation.COMMIT_LABEL], self.pins.commit)
            self.after_up = True
            self.active = set(self.id_to_role)
            if self.fail_up:
                raise activation.ActivationRefused("do not disclose Docker diagnostics")
        elif cmd[:2] == ["container", "update"]:
            self.calls.append("restart:" + cmd[3])
            self.assertTrue(set(cmd[4:]).issubset(self.id_to_role))
            self.restart = cmd[3]
            if self.fail_restart and self.restart == "unless-stopped":
                raise activation.ActivationRefused("Docker partial error")
        elif cmd[:2] == ["container", "stop"]:
            self.calls.append("stop-candidate")
            self.assertTrue(set(cmd[4:]).issubset(self.id_to_role))
            if self.fail_stop:
                raise activation.ActivationRefused("stop error")
            self.active -= set(cmd[4:])
        else:
            self.fail(f"unexpected command: {cmd[:2]}")
        return b""

    def activate(self, **overrides):
        params = dict(
            verified_model_sha256=self.sha,
            verified_images=self.images,
            caddy_image=self.caddy,
            archive_domain=self.domain,
            old_container_id="3" * 64,
            old_image_id="sha256:" + "4" * 64,
            verify_migration=lambda pins: True,
        )
        return activation.activate_protected(
            self.model, self.base, self.release, self.pins, None, **(params | overrides)
        )

    def test_admission_precedes_start_and_https_precedes_restart(self):
        self.assertEqual(self.activate(), "1" * 64)
        self.assertEqual(self.calls, ["durably-admitted", "first-start", "https", "restart:unless-stopped"])

    def test_changed_model_missing_image_or_active_caddy_refuses_before_write_admission(self):
        with self.assertRaisesRegex(activation.ActivationRefused, "verification does not match"):
            self.activate(verified_model_sha256="0" * 64)
        self.old_caddy_fenced = False
        with self.assertRaisesRegex(activation.ActivationRefused, "Existing HTTPS service"):
            self.activate()
        self.old_caddy_fenced = True
        self.image_available = False
        with self.assertRaisesRegex(activation.ActivationRefused, "Pinned release image"):
            self.activate()
        self.assertEqual(self.calls, [])

    def test_failed_start_cleans_only_candidate_and_never_enables_restart(self):
        self.fail_up = True
        with self.assertRaisesRegex(activation.ActivationRefused, "startup did not complete; candidate stopped"):
            self.activate()
        self.assertEqual(self.calls, ["durably-admitted", "first-start", "stop-candidate"])

    def test_failed_https_and_shutdown_are_reported_without_claiming_recovery(self):
        self.fail_https = True
        self.fail_stop = True
        with self.assertRaisesRegex(
            activation.ActivationRefused, "acceptance failed; candidate shutdown not confirmed"
        ):
            self.activate()
        self.assertNotIn("restart:unless-stopped", self.calls)

    def test_failed_restart_reapplies_no_restore_and_stops_candidate(self):
        self.fail_restart = True
        with self.assertRaisesRegex(activation.ActivationRefused, "candidate stopped"):
            self.activate()
        self.assertEqual(self.calls[-3:], ["restart:unless-stopped", "restart:no", "stop-candidate"])

    def test_current_publication_failure_does_not_stop_the_healthy_candidate(self):
        def publication(_):
            self.assertTrue(self.admitted)
            self.assertEqual(self.restart, "unless-stopped")
            raise OSError("private path must not be logged")

        with self.assertRaisesRegex(activation.ActivationRefused, "healthy; current release metadata"):
            self.activate(publish_current=publication)
        self.assertNotIn("stop-candidate", self.calls)
        self.assertEqual(self.restart, "unless-stopped")

    def test_wrong_identity_is_never_passed_to_stop_or_restart(self):
        self.bad_identity = True
        with self.assertRaisesRegex(activation.ActivationRefused, "candidate shutdown not confirmed"):
            self.activate()
        self.assertNotIn("restart:unless-stopped", self.calls)
        self.assertEqual(set(self.id_to_role[item] for item in self.active), {"bot"})
