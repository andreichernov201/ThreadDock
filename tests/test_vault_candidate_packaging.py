"""Synthetic package tests; no production image, keys, or archives."""

import base64
import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from scripts import vault_candidate_inputs as inputs
from scripts import vault_release_profile as profile
from scripts.release_images import ISOLATED_CI_PLAN, PLANS, REGISTRY, manifest

ROOT = Path(__file__).resolve().parents[1]
DIGEST, PROFILE_DIGEST, CLIENT_DIGEST = (number * 64 for number in "456")
SYNTHETIC_ROOT = Path(tempfile.gettempdir()).resolve() / (profile.PROJECT + "-synthetic")


def receipt(raw):
    return {
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "integrity": "sha256-" + base64.b64encode(hashlib.sha256(raw).digest()).decode(),
    }


def models():
    def service(mib):
        return {"mem_limit": mib * profile.MIB, "memswap_limit": mib * profile.MIB}

    core = service(384) | {
        "image": REGISTRY + "/core-isolated@sha256:" + "1" * 64,
        "environment": {"MEDIA_MODE": "isolated", "STORAGE_MODE": "sqlcipher"},
        "volumes": [
            {
                "type": "bind",
                "source": str(SYNTHETIC_ROOT / relative),
                "target": target,
                "read_only": True,
                "bind": {"create_host_path": False},
            }
            for relative, target in profile.BASE_BINDS
        ],
    }
    base = {
        "name": profile.PROJECT,
        "services": {
            "bot": core,
            "media": service(832),
            "egress": service(64),
            "preview": service(192),
            "backup": {"profiles": ["backup"]},
        },
        "volumes": {"candidate-data": {"name": profile.VOLUME, "external": True}},
    }
    candidate = deepcopy(base)
    bot = candidate["services"]["bot"]
    bot["image"] = profile.ROLE + "@sha256:" + DIGEST
    bot["environment"] |= {"PRIVATE_VAULT_PROFILE": profile.PROFILE, "PRIVATE_VAULT_PROFILE_SHA256": PROFILE_DIGEST}
    bot["volumes"] += [
        {
            "type": "bind",
            "source": str(SYNTHETIC_ROOT / name),
            "target": target,
            "read_only": read_only,
            "bind": {"create_host_path": False},
        }
        for name, target, read_only in profile.MOUNTS
    ]
    return base, candidate


