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
            self.assertEqual(model, public_source_budget(self.production))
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
        base = public_source_budget(self.production)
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
