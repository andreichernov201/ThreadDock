"""Stop the pinned legacy writer and capture a protected maintenance snapshot."""

import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from scripts import maintenance_snapshot as backup
from scripts.isolated_release import read, unique
from scripts.protected_cutover_fence import CutoverPins, locked_cutover
from scripts.release_images import COMPOSE_ENV, PLANS, REGISTRY, compose_environment

BASE = Path("/opt/threaddock")
SOURCE = "threaddock_threaddock-data"
BOT = "/threaddock-bot-1"
HEX = re.compile(r"[a-f0-9]{64}")
# This projection does not request Config.Env or the contents of any secret.
INSPECT = """{{json .Id}}
{{json .Image}}
{{json .Name}}
{{json (index .Config.Labels "com.docker.compose.project")}}
{{json (index .Config.Labels "com.docker.compose.service")}}
{{json (index .Config.Labels "com.docker.compose.oneoff")}}
{{json .Mounts}}
{{json .HostConfig.RestartPolicy.Name}}
{{json .State.Status}}
{{json .State.ExitCode}}
{{json .State.OOMKilled}}
{{json .State.Error}}"""


@dataclass(frozen=True)
class LegacyPins:
    commit: str
    container_id: str
    image_id: str

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-f0-9]{40}", self.commit)
            or not HEX.fullmatch(self.container_id)
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", self.image_id)
        ):
            raise ValueError("Invalid trusted legacy identity")


