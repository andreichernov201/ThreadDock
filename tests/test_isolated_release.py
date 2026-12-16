"""Synthetic CLI handoff: real detached Ed25519 signatures; no GHCR, server or service startup."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import isolated_release as release
from scripts import release_images
from scripts.release_images import PLANS, REGISTRY

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
VOLUME = "threaddock-stand-test-protected"
PROTECTED_ARGS = [
    "--protected",
    "--volume",
    VOLUME,
    "--database-version",
    "7",
    "--attachment-version",
    "2",
    "--storage-generation",
    "9",
]


class WorkflowTests(unittest.TestCase):
    def test_only_supervised_read_only_verification(self):
        source = (ROOT / ".github/workflows/isolated-stand.yml").read_text(encoding="utf-8")
        self.assertIn("on:\n  workflow_dispatch:", source)
        self.assertIn("github.actor_id == github.repository_owner_id", source)
        self.assertIn("github.actor == github.triggering_actor", source)
        self.assertIn("github.run_attempt == '1'", source)
        self.assertIn("vars.ISOLATED_STAND_VERIFY_ENABLED == 'true'", source)
        self.assertIn('test "$(gh api "repos/$GITHUB_REPOSITORY/commits/main" --jq .sha)" = "$ACCEPTED"', source)
        self.assertIn("vars.ISOLATED_STAND_KEY_SHA256", source)
        for name in ("PROFILE", "VOLUME", "DATABASE_VERSION", "ATTACHMENT_VERSION", "STORAGE_GENERATION"):
            self.assertIn("vars.ISOLATED_STAND_" + name, source)
        self.assertIn('profile_args=(--protected --volume "$VOLUME" --database-version "$DB_VERSION"', source)
        self.assertIn('--prior "$PRIOR" "${profile_args[@]}"', source)
        self.assertIn("attestations: read", source)
        self.assertIn("gh attestation verify --help", source)
        self.assertIn("python3 -m scripts.isolated_release", source)
        for forbidden in (
            "pull_request:",
            "push:",
            ": write",
            "environment:",
            "secrets.",
            "ssh ",
            "--stage",
            "upload-artifact",
        ):
            self.assertNotIn(forbidden, source)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("openssl"), "Linux and OpenSSL required")
class IsolatedReleaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.packet = self.root / "packet"
        self.state = self.root / "journal"
        for path in (self.packet, self.state):
            path.mkdir(mode=0o700)
        self.key = self.root / "test.key"
        public = self.packet / "operator.der"
        self.openssl("genpkey", "-algorithm", "Ed25519", "-out", self.key)
        self.openssl("pkey", "-in", self.key, "-pubout", "-outform", "DER", "-out", public)
        self.pin = release.sha(public.read_bytes())
        self.prior = "initial"
        self.commit = SHA
        self.calls = self.root / "calls"
        self.bin = self.root / "tools"
        self.bin.mkdir()
        # The registry is never used. Exercise every verify call via a deterministic stand-in.
        self.tool(
            "cosign",
            'case "$1" in verify-blob|verify|verify-attestation) ;; *) exit 72 ;; esac\n'
            'echo "$1" >> "$CALLS"\n'
            'test "$1" != "$DENY"\n',
        )
        self.tool(
            "gh",
            'test "$1 $2" = "attestation verify"\n'
            'case "$3" in oci://ghcr.io/*@sha256:*) ;; *) exit 74 ;; esac\n'
            'test "$DENY" != provenance\n',
        )
        self.set_packet(1)

    def tool(self, name, text):
        script = self.bin / name
        script.write_text("#!/bin/sh\nset -eu\n" + text)
        script.chmod(0o700)

    def openssl(self, *args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=15)

    def sign(self):
        go = self.packet / "go.json"
        go.write_text(json.dumps(self.decision), encoding="utf-8")
        self.openssl("pkeyutl", "-sign", "-rawin", "-inkey", self.key, "-in", go, "-out", self.packet / "go.sig")

    def set_packet(self, generation, action="stage", *, protected=False):
        images = {
            role: REGISTRY + spec[3] + "@sha256:" + release.sha((self.commit + role).encode())
            for role, spec in PLANS["isolated"].items()
        }
        manifest = json.dumps({"schema": 1, "profile": "isolated", "commit": self.commit, "images": images}).encode()
        (self.packet / release.MANIFEST).write_bytes(manifest)
        (self.packet / release.BUNDLE).write_bytes(b"synthetic bundle")
        now = int(time.time())
        snapshot = release.sha(str(generation).encode())
        self.decision = {
            "schema": "threaddock.isolated-go.v1",
            "scope": "isolated-stand",
            "decision": "GO",
            "stand": "stand-test",
            "action": action,
            "commit": self.commit,
            "predecessor": self.prior,
            "issued_at": now - 1,
            "expires_at": now + 300,
            "snapshot_time": now - 30,
            "snapshot_sha256": snapshot,
            "restored_sha256": snapshot,
            "snapshot_generation": generation,
            "restore_seconds": 10,
            "manifest_sha256": release.sha(manifest),
            "compose_sha256": release.sha(release.TEMPLATE.read_bytes()),
            "evidence": {k: {"result": "PASS", "sha256": release.sha(k.encode())} for k in release.GATES},
        }
        if protected:
            self.decision.update(
                schema="threaddock.isolated-go.v2",
                overlay_sha256=release.sha(release.OVERLAY.read_bytes()),
                protected_volume=VOLUME,
                database_key_version=7,
                attachment_key_version=2,
                storage_generation=9,
            )
        self.sign()
        services = {}
        for name, role in release.ROLES.items():
            services[name] = {
                "image": images[role],
                "read_only": True,
                "cap_drop": ["ALL"],
                "pull_policy": "never",
                "network_mode": "none",
                "volumes": [{"read_only": True}],
            }
        self.model = {"services": services}
        if protected:
            services["bot"].update(
                user="10001:10001",
                environment={
                    "STORAGE_MODE": "sqlcipher",
                    "DATA_DIR": "/app/data",
                    "STORAGE_KEY_DIRECTORY": release.KEY_DIRECTORY,
                    "STORAGE_MEDIA_SCRATCH": release.SCRATCH,
                    "DATABASE_KEY_VERSION": "7",
                    "ATTACHMENT_KEY_VERSION": "2",
                    "STORAGE_EXPECTED_GENERATION": "9",
                },
                volumes=[
                    {
                        "type": "bind",
                        "source": "$ISOLATED_KEY_DIRECTORY",
                        "target": release.KEY_DIRECTORY,
                        "read_only": True,
                        "bind": {},
                    },
                    {
                        "type": "bind",
                        "source": "$ISOLATED_CORE_ENV_FILE",
                        "target": "/app/.env",
                        "read_only": True,
                        "bind": {},
                    },
                    {"type": "volume", "source": "candidate-data", "target": "/app/data", "volume": {"nocopy": True}},
                    {
                        "type": "volume",
                        "source": "protected-scratch",
                        "target": release.SCRATCH,
                        "volume": {"nocopy": True},
                    },
                ],
            )
            for name in ("media", "preview", "egress", "backup"):
                services[name].pop("volumes")
            services["backup"].update(
                command=[],
                entrypoint=[
                    "python",
                    "-B",
                    "-c",
                    "raise SystemExit('Protected storage requires the separately verified offline backup path')",
                ],
            )
            self.model["volumes"] = {
                k: {"driver": "local", "driver_opts": {"type": "tmpfs"}, "name": k}
                for k in ("public-ipc", "gateway", "offline-ipc")
            }
            self.model["volumes"]["candidate-data"] = {"external": True, "name": VOLUME}
            self.model["volumes"]["protected-scratch"] = {
                "driver": "local",
                "name": "protected-scratch",
                "driver_opts": dict(release.SCRATCH_VOLUME_OPTIONS),
            }
        self.fake_config()

    def fake_config(self):
        self.tool(
            "docker",
            'test "$1" = compose\ncase " $* " in *" config --format json "*) ;; *) exit 73 ;; esac\n'
            + "cat <<CONFIG\n"
            + json.dumps(self.model)
            + "\nCONFIG\n",
        )

    def invoke(self, *, stage=True, ok=False, deny="", profile=()):
        args = [
            sys.executable,
            "-B",
            "-m",
            "scripts.isolated_release",
            str(self.packet),
            "--commit",
            self.commit,
            "--stand",
            "stand-test",
            "--key-sha256",
            self.pin,
            "--prior",
            self.prior,
            *profile,
        ]
        if stage:
            args.extend(["--stage", str(self.state)])
        result = subprocess.run(
            args,
            cwd=ROOT,
            timeout=30,
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": str(self.bin) + ":" + os.environ["PATH"],
                "CALLS": str(self.calls),
                "DENY": deny,
                "MEDIA_SHA256": "untrusted",
                "ISOLATED_PROTECTED_VOLUME": "untrusted",
                "STORAGE_EXPECTED_GENERATION": "999",
                "ISOLATED_KEY_DIRECTORY": "/unused",
                "DOCKER_HOST": "unused",
            },
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        if ok:
            self.assertIn("STAGED" if stage else "VERIFIED", result.stdout)
        else:
            self.assertFalse(result.stdout)

    def test_verify_only_and_late_attestation_failure_are_nonmutating(self):
        self.invoke(stage=False, ok=True)
        self.assertEqual(self.calls.read_text().splitlines(), ["verify-blob"] + ["verify", "verify-attestation"] * 4)
        self.invoke(deny="verify-attestation")
        if hasattr(release_images, "verify_provenance"):
            self.invoke(deny="provenance")
        self.tool("docker", "echo '{\"services\":{}}'\n")
        self.invoke()
        self.assertFalse(list(self.state.iterdir()))

    def test_bad_go_rejected_even_when_signed(self):
        for changes in (
            {"scope": "other"},
            {"decision": "NO-GO"},
            {"stand": "stand-other"},
            {"commit": "d" * 40},
            {"expires_at": 1},
            {"snapshot_time": 1},
            {"restore_seconds": 14401},
            {"snapshot_generation": True},
            {"restored_sha256": "f" * 64},
            {"manifest_sha256": "0" * 64},
            {"compose_sha256": "0" * 64},
            {"evidence": {}},
            {"predecessor": "e" * 64},
        ):
            with self.subTest(field=next(iter(changes))):
                self.decision.update(changes)
                self.sign()
                self.invoke()
                self.set_packet(1)
        (self.packet / "go.sig").write_bytes(bytes(64))
        self.invoke()
        self.assertFalse(self.calls.exists())
        self.assertFalse(list(self.state.iterdir()))

    def test_protected_requires_both_signed_decision_and_independent_pins(self):
        self.invoke(profile=PROTECTED_ARGS)  # v1 cannot opt in
        self.invoke(profile=PROTECTED_ARGS[1:])  # stray pins are not ignored
        self.set_packet(1, protected=True)
        self.invoke()  # v2 cannot fall back
        self.invoke(profile=["--protected"])
        self.invoke(profile=[*PROTECTED_ARGS[:-1], "09"])
        for field, value in (
            ("schema", "threaddock.isolated-go.v1"),
            ("compose_sha256", "0" * 64),
            ("overlay_sha256", "0" * 64),
            ("protected_volume", VOLUME + "_new"),
            ("database_key_version", 8),
            ("attachment_key_version", False),
            ("storage_generation", 10),
        ):
            with self.subTest(field=field):
                self.set_packet(1, protected=True)
                self.decision[field] = value
                self.sign()
                self.invoke(profile=PROTECTED_ARGS)
        for field, value, i in (
            ("protected_volume", "threaddock-isolated-candidate-data", 2),
            ("protected_volume", "threaddock-stand-other-protected", 2),
            ("database_key_version", 2**32, 4),
            ("attachment_key_version", 0, 6),
            ("storage_generation", 2**63, 8),
        ):
            with self.subTest(field=field):
                self.set_packet(1, protected=True)
                self.decision[field] = value
                self.sign()
                args = PROTECTED_ARGS.copy()
                args[i] = str(value)
                self.invoke(profile=args)
        self.assertFalse(self.calls.exists())
        self.assertFalse(list(self.state.iterdir()))

    def test_protected_render_refuses_unsafe_effective_overrides(self):
        for role, changes in (
            ("bot", {"tmpfs": [release.SCRATCH + ":size=192m"]}),
            ("media", {"volumes": [{"type": "bind", "source": "$ISOLATED_KEY_DIRECTORY"}]}),
            ("preview", {"volumes": [{"type": "volume", "source": "candidate-data"}]}),
            ("preview", {"volumes": [{"type": "volume", "source": "protected-scratch"}]}),
            ("egress", {"volumes_from": ["bot"]}),
            ("backup", {"entrypoint": ["python", "-m", "scripts.backup"]}),
            ("backup", {"volumes": [{"type": "volume", "source": "candidate-data", "read_only": True}]}),
        ):
            with self.subTest(role=role):
                self.set_packet(1, protected=True)
                self.model["services"][role].update(changes)
                self.fake_config()
                self.invoke(profile=PROTECTED_ARGS)
        for target in ("volume", "key", "generation", "mode", "ipc", "swap"):
            with self.subTest(target=target):
                self.set_packet(1, protected=True)
                bot = self.model["services"]["bot"]
                if target == "volume":
                    self.model["volumes"]["candidate-data"]["name"] = "untrusted"
                elif target == "key":
                    bot["volumes"][0]["read_only"] = False
                elif target == "generation":
                    bot["environment"]["STORAGE_EXPECTED_GENERATION"] = "8"
                elif target == "ipc":
                    self.model["volumes"]["gateway"]["name"] = VOLUME
                elif target == "swap":
                    self.model["volumes"]["protected-scratch"]["driver_opts"]["o"] = "size=192m"
                else:
                    bot["environment"]["STORAGE_MODE"] = "plaintext"
                self.fake_config()
                self.invoke(profile=PROTECTED_ARGS)
        self.assertFalse(list(self.state.iterdir()))

    def test_protected_ledger_separates_snapshot_and_storage_generations(self):
        self.set_packet(1, protected=True)
        self.invoke(profile=PROTECTED_ARGS, ok=True)
        first = self.state / "0000000000000001"
        self.assertEqual((first / release.OVERLAY.name).read_bytes(), release.OVERLAY.read_bytes())
        self.assertEqual(
            (first / "storage-pins.env").read_bytes(),
            (
                f"ISOLATED_PROTECTED_VOLUME={VOLUME}\nDATABASE_KEY_VERSION=7\nATTACHMENT_KEY_VERSION=2\nSTORAGE_EXPECTED_GENERATION=9\n"
            ).encode(),
        )
        self.prior = release.sha((first / "go.json").read_bytes())
        self.commit = "b" * 40
        self.set_packet(2)
        self.invoke()  # no downgrade in a protected journal
        for field, value, index, key in (
            ("storage_generation", 8, 8, "STORAGE_EXPECTED_GENERATION"),
            ("database_key_version", 8, 4, "DATABASE_KEY_VERSION"),
        ):
            self.set_packet(2, protected=True)
            self.decision[field] = value
            self.sign()
            self.model["services"]["bot"]["environment"][key] = str(value)
            self.fake_config()
            args = PROTECTED_ARGS.copy()
            args[index] = str(value)
            self.invoke(profile=args)
        self.set_packet(2, protected=True)
        self.invoke(profile=PROTECTED_ARGS, ok=True)  # new backup, same encrypted volume
        self.prior = release.sha((self.packet / "go.json").read_bytes())
        self.commit = SHA
        self.set_packet(3, action="rollback", protected=True)
        for name in (release.OVERLAY.name, "storage-pins.env", "image-digests.env"):
            file = first / name
            original = file.read_bytes()
            file.write_bytes(b"modified")
            self.invoke(profile=PROTECTED_ARGS)
            file.write_bytes(original)
        self.invoke(profile=PROTECTED_ARGS, ok=True)

    def test_explicit_rollback_is_a_new_record_not_a_restore(self):
        self.invoke(ok=True)
        first = self.state / "0000000000000001"
        before = {p.name: p.read_bytes() for p in first.iterdir()}
        self.assertEqual(
            set(before),
            {release.MANIFEST, release.BUNDLE, "go.json", "go.sig", release.TEMPLATE.name, "image-digests.env"},
        )
        self.invoke()  # replay
        self.prior = release.sha(before["go.json"])
        self.commit = "b" * 40
        self.set_packet(1)
        self.invoke()  # no new snapshot generation
        self.set_packet(2)
        old_snapshot = json.loads(before["go.json"])["snapshot_sha256"]
        self.decision.update(snapshot_sha256=old_snapshot, restored_sha256=old_snapshot)
        self.sign()
        self.invoke()  # old backup cannot be relabelled
        self.set_packet(2)
        self.invoke(ok=True)
        self.prior = release.sha((self.packet / "go.json").read_bytes())
        self.commit = SHA
        self.set_packet(3)
        self.invoke()  # historical manifest without explicit rollback
        self.set_packet(3, action="rollback")
        self.invoke(ok=True)
        self.assertEqual(len(list(self.state.iterdir())), 3)
        self.assertEqual(before, {p.name: p.read_bytes() for p in first.iterdir()})

    def test_busy_or_incomplete_journal_rejected(self):
        import fcntl

        lock = os.open(self.state, os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.invoke()
            self.assertFalse(list(self.state.iterdir()))
        finally:
            os.close(lock)
        marker = self.state / ".pending-interrupted"
        marker.mkdir()
        self.invoke()
        self.assertEqual(list(self.state.iterdir()), [marker])

    def test_fsync_failure_before_rename_never_publishes(self):
        (self.packet / release.TEMPLATE.name).write_bytes(release.TEMPLATE.read_bytes())
        (self.packet / "image-digests.env").write_bytes(b"synthetic")
        with patch("scripts.isolated_release.os.fsync", side_effect=OSError), self.assertRaises(OSError):
            release.publish(self.packet, self.state, self.decision)
        self.assertFalse(list(self.state.iterdir()))

    def diagnose(self, *, ok=False, **changes):
        policy = {
            "operator-der": str(self.packet / "operator.der"),
            "key-sha256": self.pin,
            "go-sha256": release.sha((self.packet / "go.json").read_bytes()),
            "bundle-sha256": release.sha((self.packet / release.BUNDLE).read_bytes()),
            "commit": self.commit,
            "stand": "stand-test",
            "prior": self.prior,
            "volume": VOLUME,
            "database-version": "7",
            "attachment-version": "2",
            "storage-generation": "9",
        }
        args = [sys.executable, "-B", "-m", "scripts.isolated_preflight", str(self.state)]
        for key, value in (policy | changes).items():
            args.extend(["--" + key, value])
        result = subprocess.run(
            args,
            cwd=ROOT,
            timeout=40,
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": str(self.bin) + ":" + os.environ["PATH"],
                "COMPOSE_PROJECT_NAME": "wrong",
                "DOCKER_HOST": "unused",
                "MEDIA_SHARED_SLOTS": "999",
                "CORE_SHA256": "wrong",
            },
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        if ok:
            self.assertIn("No runtime or deployment approval", result.stdout)
        else:
            self.assertFalse(result.stdout)

    def test_offline_preflight_requires_the_accepted_protected_stage(self):
        import fcntl

        self.set_packet(1, protected=True)
        self.invoke(profile=PROTECTED_ARGS, ok=True)
        first = self.state / "0000000000000001"
        before = {p.name: p.read_bytes() for p in first.iterdir()}
        marker = self.root / "rendered"
        self.tool("docker", f'touch "{marker}"\nexit 1\n')
        for field in ("key-sha256", "go-sha256", "bundle-sha256", "commit", "stand", "prior", "storage-generation"):
            with self.subTest(field=field):
                self.diagnose(**{field: "untrusted"})
        for name, original in before.items():
            with self.subTest(file=name):
                (first / name).write_bytes(original + b"\n")
                self.diagnose()
                (first / name).write_bytes(original)
        (self.state / ".pending-interrupted").mkdir()
        self.diagnose()
        (self.state / ".pending-interrupted").rmdir()
        locked = os.open(self.state, os.O_DIRECTORY)
        try:
            fcntl.flock(locked, fcntl.LOCK_EX)
            self.diagnose()
        finally:
            os.close(locked)
        (first / "unexpected").touch()
        self.diagnose()
        (first / "unexpected").unlink()
        self.assertFalse(marker.exists())
        self.assertEqual(before, {p.name: p.read_bytes() for p in first.iterdir()})

    @unittest.skipUnless(shutil.which("docker"), "Compose CLI required")
    def test_real_post_stage_render_and_topology(self):
        from scripts import isolated_preflight

        if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
            self.skipTest("Compose plugin missing")
        self.set_packet(1, protected=True)
        (self.bin / "docker").unlink()
        self.invoke(profile=PROTECTED_ARGS, ok=True)
        first = self.state / "0000000000000001"
        before = {p.name: p.read_bytes() for p in first.iterdir()}
        self.diagnose(ok=True)
        self.assertEqual(before, {p.name: p.read_bytes() for p in first.iterdir()})
        work = self.root / "render"
        work.mkdir()
        for source in (release.TEMPLATE, release.OVERLAY):
            shutil.copyfile(source, work / source.name)
        manifest = json.loads(before[release.MANIFEST])
        project = "threaddock-stand-test"
        model = release.check_model(
            work,
            release_images.compose_environment(manifest, self.commit),
            manifest["images"],
            self.decision,
            project=project,
        )
        isolated_preflight.topology(model, project)
        for name, updates in (
            ("bot", {"ports": []}),
            ("media", {"memswap_limit": "0"}),
            ("preview", {"volumes": model["services"]["media"]["volumes"]}),
            ("egress", {"networks": {"core-outbound": None}}),
            ("backup", {"profiles": ["isolated"]}),
        ):
            with (
                self.subTest(service=name),
                patch.dict(model["services"][name], updates),
                self.assertRaises(ValueError),
            ):
                isolated_preflight.topology(model, project)
        with self.assertRaises(ValueError):
            isolated_preflight.topology(model, "threaddock-stand-other")
        self.prior = release.sha(before["go.json"])
        self.commit = "b" * 40
        self.set_packet(2, protected=True)
        (self.bin / "docker").unlink()
        self.invoke(profile=PROTECTED_ARGS, ok=True)
        self.diagnose(ok=True)
        self.diagnose(ok=False, **{"go-sha256": self.prior})
        (first / "go.json").write_bytes(before["go.json"] + b"\n")
        self.diagnose(ok=False)
        (first / "go.json").write_bytes(before["go.json"])
        self.prior = release.sha((self.packet / "go.json").read_bytes())
        self.commit = SHA
        self.set_packet(3, action="rollback", protected=True)
        (self.bin / "docker").unlink()
        self.invoke(profile=PROTECTED_ARGS, ok=True)
        self.diagnose(ok=False)  # rollback is never evidence of a current stage

    @unittest.skipUnless(shutil.which("docker"), "Compose CLI required")
    def test_actual_compose_config_without_a_daemon(self):
        if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
            self.skipTest("Compose plugin missing")
        (self.bin / "docker").unlink()
        self.invoke(stage=False, ok=True)
        self.set_packet(1, protected=True)
        (self.bin / "docker").unlink()
        self.invoke(stage=False, ok=True, profile=PROTECTED_ARGS)
        self.assertFalse(list(self.state.iterdir()))
        self.invoke(stage=True, ok=True, profile=PROTECTED_ARGS)
        self.assertEqual(len(list(self.state.iterdir())), 1)
