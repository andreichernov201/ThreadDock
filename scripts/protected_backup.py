"""Offline, signed encrypted generations only. Never starts the app or selects a working volume."""

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

import sqlcipher3
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from archive.blobs import BlobRef
from archive.encrypted_blobs import EncryptedBlobs
from core.paths import local_path
from scripts.backup import DATABASE, age_environment
from scripts.restore import MAX_BYTES
from storage.keys import CoreKeys, FileKeyProvider, KeyID, _private_directory

MAX_FILES = 50_000
CHUNK = 1024**2
BLOB = re.compile(r"archive/blobs/[1-9][0-9]{0,18}/[0-9a-f]{32}")
DIRECTORY = re.compile(r"archive(?:/blobs(?:/[1-9][0-9]{0,18})?)?")


def require(ok) -> None:
    if not ok:
        raise ValueError("Invalid protected backup")


def private(directory: Path) -> None:
    require(directory.is_absolute() and directory.resolve(strict=True) == directory)
    with _private_directory(directory):
        pass


def regular(path: Path, limit: int) -> int:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit)
    require(path.is_absolute() and path.resolve(strict=True) == path)
    return info.st_size


def recipient(path: Path) -> bytes:
    regular(path, 128)
    with path.open("rb") as stream:
        value = stream.read(129)
    # Restrict the sealed profile to one native X25519 recipient, no external plugins.
    require(re.fullmatch(rb"age1[023456789acdefghjklmnpqrstuvwxyz]{58}\n?", value))
    return value


def inventory(root: Path) -> dict[str, tuple[int, bytes]]:
    """Only stopped, canonical generations. Even empty sidecars, temporary files and caches block export."""
    private(root)
    files = {}
    total = entries = 0

    def visit(directory):
        nonlocal entries, total
        with os.scandir(directory) as children:
            for child in children:
                entries += 1
                require(entries <= MAX_FILES * 2 + 2)
                name = Path(child.path).relative_to(root).as_posix()
                path = local_path(root, name)
                if child.is_dir(follow_symlinks=False):
                    require(DIRECTORY.fullmatch(name))
                    visit(path)
                    continue
                require(len(files) < MAX_FILES and (name == DATABASE or BLOB.fullmatch(name)))
                size = regular(path, MAX_BYTES - total)
                total += size
                with path.open("rb") as stream:
                    if name == DATABASE:
                        require(size >= 4096 and stream.read(16) != b"SQLite format 3\0")
                        stream.seek(0)
                    files[name] = (size, transfer(stream, None, size))
                    require(not stream.read(1))

    visit(root)
    require(DATABASE in files)
    return files


def fingerprint(files) -> str:
    # Same canonical path/byte commitment as the offline migration rehearsal.
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("ascii") + b"\0" + files[name][1])
    return digest.hexdigest()


