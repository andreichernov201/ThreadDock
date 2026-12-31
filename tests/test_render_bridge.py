import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from scripts import isolated_production_render as profile


class BridgeProfileTests(unittest.TestCase):
    def model(self):
        return {
            "services": {
                "media": {
                    "user": "10002:10001",
                    "network_mode": "none",
                    "command": profile.COMMAND,
                    "read_only": True,
                    "volumes": [],
                },
                "bot": {"environment": {"MEDIA_MODE": "isolated"}},
                "preview": {"volumes": []},
            }
        }

    def test_profile_only_modifies_public_worker_and_validates_actual_mount(self):
        original = self.model()
        enabled = profile.runtime_model(original, 75)
        self.assertEqual(profile.from_running(enabled["services"]["media"]["command"]), 75)
        self.assertEqual(original, self.model())
        live = {"Type": "bind", "Source": str(profile.SOURCE), "Destination": profile.TARGET, "RW": True}
        profile.live_mount(enabled, "media", [live])
        for role, mounts in (("bot", [live]), ("preview", [live]), ("media", [dict(live, RW=False)]), ("media", [])):
            with self.assertRaises(ValueError):
                profile.live_mount(enabled, role, mounts)
        altered = deepcopy(original)
        altered["services"]["bot"]["volumes"] = [dict(profile.MOUNT)]
        with self.assertRaises(ValueError):
            profile.runtime_model(altered, 75)

    def test_absence_is_vps_only_and_speed_is_local_policy(self):
        self.assertIs(profile.runtime_model(original := self.model(), 0), original)
        with tempfile.TemporaryDirectory() as work:
            self.assertEqual(profile.configured(Path(work).resolve()), 0)
        for value in ("0", "1001", "../32", "1.5", " 12"):
            with self.assertRaises(ValueError):
                profile.speed(value)
        with self.assertRaises(ValueError):
            profile.from_running([*profile.COMMAND, "--render-mbps", "10", "extra"])

    @unittest.skipUnless(os.name == "posix", "Local maintenance pins require POSIX ownership and file modes")
    def test_local_speed_pin_requires_a_canonical_private_path(self):
        with tempfile.TemporaryDirectory() as work:
            # Darwin's TMPDIR may be a symlink through /var.
            folder = Path(work).resolve()
            pin = folder / profile.CONFIG
            pin.write_text("35\n")
            os.chmod(pin, 0o600)
            self.assertEqual(profile.configured(folder), 35)
            for value in ("0", "1001", "../32", "1.5", " 12"):
                pin.write_text(value)
                with self.assertRaises(ValueError):
                    profile.configured(folder)
            pin.write_text("35\n")
            alias = folder / "alias"
            alias.symlink_to(folder, target_is_directory=True)
            with self.assertRaises(ValueError):
                profile.configured(alias)