def _docker(*args: str, timeout: int = 15) -> bytes:
    return backup._local_run(
        [*backup.DOCKER, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=timeout,
    ).stdout


def _legacy_state(legacy: LegacyPins) -> tuple[str, str, int, bool, str]:
    values = [
        json.loads(line)
        for line in _docker("container", "inspect", "--format", INSPECT, legacy.container_id).splitlines()
    ]
    if len(values) != 12 or values[:6] != [legacy.container_id, legacy.image_id, BOT, "threaddock", "bot", "False"]:
        raise ValueError("Legacy identity or Compose labels differ")
    mounts = values[6]
    data = [item for item in mounts if item["Destination"] == "/app/data"]
    if len(data) != 1 or (data[0].get("Type"), data[0].get("Name"), data[0].get("RW")) != ("volume", SOURCE, True):
        raise ValueError("Unexpected legacy source volume")
    return tuple(values[7:])


def _assert_current(legacy: LegacyPins) -> None:
    release = BASE / "releases" / legacy.commit
    if (BASE / "current").resolve(strict=True) != release or release.resolve(strict=True) != release:
        raise ValueError("Current release does not match the previous release pin")
    fd = os.open(release / "image.env", os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise ValueError("Untrusted previous image configuration")
        text = stream.read(1024)
    match = re.fullmatch(rb"THREDDOCK_IMAGE=(ghcr\.io/andreichernov201/threaddock@sha256:[a-f0-9]{64})\n", text)
    if (
        not match
        or json.loads(_docker("image", "inspect", "--format", "{{json .Id}}", match[1].decode())) != legacy.image_id
    ):
        raise ValueError("Previous image is absent or not pinned to the running container")


def _pinned_images(commit: str, manifest: Path, verified_manifest_sha256: str) -> dict[str, str]:
    # The protected GitHub job supplies the verified SHA via authenticated SSH.
    # No registry signing tools or long-lived GitHub token are needed on the VPS.
    raw = read(manifest)
    if not HEX.fullmatch(verified_manifest_sha256) or not hmac.compare_digest(
        hashlib.sha256(raw).hexdigest(), verified_manifest_sha256
    ):
        raise ValueError("Manifest differs from the signed GitHub handoff")
    verified = compose_environment(json.loads(raw, object_pairs_hook=unique), commit)
    return {
        role: f"{REGISTRY}{entry[3]}@sha256:{verified[COMPOSE_ENV[role]]}" for role, entry in PLANS["isolated"].items()
    }


def _verify_images(pins: CutoverPins, manifest: Path, verified_manifest_sha256: str) -> str:
    images = _pinned_images(pins.commit, manifest, verified_manifest_sha256)
    for reference in images.values():
        local_digests = json.loads(_docker("image", "inspect", "--format", "{{json .RepoDigests}}", reference))
        if not isinstance(local_digests, list) or reference not in local_digests:
            raise ValueError("Verified release image must be preloaded")
    return images["backup"]


def _legacy_backup_quiet() -> None:
    marker = BASE / "shared" / "offsite" / "restart-pending"
    if os.path.lexists(marker):
        raise ValueError("Resolve the legacy backup recovery marker before maintenance")
    for unit in ("threaddock-backup.timer", "threaddock-backup.service", "threaddock-backup-recover.service"):
        result = subprocess.run(
            ["systemctl", "show", "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState", unit],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if (
            fields.get("ActiveState") != "inactive"
            or fields.get("LoadState") not in {"not-found", "masked", "loaded"}
            or fields.get("UnitFileState", "") not in {"", "disabled", "masked", "static"}
        ):
            raise ValueError("Disable legacy backup and recovery units before protected maintenance")


def _preflight(image: str, recipients: bytes, digest: str, destination: Path, reserve_bytes: int) -> None:
    directory = destination.parent
    info = directory.lstat()
    if (
        directory != directory.resolve(strict=True)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
        or os.path.lexists(destination)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,142}\.tar\.age", destination.name)
        or reserve_bytes < 256 * 1024**2
        or not 0 < len(recipients) <= 8192
        or not re.fullmatch(
            rb"age1[023456789acdefghjklmnpqrstuvwxyz]{58}(?:\nage1[023456789acdefghjklmnpqrstuvwxyz]{58}){0,15}\n?",
            recipients,
        )
        or not hmac.compare_digest(hashlib.sha256(recipients).hexdigest(), digest)
    ):
        raise ValueError("Backup destination or recipient pins failed preflight")

    # Read volume metadata only while live: no application DB connection or output file.
    volume_info = json.loads(_docker("volume", "inspect", "--format", "{{json .Driver}}", SOURCE))
    if volume_info != "local":
        raise ValueError("Unexpected production volume driver")
    args = backup._command(SOURCE, image, directory, backup.ESTIMATE)[len(backup.DOCKER) :]
    recipient_index = args.index(f"type=bind,source={directory},target=/recipients.txt,readonly")
    if args[recipient_index - 1] != "--mount":
        raise ValueError("Unexpected estimate command")
    del args[recipient_index - 1 : recipient_index + 1]
    size = _docker(*args, timeout=120)
    if not re.fullmatch(rb"[1-9][0-9]{0,18}\n", size):
        raise ValueError("Invalid estimate for live source")
    # Leave room for ciphertext, the separately restored source, and the
    # existing migrator's four-times-source free-space check.
    if shutil.disk_usage(directory).free < 6 * int(size) + reserve_bytes:
        raise ValueError("Insufficient reserve for snapshot and migration")


def stop_and_snapshot(
    pins: CutoverPins,
    legacy: LegacyPins,
    *,
    manifest: Path,
    verified_manifest_sha256: str,
    recipients: bytes,
    recipient_sha256: str,
    destination: Path,
    reserve_bytes: int = 512 * 1024**2,
) -> CutoverPins:
    """No automatic restart or retry after begin. A failure leaves the fence in force."""
    if (
        pins.source_volume != SOURCE
        or pins.backup_sha256 is not None
        or not destination.is_relative_to(BASE / "backups")
    ):
        raise ValueError("Invalid production snapshot scope")
    with locked_cutover(BASE) as fence:
        _legacy_backup_quiet()
        _assert_current(legacy)
        state = _legacy_state(legacy)
        if state[0] not in ("always", "unless-stopped") or state[1] != "running":
            raise ValueError("Legacy writer is not in the expected initial state")
        image = _verify_images(pins, manifest, verified_manifest_sha256)
        _preflight(image, recipients, recipient_sha256, destination, reserve_bytes)
        _assert_current(legacy)
        if _legacy_state(legacy) != state:
            raise ValueError("Legacy state changed during preflight")

        fence.begin(pins)
        _docker("update", "--restart", "no", legacy.container_id)
        if _legacy_state(legacy)[:2] != ("no", "running"):
            raise ValueError("Could not verify old restart policy was disabled")
        _docker("stop", "--time", "45", legacy.container_id, timeout=65)

        def prove_stopped() -> bool:
            _assert_current(legacy)
            return fence.awaiting_snapshot(pins) and _legacy_state(legacy) == ("no", "exited", 0, False, "")

        digest = backup.snapshot(
            volume=SOURCE,
            verified_backup_image=image,
            recipients=recipients,
            recipient_sha256=recipient_sha256,
            destination=destination,
            prove_quiescence=prove_stopped,
            reserve_bytes=reserve_bytes,
        )
        captured = replace(pins, backup_sha256=digest)
        fence.bind_backup(captured)
        return captured


def prefetch(commit: str, verified_manifest_sha256: str) -> None:
    """Pull only the authenticated release references with the runner's temporary login."""
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Invalid protected release commit")
    release = BASE / "releases" / commit
    credential_dir = Path(os.environ["DOCKER_CONFIG"])
    info = credential_dir.lstat()
    if (
        release != release.resolve(strict=True)
        or credential_dir.parent != Path("/tmp")
        or not re.fullmatch(r"threaddock-pull\.[a-zA-Z0-9]{8}", credential_dir.name)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("Untrusted release or temporary registry credential directory")
    for reference in _pinned_images(commit, release / "release-images.json", verified_manifest_sha256).values():
        subprocess.run(
            [*backup.DOCKER, "pull", reference],
            env={"PATH": os.environ["PATH"], "LC_ALL": "C", "DOCKER_CONFIG": str(credential_dir)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
            check=True,
        )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Preload a checked isolated release without changing services")
    parser.add_argument("commit")
    parser.add_argument("manifest_sha256")
    args = parser.parse_args()
    try:
        prefetch(args.commit, args.manifest_sha256)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(1, "Protected images could not be preloaded. No service was changed.\n")
