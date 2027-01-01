import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError

from scripts import refresh_protected_release as refresh
from scripts.activate_protected_production import COMMIT_LABEL
from scripts.refresh_protected_release import RUNTIME, WORKERS, start, topology, wait_for_public_app


class ProtectedRefreshTests(unittest.TestCase):
    @staticmethod
    def model(release, image):
        return {
            "services": {
                **{name: {"image": image} for name in RUNTIME},
                "caddy": {
                    "image": "caddy",
                    "volumes": [{"source": str(release / "Caddyfile"), "target": "/etc/caddy/Caddyfile"}],
                },
            },
            "volumes": {"candidate-data": {"external": True, "name": "protected-data"}},
            "x-worker": {"image": image},
        }

    def test_previous_socket_description_never_mutates_candidate(self):
        model = {"services": {role: {"volumes": []} for role in ("media", "egress")}, "volumes": {}}
        legacy = "0acb8002f09a3a9a3e18e36f497100b2064112b4"
        for modern in (
            "b03b075bbc59de120966e82acff62652253e5bbb",
            "eabb81cb0365aa1f60a999f1adda0c2e3e8641d9",
            "a7d3c3d5a927b0ce462b6be5e25c1f72b6d03d5d",
            "b52e26f24de9e54102c12aaf27a3852284277f29",
        ):
            with self.subTest(modern=modern):
                self.assertNotIn(modern, refresh.LEGACY_COBALT_PREDECESSORS)
                self.assertEqual(refresh.predecessor_mounts(model, modern), model)
        previous = refresh.predecessor_mounts(model, legacy)
        self.assertEqual(len(previous["volumes"]), 2)
        self.assertTrue(previous["services"]["media"]["volumes"][0]["read_only"])
        self.assertFalse(model["volumes"])
        with self.assertRaises(ValueError):
            refresh.predecessor_mounts(previous, legacy)

    def test_account_vault_requires_independent_pin_from_exact_reviewed_predecessor(self):
        current = "28ad580a4e5b5a9cd4ffbccd1990adeb1cffc56a"
        previous = "2f99f4fa79a8b1c7b449608da7549879d8faf217"
        hotfix_base = "b0ded5d6012761bea3c4f7115356ad0361d2db2b"
        active = "21a72983c15d83f6a551d708db47a2982583a0ba"
        deployed = "0acb8002f09a3a9a3e18e36f497100b2064112b4"
        instagram = "5c9746d09d7b12172954a076ce988f6dca3e4b6e"
        gallery = "5dff12465abd16873d367a94ba86f74509eaabe8"
        refresh.require_vault_checkpoint_pin(gallery, "b" * 64)
        with self.assertRaises(ValueError):
            refresh.require_vault_checkpoint_pin(gallery, None)
        account_limits = "94b6487a032f318ac3dd8402bfc552b40476eb8a"
        refresh.require_vault_checkpoint_pin(account_limits, "b" * 64)
        with self.assertRaises(ValueError):
            refresh.require_vault_checkpoint_pin(account_limits, None)
        refresh.require_vault_checkpoint_pin(instagram, "b" * 64)
        with self.assertRaises(ValueError):
            refresh.require_vault_checkpoint_pin(instagram, None)
        rc2 = "b03b075bbc59de120966e82acff62652253e5bbb"
        release = "eabb81cb0365aa1f60a999f1adda0c2e3e8641d9"
        share_hotfix = "a7d3c3d5a927b0ce462b6be5e25c1f72b6d03d5d"
        image_hotfix = "b52e26f24de9e54102c12aaf27a3852284277f29"
        self.assertEqual(
            refresh.REVIEWED_PREDECESSORS,
            {
                previous,
                current,
                hotfix_base,
                active,
                deployed,
                instagram,
                account_limits,
                gallery,
                rc2,
                release,
                share_hotfix,
                image_hotfix,
            },
        )
        for modern in (rc2, release, share_hotfix, image_hotfix):
            refresh.require_vault_checkpoint_pin(modern, "b" * 64)
            for rejected in (None, "b" * 63):
                with self.subTest(modern=modern, rejected=rejected), self.assertRaises(ValueError):
                    refresh.require_vault_checkpoint_pin(modern, rejected)
        refresh.require_vault_checkpoint_pin(deployed, "b" * 64)
        with self.assertRaises(ValueError):
            refresh.require_vault_checkpoint_pin(deployed, None)
        refresh.require_vault_checkpoint_pin(active, "b" * 64)
        with self.assertRaises(ValueError):
            refresh.require_vault_checkpoint_pin(active, None)
        refresh.require_vault_checkpoint_pin(hotfix_base, "a" * 64)
        with self.assertRaises(ValueError):
            refresh.require_vault_checkpoint_pin(hotfix_base, None)
        refresh.require_vault_checkpoint_pin(current, "a" * 64)
        refresh.require_vault_checkpoint_pin(previous, None)
        for release, rejected in ((current, None), (current, "a" * 63), (previous, "a" * 64)):
            with self.subTest(release=release, rejected=rejected), self.assertRaises(ValueError):
                refresh.require_vault_checkpoint_pin(release, rejected)

    def test_account_vault_allows_only_reviewed_runtime_and_unchanged_store(self):
        old, new = Path("/releases/old"), Path("/releases/new")
        files = {
            old / "archive/vault_runtime.py": b"old-runtime",
            new / "archive/vault_runtime.py": b"reviewed-runtime",
            old / "prototypes/private_vault/sqlite_store.py": b"same-store",
            new / "prototypes/private_vault/sqlite_store.py": b"same-store",
        }
        pin = refresh.hashlib.sha256(files[new / "archive/vault_runtime.py"]).hexdigest()
        with (
            patch.object(refresh, "REVIEWED_ACCOUNT_RUNTIME_SHA256S", {pin}),
            patch.object(refresh, "_file", side_effect=lambda path, *_args, **_kw: files[path]),
        ):
            refresh.require_account_vault_compatibility(old, new)
            files[new / "archive/vault_runtime.py"] = b"unreviewed-runtime"
            with self.assertRaises(ValueError):
                refresh.require_account_vault_compatibility(old, new)
            files[new / "archive/vault_runtime.py"] = b"old-runtime"
            refresh.require_account_vault_compatibility(old, new)
            files[new / "prototypes/private_vault/sqlite_store.py"] = b"different-store"
            with self.assertRaises(ValueError):
                refresh.require_account_vault_compatibility(old, new)

    def test_additive_account_vault_upgrade_requires_exact_legacy_store_and_new_closure(self):
        previous = Path("/releases/0acb8002f09a3a9a3e18e36f497100b2064112b4")
        candidate = Path("/releases/candidate")
        files = {
            previous / "archive/vault_runtime.py": b"old-runtime",
            previous / "prototypes/private_vault/sqlite_store.py": b"reviewed legacy",
        }
        files.update({candidate / path: b"synthetic reviewed storage" for path in refresh.ACCOUNT_STORAGE_FILES})
        with (
            patch.object(refresh, "_file", side_effect=lambda path, *_a, **_kw: files[path]),
            patch.object(
                refresh,
                "LEGACY_ACCOUNT_STORE_SHA256",
                refresh.hashlib.sha256(files[previous / "prototypes/private_vault/sqlite_store.py"]).hexdigest(),
            ),
            patch.object(refresh, "REVIEWED_ACCOUNT_STORAGE_UPGRADES", {""}),
        ):
            pin = refresh.account_storage_digest(candidate)
            with patch.object(refresh, "REVIEWED_ACCOUNT_STORAGE_UPGRADES", {pin}):
                refresh.require_account_vault_compatibility(previous, candidate)
                dependency = candidate / "prototypes/private_vault/timeline_index.py"
                files[dependency] = b"unreviewed table change"
                with self.assertRaisesRegex(ValueError, "storage schema differs"):
                    refresh.require_account_vault_compatibility(previous, candidate)
                files[dependency] = b"synthetic reviewed storage"
                files[previous / "prototypes/private_vault/sqlite_store.py"] = b"unreviewed predecessor"
                with self.assertRaisesRegex(ValueError, "storage schema differs"):
                    refresh.require_account_vault_compatibility(previous, candidate)

    def test_modern_active_release_requires_unchanged_storage_closure(self):
        previous = Path("/releases/b52e26f24de9e54102c12aaf27a3852284277f29")
        candidate = Path("/releases/candidate")
        files = {
            release / path: b"current storage"
            for release in (previous, candidate)
            for path in refresh.ACCOUNT_STORAGE_FILES
        }
        with (
            patch.object(refresh, "_file", side_effect=lambda path, *_a, **_kw: files[path]),
            patch.object(refresh, "REVIEWED_ACCOUNT_STORAGE_UPGRADES", frozenset()),
        ):
            refresh.require_account_vault_compatibility(previous, candidate)
            files[candidate / "prototypes/private_vault/timeline_index.py"] = b"changed table"
            with self.assertRaisesRegex(ValueError, "storage dependencies changed"):
                refresh.require_account_vault_compatibility(previous, candidate)

    def test_checked_storage_closure_matches_the_shipped_candidate(self):
        checkout = Path(__file__).resolve().parents[1]
        with patch.object(refresh, "_file", side_effect=lambda path, *_a, **_kw: Path(path).read_bytes()):
            self.assertIn(refresh.account_storage_digest(checkout), refresh.REVIEWED_ACCOUNT_STORAGE_UPGRADES)

    def test_compare_ignores_only_pinned_image_and_release_specific_caddy_path(self):
        old = Path("/releases/old")
        new = Path("/releases/new")
        previous, candidate = self.model(old, "old-image"), self.model(new, "new-image")
        self.assertEqual(topology(previous, old), topology(candidate, new))

        candidate["volumes"]["candidate-data"]["name"] = "different-volume"
        self.assertNotEqual(topology(previous, old), topology(candidate, new))

        candidate["x-worker"]["image"] = "unrelated-worker-image"
        with self.assertRaises(ValueError):
            topology(candidate, new)

    def test_only_reviewed_media_queue_delta_is_permitted(self):
        old = Path("/releases/21a72983c15d83f6a551d708db47a2982583a0ba")
        new = Path("/releases/new")
        previous, candidate = self.model(old, "old"), self.model(new, "new")
        for model, slots in [(previous, "1"), (candidate, "2")]:
            media = model["services"]["media"]
            media["command"] = ["--socket", "/run/media/public.sock"]
            media["environment"] = {
                "MEDIA_SLOTS": slots,
                "MEDIA_COMPUTE_PROCESSES": "1",
                "MEDIA_PUBLIC_PREPARE_SOURCE_MB": "256",
            }
        media["command"].append("--diagnostics")
        self.assertTrue(refresh.compatible_topology(previous, old, candidate, new))
        for key, value in (
            ("MEDIA_SLOTS", "3"),
            ("MEDIA_COMPUTE_PROCESSES", "2"),
            ("MEDIA_PUBLIC_PREPARE_SOURCE_MB", "512"),
        ):
            with patch.dict(media["environment"], {key: value}):
                self.assertFalse(refresh.compatible_topology(previous, old, candidate, new))
        media["command"].append("--authorized")
        self.assertFalse(refresh.compatible_topology(previous, old, candidate, new))

    def test_restart_starts_only_workers_then_core_from_local_images(self):
        release = Path("/releases/pinned")
        model = self.model(release, "pinned-image")
        with patch("scripts.refresh_protected_release.docker") as docker:
            start(release, model, "no")

        workers, core = docker.call_args_list
        self.assertEqual(workers.args[-len(WORKERS) :], WORKERS)
        self.assertEqual(core.args[-1], "bot")
        for call in (workers, core):
            self.assertIn("--no-deps", call.args)
            self.assertIn("--no-build", call.args)
            self.assertEqual(call.args[call.args.index("--pull") + 1], "never")
            payload = json.loads(call.kwargs["data"])
            self.assertEqual(payload["volumes"], model["volumes"])
            for service in RUNTIME:
                self.assertEqual(payload["services"][service]["labels"][COMMIT_LABEL], "pinned")
                self.assertEqual(payload["services"][service]["restart"], "no")

    def test_account_module_must_match_verified_container_before_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            release = Path(folder)
            (release / "archive/web").mkdir(parents=True)
            (release / "archive/vault_runtime.py").touch()
            (release / "archive/web/style.css").write_bytes(b"body{}")
            digest = "d" * 64
            url = "https://archive.example.org/assets/style.css"
            style = io.BytesIO(b"body{}")
            style.url = url
            with (
                patch.object(refresh, "check_public_app", return_value=digest),
                patch.object(
                    refresh, "inspect", return_value=("core", "", "", {}, "", {COMMIT_LABEL: release.name}, [])
                ),
                patch.object(
                    refresh, "docker", return_value=f"{digest}  /opt/vault/client/vault-client.mjs\n".encode()
                ) as docker,
                patch.object(refresh, "urlopen", return_value=style) as read,
            ):
                refresh.public_check("https://archive.example.org", release)
                read.assert_called_once_with(url, timeout=15)
                docker.return_value = b"unexpected"
                with self.assertRaises(ValueError):
                    refresh.public_check("https://archive.example.org", release)

    def test_https_is_retried_after_core_replacement(self):
        release = Path("/releases/pinned")
        with (
            patch("scripts.refresh_protected_release.public_check", side_effect=[URLError("refused"), None]) as check,
            patch("scripts.refresh_protected_release.time.sleep") as sleep,
        ):
            wait_for_public_app("https://archive.example.org", release)
        self.assertEqual(check.call_count, 2)
        sleep.assert_called_once_with(2)


class ProtectedRefreshPublicationTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.before = "1" * 40
        self.after = "2" * 40
        self.packet_hash = "a" * 64
        self.previous = self.base / "releases" / self.before
        self.candidate = self.base / "releases" / self.after
        self.current = self.base / "current"
        self.volume = "threaddock-protected-test"
        self.protected = self.base / "shared/protected"
        self.protected.mkdir(parents=True, mode=0o700)
        self.marker = self.protected / "refresh-inflight.json"
        self.events = []
        self.failure = None
        self.runtime, self.writer, self.restart = self.previous, True, "unless-stopped"
        self.real_replace = os.replace
        self.prior_link_target = str(self.previous)
        for release in (self.previous, self.candidate):
            release.mkdir(parents=True)
            (release / "Caddyfile").write_bytes(b"same Caddy configuration")
        self.current.symlink_to(self.prior_link_target)
        fence = SimpleNamespace(_read=lambda: (refresh.WRITES_ALLOWED, SimpleNamespace(candidate_volume=self.volume)))
        policy = {
            "authorized": False,
            "storage_generation": 1,
            "database_version": 1,
            "attachment_version": 1,
            "caddy_sha256": "c" * 64,
        }
        maintenance = {
            "candidate_volume": self.volume,
            "recipient_sha256": refresh.hashlib.sha256(b"public recipient").hexdigest(),
            "operator_key_sha256": "d" * 64,
        }
        files = {
            "runtime-policy.json": json.dumps(policy).encode(),
            "maintenance-policy.json": json.dumps(maintenance).encode(),
            "recipients.txt": b"public recipient",
            "web-origin": b"https://archive.example.org",
            "release-refresh-from.json": json.dumps(
                {
                    "schema": "threaddock-protected-forward-v1",
                    "previous": self.before,
                    "candidate": self.after,
                    "manifest_sha256": self.packet_hash,
                }
            ).encode(),
        }
        self.enterContext(
            patch.multiple(
                refresh,
                BASE=self.base,
                locked_cutover=lambda base: nullcontext(fence),
                _directory=lambda *args, **kwargs: None,
                _file=lambda path, *args, **kwargs: path.read_bytes() if path == self.marker else files[path.name],
                manifest=self.manifest,
                _authorization=lambda *args: (None, None),
                prepare_model=self.model,
                predecessor_mounts=lambda model, previous: model,
                require_reviewed_upgrade=lambda *_: None,
                _paths=lambda *_: None,
                wait_for_offsite=self.offsite,
                inspect=self.inspect,
                image_ids=lambda refs: {ref: "id-" + ref for ref in refs},
                running=self.running,
                public_check=lambda *_: None,
                wait_for_public_app=self.wait_health,
                docker=self.docker,
                start=self.start,
                _sync=self.sync,
            )
        )
        self.enterContext(patch.object(refresh.os, "replace", self.replace))
        self.enterContext(patch.object(refresh.maintenance_snapshot, "snapshot", self.snapshot))

    def manifest(self, release):
        return {"images": {"backup": "backup-" + release.name, "core": "image-" + release.name}}, {}, self.packet_hash

    def model(self, release, digests, host, *, authorized):
        model = ProtectedRefreshTests.model(release, "image-" + release.name)
        model["services"]["backup"] = {"image": "backup-" + release.name}
        return model

    def inspect(self, service):
        if service == "caddy":
            mounts = [{"Destination": "/etc/caddy/Caddyfile", "Source": str(self.previous / "Caddyfile"), "RW": False}]
            return "caddy", "id-caddy", "caddy", {"Running": True}, None, None, mounts
        self.assertEqual(service, "bot")
        state = {"Status": "running" if self.writer else "exited", "ExitCode": 0, "OOMKilled": False, "Error": ""}
        reference = "image-" + self.runtime.name
        labels = {
            COMMIT_LABEL: self.runtime.name,
            refresh.MODEL_LABEL: refresh.compose_sha256(self.model(self.runtime, {}, None, authorized=None)),
        }
        mounts = [{"Destination": "/app/data", "Type": "volume", "Name": self.volume, "RW": True}]
        return self.runtime.name, "id-" + reference, reference, state, self.restart, labels, mounts

    def running(self, release, model, images, volume, restart_policy="unless-stopped"):
        self.assertEqual(release, self.runtime)
        self.assertTrue(self.writer)
        self.assertEqual((volume, restart_policy), (self.volume, self.restart))
        return [release.name]

    def docker(self, *args, **kwargs):
        if args[0] == "run":
            self.assertFalse(self.writer)
            self.assertEqual(args[args.index("--network") + 1], "none")
            self.assertIn("--read-only", args)
            self.assertEqual(args.count("--mount"), 1)
            self.assertTrue(args[args.index("--mount") + 1].endswith(",target=/app/.env,readonly"))
            self.events.append(("dormant-probe", self.runtime.name))
            if self.failure == "optional-config":
                raise ValueError("Activated optional profile")
            return b"protected-dormant-config-ok\n"
        if args[0] == "ps" and "--all" in args:
            return self.runtime.name.encode()
        if args[:3] == ("ps", "--quiet", "--filter") or args[:4] == ("ps", "--no-trunc", "--quiet", "--filter"):
            return self.runtime.name.encode() if self.writer else b""
        self.assertEqual(args[0], "container")
        self.assertEqual(args[-1], self.runtime.name)
        if args[1] == "update":
            self.assertEqual(args[2], "--restart")
            if self.runtime == self.candidate and args[3] == "unless-stopped":
                self.assertEqual(self.current.resolve(), self.candidate)
                self.assertIn(("sync", self.after), self.events)
            self.restart = args[3]
        elif args[1] == "start":
            self.assertEqual(self.runtime, self.previous)
            self.assertEqual(self.restart, "unless-stopped")
            self.assertFalse(self.writer)
            self.writer = True
            self.events.append(("resume-identical", self.runtime.name))
        else:
            self.assertEqual(args[1], "stop")
            if self.runtime == self.candidate and self.failure == "fence-fails":
                raise ValueError("injected candidate stop failure")
            self.assertEqual(self.restart, "no")
            self.assertTrue(self.writer)
            self.writer = False
            self.events.append(("stop", self.runtime.name))
        return b""

    def snapshot(self, *, volume, prove_quiescence, **kwargs):
        self.assertEqual(volume, self.volume)
        self.assertTrue(prove_quiescence())
        self.events.append(("snapshot", volume))
        return "b" * 64

    def offsite(self, path, pins, seconds):
        self.assertFalse(self.writer)
        state = json.loads(self.marker.read_text())
        self.assertEqual(state["phase"], "awaiting-offsite")
        self.assertEqual(pins.snapshot_sha256, state["snapshot_sha256"])
        self.events.append(("offsite", state["nonce"]))
        if self.failure == "offsite":
            raise ValueError("verification refused")
        return "f" * 64

    def start(self, release, model, restart_policy):
        self.assertFalse(self.writer)
        self.assertEqual(release, self.candidate)
        state = json.loads(self.marker.read_text())
        self.assertEqual(state["phase"], "candidate-writes-possible")
        self.assertEqual(state["receipt_sha256"], "f" * 64)
        self.runtime, self.writer, self.restart = release, True, restart_policy
        self.events.append(("start", release.name))
        if self.failure in ("candidate-start", "fence-fails"):
            raise ValueError("candidate may have written before start error")

    def wait_health(self, origin, release):
        if release == self.previous and self.failure == "resume-health":
            raise ValueError("failure after original Core already resumed")

    def replace(self, source, destination):
        if destination == self.marker:
            return self.real_replace(source, destination)
        self.assertEqual(destination, self.current)
        self.events.append(("replace", source.name))
        if self.failure == "signal":
            self.assertEqual(self.restart, "no")
            raise refresh.RefreshInterrupted("injected SIGTERM")
        if self.failure == "rename":
            raise OSError("injected replace failure")
        self.real_replace(source, destination)

    def sync(self, path):
        if path == self.protected:
            return
        self.assertEqual(path, self.base)
        target = self.current.resolve(strict=True)
        self.events.append(("sync", target.name))
        if self.failure == "sync" and target == self.candidate:
            raise OSError("injected sync failure")

    def run_apply(self, mode="--apply"):
        out, err = io.StringIO(), io.StringIO()
        argv = ["refresh", self.before, self.after, self.packet_hash, mode]
        with (
            patch.object(refresh.sys, "argv", argv),
            patch.object(refresh.signal, "signal"),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                refresh.main()
            except SystemExit as error:
                return error.code, out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def assert_runtime(self, release):
        self.assertEqual(self.runtime, release)
        self.assertTrue(self.writer)
        self.assertEqual(self.restart, "unless-stopped")
        self.assertEqual(self.current.resolve(strict=True), release)

    def assert_postwrite_fenced(self, *, pointer):
        self.assertEqual(self.runtime, self.candidate)
        self.assertFalse(self.writer)
        self.assertEqual(self.restart, "no")
        self.assertEqual(self.current.resolve(), pointer)
        self.assertEqual(json.loads(self.marker.read_text())["phase"], "candidate-writes-possible")
        self.assertNotIn(("resume-identical", self.before), self.events)

    def test_publication_switches_both_runtime_and_current(self):
        status, out, err = self.run_apply()
        self.assertEqual(status, 0, err)
        self.assertIn(f"protected-refresh-active {self.after}", out)
        self.assert_runtime(self.candidate)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.events.count(("snapshot", self.volume)), 1)

    def test_offsite_refusal_resumes_old_runtime_without_any_candidate_write(self):
        self.failure = "offsite"
        status, out, _ = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("protected-refresh-reverted-to-prior-images-before-writes", out)
        self.assertFalse(self.marker.exists())
        self.assertNotIn(("start", self.after), self.events)
        self.assertIn(("resume-identical", self.before), self.events)
        self.assert_runtime(self.previous)

    def test_optional_config_probe_failure_is_prewrite_and_resumes_old(self):
        self.failure = "optional-config"
        status, out, _ = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("reverted-to-prior-images-before-writes", out)
        self.assertNotIn(("start", self.after), self.events)
        self.assertNotIn(("snapshot", self.volume), self.events)
        self.assertIn(("resume-identical", self.before), self.events)
        self.assert_runtime(self.previous)

    def test_apify_token_preflight_refusal_leaves_live_writer_untouched(self):
        directory = self.protected / "apify-egress"
        with (
            patch.object(refresh.apify, "profile_directory", side_effect=[None, directory]),
            patch.object(refresh.apify, "runtime_model", side_effect=lambda model, _, **kwargs: model),
            patch.object(refresh.apify, "validate_roundtrip"),
            patch.object(refresh, "verify_runtime_config", side_effect=ValueError("Invalid token metadata")),
        ):
            status, _, error = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("Invalid token metadata", error)
        self.assertFalse(self.events)
        self.assertFalse(self.marker.exists())
        self.assert_runtime(self.previous)

    def test_apify_opt_in_change_after_snapshot_resumes_original_writer(self):
        directory = self.protected / "apify-egress"
        with (
            patch.object(refresh.apify, "profile_directory", side_effect=[None, directory]),
            patch.object(refresh.apify, "runtime_model", side_effect=lambda model, _, **kwargs: model),
            patch.object(refresh.apify, "validate_roundtrip"),
            patch.object(
                refresh,
                "verify_runtime_config",
                side_effect=[refresh.apify.RuntimeConfig(True)] * 2 + [refresh.apify.RuntimeConfig()],
            ),
        ):
            status, out, error = self.run_apply()
        self.assertEqual(status, 1, error)
        self.assertIn("reverted-to-prior-images-before-writes", out)
        self.assertIn("Apify settings or mounts changed during maintenance", error)
        self.assertIn(("resume-identical", self.before), self.events)
        self.assertNotIn(("start", self.after), self.events)
        self.assert_runtime(self.previous)

    def test_failure_after_possible_write_fences_candidate_without_downgrade(self):
        self.failure = "candidate-start"
        status, out, err = self.run_apply()
        self.assertEqual(status, 1)
        self.assertNotIn("reverted-to-prior-images", out)
        self.assertIn("manual recovery", err)
        self.assert_postwrite_fenced(pointer=self.previous)

    def test_failed_rename_does_not_restore_old_images(self):
        self.failure = "rename"
        status, out, err = self.run_apply()
        self.assertEqual(status, 1)
        self.assertNotIn("reverted-to-prior-images", out)
        self.assertIn("manual recovery", err)
        self.assert_postwrite_fenced(pointer=self.previous)

    def test_failed_sync_after_pointer_publication_keeps_candidate_pointer(self):
        self.failure = "sync"
        status, out, err = self.run_apply()
        self.assertEqual(status, 1)
        self.assertNotIn("reverted-to-prior-images", out)
        self.assertIn("manual recovery", err)
        self.assert_postwrite_fenced(pointer=self.candidate)

    def test_interrupt_before_pointer_publication_never_enables_restart_or_downgrades(self):
        self.failure = "signal"
        status, _, err = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("manual recovery", err)
        self.assert_postwrite_fenced(pointer=self.previous)

    def test_failed_candidate_fence_reports_manual_recovery_without_false_success(self):
        self.failure = "fence-fails"
        status, out, err = self.run_apply()
        self.assertEqual(status, 1)
        self.assertNotIn("reverted", out)
        self.assertIn("writer fence NOT proven", err)
        self.assertEqual(self.runtime, self.candidate)
        self.assertTrue(self.writer)
        self.assertFalse(json.loads(self.marker.read_text())["writer_fenced"])

    def test_unresolved_durable_marker_refuses_second_attempt(self):
        self.marker.write_text("previous unresolved attempt")
        status, _, _ = self.run_apply()
        self.assertEqual(status, 1)
        self.assertFalse(self.events)
        self.assertEqual(self.marker.read_text(), "previous unresolved attempt")

    def record(self, phase):
        return {
            "schema": "threaddock-protected-refresh-attempt-v1",
            "previous": self.before,
            "candidate": self.after,
            "manifest_sha256": self.packet_hash,
            "volume": self.volume,
            "old_bot": self.before,
            "phase": phase,
        }

    def test_interrupted_prewrite_recovery_requires_original_identity_and_no_admission(self):
        self.marker.write_text(json.dumps(self.record("candidate-writes-possible")))
        status, _, _ = self.run_apply("--abort-before-write")
        self.assertEqual(status, 1)
        self.assertFalse(self.events)
        status, out, _ = self.run_apply("--status")
        self.assertEqual(status, 0)
        self.assertIn("forward-only", out)
        self.writer, self.restart = False, "no"
        self.marker.write_text(json.dumps(self.record("awaiting-offsite")))
        status, out, err = self.run_apply("--abort-before-write")
        self.assertEqual(status, 0, err)
        self.assertIn("aborted-before-writes", out)
        self.assert_runtime(self.previous)
        self.assertFalse(self.marker.exists())
        self.assertIn(("resume-identical", self.before), self.events)

    def test_interrupted_original_resume_does_not_change_original_container_identity(self):
        self.writer, self.restart = False, "no"
        self.marker.write_text(json.dumps(self.record("awaiting-offsite")))
        self.failure = "resume-health"
        status, _, _ = self.run_apply("--abort-before-write")
        self.assertEqual(status, 1)
        self.assert_runtime(self.previous)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.events.count(("resume-identical", self.before)), 1)
        self.failure = None
        status, _, err = self.run_apply("--abort-before-write")
        self.assertEqual(status, 0, err)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.events.count(("resume-identical", self.before)), 1)


