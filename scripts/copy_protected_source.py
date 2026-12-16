"""Copy an already stopped legacy volume to operator-provisioned non-swappable RAM."""

import hmac
import os
import re
import stat
import sys
import time
from pathlib import Path

from scripts.host_maintenance import SOURCE
from scripts.protected_cutover_fence import CutoverPins, locked_cutover
from scripts.protected_first_start import OffsiteProof
from scripts.protected_writer_readiness import verify_cutover_readiness
from scripts.run_protected_migration import RestoredSource, _container, _docker, verify_backup_image
from scripts.verify_maintenance_receipt import verify_maintenance_receipt

MIB = 1024**2
# The copy runs under a 768 MiB cgroup. Leave room inside it for the copier
# even on a larger host; _scratch_identity also checks actual available RAM.
MAX_SCRATCH = 768 * MIB
RESERVE = 64 * MIB
SCRATCH = "/migration-scratch"
LEGACY = "/legacy-stopped"
READ_COPY = "/migration-copy"
# Used in the signed Backup Image with mountinfo from its own namespace.
MOUNT_CHECK = """
def require(ok):
    if not ok:
        raise ValueError("Private migration scratch check failed")

def tmpfs(path, access):
    options = [
        (fields[5].split(","), tail.split())
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
        for f, tail in [line.split(" - ", 1)]
        for fields in [f.split()]
        if fields[4] == str(path)
    ]
    require(len(options) == 1)
    mount_options, superblock = options[0]
    require(set((access, "nodev", "nosuid", "noexec")).issubset(mount_options))
    require(superblock[0] == "tmpfs" and "noswap" in superblock[2].split(","))
"""
# Probe only file metadata on read-only mounts. Charge all SQLite sidecars
# (including the entire WAL), all archival cache, per-file padding and 1%.
# The independent stopped-source checks in COPY remain authoritative.
LIVE_PROBE = (
    """
import json
import os
from pathlib import Path

from scripts.backup import DATABASE, DATABASE_FILES, estimate_stream_bytes

"""
    + MOUNT_CHECK
    + """
root, source = Path("/migration-scratch"), Path("/legacy-live")
tmpfs(root, "ro")
require(not list(root.iterdir()))
require(os.geteuid() == 10001 and os.statvfs(source).f_flag & os.ST_RDONLY)
require(os.stat(source).st_dev != os.stat(root).st_dev)
capacity = os.statvfs(root)
require(0 < capacity.f_frsize <= 4096)

def database_state():
    state = {}
    for name in DATABASE_FILES:
        try:
            info = (source / name).lstat()
        except FileNotFoundError:
            continue
        state[name] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    require(DATABASE in state and state[DATABASE][1] >= 4096)
    return state

before = database_state()
estimate = estimate_stream_bytes(source)
require(before == database_state())
print(json.dumps({"estimate": estimate, "free": capacity.f_bavail * capacity.f_frsize}))
"""
)

