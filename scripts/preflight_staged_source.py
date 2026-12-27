"""Install a verified staging checkout without running repository code or services."""

import argparse
import ctypes
import errno
import hashlib
import json
import os
import re
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

BASE = Path("/opt/threaddock")
HEX = re.compile(r"[a-f0-9]{64}")
MAX_SOURCE = 64 * 1024**2
MAX_TREE = 128 * 1024**2
MAX_MEMBERS = 4096


@dataclass(frozen=True)
class PacketPins:
    commit: str
    source_sha256: str
    manifest_sha256: str
    bundle_sha256: str
    previous_commit: str = "-"

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-f0-9]{40}", self.commit) or not all(
            HEX.fullmatch(v) for v in (self.source_sha256, self.manifest_sha256, self.bundle_sha256)
        ):
            raise ValueError("Invalid trusted packet pins")
        if self.previous_commit != "-" and (
            not re.fullmatch(r"[a-f0-9]{40}", self.previous_commit) or self.previous_commit == self.commit
        ):
            raise ValueError("Invalid trusted forward predecessor")


def _directory(path: Path, *, mode: int | None = None) -> None:
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or (mode is not None and stat.S_IMODE(info.st_mode) != mode)
    ):
        raise ValueError("Untrusted release directory")


def _checked_file(directory: Path, name: str, expected: str, limit: int):
    fd = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    stream = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o400
            or not 0 < info.st_size <= limit
            or hashlib.file_digest(stream, "sha256").hexdigest() != expected
        ):
            raise ValueError("Staged file does not match the authenticated packet")
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def _unique(items: list) -> dict:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate manifest key")
    return obj


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _extract(source, tree: Path, commit: str) -> None:
    seen: set[tuple[str, ...]] = set()
    total = 0
    with tarfile.open(fileobj=source, mode="r|gz") as archive:
        for index, member in enumerate(archive):
            if index >= MAX_MEMBERS or archive.pax_headers.get("comment") != commit:
                raise ValueError("Invalid Git archive commit or member count")
            name = member.name
            path = PurePosixPath(name)
            parts = path.parts
            if (
                not parts
                or path.is_absolute()
                or "\\" in name
                or tuple(name.split("/")) != parts
                or any(p in (".", "..", ".git") or len(os.fsencode(p)) > 255 for p in parts)
                or parts in seen
            ):
                raise ValueError("Unsafe path in source archive")
            seen.add(parts)
            target = tree.joinpath(*parts)
            if member.type == tarfile.DIRTYPE and member.size == 0:
                target.mkdir(mode=0o755)
            elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not member.sparse:
                total += member.size
                if member.size < 0 or total > MAX_TREE:
                    raise ValueError("Source archive exceeds size limit")
                content = archive.extractfile(member)
                if content is None:
                    raise ValueError("Missing source member contents")
                with content, target.open("xb") as output:
                    remaining = member.size
                    while remaining:
                        block = content.read(min(remaining, 1024 * 1024))
                        if not block:
                            raise ValueError("Short source member")
                        output.write(block)
                        remaining -= len(block)
                    output.flush()
                    os.fchmod(output.fileno(), 0o755 if member.mode & 0o111 else 0o644)
                    os.fsync(output.fileno())
            else:
                raise ValueError("Only ordinary files and directories are allowed")
    if not seen:
        raise ValueError("Empty source archive")
    for directory, _, _ in os.walk(tree, topdown=False, followlinks=False):
        _sync_dir(Path(directory))


def _publish(source: Path, dest: Path) -> None:
    # Linux RENAME_NOREPLACE: unlike os.rename(), never replace even an empty directory.
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise ValueError("No atomic non-overwrite rename support") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(dest), 1) != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise FileExistsError("Release checkout already exists")
        raise OSError(error, os.strerror(error))


def preflight(pins: PacketPins) -> Path:
    """Authenticate private staged bytes against trusted strict-SSH sender pins."""
    _directory(BASE)
    staging = BASE / "staged-protected"
    _directory(staging, mode=0o700)
    packet = staging / pins.commit
    _directory(packet, mode=0o500)
    releases = BASE / "releases"
    _directory(releases)
    dest = releases / pins.commit
    if os.path.lexists(dest):
        raise FileExistsError("Release checkout already exists")
    with (
        _checked_file(packet, "release-images.json", pins.manifest_sha256, 1024**2) as manifest,
        _checked_file(packet, "release-images.sigstore.json", pins.bundle_sha256, 1024**2),
        _checked_file(packet, "source.tar.gz", pins.source_sha256, MAX_SOURCE) as source,
    ):
        raw_manifest = manifest.read(16385)
        if len(raw_manifest) > 16384:
            raise ValueError("Isolated manifest exceeds host policy")
        document = json.loads(raw_manifest, object_pairs_hook=_unique)
        if (
            not isinstance(document, dict)
            or document.get("schema") != 1
            or document.get("profile") != "isolated"
            or document.get("commit") != pins.commit
        ):
            raise ValueError("Invalid isolated manifest envelope")
        with tempfile.TemporaryDirectory(prefix=".protected-checkout.", dir=releases) as work:
            checkout = Path(work) / "tree"
            checkout.mkdir(mode=0o700)
            _extract(source, checkout, pins.commit)
            with (checkout / "release-images.json").open("xb") as stream:
                stream.write(raw_manifest)
                stream.flush()
                os.fchmod(stream.fileno(), 0o400)
                os.fsync(stream.fileno())
            if os.path.lexists(checkout / "release-refresh-from.json"):
                raise ValueError("Source archive cannot supply trusted forward evidence")
            # This extra declaration is not read from the archive. It arrives
            # as a strict-SSH runner pin, only after Git confirmed forward ancestry.
            if pins.previous_commit != "-":
                forward = {
                    "schema": "threaddock-protected-forward-v1",
                    "previous": pins.previous_commit,
                    "candidate": pins.commit,
                    "manifest_sha256": pins.manifest_sha256,
                }
                with (checkout / "release-refresh-from.json").open("xb") as stream:
                    stream.write(json.dumps(forward, sort_keys=True).encode() + b"\n")
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o400)
                    os.fsync(stream.fileno())
            _sync_dir(checkout)
            _publish(checkout, dest)
            _sync_dir(releases)
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit")
    parser.add_argument("source_sha256")
    parser.add_argument("manifest_sha256")
    parser.add_argument("bundle_sha256")
    parser.add_argument("previous_commit", nargs="?", default="-")
    args = parser.parse_args()
    try:
        preflight(PacketPins(**vars(args)))
    except (OSError, ValueError, tarfile.TarError, EOFError):
        parser.exit(1, "Staged checkout refused. No service was changed.\n")
    print("protected-checkout-ready")


if __name__ == "__main__":
    main()
