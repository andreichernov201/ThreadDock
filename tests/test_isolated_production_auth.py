"""Authorized-worker configuration without a daemon, provider credentials or network."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import isolated_production_auth as auth
from tests import test_isolated_production_edge as edge


class CookieMetadataTests(unittest.TestCase):
    def test_require_regular_unlinked_private_worker_owned_file(self):
        with tempfile.TemporaryDirectory() as private:
            path = Path(private) / "authorized.cookies"
            path.touch(mode=0o400)
            with self.assertRaises(ValueError):
                auth.check_cookie_file(path)
            alias = path.with_name("alias")
            alias.symlink_to(path)
            with self.assertRaises(ValueError):
                auth.check_cookie_file(alias)

        qualified = dict(st_mode=stat.S_IFREG | 0o400, st_uid=10002, st_gid=10001, st_nlink=1, st_size=1)
        with patch.object(Path, "resolve", autospec=True, side_effect=lambda path, **_: path):
            for bad in (
                {},
                {"st_mode": stat.S_IFREG | 0o440},
                {"st_mode": stat.S_IFLNK | 0o400},
                {"st_uid": 10001},
                {"st_nlink": 2},
                {"st_size": 0},
            ):
                with (
                    self.subTest(bad=bad),
                    patch.object(Path, "lstat") as inspect,
                ):
                    inspect.return_value.configure_mock(**(qualified | bad))
                    if bad:
                        with self.assertRaises(ValueError):
                            auth.check_cookie_file(path)
                    else:
                        auth.check_cookie_file(path)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("docker"), "Linux Docker Compose CLI required")
class AuthorizedProductionModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.protected = edge.ProtectedProductionEdgeTests.render()
        cls.production = edge.ProtectedProductionEdgeTests.render(edge.PRODUCTION_OVERLAY)
        cls.cookies = edge.ROOT / "private-authorized-fixture"

    def render(self, **overrides):
        args = {
            "domain": edge.DOMAIN,
            "caddy_sha256": edge.CADDY,
            "caddyfile": edge.ROOT / "Caddyfile",
            "cookies": self.cookies,
            "epoch": "synthetic-epoch",
            "owners": frozenset({17, 7}),
        }
        return auth.authorized_model(self.production, self.protected, **(args | overrides))

    def test_explicit_authorization_roundtrips_real_compose(self):
        with patch.object(auth, "check_cookie_file") as metadata:
            model = self.render()
        metadata.assert_called_once_with(self.cookies)
        resolved = subprocess.check_output(
            [
                "docker",
                "compose",
                "--env-file",
                os.devnull,
                "-f",
                "-",
                "--profile",
                "isolated",
                "--profile",
                "backup",
                "config",
                "--format",
                "json",
            ],
            input=json.dumps(model).encode(),
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(edge.ROOT),
                "DOCKER_HOST": "unix://" + str(edge.ROOT / "nonexistent-daemon.sock"),
                "COMPOSE_DISABLE_ENV_FILE": "1",
            },
            cwd=edge.ROOT,
            timeout=15,
        )
        rendered = json.loads(resolved)
        auth.check_authorized_roundtrip(rendered, model)
        for mount in rendered["services"]["media-auth"]["volumes"]:
            if mount["target"] == auth.COOKIES:
                mount["bind"] = {"create_host_path": True}
        with self.assertRaises(ValueError):
            auth.check_authorized_roundtrip(rendered, model)
        services = model["services"]
        self.assertNotIn("media-auth", self.production["services"])
        public, worker = services["media"], services["media-auth"]
        self.assertEqual(worker["image"], public["image"])
        self.assertNotIn("build", worker)
        self.assertEqual(worker["network_mode"], "none")
        self.assertTrue(all(service["restart"] == "no" for service in services.values()))
        self.assertEqual(int(public["mem_limit"]) + int(worker["mem_limit"]), 832 * 1024**2)
        self.assertEqual(worker["memswap_limit"], worker["mem_limit"])
        self.assertEqual(
            {
                name
                for name, service in services.items()
                if auth.COOKIES in {v["target"] for v in service.get("volumes", [])}
            },
            {"media-auth"},
        )
        self.assertEqual(
            {
                name
                for name, service in services.items()
                if "auth-gateway" in {v["source"] for v in service.get("volumes", [])}
            },
            {"media-auth", "egress"},
        )
        self.assertEqual(services["bot"]["environment"]["COOKIES_FILE"], "")
        self.assertEqual(services["bot"]["environment"]["COOKIES_ALLOWED_USER_IDS"], "7,17")
        self.assertEqual(services["bot"]["environment"]["MEDIA_SHARED_SLOTS"], "1")

    def test_rejects_bad_opt_in_or_missing_cookie(self):
        for overrides in (
            {"epoch": ""},
            {"owners": frozenset()},
            {"owners": frozenset({True})},
            {"cookies": self.cookies.parent / "$COOKIE_PATH"},
            {},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.render(**overrides)

    def test_public_model_verifier_does_not_accept_authorized_output(self):
        with patch.object(auth, "check_cookie_file"):
            result = self.render()
        with self.assertRaises(ValueError):
            edge.check_production_edge(
                result, self.protected, domain=edge.DOMAIN, caddy_sha256=edge.CADDY, caddyfile=edge.ROOT / "Caddyfile"
            )
