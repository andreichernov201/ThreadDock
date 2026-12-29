"""Render both isolation models with the real Compose CLI, without a daemon."""

import json
import os
import shutil
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from scripts import isolated_production_apify as apify
from scripts.isolated_production_cobalt import cobalt_sockets
from scripts.isolated_production_edge import PRODUCTION_OVERLAY, check_production_edge
from scripts.isolated_release import COMPOSE_DIRECTORY
from scripts.prepare_protected_production import HostPins, prepare_model, public_source_budget

ROOT = Path(__file__).resolve().parents[1]
CADDY = "e" * 64
DOMAIN = "archive.example.org"


@unittest.skipUnless(sys.platform == "linux" and shutil.which("docker"), "Linux Docker Compose CLI required")
class ProtectedProductionEdgeTests(unittest.TestCase):
    @classmethod
    def render(cls, *overlays, **pins):
        environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(ROOT),
            "DOCKER_HOST": "unix://" + str(ROOT / "nonexistent-daemon.sock"),
            "COMPOSE_DISABLE_ENV_FILE": "1",
            "ISOLATED_CORE_ENV_FILE": str(ROOT / "core-placeholder"),
            "ISOLATED_KEY_DIRECTORY": str(ROOT / "keys-placeholder"),
            "BACKUP_RECIPIENTS_PATH": str(ROOT / "recipients-placeholder"),
            "ISOLATED_PROTECTED_VOLUME": "threaddock-protected-generation1",
            "DATABASE_KEY_VERSION": "1",
            "ATTACHMENT_KEY_VERSION": "1",
            "STORAGE_EXPECTED_GENERATION": "1",
            "CORE_SHA256": "a" * 64,
            "MEDIA_SHA256": "b" * 64,
            "EGRESS_SHA256": "c" * 64,
            "BACKUP_SHA256": "d" * 64,
            "CADDY_SHA256": CADDY,
            "ARCHIVE_DOMAIN": DOMAIN,
            **pins,
        }
        files = ("compose.isolated-candidate.yaml", "compose.isolated-protected.yaml", *overlays)
        return json.loads(
            subprocess.check_output(
                [
                    "docker",
                    "compose",
                    "--project-directory",
                    str(ROOT),
                    "--env-file",
                    os.devnull,
                    "-p",
                    "threaddock-protected",
                    *(arg for file in files for arg in ("-f", str(COMPOSE_DIRECTORY / file))),
                    "--profile",
                    "isolated",
                    "--profile",
                    "backup",
                    "config",
                    "--format",
                    "json",
                ],
                cwd=ROOT,
                env=environment,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        )

    @classmethod
    def setUpClass(cls):
        cls.protected = cls.render()
        cls.production = cls.render(PRODUCTION_OVERLAY)

    def verify(self, model, **options):
        check_production_edge(
            model,
            self.protected,
            **({"domain": DOMAIN, "caddy_sha256": CADDY, "caddyfile": ROOT / "Caddyfile"} | options),
        )

    def test_production_renderer_uses_only_verified_pins_and_explicit_hosts(self):
        host = HostPins(
            "threaddock-protected-generation1",
            1,
            1,
            1,
            ROOT / "core-placeholder",
            ROOT / "keys-placeholder",
            ROOT / "recipients-placeholder",
            DOMAIN,
            CADDY,
        )
        digests = {
            key + "_SHA256": letter * 64
            for key, letter in zip(("CORE", "MEDIA", "EGRESS", "BACKUP"), "abcd", strict=True)
        }
        with patch.dict(os.environ, {"CORE_SHA256": "0" * 64, "COMPOSE_FILE": "/unexpected"}):
            model = prepare_model(ROOT, digests, host)
            self.assertEqual(model, public_source_budget(cobalt_sockets(self.production)))
        services = model["services"]
        for role in ("bot", "media"):
            self.assertEqual(services[role]["environment"]["MAX_DOWNLOAD_MB"], "64")
            self.assertEqual(services[role]["environment"]["MEDIA_PUBLIC_PREPARE_SOURCE_MB"], "256")
        self.assertNotIn("MEDIA_PUBLIC_PREPARE_SOURCE_MB", services["preview"]["environment"])
        self.assertEqual(services["media"]["tmpfs"], ["/tmp:size=384m,mode=1777,nosuid,nodev,noexec"])
        self.assertEqual(services["media"]["mem_limit"], self.production["services"]["media"]["mem_limit"])
        with self.assertRaises(ValueError):
            prepare_model(ROOT, {**digests, "DOCKER_HOST": "tcp://unexpected"}, host)

    def test_production_apify_delta_roundtrips_with_real_compose(self):
        base = public_source_budget(cobalt_sockets(self.production))
        model = apify.runtime_model(base, ROOT / "apify-egress-placeholder")

        def render(*args, data):
            return subprocess.check_output(
                ["docker", *args],
                input=data,
                cwd=ROOT,
                env={
                    "PATH": os.environ["PATH"],
                    "HOME": str(ROOT),
                    "DOCKER_HOST": "unix://" + str(ROOT / "nonexistent-daemon.sock"),
                    "COMPOSE_DISABLE_ENV_FILE": "1",
                },
                stderr=subprocess.DEVNULL,
                timeout=15,
            )

        apify.validate_roundtrip(ROOT, model, render)
        self.assertEqual(model["volumes"], base["volumes"])
        self.assertEqual(
            [
                role
                for role, service in model["services"].items()
                if any(mount.get("target") == apify.SECRET_MOUNT for mount in service.get("volumes", []))
            ],
            ["egress"],
        )

    def test_ipv6_network_is_exclusive_to_egress(self):
        self.verify(self.production)
        self.assertEqual(
            [
                role
                for role, service in self.production["services"].items()
                if "instagram-v6" in service.get("networks", {})
            ],
            ["egress"],
        )
        drift = deepcopy(self.production)
        drift["networks"]["instagram-v6"]["enable_ipv4"] = True
        with self.assertRaises(ValueError):
            self.verify(drift)

    def test_isolated_https_preserves_old_certs_without_exposing_core(self):
        self.verify(self.production)
        self.assertIn("reverse_proxy bot:8080", (ROOT / "Caddyfile").read_text())
        self.assertNotIn("ports", self.production["services"]["bot"])
        self.assertEqual(
            {
                name
                for name, service in self.production["services"].items()
                if "archive-ingress" in service.get("networks", {})
            },
            {"bot", "caddy"},
        )
        self.assertEqual(
            {name for name, service in self.production["services"].items() if service.get("ports")}, {"caddy"}
        )

    def test_public_cobalt_is_a_separate_project_with_only_two_socket_volumes(self):
        consumer = cobalt_sockets(self.production)
        self.assertEqual(consumer["services"].keys(), self.production["services"].keys())
        for role in ("bot", "preview", "backup", "caddy"):
            self.assertEqual(consumer["services"][role], self.production["services"][role])
        for role, socket, ro in [("media", "/run/cobalt", True), ("egress", "/run/egress-cobalt", False)]:
            service = consumer["services"][role]
            self.assertEqual(service.get("depends_on"), self.production["services"][role].get("depends_on"))
            mount = service["volumes"][-1]
            self.assertEqual(mount["target"], socket)
            self.assertEqual(mount.get("read_only", False), ro)
            self.assertEqual(consumer["volumes"][mount["source"]]["driver_opts"]["type"], "tmpfs")
        companion = json.loads(
            subprocess.check_output(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    os.devnull,
                    "-f",
                    str(COMPOSE_DIRECTORY / "compose.cobalt-production.yaml"),
                    "config",
                    "--format",
                    "json",
                ],
                cwd=ROOT,
                env={"PATH": os.environ["PATH"], "EGRESS_SHA256": "c" * 64, "COBALT_SHA256": "f" * 64},
                timeout=15,
            )
        )
        self.assertEqual(companion["name"], "threaddock-cobalt")
        self.assertEqual(companion["services"].keys(), {"cobalt", "cobalt-relay"})
        self.assertFalse(companion.get("networks"))
        for name, volume in companion["volumes"].items():
            self.assertTrue(volume["external"])
            self.assertEqual(volume["name"], consumer["volumes"][name]["name"])
        cobalt = companion["services"]["cobalt"]
        relay = companion["services"]["cobalt-relay"]
        self.assertEqual(cobalt["network_mode"], "service:cobalt-relay")
        self.assertEqual(relay["network_mode"], "none")
        for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertEqual(cobalt["environment"][proxy], "http://127.0.0.1:9001")
        for exception in ("NO_PROXY", "no_proxy"):
            self.assertEqual(cobalt["environment"][exception], "127.0.0.1")
        self.assertFalse(cobalt.get("volumes"))
        self.assertFalse(cobalt.get("ports"))
        self.assertFalse(relay.get("ports"))
        self.assertTrue(all(mount["type"] == "volume" for mount in relay["volumes"]))

    def test_missing_domain_or_caddy_pin_fails_before_deploy(self):
        for pin in ("ARCHIVE_DOMAIN", "CADDY_SHA256"):
            with self.subTest(pin=pin), self.assertRaises(subprocess.CalledProcessError):
                self.render(PRODUCTION_OVERLAY, **{pin: ""})

    def test_rejects_bad_caddy_provenance_inputs(self):
        for options in ({"domain": "https://archive.example.org"}, {"caddy_sha256": "bad"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.verify(self.production, **options)

    def test_rejects_configuration_drift_including_secrets_or_extra_workers(self):
        def set_value(path, value):
            model = deepcopy(self.production)
            parent = model
            for key in path[:-1]:
                parent = parent[key]
            parent[path[-1]] = value
            return model

        changes = (
            (("services", "bot", "ports"), [{"target": 8080, "published": "8080"}]),
            (("services", "bot", "restart"), "unless-stopped"),
            (("services", "caddy", "restart"), "always"),
            (("services", "caddy", "environment", "BOT_TOKEN"), "NOT_A_TOKEN"),
            (("services", "caddy", "volumes", 1, "source"), "candidate-data"),
            (("services", "caddy", "image"), "caddy:latest"),
            (("services", "caddy", "volumes", 0, "bind"), {"create_host_path": True}),
            (("services", "media", "networks"), {"archive-ingress": {}}),
            (("services", "bot", "environment", "COOKIES_FILE"), "/unexpected"),
            (("services", "media-auth"), {"image": "authorized-worker"}),
            (("volumes", "caddy-data", "name"), "new-certs-instead-of-prior-certs"),
            (("networks", "archive-ingress", "internal"), False),
        )
        for path, replacement in changes:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.verify(set_value(path, replacement))

    def test_networkless_cobalt_rehearsal_cannot_be_added_to_protected_release(self):
        repository, digest = "ghcr.io/test/cobalt-candidate", "f" * 64
        drifted = self.render(
            PRODUCTION_OVERLAY,
            "../compose.cobalt-networkless.yaml",
            COBALT_REHEARSAL_REPO=repository,
            COBALT_REHEARSAL_SHA256=digest,
        )
        services = drifted["services"]
        relay = services["cobalt-relay"]
        cobalt = services["cobalt"]
        self.assertEqual(relay["network_mode"], "none")
        for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertEqual(cobalt["environment"][proxy], "http://127.0.0.1:9001")
        for exception in ("NO_PROXY", "no_proxy"):
            self.assertEqual(cobalt["environment"][exception], "127.0.0.1")
        self.assertEqual(cobalt["network_mode"], "service:cobalt-relay")
        self.assertFalse(any(cobalt.get(key) for key in ("ports", "volumes", "secrets", "networks")))
        self.assertEqual(cobalt["image"], repository + "@sha256:" + digest)
        self.assertEqual(cobalt["pull_policy"], "never")
        self.assertEqual(services["media"]["network_mode"], "none")
        for role in ("bot", "preview", "media", "egress"):
            self.assertFalse({"cobalt", "cobalt-relay"}.intersection(services[role].get("depends_on", {})))
        self.assertEqual(
            sum(int(service["mem_limit"]) for name, service in services.items() if name != "backup"),
            1792 * 1024**2,
        )
        # The unmodified, exact production policy never admits this rehearsal.
        with self.assertRaises(ValueError):
            self.verify(drifted)
