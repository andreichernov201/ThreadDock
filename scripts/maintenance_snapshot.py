"""Stream a fenced legacy volume into a private encrypted host file."""

import hashlib
import hmac
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from scripts.protected_cutover_fence import CutoverPins, locked_cutover

DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")

BACKUP_REPOSITORY = "ghcr.io/andreichernov201/threaddock/backup"
AGE_MAGIC = b"age-encryption.org/v1\n"
# First migration needs the intact legacy tree, including temporary cache rows
# still referenced by SQLite. The recurring backup intentionally omits that cache.
SOURCE_CHECK = r'''test -s /source/threaddock.sqlite3
unexpected=$(find /source -xdev \( ! -type d ! -type f -o -type f -links +1 \) -print -quit)
test -z "$unexpected"'''
ESTIMATE = SOURCE_CHECK + "\ndu -sbx /source | cut -f1"
TAR = "--one-file-system --numeric-owner -cpf - -C /source . | age -R /recipients.txt"
ENCRYPT = SOURCE_CHECK + "\ntar " + TAR
# The canonical Vault attachment path exceeds GNU tar's 100-byte name field.
# USTAR carries it in the prefix field without an untrusted extension member.
VAULT_ENCRYPT = SOURCE_CHECK + "\ntar --format=ustar " + TAR


def _command(volume: str, image: str, recipients: Path, action: str) -> list[str]:
    return [
        *DOCKER,
        "run",
        "--rm",
        "--pull",
        "never",
        "--log-driver",
        "none",
        "--network",
        "none",
        "--read-only",
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
        "--pids-limit",
        "32",
        "--memory",
        "128m",
        "--memory-swap",
        "128m",
        "--user",
        "10001:10001",
        "--ulimit",
        "core=0:0",
        "--mount",
        f"type=volume,source={volume},target=/source,readonly,volume-nocopy",
        "--mount",
        f"type=bind,source={recipients},target=/recipients.txt,readonly",
        "--entrypoint",
        "/bin/bash",
        image,
        "-e",
        "-o",
        "pipefail",
        "-c",
        action,
    ]


def _local_run(args, **options):
    return subprocess.run(args, env={"PATH": os.environ["PATH"], "LC_ALL": "C"}, **options)


def _check_quiescence(volume: str, prove: Callable[[], bool]) -> None:
    if prove() is not True:
        raise ValueError("Durable quiescence not proven by maintenance controller")
    result = _local_run(
        [*DOCKER, "ps", "--filter", f"volume={volume}", "--quiet"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=15,
    )
    if result.stdout.strip():
        raise ValueError("Data volume is still mounted by a running container")


def snapshot(
    *,
    volume: str,
    verified_backup_image: str,
    recipients: bytes,
    recipient_sha256: str,
    destination: Path,
    prove_quiescence: Callable[[], bool],
    reserve_bytes: int = 256 * 1024**2,
    account_vault: bool = False,
) -> str:
    """Return ciphertext SHA-256; caller must hold common lock until return.

    Image must already be pulled and signature/provenance-verified for this release.
    Public recipients and their independent hash come from trusted host policy.
    Caller must prevent unmanaged Docker/host writers, including after daemon reboot.
    Previous release files and shared config stay on the host; never copied here.
    """
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", volume)
        or not re.fullmatch(re.escape(BACKUP_REPOSITORY) + r"@sha256:[a-f0-9]{64}", verified_backup_image)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,142}\.tar\.age", destination.name)
        or reserve_bytes < 64 * 1024**2
    ):
        raise ValueError("Invalid snapshot pins")
    if (
        not 0 < len(recipients) <= 8192
        or not re.fullmatch(rb"(?:age1[023456789acdefghjklmnpqrstuvwxyz]{58}\n?){1,16}", recipients)
        or not hmac.compare_digest(hashlib.sha256(recipients).hexdigest(), recipient_sha256)
    ):
        raise ValueError("Invalid independent public age recipients")

    parent = destination.parent.resolve(strict=True)
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Snapshot requires a private caller-owned directory")
        destination = parent / destination.name
        if os.path.lexists(destination):
            raise FileExistsError("Snapshot already exists")
        _local_run(
            [*DOCKER, "volume", "inspect", volume],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        _check_quiescence(volume, prove_quiescence)
        with tempfile.TemporaryDirectory(dir=parent) as scratch:
            recipient_path = Path(scratch) / "recipients.txt"
            if "," in str(recipient_path) or '"' in str(recipient_path):
                raise ValueError("Unsupported Docker bind path")
            recipient_path.write_bytes(recipients)
            recipient_path.chmod(0o444)
            result = _local_run(
                _command(volume, verified_backup_image, recipient_path, ESTIMATE),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=60,
            )
            if not re.fullmatch(rb"[1-9][0-9]{0,18}\n", result.stdout):
                raise ValueError("Invalid backup size estimate")
            estimate = int(result.stdout)
            if shutil.disk_usage(parent).free < estimate + max(reserve_bytes, estimate // 5):
                raise ValueError("Insufficient space for snapshot and safety reserve")
            _check_quiescence(volume, prove_quiescence)

            output_path = Path(scratch) / "snapshot"
            with output_path.open("x+b") as output:
                _local_run(
                    _command(
                        volume, verified_backup_image, recipient_path, VAULT_ENCRYPT if account_vault else ENCRYPT
                    ),
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=900,
                )
                _check_quiescence(volume, prove_quiescence)
                output.seek(0)
                if output.read(len(AGE_MAGIC)) != AGE_MAGIC:
                    raise ValueError("Snapshot is not a binary age stream")
                output.seek(0)
                digest = hashlib.file_digest(output, "sha256").hexdigest()
                os.fchmod(output.fileno(), 0o400)
                os.fsync(output.fileno())
            os.link(output_path, destination)
            os.fsync(fd)
            return digest
    finally:
        os.close(fd)


def capture_maintenance_snapshot(
    base: Path,
    pins: CutoverPins,
    *,
    verified_backup_image: str,
    recipients: bytes,
    recipient_sha256: str,
    destination: Path,
    verify_old_writer_stopped: Callable[[], bool],
) -> CutoverPins:
    """Bind the full encrypted offline snapshot to an existing protected maintenance window."""
    with locked_cutover(base) as fence:
        digest = snapshot(
            volume=pins.source_volume,
            verified_backup_image=verified_backup_image,
            recipients=recipients,
            recipient_sha256=recipient_sha256,
            destination=destination,
            prove_quiescence=lambda: fence.awaiting_snapshot(pins) and verify_old_writer_stopped() is True,
        )
        captured = replace(pins, backup_sha256=digest)
        fence.bind_backup(captured)
        return captured