COPY = (
    """
import json
import os
import stat
import sys
from pathlib import Path

from core.paths import local_path
from scripts import protected_backup as vault
from scripts.backup import disposable_download_cache

"""
    + MOUNT_CHECK
    + """
os.umask(0o077)
root, source = Path("/migration-scratch"), Path("/legacy-stopped")
maximum, reserve = map(int, sys.argv[1:])
require(os.geteuid() == 10001 and os.statvfs(source).f_flag & os.ST_RDONLY)
require(os.stat(source).st_dev != os.stat(root).st_dev)
tmpfs(root, "rw")
vault.private(root)
require(not list(root.iterdir()))
capacity = os.statvfs(root)
require(0 < capacity.f_blocks * capacity.f_frsize <= maximum)

# The legacy image can use a 0755 data root, unlike the new private scratch.
# Select only names accepted by the existing migrator; never open logs or locks.
files, entries, allocated = {}, 0, 0
source_mount = vault._mount(source)

def failed(error):
    raise error

for directory, dirs, filenames in os.walk(source, followlinks=False, onerror=failed):
    for name in dirs + filenames:
        path = Path(directory) / name
        relative = path.relative_to(source).as_posix()
        info = path.lstat()
        entries += 1
        require(entries <= vault.MAX_FILES * 2 + 2 and vault._mount(path) == source_mount)
        if stat.S_ISDIR(info.st_mode):
            require(
                vault.DIRECTORY.fullmatch(relative)
                or vault.WORKING_DIR.fullmatch(relative)
                or disposable_download_cache(relative, directory=True)
            )
            continue
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        if disposable_download_cache(relative, directory=False):
            require(0 < info.st_size <= vault.MAX_BYTES)
            continue
        if vault.DIAGNOSTIC.fullmatch(relative):
            continue
        require(relative == vault.DATABASE or vault.BLOB.fullmatch(relative) or vault.WORKING_CACHE.fullmatch(relative))
        require(0 < info.st_size <= vault.MAX_BYTES and len(files) < vault.MAX_FILES)
        files[relative] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        allocated += info.st_size + capacity.f_frsize
require(vault.DATABASE in files and files[vault.DATABASE][2] >= 4096)
require(allocated + reserve <= capacity.f_bavail * capacity.f_frsize)
marker = root / ".reserved"
marker.touch(mode=0o600, exist_ok=False)
for name, stamp in files.items():
    original = local_path(source, name)
    target = local_path(root, name)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(original, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as reader, target.open("xb") as writer:
        info = os.fstat(reader.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) == stamp
        )
        vault.transfer(reader, writer, info.st_size)
        require(not reader.read(1))
marker.unlink()
print(json.dumps({"files": len(files), "bytes": allocated}))
"""
)

INSPECT = (
    """
import json
import sqlite3
from argparse import Namespace
from contextlib import closing
from pathlib import Path

from scripts import protected_migrate
from scripts.backup import DATABASE

"""
    + MOUNT_CHECK
    + """
root = Path("/migration-copy")
tmpfs(root, "ro")
result = protected_migrate.run(Namespace(command="inspect", source=root, stopped=True))
with closing(sqlite3.connect((root / DATABASE).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
    require(db.execute("PRAGMA user_version").fetchone() == (2,))
print(json.dumps(result))
"""
)


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _scratch_identity(scratch: Path, maximum: int, reserve: int, *, preflight: bool = True) -> tuple[str, int, int]:
    _require(
        bool(re.fullmatch(r"/[a-zA-Z0-9._/-]{1,250}", str(scratch))) and scratch.resolve(strict=True) == scratch,
        "Expected an exact preprovisioned private scratch mount",
    )
    info = scratch.lstat()
    mount = [
        (left.split(), right.split())
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
        for left, right in [line.split(" - ", 1)]
        if left.split()[4] == str(scratch)
    ]
    _require(len(mount) == 1, "The scratch path itself must be a mountpoint")
    fields, superblock = mount[0]
    size = os.statvfs(scratch)
    if preflight:
        available = re.search(r"^MemAvailable:\s+(\d+) kB$", Path("/proc/meminfo").read_text(), re.M)
        _require(
            available is not None
            and int(available[1]) * 1024 >= size.f_blocks * size.f_frsize + max(256 * MIB, reserve),
            "Insufficient present host RAM for stopped-source scratch and safety reserve",
        )
    _require(
        superblock[0] == "tmpfs"
        and "noswap" in superblock[2].split(",")
        and {"rw", "nodev", "nosuid", "noexec"}.issubset(fields[5].split(","))
        and stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and (info.st_uid, info.st_gid) == (10001, 10001)
        and 0 < size.f_blocks * size.f_frsize <= maximum
        and size.f_bavail * size.f_frsize > reserve,
        "Scratch is not private non-swappable tmpfs or has insufficient memory reserve",
    )
    return fields[0], info.st_dev, info.st_ino


