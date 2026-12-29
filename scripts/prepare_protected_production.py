"""Render a verified production Compose model without access to the Docker daemon."""

import json
import os
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from scripts import isolated_preflight, isolated_release
from scripts.isolated_production_auth import authorized_model, check_authorized_roundtrip
from scripts.isolated_production_cobalt import cobalt_sockets
from scripts.isolated_production_edge import PRODUCTION_OVERLAY, check_production_edge
from scripts.isolated_release import require
from scripts.release_images import COMPOSE_ENV, PLANS, REGISTRY

PROJECT = "threaddock-protected"


@dataclass(frozen=True)
class HostPins:
    volume: str
    generation: int
    database_version: int
    attachment_version: int
    core_env: Path
    key_directory: Path
    recipients: Path
    domain: str
    caddy_sha256: str

    def compose_env(self) -> dict[str, str]:
        require(bool(re.fullmatch(r"threaddock-protected-[a-z0-9][a-z0-9_-]{0,62}", self.volume)))
        for value, bits in ((self.generation, 63), (self.database_version, 31), (self.attachment_version, 31)):
            require(type(value) is int and 0 < value < 2**bits)
        paths = (self.core_env, self.key_directory, self.recipients)
        require(len(set(paths)) == len(paths))
        require(all(p.is_absolute() and not any(ch in str(p) for ch in "$\r\n") for p in paths))
        return {
            "ISOLATED_PROTECTED_VOLUME": self.volume,
            "STORAGE_EXPECTED_GENERATION": str(self.generation),
            "DATABASE_KEY_VERSION": str(self.database_version),
            "ATTACHMENT_KEY_VERSION": str(self.attachment_version),
            "ISOLATED_CORE_ENV_FILE": str(self.core_env),
            "ISOLATED_KEY_DIRECTORY": str(self.key_directory),
            "BACKUP_RECIPIENTS_PATH": str(self.recipients),
            "ARCHIVE_DOMAIN": self.domain,
            "CADDY_SHA256": self.caddy_sha256,
        }


@dataclass(frozen=True)
class Authorized:
    cookies: Path
    epoch: str
    owners: frozenset[int]


def public_source_budget(model: dict) -> dict:
    """Set a larger source budget only on the unsplit public worker.

    Core retains its output and archive limits. A 384 MiB tmpfs fits one
    256 MiB progressive input, a Telegram-sized output and working headroom;
    split inputs and concurrent intermediate files still need capacity checks.
    """
    services = model["services"]
    require("media-auth" not in services)
    for role in ("bot", "media"):
        env = services[role]["environment"]
        require(env["MAX_DOWNLOAD_MB"] == "64" and "MEDIA_PUBLIC_PREPARE_SOURCE_MB" not in env)
        env["MEDIA_PUBLIC_PREPARE_SOURCE_MB"] = "256"
    public = services["media"]
    # The predecessor has one slot. New workers serialize large sources
    # and reserve the second slot for overlapping bounded work.
    require(public["environment"]["MEDIA_SLOTS"] in {"1", "2"})
    require(public["environment"]["MEDIA_COMPUTE_PROCESSES"] == "1")
    require(str(public["mem_limit"]) == str(public["memswap_limit"]) == str(832 * 1024**2))
    require(public["tmpfs"] == ["/tmp:size=320m,mode=1777,nosuid,nodev,noexec"])
    public["tmpfs"] = ["/tmp:size=384m,mode=1777,nosuid,nodev,noexec"]
    return model


def prepare_model(
    release_dir: Path,
    verified_digests: Mapping[str, str],
    host: HostPins,
    *,
    authorized: Authorized | None = None,
) -> dict:
    """Consume only digests returned by signature verification, not a local manifest."""
    require(verified_digests.keys() == set(COMPOSE_ENV.values()))
    require(all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in verified_digests.values()))
    require(release_dir.is_absolute() and release_dir.resolve(strict=True) == release_dir)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(release_dir),
        "DOCKER_HOST": "unix:///dev/null",
        "COMPOSE_DISABLE_ENV_FILE": "1",
        **verified_digests,
        **host.compose_env(),
    }

    def render(files: tuple[str, ...], content: bytes | None = None) -> dict:
        output = subprocess.run(
            [
                "docker",
                "compose",
                "--project-directory",
                str(release_dir),
                "--env-file",
                os.devnull,
                "-p",
                PROJECT,
                *(arg for file in files for arg in ("-f", file)),
                "--profile",
                "isolated",
                "--profile",
                "backup",
                "config",
                "--format",
                "json",
            ],
            input=content,
            cwd=release_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=30,
        ).stdout
        return json.loads(output, object_pairs_hook=isolated_release.unique)

    compose_dir = isolated_release.COMPOSE_DIRECTORY
    base_files = (str(compose_dir / isolated_release.TEMPLATE.name), str(compose_dir / isolated_release.OVERLAY.name))
    base = render(base_files)
    require(base["services"].keys() == isolated_release.ROLES.keys())
    for name, role in isolated_release.ROLES.items():
        service = base["services"][name]
        digest = verified_digests[COMPOSE_ENV[role]]
        require(service["image"] == f"{REGISTRY}{PLANS['isolated'][role][3]}@sha256:{digest}")
        require(service["read_only"] is True and service["cap_drop"] == ["ALL"])
        require(service["pull_policy"] == "never" and not service.get("privileged") and "build" not in service)
    isolated_release.check_protected_model(base, env)
    isolated_preflight.topology(base, PROJECT)

    final = render((*base_files, str(compose_dir / PRODUCTION_OVERLAY)))
    edge = {"domain": host.domain, "caddy_sha256": host.caddy_sha256, "caddyfile": release_dir / "Caddyfile"}
    if authorized is None:
        check_production_edge(final, base, **edge)
        final = public_source_budget(cobalt_sockets(final))
        check_authorized_roundtrip(render(("-",), json.dumps(final).encode()), final)
        return final
    final = authorized_model(
        final, base, **edge, cookies=authorized.cookies, epoch=authorized.epoch, owners=authorized.owners
    )
    check_authorized_roundtrip(render(("-",), json.dumps(final).encode()), final)
    final = cobalt_sockets(final)
    check_authorized_roundtrip(render(("-",), json.dumps(final).encode()), final)
    return final
