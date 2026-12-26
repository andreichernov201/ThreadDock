import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.release_images import (
    CHAT_TOOLS_ROLE,
    COMPOSE_ENV,
    IDENTITY,
    ISOLATED_CI_PLAN,
    ISSUER,
    PLANS,
    REGISTRY,
    REPOSITORY,
    WORKFLOW,
    chat_tools_manifest,
    compose_environment,
    manifest,
    promotion_record,
    verify_chat_tools,
    verify_isolated,
)

COMMIT = "a" * 40


class ReleaseImageManifestTests(unittest.TestCase):
    def setUp(self):
        self.refs = {
            role: REGISTRY + spec[3] + "@sha256:" + f"{index:x}" * 64
            for index, (role, spec) in enumerate(PLANS["isolated"].items(), 1)
        }

    def test_chat_tools_release_reuses_verified_minimal_media_variant(self):
        self.assertEqual(ISOLATED_CI_PLAN[CHAT_TOOLS_ROLE][2], "minimal")
        self.assertEqual(ISOLATED_CI_PLAN["minimal_worker"], PLANS["isolated"]["minimal_worker"])
        self.assertNotIn(CHAT_TOOLS_ROLE, PLANS["isolated"])
        self.assertEqual(PLANS["legacy"]["worker"][2], "debian")

    def test_isolated_requires_all_images_bound_to_their_roles(self):
        model = manifest("isolated", COMMIT, self.refs)
        configured = compose_environment(model, COMMIT)
        self.assertEqual(set(configured), set(COMPOSE_ENV.values()))
        self.assertEqual(configured["MEDIA_SHA256"], "2" * 64)
        for role in self.refs:
            with self.subTest(role=role), self.assertRaises(ValueError):
                manifest("isolated", COMMIT, {k: v for k, v in self.refs.items() if k != role})
        with self.assertRaises(ValueError):
            manifest("isolated", COMMIT, self.refs | {"minimal_worker": self.refs["backup"]})
        with self.assertRaises(ValueError):
            manifest("isolated", COMMIT, self.refs | {"backup": REGISTRY + "/backup:latest"})

    def test_legacy_or_stale_manifest_cannot_configure_isolated_profile(self):
        with self.assertRaises(ValueError):
            compose_environment(manifest("isolated", COMMIT, self.refs), "b" * 40)
        with self.assertRaises(ValueError):
            compose_environment({"schema": 1, "profile": "legacy", "commit": COMMIT, "images": self.refs}, COMMIT)
        self.assertNotEqual(PLANS["legacy"]["worker"][3], PLANS["isolated"]["minimal_worker"][3])

    def test_signed_manifest_validates_the_preserved_ci_source_coordinates(self):
        evidence = promotion_record("123", "456", "sha256:" + "b" * 64)
        model = manifest("isolated", COMMIT, self.refs, promotion=evidence)
        self.assertEqual(model["promotion"], evidence)
        self.assertEqual(
            compose_environment(model, COMMIT), compose_environment(manifest("isolated", COMMIT, self.refs), COMMIT)
        )
        for invalid in (
            None,
            {},
            evidence | {"run_attempt": True},
            evidence | {"run_attempt": 2},
            evidence | {"artifact_id": "456/zip"},
            evidence | {"artifact_digest": "wrong"},
        ):
            with self.subTest(evidence=invalid), self.assertRaises(ValueError):
                compose_environment(model | {"promotion": invalid}, COMMIT)
        legacy = {role: REGISTRY + spec[3] + "@sha256:" + "a" * 64 for role, spec in PLANS["legacy"].items()}
        with self.assertRaises(ValueError):
            manifest("legacy", COMMIT, legacy, promotion=evidence)

    def test_verifier_checks_blob_then_every_image_and_attestation(self):
        with tempfile.TemporaryDirectory() as work:
            doc = Path(work) / "manifest.json"
            bundle = Path(work) / "signature.json"
            source = promotion_record("123", "456", "sha256:" + "b" * 64)
            doc.write_text(json.dumps(manifest("isolated", COMMIT, self.refs, promotion=source)))
            bundle.write_text("{}")

            def verify_exact_release_blob(args, **_kwargs):
                if args[:2] == ["cosign", "verify-blob"]:
                    self.assertEqual(Path(args[2]).read_bytes(), doc.read_bytes())
                    self.assertEqual(json.loads(Path(args[2]).read_bytes())["promotion"], source)

            with patch("scripts.release_images.subprocess.run", side_effect=verify_exact_release_blob) as cosign:
                configured = verify_isolated(doc, bundle, COMMIT)
            calls = [call.args[0] for call in cosign.call_args_list]
            self.assertEqual(calls[0][:2], ["cosign", "verify-blob"])
            self.assertEqual(len(calls), 13)
            self.assertEqual(set(configured), set(COMPOSE_ENV.values()))
            for args in (args for args in calls if args[0] == "cosign"):
                self.assertIn(IDENTITY, args)
                self.assertIn(ISSUER, args)
            for ref in self.refs.values():
                self.assertEqual([args[1] for args in calls if args[-1] == ref], ["verify", "verify-attestation"])
                provenance = [args for args in calls if f"oci://{ref}" in args]
                self.assertEqual(len(provenance), 1)
                args = provenance[0]
                self.assertEqual(args[:3], ["gh", "attestation", "verify"])
                for flag, value in {
                    "--repo": REPOSITORY,
                    "--signer-workflow": WORKFLOW,
                    "--source-ref": "refs/heads/main",
                    "--source-digest": COMMIT,
                    "--signer-digest": COMMIT,
                }.items():
                    self.assertEqual(args[args.index(flag) + 1], value)
                self.assertIn("--deny-self-hosted-runners", args)
            with patch(
                "scripts.release_images.subprocess.run", side_effect=subprocess.CalledProcessError(1, ["cosign"])
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    verify_isolated(doc, bundle, COMMIT)

            def no_provenance(args, **kwargs):
                if args[0] == "gh":
                    raise subprocess.CalledProcessError(1, args)

            with patch("scripts.release_images.subprocess.run", side_effect=no_provenance):
                with self.assertRaises(subprocess.CalledProcessError):
                    verify_isolated(doc, bundle, COMMIT)

    def test_optional_chat_tools_supplement_does_not_change_base_and_checks_all_proofs(self):
        base = json.dumps(manifest("isolated", COMMIT, self.refs)).encode()
        image = REGISTRY + "/chat-tools-worker@sha256:" + "5" * 64
        companion = chat_tools_manifest(COMMIT, base, image)
        self.assertNotIn("CHAT_TOOLS_SHA256", compose_environment(json.loads(base), COMMIT))
        self.assertEqual(companion["image"], image)
        with tempfile.TemporaryDirectory() as work:
            for filename, raw in (
                ("base.json", base),
                ("base.sigstore.json", b"{}"),
                ("worker.json", json.dumps(companion).encode()),
                ("worker.sigstore.json", b"{}"),
            ):
                (Path(work) / filename).write_bytes(raw)
            paths = tuple(
                Path(work) / name for name in ("base.json", "base.sigstore.json", "worker.json", "worker.sigstore.json")
            )
            with patch("scripts.release_images.subprocess.run") as verify:
                configured = verify_chat_tools(*paths, COMMIT)
            self.assertEqual(configured, {"CHAT_TOOLS_SHA256": "5" * 64})
            calls = [call.args[0] for call in verify.call_args_list]
            self.assertEqual(
                [args[1] for args in calls],
                [
                    "verify-blob",
                    "verify-blob",
                    "verify",
                    "verify-attestation",
                    "attestation",
                ],
            )
            self.assertEqual(calls[-1][3], f"oci://{image}")
            self.assertIn(COMMIT, calls[-1])
            for candidate in (
                json.dumps(companion | {"base_manifest_sha256": "0" * 64}),
                json.dumps(companion | {"commit": "b" * 40}),
                json.dumps(companion | {"image": REGISTRY + "/chat-tools-worker:latest"}),
                json.dumps(companion | {"image": self.refs["backup"]}),
                json.dumps(companion | {"extra": True}),
                json.dumps(companion)[:-1] + ', "commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}',
            ):
                paths[2].write_text(candidate)
                with patch("scripts.release_images.subprocess.run") as mocked, self.assertRaises(ValueError):
                    verify_chat_tools(*paths, COMMIT)
                self.assertEqual(mocked.call_count, 2)
            paths[2].write_text(json.dumps(companion))
            paths[0].write_bytes(base + b"\n")
            with patch("scripts.release_images.subprocess.run"), self.assertRaises(ValueError):
                verify_chat_tools(*paths, COMMIT)