class VaultCandidatePackaging(unittest.TestCase):
    def test_isolated_runtime_closure(self):
        reference = ROOT / "prototypes/private_vault"
        with tempfile.TemporaryDirectory() as work:
            target = Path(work) / "runtime"
            inputs.install_runtime(reference, target)
            self.assertEqual(len(list(target.iterdir())), len(inputs.RUNTIME))
            self.assertFalse((target / "migration_rehearsal.py").exists())
            self.assertEqual(inputs.runtime_inputs(reference), inputs.runtime_inputs(target))

    def test_offline_backup_has_additive_vault_schema_and_inventory(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        backup = dockerfile.split("FROM runtime AS backup", 1)[1].split("FROM media-base AS bot", 1)[0]
        core = dockerfile.split("FROM runtime AS core-isolated", 1)[1].split("FROM core-isolated AS", 1)[0]
        for module in ("timeline_index", "deferred_media"):
            self.assertIn(module, inputs.ACCOUNT_RUNTIME)
            self.assertIn(f"prototypes/private_vault/{module}.py", backup)
        for stage in (core, backup):
            self.assertIn("scripts/check_vault_integrity.py", stage)
        self.assertNotIn("COPY prototypes/ ", backup)

    def test_archive_bad_digest_does_not_create_directory(self):
        with tempfile.TemporaryDirectory() as work:
            archive, output = (Path(work) / name for name in ("bad.tar.gz", "age"))
            archive.write_bytes(b"not an official release")
            with self.assertRaises(ValueError):
                inputs.prepare_age(archive, output)
            self.assertFalse(output.exists())

    def test_client_receipt_fails_closed(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            assets = {"vault-client.mjs": b"export{};", "licenses.txt": b"synthetic license"}
            value = {
                "format": "threaddock.private-vault.browser-candidate.v1",
                "files": {name: receipt(raw) for name, raw in assets.items()},
            }
            raw = json.dumps(value).encode()
            for name, file in (assets | {"manifest.json": raw}).items():
                (path / name).write_bytes(file)
            inputs.verify_client(path, receipt(raw)["sha256"])
            with self.assertRaises(ValueError):
                inputs.verify_client(path, "0" * 64)
            (path / "vault-client.mjs").write_bytes(b"tamper")
            with self.assertRaises(ValueError):
                inputs.verify_client(path, receipt(raw)["sha256"])

    def test_rehearsal_client_receipt_checks_the_exact_shared_archive_text_source(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            path, sources = root / "assets", root / "client"
            path.mkdir()
            sources.mkdir()
            archive_texts = root / "archive/web/texts.js"
            archive_texts.parent.mkdir(parents=True)
            shared = b"export const texts = {};"
            archive_texts.write_bytes(shared)
            lock = b"synthetic lockfile"
            (sources / "package-lock.json").write_bytes(lock)
            receipts = {}
            for letter in "abcdefghijklmnopqrst":
                name = f"module_{letter}.mjs"
                raw = f"export const {letter} = 1;".encode()
                (sources / name).write_bytes(raw)
                receipts[name] = receipt(raw)["sha256"]
            receipts[inputs.SHARED_ARCHIVE_TEXT] = receipt(shared)["sha256"]
            assets = {"vault-client.mjs": b"export{};", "licenses.txt": b"synthetic license"}
            for name, raw in assets.items():
                (path / name).write_bytes(raw)

            def verify(source_receipts=receipts):
                model = {
                    "format": "threaddock.private-vault.browser-candidate.v1",
                    "files": {name: receipt(raw) for name, raw in assets.items()},
                    "package_lock_sha256": receipt(lock)["sha256"],
                    "sources": source_receipts,
                }
                raw = json.dumps(model).encode()
                (path / "manifest.json").write_bytes(raw)
                inputs.verify_client(path, receipt(raw)["sha256"], sources, archive_texts=archive_texts)

            verify()
            archive_texts.write_bytes(b"modified source")
            with self.assertRaisesRegex(ValueError, "Candidate source changed"):
                verify()
            archive_texts.write_bytes(shared)
            for name in ("../archive_texts.js", "browser/archive_texts.js", "other.js"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Invalid client source path"):
                    verify(receipts | {name: receipt(shared)["sha256"]})
            without_shared = dict(receipts)
            del without_shared[inputs.SHARED_ARCHIVE_TEXT]
            with self.assertRaisesRegex(ValueError, "Missing shared archive text receipt"):
                verify(without_shared)

    def test_distinct_image_role_release_exclusion(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        base, distinct = dockerfile.split("FROM core-isolated AS core-vault-candidate", 1)
        self.assertIn("'age', 'uv'", base)
        self.assertIn("/opt/threaddock-vault/bin/age", distinct)
        self.assertIn("--archive-texts /app/archive/web/texts.js", distinct)
        self.assertNotIn("vault", " ".join(ISOLATED_CI_PLAN))
        self.assertNotIn("vault", json.dumps(PLANS))
        # The production/staging workflows cannot select the extra role.
        for name in ("isolated-production.yml", "isolated-stand.yml"):
            self.assertNotIn("core-vault-candidate", (ROOT / ".github/workflows" / name).read_text())

    def test_overlay_strict_comparison(self):
        base, model = models()
        profile.check_overlay(base, model, DIGEST, PROFILE_DIGEST, SYNTHETIC_ROOT)
        for field in ("image", "privileged", "network_mode", "mem_limit"):
            changed = deepcopy(model)
            changed["services"]["bot"][field] = True
            with self.assertRaises(ValueError):
                profile.check_overlay(base, changed, DIGEST, PROFILE_DIGEST, SYNTHETIC_ROOT)
        changed = deepcopy(model)
        changed["services"]["bot"]["volumes"][4]["read_only"] = False
        with self.assertRaises(ValueError):
            profile.check_overlay(base, changed, DIGEST, PROFILE_DIGEST, SYNTHETIC_ROOT)
        with self.assertRaises(ValueError):
            profile.check_overlay(base, model, DIGEST, PROFILE_DIGEST, "/opt/threaddock/threaddock-vault-test-bad")

    def test_overlay_refuses_inherited_production_or_unexpected_host_binds(self):
        for index, source in enumerate(
            ("/opt/threaddock/shared/protected/core.env", "/opt/threaddock/shared/protected/keys")
        ):
            base, model = models()
            for selected in (base, model):
                selected["services"]["bot"]["volumes"][index]["source"] = source
            with self.assertRaises(ValueError):
                profile.check_overlay(base, model, DIGEST, PROFILE_DIGEST, SYNTHETIC_ROOT)
        base, model = models()
        for selected in (base, model):
            selected["services"]["media"]["volumes"] = [
                {"type": "bind", "source": "/tmp/synthetic", "target": "/tmp/tool"}
            ]
        with self.assertRaises(ValueError):
            profile.check_overlay(base, model, DIGEST, PROFILE_DIGEST, SYNTHETIC_ROOT)
        base, model = models()
        for selected in (base, model):
            selected["services"]["bot"]["volumes"][0]["read_only"] = False
        with self.assertRaises(ValueError):
            profile.check_overlay(base, model, DIGEST, PROFILE_DIGEST, SYNTHETIC_ROOT)

    def test_memory_no_swap_and_external_capacity(self):
        _, model = models()
        self.assertEqual(profile.check_memory(model, 2048, 320), 2048)
        with self.assertRaises(ValueError):
            profile.check_memory(model, 1962, 320)
        model["services"]["bot"]["memswap_limit"] += profile.MIB
        with self.assertRaises(ValueError):
            profile.check_memory(model, 4096, 0)

    def test_distinct_manifest_binds_verified_base_and_commit(self):
        commit = "1" * 40
        refs = {role: REGISTRY + value[3] + "@sha256:" + DIGEST for role, value in PLANS["isolated"].items()}
        base = json.dumps(manifest("isolated", commit, refs)).encode()
        image = profile.ROLE + "@sha256:" + DIGEST
        candidate = profile.manifest(base, commit, image, CLIENT_DIGEST)
        self.assertEqual(candidate["purpose"], "rehearsal-only")
        self.assertEqual(candidate["base_manifest_sha256"], hashlib.sha256(base).hexdigest())
        with self.assertRaises(ValueError):
            profile.manifest(base, "2" * 40, image, CLIENT_DIGEST)
        with self.assertRaises(ValueError):
            profile.manifest(base, commit, refs["core"], CLIENT_DIGEST)
        with tempfile.TemporaryDirectory() as tmp:
            files = [Path(tmp) / str(n) for n in range(4)]
            for path, data in zip(
                files, (base, b"base bundle", json.dumps(candidate).encode(), b"candidate bundle"), strict=True
            ):
                path.write_bytes(data)
            with patch.object(profile, "_verify_blob") as blob, patch.object(profile, "_verify_image") as verify:
                self.assertEqual(profile.verify(*files, commit), candidate)
                self.assertEqual(blob.call_count, 2)
                self.assertEqual(verify.call_count, len(refs) + 1)

    def test_profile_requires_explicit_synthetic_scope(self):
        data = {
            "archive_root": profile.MOUNTS[0][1],
            "witness_root": profile.MOUNTS[1][1],
            "checkpoint": profile.MOUNTS[2][1] + "/head.json",
            "author_key": profile.MOUNTS[4][1],
            "routing_key": profile.MOUNTS[5][1],
            "witness_key": profile.MOUNTS[6][1],
            "age": str(inputs.ROOT / "bin/age"),
            "candidate_dir": str(inputs.ROOT / "client"),
            "age_sha256": inputs.AGE_SHA256,
            "candidate_sha256": CLIENT_DIGEST,
            "lineage": "0123456789ab4cde8fed0123456789ab",
            "max_bytes": 1024,
            "quota_bytes": 4096,
            "bindings": [{"owner_id": 1, "connection_id": "fixture", "chat_ids": [2]}],
        }
        profile.validate_profile(data, CLIENT_DIGEST)
        # Exact native constructor must agree with the static profile check.
        from prototypes.private_vault.erasure_authority import ErasureAuthorityError, SQLiteErasureWitness

        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            archive, witness = (root / name for name in ("archive", "witness"))
            for path in (archive, witness):
                path.mkdir(mode=0o700)
            valid = SQLiteErasureWitness(witness, archive, lineage=data["lineage"], authority_key=b"X" * 32)
            self.assertEqual(valid.lineage, data["lineage"])
            for lineage in ("01234567-89ab-4cde-8fed-0123456789ab", data["lineage"].upper(), "0" * 32):
                with self.assertRaises(ValueError):
                    profile.validate_profile(data | {"lineage": lineage}, CLIENT_DIGEST)
                with self.assertRaises(ErasureAuthorityError):
                    SQLiteErasureWitness(witness, archive, lineage=lineage, authority_key=b"X" * 32)
        for bindings in ([], data["bindings"] * 2, [{"owner_id": 1, "connection_id": "fixture", "chat_ids": [-2]}]):
            with self.assertRaises(ValueError):
                profile.validate_profile(data | {"bindings": bindings}, CLIENT_DIGEST)


if __name__ == "__main__":
    unittest.main()