def statement(
    tree, generation, storage_generation, database_version, attachment_version, backup_version, public
) -> bytes:
    require(type(generation) is int and 0 < generation < 2**63 and re.fullmatch("[0-9a-f]{64}", tree))
    require(type(storage_generation) is int and 0 < storage_generation < 2**63)
    fields = {
        "type": "ThreadDock.protected-generation.v1",
        "snapshot_generation": generation,
        "storage_generation": storage_generation,
        "database": KeyID("database", database_version).version,
        "attachments": KeyID("attachments", attachment_version).version,
        "backup": KeyID("backup", backup_version).version,
        "recipient_sha256": hashlib.sha256(public).hexdigest(),
        "tree_sha256": tree,
    }
    return (json.dumps(fields, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def declaration(
    source: Path,
    *,
    generation: int,
    storage_generation: int,
    database_version: int,
    attachment_version: int,
    backup_version: int,
    recipients: Path,
) -> bytes:
    require(not recipients.resolve(strict=True).is_relative_to(source))
    return statement(
        fingerprint(inventory(source)),
        generation,
        storage_generation,
        database_version,
        attachment_version,
        backup_version,
        recipient(recipients),
    )


def authenticate(key: bytes, signature: bytes, digest: bytes) -> str:
    return hmac.digest(key, b"ThreadDock.protected-backup.v1\0" + signature + digest, "sha256").hex()


def header(name: str, size: int) -> bytes:
    entry = tarfile.TarInfo(name)
    entry.size = size
    entry.mode = 0o600
    return entry.tobuf(tarfile.GNU_FORMAT)


def transfer(source, output, size: int) -> bytes:
    digest = hashlib.sha256()
    while size:
        block = source.read(min(size, CHUNK))
        require(block)
        if output is not None:
            require(output.write(block) == len(block))
        digest.update(block)
        size -= len(block)
    return digest.digest()


def pack(root, files, stream) -> None:
    for name, (size, expected) in sorted(files.items()):
        path = local_path(root, name)
        require(regular(path, size) == size)
        require(stream.write(header(name, size)) == tarfile.BLOCKSIZE)
        with path.open("rb") as source:
            # Hash the actual bytes sent to age, not just a previous or subsequent scan.
            require(transfer(source, stream, size) == expected and not source.read(1))
        padding = bytes(-size % tarfile.BLOCKSIZE)
        require(stream.write(padding) == len(padding))
    require(stream.write(bytes(2 * tarfile.BLOCKSIZE)) == 2 * tarfile.BLOCKSIZE)


def unpack(stream, root: Path) -> None:
    # Parse only the exact fixed-size headers we emit. No PAX, compression,
    # links, sparse or long-name extensions, even with a valid writer MAC.
    remaining = MAX_BYTES
    for _ in range(MAX_FILES + 1):
        block = stream.read(tarfile.BLOCKSIZE)
        if block == bytes(tarfile.BLOCKSIZE):
            require(stream.read(tarfile.BLOCKSIZE) == block and not stream.read(1))
            return
        entry = tarfile.TarInfo.frombuf(block, "ascii", "strict")
        name, size = entry.name, entry.size
        require(name == DATABASE or BLOB.fullmatch(name))
        require(0 < size <= remaining and block == header(name, size))
        remaining -= size
        path = root / name
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with path.open("xb") as output:
            transfer(stream, output, size)
        padding = bytes(-size % tarfile.BLOCKSIZE)
        require(stream.read(len(padding)) == padding)
    raise ValueError("Excessive members")


def snapshot(args, key, signature, public) -> dict:
    src, dest = args.source, args.destination
    private(dest.parent)
    require(dest.name.endswith(".tar.age") and not os.path.lexists(dest))
    require(not dest.is_relative_to(src) and not dest.is_relative_to(args.key_directory))
    require(not args.recipients.is_relative_to(src))
    files = inventory(src)
    require(fingerprint(files) == args.tree_sha256)
    with tempfile.NamedTemporaryFile(dir=dest.parent) as output:
        with subprocess.Popen(
            ["age", "--encrypt", "-r", public.decode("ascii").strip()],
            env=age_environment(),
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.DEVNULL,
        ) as process:
            with process.stdin as stream:
                pack(src, files, stream)
            require(process.wait() == 0)
        output.flush()
        os.fsync(output.fileno())
        require(0 < os.fstat(output.fileno()).st_size <= MAX_BYTES)
        output.seek(0)
        require(output.read(22) == b"age-encryption.org/v1\n")
        output.seek(0)
        digest = hashlib.file_digest(output, "sha256").digest()
        tag = authenticate(key, signature, digest)
        os.link(output.name, dest)
    fd = os.open(dest.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return {
        "storage_generation": args.storage_generation,
        "snapshot_generation": args.generation,
        "snapshot_sha256": digest.hex(),
        "mac": tag,
    }


def check_contents(root: Path, keys: CoreKeys, files) -> None:
    store = EncryptedBlobs(root / "archive", keys.attachment_version, keys.attachment_key)
    with closing(keys.open_existing(root / DATABASE)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        require(not db.execute("PRAGMA cipher_integrity_check").fetchone())
        require([r[0] for r in db.execute("PRAGMA integrity_check")] == ["ok"])
        require(not db.execute("PRAGMA foreign_key_check").fetchone())
        db.execute("BEGIN")
        db.execute("INSERT INTO archive_search(archive_search) VALUES('integrity-check')")
        db.rollback()
        # The exact signed DB pages include queue state and delivery receipts.
        require(
            not db.execute("""SELECT 1 FROM deliveries d LEFT JOIN jobs j ON j.id=d.job_id
                                   WHERE j.id IS NULL OR d.piece<0 OR NOT json_valid(d.message_ids)
                                   OR json_type(d.message_ids)!='array' OR j.status IS NULL""").fetchone()
        )
        require(not db.execute("SELECT 1 FROM archive_media_cache").fetchone())
        require(store.verify_existing(db) == len(files) - 1)
        remaining = set(files) - {DATABASE}
        for owner, identifier, size in db.execute(
            "SELECT owner_id,id,size FROM archive_media WHERE local_path IS NOT NULL"
        ):
            ref = BlobRef(owner, identifier, size)
            remaining.remove("archive/" + ref.relative)
            require(sum(map(len, store.read_range(ref))) == size)
        require(not remaining)


def verify(args, key, signature) -> dict:
    private(args.scratch)
    require(not args.identity.is_relative_to(args.scratch) and not args.source.is_relative_to(args.scratch))
    size = regular(args.source, MAX_BYTES)
    regular(args.identity, 16 * 1024)
    require(stat.S_IMODE(args.identity.stat().st_mode) in (0o400, 0o600))
    require(args.identity.stat().st_uid in (0, os.geteuid()))
    with tempfile.TemporaryDirectory(dir=args.scratch) as work:
        root = Path(work)
        # Pin the exact authenticated input in a private, unlinked file before
        # giving any bytes to age. Nothing from a mutable offsite path is reopened.
        with tempfile.TemporaryFile(dir=root) as encrypted, args.source.open("rb") as source:
            digest = transfer(source, encrypted, size)
            require(not source.read(1) and hmac.compare_digest(args.sha256, digest.hex()))
            require(hmac.compare_digest(args.mac, authenticate(key, signature, digest)))
            encrypted.seek(0)
            with subprocess.Popen(
                ["age", "--decrypt", "-i", str(args.identity)],
                env=age_environment(),
                stdin=encrypted,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process:
                with process.stdout as stream:
                    unpack(stream, root)
                require(process.wait() == 0)
        files = inventory(root)
        require(fingerprint(files) == args.tree_sha256)
        keys = CoreKeys.load(
            FileKeyProvider(args.key_directory, root),
            expected_generation=args.storage_generation,
            database_version=args.database_version,
            attachment_version=args.attachment_version,
        )
        require(key not in (keys.cipher.key, keys.attachment_key))
        check_contents(root, keys, files)
    return {
        "storage_generation": args.storage_generation,
        "snapshot_generation": args.generation,
        "restored_sha256": digest.hex(),
    }


def run(args) -> None:
    require(sys.platform == "linux")
    if args.command == "inventory":
        sys.stdout.buffer.write(
            declaration(
                args.source,
                generation=args.generation,
                storage_generation=args.storage_generation,
                database_version=args.database_version,
                attachment_version=args.attachment_version,
                backup_version=args.backup_version,
                recipients=args.recipients,
            )
        )
        return
    public = recipient(args.recipients)
    signature = bytes.fromhex(args.signature)
    trusted = Ed25519PublicKey.from_public_bytes(bytes.fromhex(args.public_key))
    trusted.verify(
        signature,
        statement(
            args.tree_sha256,
            args.generation,
            args.storage_generation,
            args.database_version,
            args.attachment_version,
            args.backup_version,
            public,
        ),
    )
    data = args.source if args.command == "snapshot" else args.scratch
    provider = FileKeyProvider(args.key_directory, data)
    role = KeyID("backup", args.backup_version)
    if args.command == "snapshot":
        provider.require_only(role)
    else:
        provider.require_only(
            role, KeyID("database", args.database_version), KeyID("attachments", args.attachment_version)
        )
    key = provider.read(role)
    result = snapshot(args, key, signature, public) if args.command == "snapshot" else verify(args, key, signature)
    print(json.dumps(result, sort_keys=True))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("inventory", "snapshot", "verify"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("source", type=Path)
        for option in ("generation", "storage-generation", "database-version", "attachment-version", "backup-version"):
            command.add_argument("--" + option, type=int, required=True)
        command.add_argument("--recipients", type=Path, required=True)
        if name != "inventory":
            command.add_argument("--key-directory", type=Path, required=True)
            command.add_argument("--public-key", required=True, help="Externally pinned raw Ed25519 public key, hex")
            command.add_argument("--signature", required=True, help="Detached Ed25519 signature, hex")
            command.add_argument("--tree-sha256", required=True)
        if name == "snapshot":
            command.add_argument("destination", type=Path)
        elif name == "verify":
            command.add_argument("--identity", type=Path, required=True)
            command.add_argument("--scratch", type=Path, required=True)
            command.add_argument("--sha256", required=True)
            command.add_argument("--mac", required=True)
    try:
        run(parser.parse_args())
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        RuntimeError,
        tarfile.TarError,
        sqlcipher3.Error,
        InvalidSignature,
        InvalidTag,
    ):
        parser.exit(1, "Protected backup failed. No eligibility; check custody, generation, integrity and space.\n")


if __name__ == "__main__":
    main()
