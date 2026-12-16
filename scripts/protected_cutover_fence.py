"""Host-local cutover journal. Does not stop, start, or authorize a service."""

import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

MARKER = "protected-cutover"
PREPARING = "preparing"
FENCED = "fenced"
WRITES_ALLOWED = "writes-allowed"


@dataclass(frozen=True)
class CutoverPins:
    commit: str
    source_volume: str
    candidate_volume: str
    backup_sha256: str | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-f0-9]{40}", self.commit):
            raise ValueError("Invalid release commit")
        if self.backup_sha256 is not None and not re.fullmatch(r"[a-f0-9]{64}", self.backup_sha256):
            raise ValueError("Invalid backup digest")
        for volume in (self.source_volume, self.candidate_volume):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", volume):
                raise ValueError("Invalid volume")
        if self.source_volume == self.candidate_volume:
            raise ValueError("Candidate volume must be separate")


class FenceRefused(RuntimeError):
    pass


def _trusted(fd: int, *, directory: bool = False) -> os.stat_result:
    info = os.fstat(fd)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise FenceRefused("Untrusted cutover path")
    if not directory and info.st_nlink != 1:
        raise FenceRefused("Unexpected links to cutover path")
    return info


class _Fence:
    def __init__(self, shared_fd: int) -> None:
        self._shared = shared_fd

    def _fd(self) -> int:
        if self._shared < 0:
            raise FenceRefused("Cutover lock not held")
        return self._shared

    def _read(self) -> tuple[str, CutoverPins] | None:
        try:
            fd = os.open(MARKER, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._fd())
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            _trusted(fd)
            payload = stream.read(4097)
        if len(payload) > 4096:
            raise FenceRefused("Cutover record too large")
        try:
            record = json.loads(payload)
            phase = record["phase"]
            pins = CutoverPins(**record["pins"])
            if set(record) != {"phase", "pins", "version"} or record["version"] != 1:
                raise ValueError
            if (
                phase not in (PREPARING, FENCED, WRITES_ALLOWED)
                or (phase == PREPARING) != (pins.backup_sha256 is None)
                or payload != self._record(phase, pins)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise FenceRefused("Invalid cutover record") from exc
        return phase, pins

    @staticmethod
    def _record(phase: str, pins: CutoverPins) -> bytes:
        return (json.dumps({"phase": phase, "pins": asdict(pins), "version": 1}, sort_keys=True) + "\n").encode()

    def _write(self, phase: str, pins: CutoverPins) -> None:
        shared = self._fd()
        name = f".{MARKER}.{secrets.token_hex(12)}"
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o600, dir_fd=shared)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(self._record(phase, pins))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, MARKER, src_dir_fd=shared, dst_dir_fd=shared)
            os.fsync(shared)
        finally:
            try:
                os.unlink(name, dir_fd=shared)
            except FileNotFoundError:
                pass

    def begin(self, pins: CutoverPins) -> None:
        """Block competing deploys before stopping writers or capturing the backup."""
        if pins.backup_sha256 is not None or self._read() is not None:
            raise FenceRefused("Cannot start maintenance")
        self._write(PREPARING, pins)

    def awaiting_snapshot(self, pins: CutoverPins) -> bool:
        return pins.backup_sha256 is None and self._read() == (PREPARING, pins)

    def bind_backup(self, pins: CutoverPins) -> None:
        """Pin the ciphertext hash after the stopped source was captured."""
        if pins.backup_sha256 is None or self._read() != (PREPARING, replace(pins, backup_sha256=None)):
            raise FenceRefused("Backup does not match maintenance")
        self._write(FENCED, pins)

    def awaiting_first_writer(self, pins: CutoverPins) -> bool:
        return pins.backup_sha256 is not None and self._read() == (FENCED, pins)

    def allow_candidate_writes(self, pins: CutoverPins, verify: Callable[[CutoverPins], bool]) -> None:
        """Persist irreversible barrier before the caller starts candidate writers."""
        if self._read() != (FENCED, pins) or verify(pins) is not True:
            raise FenceRefused("Candidate readiness not proven")
        self._write(WRITES_ALLOWED, pins)

    def abort_before_writes(self, pins: CutoverPins, verify: Callable[[CutoverPins], bool]) -> None:
        """Clear only if caller proves prior mapping intact and no candidate writer ever ran."""
        if self._read() not in ((PREPARING, pins), (FENCED, pins)) or verify(pins) is not True:
            raise FenceRefused("Safe abort not proven")
        shared = self._fd()
        os.unlink(MARKER, dir_fd=shared)
        os.fsync(shared)


@contextmanager
def locked_cutover(base: Path) -> Iterator[_Fence]:
    """Use the same lock as deploy.sh; keep it through any caller actions."""
    import fcntl

    directory_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY
    root = os.open(base, directory_flags)
    try:
        _trusted(root, directory=True)
        fd = os.open("deploy.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600, dir_fd=root)
        try:
            _trusted(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            shared = os.open("shared", directory_flags, dir_fd=root)
            try:
                _trusted(shared, directory=True)
                fence = _Fence(shared)
                try:
                    yield fence
                finally:
                    fence._shared = -1
            finally:
                os.close(shared)
        finally:
            os.close(fd)
    finally:
        os.close(root)
