"""Offline publication of the reviewed migrator's ciphertext into a new local Docker volume."""

import json
import os
import re
import secrets
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from scripts.protected_writer_readiness import DOCKER_SOCKET, _template

ATTEMPT = "org.threaddock.migration-attempt"
HEX = re.compile(r"[a-f0-9]{64}")
VOLUME = re.compile(r"threaddock-protected-[a-z0-9][a-z0-9_-]{0,62}")
BACKUP_IMAGE = re.compile(r"ghcr\.io/andreichernov201/threaddock/backup@sha256:[a-f0-9]{64}")
DATA = "/candidate-volume"
KEYS = "/mounted-keys"
SOURCE = "/restored-source"

# Only the newly allocated, empty destination is mounted during this UID setup.
BOOTSTRAP = """
import os
from pathlib import Path
p = Path("/candidate-volume")
if os.geteuid() != 0 or list(p.iterdir()):
    raise SystemExit(4)
fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    os.fchmod(fd, 0o700)
    os.fchown(fd, 10001, 10001)
    os.fsync(fd)
finally:
    os.close(fd)
"""

# Runs inside the immutable Backup Image, using its versioned migration and
# inventory code. No tables or attachment bytes are copied by this wrapper.
OPERATE = """
import json
import os
import sys
from argparse import Namespace
from contextlib import closing
from pathlib import Path

from scripts import protected_backup as vault, protected_migrate as migration
from storage.keys import CoreKeys, FileKeyProvider, KeyID

os.umask(0o077)
require = migration.require
mode, source_sha, tree_sha, generation, database, attachment = sys.argv[1:]
dbv, atv, gen = int(database), int(attachment), int(generation)
root, pins, source = map(Path, ("/candidate-volume", "/mounted-keys", "/restored-source"))
readonly = lambda path: bool(os.statvfs(path).f_flag & os.ST_RDONLY)
require(os.geteuid() == 10001 and readonly(pins))
vault.private(root)

def verify_binding(directory):
    provider = FileKeyProvider(pins, directory)
    provider.require_only(KeyID("database", dbv), KeyID("attachments", atv))
    keys = CoreKeys.load(provider, database_version=dbv, attachment_version=atv, expected_generation=gen)
    with closing(keys.open_existing(directory / vault.DATABASE, readonly=True)):
        pass

if mode == "verify":
    require(readonly(root))
    require(vault.fingerprint(vault.inventory(root)) == tree_sha)
    verify_binding(root)
    print(json.dumps({"tree_sha256": tree_sha, "storage_generation": gen}))
else:
    require(mode == "prepare" and not readonly(root) and readonly(source) and not list(root.iterdir()))
    marker, attempt = root / ".incomplete", root / ".migration"
    marker.touch(mode=0o600, exist_ok=False)
    vault.sync_directory(root)
    completed = False
    try:
        base = dict(source=source, stopped=True)
        require(migration.run(Namespace(command="inspect", **base)) == {"source_sha256": source_sha})
        result = migration.run(Namespace(
            command="prepare", destination=attempt, source_sha256=source_sha,
            key_directory=pins, database_version=dbv, attachment_version=atv,
            storage_generation=gen, **base,
        ))
        require(result["storage_generation"] == gen and result["compared_rows"] > 0)
        final = attempt / "candidate"
        require(vault.fingerprint(vault._inventory(final, durable=True)) == result["tree_sha256"])
        verify_binding(final)
        for child in final.iterdir():
            child.rename(root / child.name)
        final.rmdir()
        attempt.rmdir()
        verify_binding(root)
        marker.unlink()
        require(vault.fingerprint(vault._inventory(root, durable=True)) == result["tree_sha256"])
        print(json.dumps(result, sort_keys=True), flush=True)
        completed = True
    finally:
        if not completed:
            marker.touch(mode=0o600, exist_ok=True)
            vault.sync_directory(root)
"""


class OfflineMigrationRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class MigrationPins:
    snapshot_sha256: str
    candidate_volume: str
    generation: int
    database_version: int
    attachment_version: int


@dataclass(frozen=True)
class RestoredSource:
    directory: Path
    snapshot_sha256: str
    source_sha256: str


