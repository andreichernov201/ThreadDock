"""Finish an existing fenced maintenance transaction, never prepare or restore one."""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from scripts.activate_protected_production import activate_protected, compose_sha256
from scripts.host_maintenance import LegacyPins, _docker, _legacy_backup_quiet
from scripts.isolated_release import unique
from scripts.prepare_protected_production import Authorized, HostPins, prepare_model
from scripts.protected_cutover_fence import CutoverPins
from scripts.protected_first_start import OffsiteProof
from scripts.protected_writer_readiness import _template
from scripts.release_images import compose_environment
from scripts.run_protected_migration import MigrationPins, MigrationReceipt, verify_migrated_volume
from scripts.verify_maintenance_receipt import ReceiptPins

CERTIFICATES = {"/data": "threaddock_caddy-data", "/config": "threaddock_caddy-config"}
DISABLED = {"Name": "no", "MaximumRetryCount": 0}
CADDY_FIELDS = (
    ".Id",
    ".Image",
    ".Name",
    '.Config.Labels "com.docker.compose.project"',
    '.Config.Labels "com.docker.compose.service"',
    '.Config.Labels "com.docker.compose.oneoff"',
    ".State.Status",
    ".State.Running",
    ".State.Restarting",
    ".State.Pid",
    ".HostConfig.RestartPolicy",
    ".Mounts",
)


@dataclass(frozen=True)
class LegacyCaddy:
    container_id: str
    image_id: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-f0-9]{64}", self.container_id) or not re.fullmatch(
            r"sha256:[a-f0-9]{64}", self.image_id
        ):
            raise ValueError("Invalid trusted legacy HTTPS identity")


@dataclass(frozen=True)
class ActivationPlan:
    """Trusted local inputs selected independently of the files they authenticate."""

    cutover: CutoverPins
    legacy: LegacyPins
    caddy: LegacyCaddy
    host: HostPins
    offsite: ReceiptPins
    migration: MigrationReceipt
    expected_source_sha256: str
    authorized: Authorized | None
    omit_legacy_session: bool = False


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _file(path: Path, limit: int, *, private: bool = False) -> bytes:
    try:
        _require(path.resolve(strict=True) == path, "Unexpected protected handoff path")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_nlink == 1
                and not info.st_mode & (0o077 if private else 0o022)
                and 0 < info.st_size <= limit,
                "Untrusted protected handoff file",
            )
            data = stream.read(limit + 1)
            _require(
                len(data) == info.st_size and os.fstat(stream.fileno()).st_mtime_ns == info.st_mtime_ns,
                "Protected handoff file changed during the check",
            )
            return data
    except OSError:
        raise ValueError("Required protected handoff file unavailable") from None


def _current(base: Path, previous: Path) -> None:
    current = base / "current"
    _require(
        current.is_symlink() and current.resolve(strict=True) == previous and previous.resolve(strict=True) == previous,
        "Legacy current release does not match the previous release pin",
    )


def _legacy_cookie_present(legacy: LegacyPins) -> bool:
    container, image, mounts = json.loads(
        _docker("container", "inspect", "--format", _template((".Id", ".Image", ".Mounts")), legacy.container_id)
    )
    _require((container, image) == (legacy.container_id, legacy.image_id), "Legacy bot identity changed")
    cookies = [mount for mount in mounts if mount["Destination"] == "/run/secrets/cookies.txt"]
    _require(
        not cookies or len(cookies) == 1 and cookies[0]["Type"] == "bind" and cookies[0]["RW"] is False,
        "Unexpected legacy authorization mount",
    )
    return bool(cookies)


def _check_legacy_session(legacy: LegacyPins, authorized: Authorized | None, *, omit_legacy_session: bool) -> None:
    present = _legacy_cookie_present(legacy)
    _require(
        (present and authorized is None) if omit_legacy_session else present == (authorized is not None),
        "Legacy authorized downloads must be preserved explicitly or omitted by local policy",
    )


def _caddy_state(legacy: LegacyCaddy, previous: Path) -> tuple[bool, dict]:
    container, image, name, project, role, oneoff, status, running, restarting, pid, policy, mounts = json.loads(
        _docker("container", "inspect", "--format", _template(CADDY_FIELDS), legacy.container_id)
    )
    _require(
        (container, image, name, project, role, oneoff)
        == (legacy.container_id, legacy.image_id, "/threaddock-caddy-1", "threaddock", "caddy", "False"),
        "Legacy HTTPS identity changed",
    )
    destinations = {mount["Destination"]: mount for mount in mounts}
    _require(
        len(mounts) == 3 and destinations.keys() == CERTIFICATES.keys() | {"/etc/caddy/Caddyfile"},
        "Unexpected legacy HTTPS mounts",
    )
    configuration = destinations["/etc/caddy/Caddyfile"]
    _require(
        configuration["Type"] == "bind"
        and configuration["Source"] == str(previous / "Caddyfile")
        and configuration["RW"] is False
        and all(
            mount["Type"] == "volume" and mount.get("Name") == expected and mount["RW"] is True
            for dest, expected in CERTIFICATES.items()
            for mount in (destinations[dest],)
        ),
        "Legacy HTTPS mount pins do not match",
    )
    _require(
        type(pid) is int
        and restarting is False
        and (
            running is True
            and status == "running"
            and pid > 0
            or running is False
            and status == "exited"
            and pid == 0
            and policy == DISABLED
        ),
        "Legacy HTTPS is not in a controllable state",
    )
    return running, policy