class DormantConfigurationTests(unittest.TestCase):
    def test_dotenv_probe_refuses_all_optional_flags_even_if_not_in_compose_model(self):
        for values in (
            {"ENABLE_CHAT_TOOLS": "true", "CHAT_TOOLS_OWNER_IDS": "123"},
            {"APIFY_ALLOWED_USER_IDS": "123"},
            {"APIFY_API_TOKEN": "fixture-token"},
            {"APIFY_API_TOKEN_FILE": "/not-for-core"},
            {"MEDIA_APIFY_SOCKET": "/not-for-core"},
            {"CHAT_TOOLS_TEST_OWNER_IDS": "0"},
            {"ENABLE_CHAT_TOOLS": "${ACTIVATE}"},
            {"ENABLE_CHAT_TOOLS": ""},
            {"PRIVATE_VAULT_PROFILE": "/run/vault/profile.json", "PRIVATE_VAULT_PROFILE_SHA256": "a" * 64},
            {"PRIVATE_VAULT_PROFILE": "false"},
            {"PRIVATE_VAULT_PROFILE": " "},
            {"PRIVATE_VAULT_PROFILE_SHA256": "not-a-hash"},
            {"PRIVATE_VAULT_PROFILE_SHA256": "${ACTIVATE}"},
            {"BOT_API_BASE_URL": "http://telegram-api:8081"},
            {"BOT_API_FILES_DIRECTORY": "/mnt/local-bot-api"},
            {"BOT_API_SERVER_FILES_DIRECTORY": "/var/lib/telegram-bot-api"},
            {"MEDIA_DISK_SPOOL": "/mnt/spool"},
        ):
            with (
                self.subTest(values=tuple(values)),
                patch.dict(sys.modules, {"dotenv": SimpleNamespace(dotenv_values=lambda *args, **kwargs: values)}),
                self.assertRaises(SystemExit),
            ):
                exec(refresh.DORMANT_PROBE, {})
        values = {
            "ENABLE_CHAT_TOOLS": "false",
            "PRIVATE_VAULT_PROFILE": "",
            "PRIVATE_VAULT_PROFILE_SHA256": "",
            "BOT_TOKEN": "synthetic-value",
        }
        with (
            patch.dict(sys.modules, {"dotenv": SimpleNamespace(dotenv_values=lambda *args, **kwargs: values)}),
            redirect_stdout(io.StringIO()) as out,
        ):
            exec(refresh.DORMANT_PROBE, {})
        self.assertEqual(out.getvalue(), "protected-dormant-config-ok\n")

    def test_actual_vault_settings_are_never_admitted_by_dormant_compose_preflight(self):
        for key in refresh.DORMANT_VAULT + refresh.DORMANT_LOCAL_API:
            for value in ("/run/vault/profile.json", "a" * 64, "not-a-hash", "0", " ", "${ACTIVATE}"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    refresh.require_dormant({"services": {"bot": {"environment": {key: value}}}})
        refresh.require_dormant(
            {"services": {"bot": {"environment": {"PRIVATE_VAULT_PROFILE": "", "PRIVATE_VAULT_PROFILE_SHA256": ""}}}}
        )
        refresh.require_dormant({"services": {"bot": {"environment": {}}}})

    def test_exact_reviewed_predecessor_and_executed_candidate_required(self):
        previous = Path("/release/" + next(iter(refresh.REVIEWED_PREDECESSORS)))
        candidate = Path("/release/candidate")
        with patch.object(refresh, "__file__", str(candidate / "scripts/refresh_protected_release.py")):
            refresh.require_reviewed_upgrade(previous, candidate)
            with self.assertRaises(ValueError):
                refresh.require_reviewed_upgrade(Path("/release/stale"), candidate)
            with self.assertRaises(ValueError):
                refresh.require_reviewed_upgrade(previous, Path("/release/other"))
