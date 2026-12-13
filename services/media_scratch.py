"""Verify an operator-provisioned plaintext scratch boundary for protected Core."""

import os
import re
import stat
import sys
from pathlib import Path

_REQUIRED = {"nosuid", "nodev", "noexec"}


def verify_mount(mountinfo: str, root: Path, device: int) -> None:
    # mountinfo encodes whitespace and backslashes as octal sequences.
    expected = os.fspath(root)
    mount_device = f"{os.major(device)}:{os.minor(device)}"
    matches = []
    for line in mountinfo.splitlines():
        head, sep, tail = line.partition(" - ")
        fields, filesystem = head.split(), tail.split()
        if not sep or len(fields) < 6 or len(filesystem) < 3:
            raise ValueError("Invalid Linux mount information")
        mountpoint = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
        if mountpoint == expected and fields[2] == mount_device:
            matches.append((fields[3], fields[5].split(","), filesystem[0], filesystem[2].split(",")))
    if len(matches) != 1:
        raise ValueError("Expected one dedicated media scratch mount")
    subtree, mount_options, kind, filesystem_options = matches[0]
    if subtree != "/" or kind != "tmpfs" or not _REQUIRED.issubset(mount_options) or "noswap" not in filesystem_options:
        raise ValueError("Media scratch requires a dedicated nosuid,nodev,noexec,noswap tmpfs")


def require_media_scratch(root: Path, data_dir: Path) -> Path:
    if sys.platform != "linux" or not root.is_absolute() or root == root.parent:
        raise ValueError("Expected an absolute Linux media scratch mount path")
    if root.resolve(strict=True) != root:
        raise ValueError("Media scratch must not use a relative component or symlink")
    data = data_dir.resolve(strict=True)
    if root.is_relative_to(data) or data.is_relative_to(root):
        raise ValueError("Media scratch and the durable data directory must be separate")
    for parent in root.parents:
        info = parent.stat()
        if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
            raise ValueError("Untrusted media scratch ancestor")
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Media scratch must be a private directory owned by Core")
    verify_mount(Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape"), root, info.st_dev)
    return root