def _require_caddy_certificate_holders(legacy: LegacyCaddy) -> None:
    for volume in CERTIFICATES.values():
        holders = _docker("container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"volume={volume}")
        _require(holders.splitlines() == [legacy.container_id.encode()], "Unexpected HTTPS certificate volume holders")


def _stop_legacy_caddy(legacy: LegacyCaddy, previous: Path) -> None:
    _require_caddy_certificate_holders(legacy)
    running, policy = _caddy_state(legacy, previous)
    if not running:
        return
    _require(
        policy
        in (DISABLED, {"Name": "always", "MaximumRetryCount": 0}, {"Name": "unless-stopped", "MaximumRetryCount": 0}),
        "Unexpected legacy HTTPS restart policy",
    )
    if policy != DISABLED:
        _docker("container", "update", "--restart", "no", legacy.container_id)
        _require(_caddy_state(legacy, previous) == (True, DISABLED), "Could not verify the legacy HTTPS fence")
    _docker("container", "stop", "--time", "35", legacy.container_id, timeout=50)
    _require(_caddy_state(legacy, previous) == (False, DISABLED), "Could not verify legacy HTTPS shutdown")


def _publish(base: Path, previous: Path, release: Path) -> None:
    _current(base, previous)
    fd = os.open(base, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY)
    name = ".current-protected-" + secrets.token_hex(12)
    try:
        os.symlink(str(release.relative_to(base)), name, dir_fd=fd)
        try:
            os.replace(name, "current", src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(fd)
    _require((base / "current").resolve(strict=True) == release, "Protected release pointer not confirmed")


def finish_protected_release(base: Path, plan: ActivationPlan) -> str:
    _require(sys.platform == "linux", "Protected activation requires a Linux host")
    pins, host, offsite = plan.cutover, plan.host, plan.offsite
    _require(
        base.resolve(strict=True) == base
        and pins.source_volume == "threaddock_threaddock-data"
        and pins.backup_sha256 is not None
        and (offsite.commit, offsite.snapshot_sha256) == (pins.commit, pins.backup_sha256)
        and host.volume == pins.candidate_volume
        and plan.legacy.commit != pins.commit,
        "Protected activation does not match the fenced transaction",
    )
    migration = MigrationPins(
        pins.backup_sha256, pins.candidate_volume, host.generation, host.database_version, host.attachment_version
    )
    _require(
        plan.migration.pins == migration
        and bool(re.fullmatch(r"[a-f0-9]{64}", plan.expected_source_sha256))
        and hmac.compare_digest(plan.migration.source_sha256, plan.expected_source_sha256)
        and hmac.compare_digest(offsite.source_sha256, plan.expected_source_sha256),
        "Migration is not tied to the independently pinned restored source",
    )
    shared = base / "shared"
    protected = shared / "protected"
    paths = (host.core_env, host.key_directory)
    if plan.authorized is not None:
        paths += (plan.authorized.cookies,)
    _require(
        all(path.is_relative_to(protected) and ".." not in path.parts for path in paths)
        and host.recipients.is_relative_to(shared)
        and ".." not in host.recipients.parts,
        "Protected runtime paths are outside the approved host area",
    )
    release = base / "releases" / pins.commit
    previous = base / "releases" / plan.legacy.commit
    packet = protected / pins.commit / "offsite-receipt"
    try:
        info = packet.lstat()
        canonical = packet.resolve(strict=True)
    except OSError:
        raise ValueError("Required off-host receipt directory unavailable") from None
    _require(
        canonical == packet
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o700,
        "Untrusted or incomplete off-host receipt directory",
    )
    manifest = _file(release / "release-images.json", 16384)
    _require(
        hmac.compare_digest(hashlib.sha256(manifest).hexdigest(), offsite.manifest_sha256),
        "Image manifest differs from the verified release",
    )
    document = json.loads(manifest, object_pairs_hook=unique)
    digests = compose_environment(document, pins.commit)
    proof = OffsiteProof(
        _file(packet / "receipt.json", 8192, private=True),
        _file(packet / "receipt.sig", 64, private=True),
        _file(packet / "operator.der", 44, private=True),
        offsite,
    )
    model = prepare_model(release, digests, host, authorized=plan.authorized)

    def verify(expected: CutoverPins) -> bool:
        _legacy_backup_quiet()
        _current(base, previous)
        _require(
            _file(shared / "web-origin", 1024).strip() == f"https://{host.domain}".encode(),
            "Established HTTPS origin changed",
        )
        _check_legacy_session(plan.legacy, plan.authorized, omit_legacy_session=plan.omit_legacy_session)
        return expected == pins and verify_migrated_volume(
            plan.migration, migration, keys=host.key_directory, verified_backup_image=document["images"]["backup"]
        )

    def ingress(expected: CutoverPins) -> None:
        _require(expected == pins, "HTTPS switch does not match the cutover")
        _stop_legacy_caddy(plan.caddy, previous)

    def publish(expected: CutoverPins) -> None:
        _require(expected == pins, "Publication does not match the cutover")
        _publish(base, previous, release)

    return activate_protected(
        model,
        base,
        release,
        pins,
        proof,
        verified_model_sha256=compose_sha256(model),
        verified_images=document["images"],
        caddy_image="docker.io/library/caddy@sha256:" + host.caddy_sha256,
        archive_domain=host.domain,
        old_container_id=plan.legacy.container_id,
        old_image_id=plan.legacy.image_id,
        verify_migration=verify,
        switch_ingress=ingress,
        publish_current=publish,
    )
