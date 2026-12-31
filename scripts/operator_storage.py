"""Verify the recovery operator's local encrypted storage before receipt signing."""

import json
import os
import re
import stat
import struct
import subprocess
import sys
from pathlib import Path, PurePosixPath

_SYSTEM = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
_LUKS2 = re.compile(r"CRYPT-LUKS2-[0-9a-f]{32}-.+")
# Linux UAPI BTRFS_IOC_FS_INFO, struct btrfs_ioctl_fs_info_args (1024 bytes).
_BTRFS_FS_INFO = 0x8400941F


def _luks2_device(path: Path) -> bool:
    info = path.stat()
    if not stat.S_ISBLK(info.st_mode):
        return False

    device = _sys_device(info.st_rdev)
    uuid = device / "dm" / "uuid"
    return uuid.is_file() and bool(_LUKS2.fullmatch(uuid.read_text(encoding="ascii").strip()))


def _sys_device(number: int) -> Path:
    return Path("/sys/dev/block") / f"{os.major(number)}:{os.minor(number)}"


def _single_btrfs_device(path: Path) -> bool:
    import fcntl

    # fcntl needs a directory fd; Path.open() rejects directories.
    fd = os.open(path if path.is_dir() else path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        info = bytearray(1024)
        fcntl.ioctl(fd, _BTRFS_FS_INFO, info)
        return struct.unpack_from("=Q", info, 8)[0] == 1
    finally:
        os.close(fd)


def _require_luks2_mount(path: Path) -> None:
    result = subprocess.run(
        ["/usr/bin/findmnt", "--kernel", "--json", "--output", "SOURCE,FSTYPE", "--target", str(path)],
        capture_output=True,
        check=True,
        timeout=15,
        env=_SYSTEM,
    )
    mounts = json.loads(result.stdout)["filesystems"]
    if len(mounts) != 1:
        raise ValueError("Expected one operator filesystem")
    source = mounts[0]["source"].partition("[")[0]  # findmnt adds the Btrfs subvolume in brackets.
    filesystem = mounts[0]["fstype"]
    if (
        not source.startswith("/dev/")
        or filesystem not in {"btrfs", "ext4", "xfs", "f2fs"}
        or not _luks2_device(Path(source))
        or (filesystem == "btrfs" and not _single_btrfs_device(path))
    ):
        raise ValueError("Operator files require a direct LUKS2 filesystem")


def _check_swap() -> None:
    rows = Path("/proc/swaps").read_text(encoding="utf-8").splitlines()
    if not rows or rows[0].split() != ["Filename", "Type", "Size", "Used", "Priority"]:
        raise ValueError("Unable to verify operator swap")
    for row in rows[1:]:
        path, kind, *_ = row.split()
        # /proc/swaps always uses Unix syntax, independent of the test host.
        decoded = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), path)
        if not PurePosixPath(decoded).is_absolute():
            raise ValueError("Unrecognized operator swap")
        path = Path(decoded)
        if kind == "file":
            _require_luks2_mount(path)
            continue
        if kind != "partition":
            raise ValueError("Unrecognized operator swap")
        device = _sys_device(path.stat().st_rdev).resolve(strict=True)
        if re.fullmatch(r"zram[0-9]+", device.name):
            try:
                backing = (device / "backing_dev").read_text(encoding="ascii").strip()
            except FileNotFoundError:
                # A kernel without zram writeback has no backing_dev file.
                backing = "none"
            if backing == "none":
                continue
        if not _luks2_device(path):
            raise ValueError("Unencrypted operator swap")


def require_encrypted_home(*paths: Path) -> None:
    home = Path.home().resolve(strict=True)
    device = home.stat().st_dev
    for path in paths:
        if path != path.resolve(strict=True) or not path.is_relative_to(home) or path.stat().st_dev != device:
            raise ValueError("Operator files must be on the encrypted home filesystem")
    if sys.platform == "linux":
        _require_luks2_mount(home)
        _check_swap()
    elif sys.platform == "darwin":
        if device != Path("/System/Volumes/Data").stat().st_dev or not subprocess.run(
            ["/usr/bin/fdesetup", "status"], capture_output=True, check=True, timeout=15, env=_SYSTEM
        ).stdout.startswith(b"FileVault is On."):
            raise ValueError("FileVault must be on")
    else:
        raise ValueError("Operator signing requires Linux LUKS2 or macOS FileVault")