def preflight_empty_scratch(scratch: Path, verified_backup_image: str, candidate_volume: str) -> None:
    """Reject an undersized private mount while the old service is still running."""
    _scratch_identity(scratch, MAX_SCRATCH, RESERVE)
    if candidate_volume.encode("ascii") in _docker("volume", "ls", "--format", "{{.Name}}").splitlines():
        raise ValueError("Protected destination volume already exists")
    # Docker can otherwise create a missing named volume, even for a read-only mount.
    _require(
        _docker("volume", "inspect", "--format", "{{.Driver}}", SOURCE).strip() == b"local", "Missing local source"
    )
    image = verify_backup_image(verified_backup_image)
    result = _container(
        image,
        [
            f"type=bind,source={scratch},target={SCRATCH},readonly,bind-recursive=disabled",
            f"type=volume,source={SOURCE},target=/legacy-live,readonly,volume-nocopy",
        ],
        LIVE_PROBE,
        seconds=60,
    )
    _require(
        isinstance(result, dict)
        and result.keys() == {"estimate", "free"}
        and all(type(value) is int and value > 0 for value in result.values())
        and result["estimate"] + RESERVE <= result["free"] <= MAX_SCRATCH,
        "Expected an empty private migration scratch large enough for the live source and reserve",
    )


def copy_migration_source(
    base: Path,
    pins: CutoverPins,
    offsite: OffsiteProof,
    *,
    old_container_id: str,
    old_image_id: str,
    scratch: Path,
    verified_backup_image: str,
    max_scratch_bytes: int = MAX_SCRATCH,
    reserve_bytes: int = RESERVE,
) -> RestoredSource:
    """Return a stopped source only after comparison with the signed Mac restore."""
    _require(sys.platform == "linux", "The protected source copy requires a Linux host")
    _require(
        pins.backup_sha256 is not None
        and (offsite.pins.commit, offsite.pins.snapshot_sha256) == (pins.commit, pins.backup_sha256)
        and bool(re.fullmatch(r"[a-f0-9]{64}", offsite.pins.source_sha256))
        and type(max_scratch_bytes) is int
        and type(reserve_bytes) is int
        and RESERVE <= reserve_bytes < max_scratch_bytes <= MAX_SCRATCH,
        "Source copy does not match the fenced snapshot or private scratch policy",
    )
    with locked_cutover(base) as fence:
        _require(fence.awaiting_first_writer(pins), "The stopped source is not tied to the durable fence")
        verify_maintenance_receipt(
            offsite.receipt, offsite.signature, offsite.public_key_der, offsite.pins, now=int(time.time())
        )
        verify_cutover_readiness(
            old_container_id=old_container_id,
            old_image_id=old_image_id,
            source_volume=pins.source_volume,
            candidate_volume=pins.candidate_volume,
            candidate_created=False,
        )
        identity = _scratch_identity(scratch, max_scratch_bytes, reserve_bytes)
        image = verify_backup_image(verified_backup_image)
        try:
            staged = _container(
                image,
                [
                    f"type=volume,source={pins.source_volume},target={LEGACY},readonly,volume-nocopy",
                    f"type=bind,source={scratch},target={SCRATCH},bind-recursive=disabled",
                ],
                COPY,
                (str(max_scratch_bytes), str(reserve_bytes)),
                seconds=180,
            )
            _require(
                isinstance(staged, dict) and type(staged.get("files")) is int and staged["files"] > 0,
                "Empty migration source copy",
            )
            # Host available RAM is checked against the prospective allocation
            # before copying, not a second time against the already allocated pages.
            _require(
                _scratch_identity(scratch, max_scratch_bytes, reserve_bytes, preflight=False) == identity,
                "Scratch mount changed",
            )
            verified = _container(
                image,
                [f"type=bind,source={scratch},target={READ_COPY},readonly,bind-recursive=disabled"],
                INSPECT,
                seconds=120,
            )
            _require(
                isinstance(verified, dict)
                and verified.keys() == {"source_sha256"}
                and isinstance(verified["source_sha256"], str)
                and hmac.compare_digest(verified["source_sha256"], offsite.pins.source_sha256),
                "Stopped source does not match the signed off-host restore",
            )
            _require(
                _scratch_identity(scratch, max_scratch_bytes, reserve_bytes, preflight=False) == identity,
                "Scratch mount changed during read-only verification",
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            raise ValueError("Source copy not verified; quarantine the private scratch and do not reuse it") from None
        return RestoredSource(scratch, pins.backup_sha256, offsite.pins.source_sha256)
