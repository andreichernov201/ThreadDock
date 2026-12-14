import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import verify_protected_handoff as handoff

COMMIT = "a" * 40
CONTEXT = {**handoff.CONTEXT, "GITHUB_SHA": COMMIT}
RUN = {
    "id": 123,
    "head_sha": COMMIT,
    "head_branch": "main",
    "path": ".github/workflows/pipeline.yml",
    "event": "workflow_dispatch",
    "run_attempt": 1,
    "status": "completed",
    "conclusion": "success",
    "actor": {"id": handoff.OWNER_ID},
    "triggering_actor": {"id": handoff.OWNER_ID},
    "head_repository": {"full_name": handoff.REPOSITORY},
}
PACKET = Path("private-packet")


class ProtectedHandoffTest(unittest.TestCase):
    def test_exact_publication_reaches_crypto_verifier(self):
        main = {"sha": COMMIT}
        with (
            patch.object(handoff, "gh_api", side_effect=[RUN, main, main]) as api,
            patch.object(handoff, "verify_isolated", return_value={"CORE": "digest"}) as verify,
        ):
            self.assertEqual(handoff.verify_handoff(COMMIT, "123", PACKET, CONTEXT), {"CORE": "digest"})
        self.assertEqual(api.call_count, 3)
        verify.assert_called_once_with(PACKET / "release-images.json", PACKET / "release-images.sigstore.json", COMMIT)

    def test_invalid_execution_context_never_calls_api(self):
        for key in CONTEXT:
            with self.subTest(key=key), patch.object(handoff, "gh_api") as api:
                with self.assertRaises(ValueError):
                    handoff.verify_handoff(COMMIT, "123", PACKET, {**CONTEXT, key: "unexpected"})
                api.assert_not_called()

    def test_invalid_publication_never_calls_crypto(self):
        for key in RUN:
            with (
                self.subTest(key=key),
                patch.object(handoff, "gh_api", return_value={**RUN, key: None}),
                patch.object(handoff, "verify_isolated") as verify,
            ):
                with self.assertRaises(ValueError):
                    handoff.verify_handoff(COMMIT, "123", PACKET, CONTEXT)
                verify.assert_not_called()

    def test_stale_main_before_or_after_verification(self):
        current = {"sha": COMMIT}
        stale = {"sha": "b" * 40}
        for replies, called in (([RUN, stale], False), ([RUN, current, stale], True)):
            with (
                self.subTest(called=called),
                patch.object(handoff, "gh_api", side_effect=replies),
                patch.object(handoff, "verify_isolated") as verify,
            ):
                with self.assertRaises(ValueError):
                    handoff.verify_handoff(COMMIT, "123", PACKET, CONTEXT)
                self.assertEqual(verify.called, called)

    def test_crypto_failure_is_not_converted_to_success(self):
        with (
            patch.object(handoff, "gh_api", side_effect=[RUN, {"sha": COMMIT}]),
            patch.object(handoff, "verify_isolated", side_effect=subprocess.CalledProcessError(1, ["cosign"])),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            handoff.verify_handoff(COMMIT, "123", PACKET, CONTEXT)
