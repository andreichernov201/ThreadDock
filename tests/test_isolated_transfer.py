"""Exercise the hosted transport CLI offline; fake Docker must never contact a registry."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.release_images import ISOLATED_CI_PLAN

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40


class TransferWorkflowTests(unittest.TestCase):
    def test_isolated_load_compares_against_the_image_job_before_login(self):
        workflow = (ROOT / ".github/workflows/pipeline.yml").read_text(encoding="utf-8")
        image, release = workflow.split("\n  image:\n", 1)[1].split("\n  release:\n", 1)
        self.assertIn("isolated_proof: ${{ steps.isolated_export.outputs.proof }}", image)
        self.assertLess(image.index("scripts.isolated_transfer pin"), image.index("Trivy scan"))
        self.assertLess(image.index("Trivy scan"), image.index("scripts.isolated_transfer seal"))
        self.assertIn("IMAGE_PIN: ${{ steps.isolated_pin.outputs.pin }}", image)
        self.assertIn("TRANSFER: ${{ steps.isolated_export.outputs.proof }}", image)
        self.assertIn('scripts.isolated_transfer rehearse "$TRANSFER"', image)
        self.assertIn("TRANSFER: ${{ needs.image.outputs.isolated_proof }}", release)
        self.assertLess(release.index("scripts.isolated_transfer load"), release.index("docker/login-action"))
        self.assertIn(
            """- run: docker load -i "$RUNNER_TEMP/runtime.tar"
        if: inputs.release_profile == 'legacy'""",
            release,
        )
        self.assertNotIn("docker/login-action", image)
        self.assertNotIn("docker push", image)


@unittest.skipUnless(sys.platform == "linux", "only the hosted Linux job transfers Docker images")
class TransferTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "GITHUB_ACTIONS": "true",
            "RUNNER_ENVIRONMENT": "github-hosted",
            "RUNNER_TEMP": str(self.root),
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": COMMIT,
            "CHECKOUT": COMMIT,
        }
        self.tool("git", 'test "$*" = "rev-parse HEAD"\necho "$CHECKOUT"\n')
        mappings = []
        self.sbom = []
        for index, (role, (target, *_)) in enumerate(ISOLATED_CI_PLAN.items(), 1):
            mappings.append(f"threaddock:{target}) id={str(index) * 64} ;;")
            path = self.root / f"{target}.cdx.json"
            path.write_text(json.dumps({"bomFormat": "CycloneDX", "components": [{"name": role}]}))
            self.sbom.append(path)
        self.tool(
            "docker",
            'case "$1" in\n'
            '  image) if [ "$2" = rm ]; then shift 2; printf "%s\\n" "$@" > "$RUNNER_TEMP/removed"; exit; fi;\n'
            '    test "$2" = inspect; case "$5" in\n' + "\n".join(mappings) + "\n*) exit 61 ;; esac\n"
            '    if [ "$5" = "threaddock:backup" ]; then id=${REPLACE_ID:-$id}; fi\n'
            '    echo "sha256:$id linux/${ARCH:-amd64}" ;;\n'
            '  save) shift; printf "%s\\n" "$@" ;;\n'
            '  load) test "$#" -eq 1; cmp - "$RUNNER_TEMP/runtime.tar"; touch "$RUNNER_TEMP/loaded" ;;\n'
            "  *) exit 62 ;;\nesac\n",
        )
        self.loaded = self.root / "loaded"
        self.archive = self.root / "runtime.tar"
        self.pin = self.invoke("pin")

    def tool(self, name, script):
        path = self.root / name
        path.write_text("#!/bin/sh\nset -eu\n" + script)
        path.chmod(0o700)

    def invoke(self, *args, ok=True, **changes):
        # Substitute the fake Docker only in this test process. Production has
        # no environment-variable override for its local socket or client.
        instrument = (
            "import os, sys; from scripts import isolated_transfer as app; "
            "app.DOCKER = (os.path.join(os.environ['RUNNER_TEMP'], 'docker'),); "
            "app.ENV = os.environ.copy(); sys.exit(app.main())"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", instrument, *args],
            cwd=ROOT,
            env=self.env | changes,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return result.stdout.strip()

    def test_export_and_reload_same_set(self):
        proof = self.invoke("seal", self.pin)
        self.assertEqual(
            self.archive.read_text().splitlines(), ["threaddock:" + spec[0] for spec in ISOLATED_CI_PLAN.values()]
        )
        self.assertIn("transfer verified", self.invoke("load", proof))
        self.assertTrue(self.loaded.exists())
        self.invoke("seal", self.pin, ok=False)  # never overwrite an old archive

    def test_main_ci_receipt_binds_the_original_push_to_a_later_dispatch(self):
        push = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}
        self.invoke("pin", ok=False, **(push | {"GITHUB_REF": "refs/heads/release/4.5"}))
        self.invoke("seal", self.pin, ok=False, **(push | {"GITHUB_RUN_ATTEMPT": "2"}))
        proof = self.invoke("seal", self.pin, **push)
        file = self.root / "runtime-proof.txt"
        file.write_text(proof + "\n", encoding="ascii")
        dispatch = push | {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ID": "789"}
        self.invoke("load-main-ci", "999", ok=False, **dispatch)
        self.invoke("load-main-ci", "123", ok=False, **push)
        self.invoke("load-main-ci", "123", ok=False, **(dispatch | {"GITHUB_RUN_ATTEMPT": "2"}))
        self.assertFalse(self.loaded.exists())
        self.assertIn("transfer verified", self.invoke("load-main-ci", "123", **dispatch))
        self.assertTrue(self.loaded.exists())
        self.loaded.unlink()
        for path in (self.archive, self.sbom[-1], file):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                self.invoke("load-main-ci", "123", ok=False, **dispatch)
                path.write_bytes(original)
                self.assertFalse(self.loaded.exists())

    def test_pr_rehearsal_checks_proof_then_removes_only_the_pinned_ci_tags(self):
        proof = self.invoke("seal", self.pin)
        removed = self.root / "removed"
        self.invoke("rehearse", proof[:-1], ok=False)
        self.invoke("rehearse", proof, GITHUB_EVENT_NAME="workflow_dispatch", ok=False)
        self.assertFalse(removed.exists())
        self.assertIn("transfer verified", self.invoke("rehearse", proof))
        self.assertEqual(removed.read_text().splitlines(), self.archive.read_text().splitlines())
        self.assertTrue(self.loaded.exists())

    def test_isolated_dispatch_transfer_with_empty_or_malformed_sbom_cannot_load(self):
        self.env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        proof = self.invoke("seal", self.pin)
        self.sbom[-1].write_text('{"bomFormat":"CycloneDX","components":[]}')
        self.invoke("load", proof, ok=False)
        self.sbom[-1].write_text("not a document")
        self.invoke("load", proof, ok=False)
        self.assertFalse(self.loaded.exists())

    def test_missing_pin_wrong_platform_and_id_drift_are_blocking(self):
        self.invoke("seal", "", ok=False)
        self.invoke("seal", self.pin, ARCH="arm64", ok=False)
        self.invoke("seal", self.pin, REPLACE_ID="0" * 64, ok=False)
        self.assertFalse(self.archive.exists())
        proof = self.invoke("seal", self.pin)
        self.invoke("load", proof, REPLACE_ID="0" * 64, ok=False)
        self.assertTrue(self.loaded.exists())  # checked again after import

    def test_wrong_job_archive_or_sbom_block_before_load(self):
        proof = self.invoke("seal", self.pin)
        self.invoke("load", "", ok=False)
        for changes in (
            {"RUNNER_ENVIRONMENT": "self-hosted"},
            {"GITHUB_EVENT_NAME": "push"},
            {"GITHUB_RUN_ID": "999"},
            {"GITHUB_RUN_ATTEMPT": "2"},
            {"CHECKOUT": "b" * 40},
            {"GITHUB_SHA": "b" * 40, "CHECKOUT": "b" * 40},
        ):
            with self.subTest(changes=changes):
                self.invoke("load", proof, ok=False, **changes)
        for path in [self.archive, *self.sbom]:
            with self.subTest(file=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                self.invoke("load", proof, ok=False)
                path.write_bytes(original)
        self.sbom[0].write_bytes(self.sbom[1].read_bytes())
        self.invoke("load", proof, ok=False)
        self.sbom[0].unlink()
        self.invoke("load", proof, ok=False)
        self.assertFalse(self.loaded.exists())
