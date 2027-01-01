"""Private, disk-backed work areas for isolated public media."""

import os
import re
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path

from core.paths import local_path


def require_disk_spool(root: Path, *, needed: int, separate_from: tuple[Path, ...] = ()) -> Path:
    if root.resolve(strict=True) != root or not root.is_absolute() or root == root.parent:
        raise ValueError("The media spool requires a dedicated absolute path")
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("The media spool must be a private directory owned by its service")
    # Reject overlap with private storage and exact aliases of mounted paths.
    for directory in separate_from:
        directory = directory.resolve(strict=True)
        if root.is_relative_to(directory) or directory.is_relative_to(root) or root.samefile(directory):
            raise ValueError("The media spool must be separate from storage and Local Bot API files")
    if os.name == "posix" and Path("/proc/self/mountinfo").is_file():
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            head, _, tail = line.partition(" - ")
            fields, filesystem = head.split(), tail.split()
            if len(fields) < 5 or not filesystem:
                continue
            mountpoint = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
            if mountpoint == root.as_posix():
                if filesystem[0] in {"tmpfs", "ramfs"}:
                    raise ValueError("The media spool cannot be memory-backed")
                break
        else:
            raise ValueError("Mount a dedicated filesystem or directory at the media spool path")
    if shutil.disk_usage(root).free < needed:
        raise ValueError("Not enough free space on the media spool")
    for child in ("work", "cache"):
        path = local_path(root, child)
        if path.exists() and (not path.is_dir() or path.stat().st_dev != info.st_dev):
            raise ValueError("Unexpected media spool filesystem")
    return root


@contextmanager
def worker_spool_lock(root: Path):
    # A previous process may have died before TemporaryDirectory cleanup.
    # Only the public worker ever owns these directories.
    import fcntl

    fd = os.open(root / ".worker.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise ValueError("Invalid media spool lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for directory in root.glob("media-*"):
            if not directory.is_symlink() and directory.is_dir():
                shutil.rmtree(directory)
        yield
    finally:
        os.close(fd)
