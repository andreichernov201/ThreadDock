"""Owner-local begin: prepare a maintenance session and capture ciphertext only."""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from scripts.host_maintenance import BASE, SOURCE, LegacyPins, stop_and_snapshot
from scripts.protected_cutover_fence import CutoverPins, FenceRefused

HEX = re.compile(r"[a-f0-9]{64}")
COMMIT = re.compile(r"[a-f0-9]{40}")
POLICY_SCHEMA = "threaddock-maintenance-policy-v1"
SESSION_SCHEMA = "threaddock-maintenance-session-v1"


@dataclass(frozen=True)
class Policy:
    schema: str
    commit: str
    manifest_sha256: str
    previous_commit: str
    old_container_id: str
    old_image_id: str
    candidate_volume: str
    recipient_sha256: str
    operator_key_sha256: str

    def __post_init__(self) -> None:
        if (
            self.schema != POLICY_SCHEMA
            or not COMMIT.fullmatch(self.commit)
            or not re.fullmatch(r"threaddock-protected-[a-z0-9][a-z0-9_-]{0,62}", self.candidate_volume)
            or self.commit == self.previous_commit
            or not all(
                HEX.fullmatch(v) for v in (self.manifest_sha256, self.recipient_sha256, self.operator_key_sha256)
            )
        ):
            raise ValueError("Invalid local maintenance policy")
        self.legacy()

    def legacy(self) -> LegacyPins:
        return LegacyPins(self.previous_commit, self.old_container_id, self.old_image_id)


@dataclass(frozen=True)
class Session:
    schema: str
    policy: Policy
    maintenance_nonce: str
    fence_started_at: int
    snapshot_sha256: str | None = None
    snapshot_created_at: int | None = None

    def __post_init__(self) -> None:
        if (
            self.schema != SESSION_SCHEMA
            or not HEX.fullmatch(self.maintenance_nonce)
            or type(self.fence_started_at) is not int
            or self.fence_started_at <= 0
            or (self.snapshot_sha256 is None) != (self.snapshot_created_at is None)
        ):
            raise ValueError("Invalid maintenance session")
        if self.snapshot_sha256 is not None and (
            not HEX.fullmatch(self.snapshot_sha256)
            or type(self.snapshot_created_at) is not int
            or self.snapshot_created_at < self.fence_started_at
        ):
            raise ValueError("Invalid captured maintenance session")


def _unique(items: list) -> dict:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate local maintenance metadata")
    return obj


def _directory(path: Path, *, private: bool = True) -> None:
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or (stat.S_IMODE(info.st_mode) != 0o700 if private else info.st_mode & 0o022)
    ):
        raise ValueError("Untrusted local maintenance directory")


def _file(path: Path, limit: int, *, private: bool = True) -> bytes:
    if path.resolve(strict=True) != path:
        raise ValueError("Untrusted local maintenance path")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or (stat.S_IMODE(info.st_mode) != 0o600 if private else info.st_mode & 0o022)
            or not 0 < info.st_size <= limit
        ):
            raise ValueError("Untrusted local maintenance file")
        data = stream.read(limit + 1)
        if len(data) != info.st_size or os.fstat(fd).st_mtime_ns != info.st_mtime_ns:
            raise ValueError("Local maintenance file changed")
        return data


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _encode(session: Session) -> bytes:
    return json.dumps(asdict(session), ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _store(directory: Path, session: Session, *, initial: bool) -> None:
    fd, temp = tempfile.mkstemp(prefix=".session.", dir=directory)
    path = Path(temp)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_encode(session))
            stream.flush()
            os.fsync(stream.fileno())
        target = directory / "session.json"
        if initial:
            os.link(path, target)
            path.unlink()
        else:
            os.replace(path, target)
        _sync(directory)
    finally:
        path.unlink(missing_ok=True)


def load_session(base: Path, commit: str) -> Session:
    """Load canonical owner-local state; callers still verify receipt and fence."""
    if not COMMIT.fullmatch(commit):
        raise ValueError("Invalid session commit")
    protected = base / "shared" / "protected"
    directory = protected / commit
    _directory(protected)
    _directory(directory)
    data = _file(directory / "session.json", 8192)
    raw = json.loads(data, object_pairs_hook=_unique)
    raw["policy"] = Policy(**raw["policy"])
    session = Session(**raw)
    if session.policy.commit != commit or _encode(session) != data:
        raise ValueError("Invalid canonical maintenance session")
    return session


def snapshot_path(base: Path, session: Session) -> Path:
    return base / "backups" / "protected" / f"{session.policy.commit}-{session.maintenance_nonce}.tar.age"


def begin(commit: str, verified_manifest_sha256: str) -> Session:
    if not COMMIT.fullmatch(commit) or not HEX.fullmatch(verified_manifest_sha256):
        raise ValueError("Invalid authenticated release pins")
    _directory(BASE, private=False)
    shared = BASE / "shared"
    protected = shared / "protected"
    _directory(shared, private=False)
    _directory(protected)
    policy = Policy(**json.loads(_file(protected / "maintenance-policy.json", 8192), object_pairs_hook=_unique))
    if (policy.commit, policy.manifest_sha256) != (commit, verified_manifest_sha256):
        raise ValueError("Local owner policy does not allow this authenticated release")
    manifest = BASE / "releases" / commit / "release-images.json"
    recipient_dir = shared / "backup-age"
    _directory(recipient_dir, private=False)
    recipients = _file(recipient_dir / "recipients.txt", 8192, private=False)
    if not (
        hmac.compare_digest(hashlib.sha256(_file(manifest, 16384, private=False)).hexdigest(), verified_manifest_sha256)
        and hmac.compare_digest(hashlib.sha256(recipients).hexdigest(), policy.recipient_sha256)
    ):
        raise ValueError("Staged manifest or backup recipients do not match owner pins")

    session = Session(SESSION_SCHEMA, policy, secrets.token_hex(32), int(time.time()))
    destination = snapshot_path(BASE, session)
    _directory(destination.parent)
    directory = protected / commit
    directory.mkdir(mode=0o700)
    _store(directory, session, initial=True)
    _sync(protected)

    pins = CutoverPins(commit, SOURCE, policy.candidate_volume)
    captured = stop_and_snapshot(
        pins,
        policy.legacy(),
        manifest=manifest,
        verified_manifest_sha256=verified_manifest_sha256,
        recipients=recipients,
        recipient_sha256=policy.recipient_sha256,
        destination=destination,
    )
    if captured.backup_sha256 is None or replace(captured, backup_sha256=None) != pins:
        raise ValueError("Captured snapshot does not match the maintenance session")
    session = replace(session, snapshot_sha256=captured.backup_sha256, snapshot_created_at=int(time.time()))
    _store(directory, session, initial=False)
    return session


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", help="Exact accepted release commit")
    parser.add_argument("verified_manifest_sha256", help="Manifest hash delivered by the verified production runner")
    args = parser.parse_args()
    try:
        session = begin(args.commit, args.verified_manifest_sha256)
    except (OSError, ValueError, TypeError, KeyError, FenceRefused, subprocess.SubprocessError):
        parser.exit(1, "Maintenance begin refused or interrupted; inspect local state before any retry.\n")
    print(
        json.dumps(
            {
                "snapshot_sha256": session.snapshot_sha256,
                "maintenance_nonce": session.maintenance_nonce,
                "snapshot_created_at": session.snapshot_created_at,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
