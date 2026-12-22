"""Pin the release/deploy trigger policy without GitHub or production access."""

import re
import unittest
from pathlib import Path

from scripts.check import python_checks

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pipeline.yml"
OWNER = "andreichernov201"
SHA = "a" * 40


def condition(workflow: str, name: str) -> str:
    job = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow)[1]
    return re.search(r"(?m)^    if: >-\n((?:^      .*\n)+)", job)[1].strip()


def matches(guard: str, values: dict[str, object]) -> bool:
    # Deliberately only accept the conjunction of exact equality tests used by
    # these two guards. A new expression shape requires new compatibility tests.
    decisions = []
    for clause in guard.split("&&"):
        left, right = clause.strip().split(" == ")
        if right.startswith("'") and right.endswith("'"):
            expected = right[1:-1]
        elif right.isdecimal():
            expected = int(right)
        else:
            expected = values[right]
        actual = values[left]
        if isinstance(actual, str) and isinstance(expected, str):
            decisions.append(actual.casefold() == expected.casefold())
        else:
            decisions.append(actual == expected)
    return all(decisions)


class ReleaseWorkflowTests(unittest.TestCase):
    def test_only_exact_owner_dispatch_can_release_or_deploy(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("default: isolated", workflow.split("\npermissions:", 1)[0])
        valid = {
            "github.event_name": "workflow_dispatch",
            "github.ref": "refs/heads/main",
            "github.repository": "andreichernov201/ThreadDock",
            "github.event.sender.id": 109844848,
            "github.actor": OWNER,
            "github.triggering_actor": OWNER,
            "github.run_attempt": "1",
            "inputs.production_sha": SHA,
            "github.sha": SHA,
            "vars.DEPLOY_ENABLED": "true",
            "vars.RELEASE_IMAGES_ENABLED": "true",
            "inputs.release_profile": "legacy",
        }
        invalid = {
            "github.event_name": ("push", "pull_request"),
            "github.ref": ("refs/heads/codex/candidate", "refs/tags/main"),
            "github.repository": ("other/ThreadDock",),
            "github.event.sender.id": (12345, None),
            "github.actor": ("other",),
            "github.triggering_actor": ("other",),
            "github.run_attempt": ("2",),
            "inputs.production_sha": ("", "b" * 40, SHA[:7]),
            "github.sha": ("b" * 40,),
        }
        for job in ("release", "deploy"):
            guard = condition(workflow, job)
            self.assertTrue(matches(guard, valid))
            for key, wrong_values in invalid.items():
                for wrong in wrong_values:
                    with self.subTest(job=job, key=key, wrong=wrong):
                        self.assertFalse(matches(guard, valid | {key: wrong}))
        self.assertFalse(matches(condition(workflow, "release"), valid | {"vars.RELEASE_IMAGES_ENABLED": "false"}))
        self.assertFalse(matches(condition(workflow, "deploy"), valid | {"vars.DEPLOY_ENABLED": "false"}))
        self.assertTrue(matches(condition(workflow, "release"), valid | {"vars.DEPLOY_ENABLED": "false"}))
        self.assertFalse(matches(condition(workflow, "deploy"), valid | {"inputs.release_profile": "isolated"}))

    def test_deploy_needs_signed_release_and_keeps_protected_environment(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        image = workflow.split("\n  image:\n", 1)[1].split("\n  release:\n", 1)[0]
        release = workflow.split("\n  release:\n", 1)[1].split("\n  development:\n", 1)[0]
        deploy = workflow.split("\n  deploy:\n", 1)[1]
        self.assertNotRegex(image, r"(?m)^    needs:")
        self.assertTrue(release.startswith("    needs: [security, codeql, compatibility, test, development, image]\n"))
        self.assertLess(image.index("Trivy scan"), image.index("Exercise isolation"))
        self.assertRegex(deploy, r"(?m)^    needs: \[[^\n]*\brelease\b[^\n]*\]$")
        self.assertIn("\n    environment: production\n", deploy)
        for job in (release, deploy):
            self.assertIn('test "$GITHUB_REF" = refs/heads/main', job)
            self.assertIn('test "$ACCEPTED_SHA" = "$GITHUB_SHA"', job)
            self.assertIn('test "$(gh api "repos/$GITHUB_REPOSITORY/commits/main" --jq .sha)" = "$GITHUB_SHA"', job)

    def test_isolated_production_preparation_is_read_only(self):
        workflow = WORKFLOW.with_name("isolated-production.yml").read_text(encoding="utf-8")
        guard = condition(workflow, "verify")
        valid = {
            "github.event_name": "workflow_dispatch",
            "github.ref": "refs/heads/main",
            "github.repository": "andreichernov201/ThreadDock",
            "github.event.sender.id": 109844848,
            "github.actor": OWNER,
            "github.triggering_actor": OWNER,
            "github.run_attempt": "1",
            "inputs.accepted_sha": SHA,
            "github.sha": SHA,
            "vars.DEPLOY_ENABLED": "true",
        }
        self.assertTrue(matches(guard, valid))
        for key in valid:
            with self.subTest(key=key):
                self.assertFalse(matches(guard, valid | {key: None}))

        self.assertRegex(
            workflow, r"(?m)^          run-id: \$\{\{ inputs\.release_run \}\}\n          name: release-images$"
        )
        self.assertIn("scripts.verify_protected_handoff", workflow)
        verify, changes = workflow.split("\n  stage:\n", 1)
        stage, switches = changes.split("\n  begin:\n", 1)
        begin, finish = switches.split("\n  finish:\n", 1)
        self.assertNotRegex(verify, r"(?im)\bwrite\b|\bssh\b|\bscp\b|secrets\.|^ +environment:")
        self.assertIn("needs: verify", stage)
        self.assertIn("inputs.stage_source == true", stage)
        self.assertIn("environment: production", stage)
        self.assertIn("needs.verify.outputs.manifest_sha256", stage)
        self.assertIn("needs.verify.outputs.bundle_sha256", stage)
        self.assertIn("scripts/ship_protected_source.sh", stage)
        self.assertNotRegex(stage, r"(?i)deploy\.sh|docker\s|stop_and_snapshot|activate_protected")

        self.assertIn("inputs.begin_maintenance == false", stage)
        self.assertIn("inputs.begin_maintenance == true", begin)
        self.assertIn("inputs.stage_source == false", begin)
        self.assertIn("needs: verify", begin)
        self.assertIn("environment: production", begin)
        self.assertIn("scripts/dispatch_protected_host.sh begin", begin)
        self.assertNotIn("scripts/deploy.sh", begin)

        self.assertIn("inputs.finish_release == false", begin)
        self.assertIn("inputs.finish_release == false", stage)
        self.assertIn("inputs.begin_maintenance == false", finish)
        self.assertIn("inputs.stage_source == false", finish)
        self.assertIn("needs: verify", finish)
        self.assertIn("environment: production", finish)
        self.assertIn("scripts/dispatch_protected_host.sh finish", finish)
        self.assertNotIn("scripts/deploy.sh", finish)

    def test_optional_cobalt_uses_the_verified_transfer_and_never_deploys_with_the_legacy_job(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        cobalt = workflow.split("\n  cobalt-build:\n", 1)[1].split("\n  release:\n", 1)[0]
        publish = workflow.split("\n  cobalt-publish:\n", 1)[1].split("\n  development:\n", 1)[0]
        release_guard = condition(workflow, "release")
        for job in ("cobalt-build", "cobalt-publish"):
            self.assertEqual(
                [part.strip() for part in condition(workflow, job).split("&&")],
                [part.strip() for part in release_guard.split("&&")] + ["inputs.release_profile == 'isolated'"],
            )
        self.assertIn("bash scripts/check-cobalt-image.sh --export", cobalt)
        self.assertNotRegex(cobalt, r"id-token:|packages: write|secrets\.")
        self.assertIn("needs: [release, cobalt-build]", publish)
        self.assertLess(publish.index("sha256sum --strict --check SHA256SUMS"), publish.index("docker/login-action"))
        self.assertLess(publish.index("docker load -i cobalt.tar"), publish.index("docker push"))
        self.assertIn("cosign verify-attestation", publish)
        self.assertIn('--source-digest "$GITHUB_SHA"', publish)
        self.assertNotIn("VPS_HOST", publish)

    def test_push_checks_protected_images_and_never_exports_a_legacy_release_artifact(self):
        image = WORKFLOW.read_text(encoding="utf-8").split("\n  image:\n", 1)[1].split("\n  cobalt-build:\n", 1)[0]
        strict = image.split("Block publication on any critical or fixable high finding", 1)[1]
        self.assertIn("github.event_name == 'push' && 'isolated'", strict)
        self.assertIn("--severity CRITICAL --exit-code 1", strict)
        self.assertIn("--severity HIGH --ignore-unfixed --exit-code 1", strict)
        export = image.split("Export scanned image for publication", 1)[1]
        self.assertIn("github.event_name == 'workflow_dispatch'", export)
        self.assertIn("inputs.release_profile == 'legacy'", export)

    def test_linux_vps_suite_does_not_replace_portable_bot_checks(self):
        portable = ["python", "-m", "unittest", "discover", "-s", "tests"]
        vps = [*portable, "-p", "vps_*.py"]
        for platform in ("linux", "darwin", "win32"):
            with self.subTest(platform=platform):
                commands = python_checks("python", platform)
                self.assertIn(portable, commands)
                self.assertEqual(vps in commands, platform == "linux")

    def test_coverage_wraps_the_portable_suite_once_and_keeps_vps_checks(self):
        portable = ["python", "-m", "unittest", "discover", "-s", "tests"]
        measured = [
            "python",
            "-m",
            "coverage",
            "run",
            "--source=archive,services,storage,handlers,core,worker",
            "-m",
            *portable[2:],
        ]
        for platform in ("linux", "darwin", "win32"):
            with self.subTest(platform=platform):
                default = python_checks("python", platform)
                commands = python_checks("python", platform, record_coverage=True)
                self.assertEqual(commands, [measured if cmd == portable else cmd for cmd in default])
                self.assertEqual(commands.count(measured), 1)

    def test_macos_diagnostics_keep_discovery_and_the_job_cap(self):
        compatibility = WORKFLOW.read_text(encoding="utf-8").split("\n  compatibility:\n", 1)[1]
        compatibility = compatibility.split("\n  test:\n", 1)[0]
        self.assertIn("timeout-minutes: 15", compatibility)
        self.assertIn(
            "if: runner.os == 'macOS'\n        run: uv run --locked python scripts/check.py --diagnose-hangs",
            compatibility,
        )
        self.assertIn("if: runner.os != 'macOS'\n        run: uv run --locked python scripts/check.py\n", compatibility)
        normal = python_checks("python", "darwin")
        diagnosed = python_checks("python", "darwin", diagnose_hangs=True)
        self.assertEqual(normal[:2], diagnosed[:2])
        self.assertEqual(normal[2], ["python", "-m", "unittest", "discover", "-s", "tests"])
        self.assertEqual(diagnosed[2], ["python", "-m", "scripts.unittest_trace", "discover", "-s", "tests", "-v"])
        self.assertEqual(len(normal), len(diagnosed))
