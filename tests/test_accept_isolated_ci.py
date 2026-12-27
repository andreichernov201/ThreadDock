"""Verify the CI selector with synthetic GitHub responses, without registry access."""

import unittest
from unittest.mock import patch

from scripts.accept_isolated_ci import ARTIFACT, REQUIRED_JOBS, select_artifact
from scripts.verify_protected_handoff import CONTEXT, REPOSITORY

COMMIT = "a" * 40
RUN = "123"
PREFIX = f"repos/{REPOSITORY}"
RUN_PATH = f"{PREFIX}/actions/runs/{RUN}"


class AcceptedCiTests(unittest.TestCase):
    def setUp(self):
        self.context = CONTEXT | {"GITHUB_SHA": COMMIT, "RUNNER_ENVIRONMENT": "github-hosted"}
        self.run = {
            "id": int(RUN),
            "head_sha": COMMIT,
            "head_branch": "main",
            "path": ".github/workflows/pipeline.yml",
            "event": "push",
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "head_repository": {"full_name": REPOSITORY},
            "repository": {"full_name": REPOSITORY},
        }
        self.head = {"sha": COMMIT}
        self.jobs = [{"name": name, "status": "completed", "conclusion": "success"} for name in sorted(REQUIRED_JOBS)]
        self.artifact = {
            "id": 71,
            "name": ARTIFACT,
            "expired": False,
            "digest": "sha256:" + "b" * 64,
            "workflow_run": {"id": int(RUN), "head_sha": COMMIT, "head_branch": "main"},
        }
        self.results = {
            RUN_PATH: self.run,
            f"{PREFIX}/commits/main": self.head,
            f"{RUN_PATH}/attempts/1/jobs?per_page=100": {"total_count": len(self.jobs), "jobs": self.jobs},
            f"{RUN_PATH}/artifacts?name={ARTIFACT}&per_page=100": {"total_count": 1, "artifacts": [self.artifact]},
        }
        self.api = self.enterContext(patch("scripts.accept_isolated_ci.gh_api", side_effect=self.results.__getitem__))

    def test_exact_passing_first_main_run_selects_one_artifact_id(self):
        self.assertEqual(select_artifact(COMMIT, RUN, self.context), (71, self.artifact["digest"]))
        self.assertEqual([call.args[0] for call in self.api.call_args_list], list(self.results))

    def test_refuses_wrong_owner_ref_commit_or_run_selector_before_api(self):
        for key in self.context:
            with self.subTest(key=key), self.assertRaises(ValueError):
                select_artifact(COMMIT, RUN, self.context | {key: "different"})
        for run in ("", "0", "0123", "123/attempts/2"):
            with self.subTest(run=run), self.assertRaises(ValueError):
                select_artifact(COMMIT, run, self.context)
        self.api.assert_not_called()

    def test_refuses_pr_manual_wrong_repo_stale_and_retried_runs(self):
        wrong_values = {
            "id": 124,
            "event": "pull_request",
            "conclusion": "cancelled",
            "status": "in_progress",
            "path": ".github/workflows/other.yml",
            "run_attempt": 2,
            "head_sha": "c" * 40,
            "head_branch": "release/4.5",
            "head_repository": {"full_name": "other/ThreadDock"},
            "repository": {"full_name": "other/ThreadDock"},
        }
        for key, wrong in wrong_values.items():
            with self.subTest(key=key):
                original = self.run[key]
                self.run[key] = wrong
                with self.assertRaises(ValueError):
                    select_artifact(COMMIT, RUN, self.context)
                self.run[key] = original
        self.head["sha"] = "c" * 40
        with self.assertRaisesRegex(ValueError, "Main has moved"):
            select_artifact(COMMIT, RUN, self.context)

    def test_refuses_missing_failed_skipped_or_duplicate_required_job(self):
        first = self.jobs[0].copy()
        for wrong in (
            first | {"conclusion": "failure"},
            first | {"conclusion": "skipped"},
            first | {"name": "unrelated successful job"},
            self.jobs[-1],
        ):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "required CI job"):
                self.jobs[0] = wrong
                select_artifact(COMMIT, RUN, self.context)

    def test_refuses_missing_duplicate_expired_or_unverified_artifact(self):
        record = self.results[f"{RUN_PATH}/artifacts?name={ARTIFACT}&per_page=100"]
        for total, artifacts in (
            (0, []),
            (2, [self.artifact, self.artifact | {"id": 72}]),
            (1, [self.artifact | {"expired": True}]),
            (1, [self.artifact | {"digest": None}]),
            (1, [self.artifact | {"id": "71"}]),
            (1, [self.artifact | {"name": "pr-build"}]),
            (1, [self.artifact | {"workflow_run": {"id": 124, "head_sha": COMMIT, "head_branch": "main"}}]),
        ):
            with self.subTest(total=total, artifacts=artifacts), self.assertRaises(ValueError):
                record.update(total_count=total, artifacts=artifacts)
                select_artifact(COMMIT, RUN, self.context)
