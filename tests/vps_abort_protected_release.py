import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import abort_protected_release as abort
from scripts.begin_protected_release import (
    POLICY_SCHEMA,
    SESSION_SCHEMA,
    Policy,
    Session,
)
from scripts.finish_protected_release import DISABLED, LegacyCaddy
from scripts.protected_cutover_fence import (
    MARKER,
    CutoverPins,
    FenceRefused,
    locked_cutover,
)

POLICY = Policy(
    POLICY_SCHEMA,
    "a" * 40,
    "b" * 64,
    "c" * 40,
    "d" * 64,
    "sha256:" + "e" * 64,
    "threaddock-protected-test",
    "1" * 64,
    "2" * 64,
)
SESSION = Session(SESSION_SCHEMA, POLICY, "3" * 64, 100, "4" * 64, 101)
CADDY = LegacyCaddy("5" * 64, "sha256:" + "6" * 64)
PINS = CutoverPins(POLICY.commit, abort.SOURCE, POLICY.candidate_volume, SESSION.snapshot_sha256)


@unittest.skipUnless(os.name == "posix", "Host abort requires Unix file modes and flock")
class AbortTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        (self.base / "shared").mkdir()
        self.marker = self.base / "shared" / MARKER
        self.actions = []
        self.bot = ("no", "exited", 0, False, "")
        self.caddy = (False, DISABLED)
        with locked_cutover(self.base) as fence:
            fence.begin(CutoverPins(POLICY.commit, abort.SOURCE, POLICY.candidate_volume))
            fence.bind_backup(PINS)
        for key, value in (
            ("load_session", lambda *_: SESSION),
            ("_runtime_caddy", lambda _: CADDY),
            ("_assert_current", lambda _: None),
            ("verify_cutover_readiness", lambda **_: None),
            ("_legacy_state", lambda _: self.bot),
            ("_caddy_state", lambda *_: self.caddy),
            ("_legacy_health", lambda _: None),
            ("_docker", self.docker),
        ):
            mocked = patch.object(abort, key, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def invoke(self):
        abort.abort_before_writes(
            self.base, POLICY.commit, bot_restart="unless-stopped", caddy_restart="unless-stopped"
        )

    def docker(self, *args, **kwargs):
        self.assertTrue(self.marker.exists())
        if args[:2] == ("container", "ls"):
            return CADDY.container_id.encode() + b"\n" if args[-1].startswith("volume=") else b""
        self.actions.append(args)
        op, identifier = args[1], args[-1]
        if identifier == POLICY.old_container_id:
            restart, status, code, killed, error = self.bot
            self.bot = (
                args[-2] if op == "update" else restart,
                {"start": "running", "stop": "exited"}.get(op, status),
                code,
                killed,
                error,
            )
        elif identifier == CADDY.container_id:
            running, policy = self.caddy
            self.caddy = (
                {"start": True, "stop": False}.get(op, running),
                {"Name": args[-2], "MaximumRetryCount": 0} if op == "update" else policy,
            )
        else:
            self.fail("Mutation on unknown container")
        return b""

    def test_only_pinned_containers_restart_before_fence_clear(self):
        self.invoke()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.bot[:2], ("unless-stopped", "running"))
        self.assertTrue(self.caddy[0])
        self.assertEqual(
            [x[-1] for x in self.actions],
            [CADDY.container_id, POLICY.old_container_id, CADDY.container_id, POLICY.old_container_id],
        )

    def test_never_restarts_after_write_admission(self):
        with locked_cutover(self.base) as fence:
            fence.allow_candidate_writes(PINS, lambda _: True)
        with self.assertRaises(FenceRefused):
            self.invoke()
        self.assertEqual(self.actions, [])
        self.assertTrue(self.marker.exists())

    def test_any_known_candidate_blocks_abort(self):
        with (
            patch.object(abort, "verify_cutover_readiness", side_effect=ValueError("candidate exists")),
            self.assertRaises(ValueError),
        ):
            self.invoke()
        self.assertEqual(self.actions, [])
        self.assertTrue(self.marker.exists())

    def test_start_timeout_may_have_started_bot_and_refences_both(self):
        def slow(*args, **kwargs):
            result = self.docker(*args, **kwargs)
            if args == ("container", "start", POLICY.old_container_id):
                raise subprocess.TimeoutExpired(args, 30)
            return result

        with patch.object(abort, "_docker", slow), self.assertRaises(subprocess.TimeoutExpired):
            self.invoke()
        self.assertEqual(self.bot[:2], ("no", "exited"))
        self.assertFalse(self.caddy[0])
        self.assertTrue(self.marker.exists())

    def test_already_live_caddy_is_not_stopped_on_bot_failure(self):
        self.caddy = (True, {"Name": "unless-stopped", "MaximumRetryCount": 0})
        with (
            patch.object(abort, "_legacy_health", side_effect=FenceRefused("health")),
            self.assertRaises(FenceRefused),
        ):
            self.invoke()
        self.assertEqual(self.bot[:2], ("no", "exited"))
        self.assertTrue(self.caddy[0])
        self.assertTrue(all(action[-1] != CADDY.container_id for action in self.actions))
        self.assertTrue(self.marker.exists())