@dataclass(frozen=True)
class MigrationReceipt:
    pins: MigrationPins
    source_sha256: str
    tree_sha256: str
    attempt: str
    compared_rows: int


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise OfflineMigrationRefused(message)


def _docker(*args: str, timeout: int = 20) -> bytes:
    _require(sys.platform == "linux", "Offline Docker migration is supported only on Linux hosts")
    try:
        return subprocess.run(
            ["docker", "--host", "unix://" + DOCKER_SOCKET, *args],
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
            capture_output=True,
            check=True,
            timeout=timeout,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise OfflineMigrationRefused("Offline migration Docker command failed") from None


def _validated_image(pins: MigrationPins, backup_image: str) -> str:
    _require(
        bool(HEX.fullmatch(pins.snapshot_sha256))
        and bool(VOLUME.fullmatch(pins.candidate_volume))
        and all(
            type(value) is int and 0 < value < 2**bits
            for value, bits in ((pins.generation, 63), (pins.database_version, 32), (pins.attachment_version, 32))
        ),
        "Invalid offline migration pins",
    )
    return verify_backup_image(backup_image)


def verify_backup_image(backup_image: str) -> str:
    _require(bool(BACKUP_IMAGE.fullmatch(backup_image)), "Unpinned Backup Image")
    image, refs = json.loads(_docker("image", "inspect", "--format", _template((".Id", ".RepoDigests")), backup_image))
    _require(
        bool(re.fullmatch(r"sha256:[a-f0-9]{64}", image)) and backup_image in (refs or []),
        "Verified Backup Image is not available locally",
    )
    return image


def _root() -> Path:
    raw = json.loads(_docker("info", "--format", "{{json .DockerRootDir}}"))
    root = Path(raw)
    _require(root.is_absolute() and ".." not in root.parts and str(root) == raw, "Unknown Docker root")
    return root


def _private_path(path: Path, docker_root: Path) -> None:
    try:
        info = path.lstat()
        valid = (
            path.resolve(strict=True) == path
            and not path.is_relative_to(docker_root)
            and not docker_root.is_relative_to(path)
            and not any(ch in str(path) for ch in ",\r\n")
            and stat.S_ISDIR(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o700
            and (info.st_uid, info.st_gid) == (10001, 10001)
        )
    except OSError:
        valid = False
    _require(valid, "Expected a separate owner-only restored source or key directory")


def _volume(pins: MigrationPins, attempt: str, root: Path) -> None:
    name = pins.candidate_volume
    fields = (".Name", ".Driver", ".Scope", ".Options", ".Mountpoint", f'.Labels "{ATTEMPT}"')
    found, driver, scope, options, path, label = json.loads(
        _docker("volume", "inspect", "--format", _template(fields), name)
    )
    _require(
        (found, driver, scope, path, label) == (name, "local", "local", str(root / "volumes" / name / "_data"), attempt)
        and options in (None, {}),
        "Candidate volume identity changed",
    )
    _require(
        not _docker("container", "ls", "--all", "--quiet", "--filter", f"volume={name}").strip(),
        "Candidate volume has another Docker holder",
    )


def _container(
    image: str, mounts: list[str], code: str, arguments: tuple[str, ...] = (), *, seconds: int, provision: bool = False
) -> dict | None:
    command = [
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--log-driver",
        "none",
        "--no-healthcheck",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--pids-limit",
        "32",
        "--cpus",
        "0.8",
        "--memory",
        "768m",
        "--memory-swap",
        "768m",
        "--ulimit",
        "core=0:0",
        "--user",
        "0:0" if provision else "10001:10001",
    ]
    if provision:
        command += ["--cap-add", "CHOWN"]
    for mount in mounts:
        command += ["--mount", mount]
    command += [
        "--entrypoint",
        "/usr/bin/timeout",
        image,
        "-k",
        "5",
        str(seconds),
        "python",
        "-B",
        "-c",
        code,
        *arguments,
    ]
    raw = _docker(*command, timeout=seconds + 20)
    _require(len(raw) <= 8192, "Unexpected offline migration output")
    return json.loads(raw) if raw else None


def _args(pins: MigrationPins, mode: str, source: str, tree: str) -> tuple[str, ...]:
    return mode, source, tree, str(pins.generation), str(pins.database_version), str(pins.attachment_version)


def _candidate(pins: MigrationPins, *, readonly: bool = False) -> str:
    return f"type=volume,source={pins.candidate_volume},target={DATA},volume-nocopy" + (",readonly" if readonly else "")


def _keys(keys: Path) -> str:
    return f"type=bind,source={keys},target={KEYS},readonly,bind-recursive=disabled"


def migrate_into_new_volume(
    restored: RestoredSource, pins: MigrationPins, *, keys: Path, verified_backup_image: str
) -> MigrationReceipt:
    """The trusted restore step supplies the snapshot/chosen copy linkage. Hold the maintenance lock."""
    _require(
        restored.snapshot_sha256 == pins.snapshot_sha256 and bool(HEX.fullmatch(restored.source_sha256)),
        "Restored source does not match the approved snapshot",
    )
    image = _validated_image(pins, verified_backup_image)
    root = _root()
    _private_path(restored.directory, root)
    _private_path(keys, root)
    _require(
        not restored.directory.is_relative_to(keys) and not keys.is_relative_to(restored.directory),
        "Restored source and keys must be separate",
    )
    name = pins.candidate_volume
    _require(
        name.encode() not in _docker("volume", "ls", "--quiet").splitlines(), "Never reuse an existing candidate volume"
    )
    nonce = secrets.token_hex(16)
    try:
        _require(
            _docker("volume", "create", "--driver", "local", "--label", f"{ATTEMPT}={nonce}", name).strip()
            == name.encode(),
            "Unexpected candidate volume creation result",
        )
        _volume(pins, nonce, root)
        _container(image, [_candidate(pins)], BOOTSTRAP, seconds=15, provision=True)
        result = _container(
            image,
            [
                _candidate(pins),
                f"type=bind,source={restored.directory},target={SOURCE},readonly,bind-recursive=disabled",
                _keys(keys),
            ],
            OPERATE,
            _args(pins, "prepare", restored.source_sha256, ""),
            seconds=600,
        )
        _require(
            isinstance(result, dict)
            and set(result) == {"source_sha256", "tree_sha256", "storage_generation", "compared_rows", "promoted"}
            and result["source_sha256"] == restored.source_sha256
            and type(result["storage_generation"]) is int
            and result["storage_generation"] == pins.generation
            and isinstance(result["tree_sha256"], str)
            and bool(HEX.fullmatch(result["tree_sha256"]))
            and type(result["compared_rows"]) is int
            and result["compared_rows"] > 0
            and type(result["promoted"]) is int
            and result["promoted"] >= 0,
            "Incomplete or inconsistent offline migration receipt",
        )
        receipt = MigrationReceipt(pins, restored.source_sha256, result["tree_sha256"], nonce, result["compared_rows"])
        verify_migrated_volume(receipt, pins, keys=keys, verified_backup_image=verified_backup_image)
        return receipt
    except (OfflineMigrationRefused, KeyError, TypeError, ValueError):
        raise OfflineMigrationRefused(
            "Offline migration not confirmed; quarantine the candidate volume, never reuse it"
        ) from None


def verify_migrated_volume(
    receipt: MigrationReceipt, pins: MigrationPins, *, keys: Path, verified_backup_image: str
) -> bool:
    """Read-only activation evidence; only a trusted receipt from this maintenance attempt qualifies."""
    _require(
        receipt.pins == pins
        and bool(HEX.fullmatch(receipt.source_sha256))
        and bool(HEX.fullmatch(receipt.tree_sha256))
        and bool(re.fullmatch(r"[a-f0-9]{32}", receipt.attempt))
        and type(receipt.compared_rows) is int
        and receipt.compared_rows > 0,
        "Migration receipt does not match trusted pins",
    )
    image = _validated_image(pins, verified_backup_image)
    root = _root()
    _private_path(keys, root)
    _volume(pins, receipt.attempt, root)
    result = _container(
        image,
        [_candidate(pins, readonly=True), _keys(keys)],
        OPERATE,
        _args(pins, "verify", receipt.source_sha256, receipt.tree_sha256),
        seconds=90,
    )
    _require(
        isinstance(result, dict)
        and type(result.get("storage_generation")) is int
        and result == {"tree_sha256": receipt.tree_sha256, "storage_generation": pins.generation},
        "Candidate tree or storage generation not verified",
    )
    _volume(pins, receipt.attempt, root)
    return True
