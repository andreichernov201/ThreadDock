"""Offline, signed encrypted generations only. Never starts the app or selects a working volume."""

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

import sqlcipher3
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from archive.blobs import BlobRef, new_blob, sync_directory
from archive.categories import RETAINED_MESSAGE
from archive.encrypted_blobs import EncryptedBlobs
from core.paths import local_path
from scripts.backup import (
    DATABASE,
    VAULT_DIRECTORY,
    VAULT_FILE,
    age_environment,
    disposable_download_cache,
    vault_files,
)
from scripts.backup import fingerprint as fingerprint
from scripts.restore import MAX_BYTES, require_current_checkpoint
from scripts.verify_maintenance_receipt import REFRESH_REPORT, VAULT_REFRESH_REPORT, _unique
from storage.keys import CoreKeys, FileKeyProvider, KeyID, _private_directory

MAX_FILES = 50_000
CHUNK = 1024**2
BLOB = re.compile(r"archive/blobs/[1-9][0-9]{0,18}/[0-9a-f]{32}")
WORKING_DIR = re.compile(r"(?:archive/(?:cache(?:/[1-9][0-9]{0,18})?|exports|uploads)|cache|work|logs)")
WORKING_CACHE = re.compile(r"archive/cache/[1-9][0-9]{0,18}/[0-9a-f]{32}")
DIAGNOSTIC = re.compile(r"app\.lock|logs/app\.log(?:\.[1-4])?")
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


def recipient(path: Path, *, pinned: bool = False) -> bytes:
    regular(path, 128)
    with _pinned(path, 128) if pinned else path.open("rb") as stream:
        value = stream.read(129)
    # Restrict the sealed profile to one native X25519 recipient, no external plugins.
    require(re.fullmatch(rb"age1[023456789acdefghjklmnpqrstuvwxyz]{58}\n?", value))
    return value


def inventory(root: Path) -> dict[str, tuple[int, bytes]]:
    """Only stopped, canonical generations. Even empty sidecars, temporary files and caches block export."""
    return _inventory(root)


def _mount(path: Path) -> int:
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    finally:
        os.close(fd)
    raise ValueError("Unidentified mount")


def _stamp(path: Path, fd: int | None = None) -> tuple:
    info = path.lstat() if fd is None else os.fstat(fd)
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _inventory(
    root: Path, *, working_metadata: dict | None = None, plaintext: bool = False, durable: bool = False
) -> dict[str, tuple[int, bytes]]:
    private(root)
    working = working_metadata is not None
    require(not plaintext or working)
    require(not durable or not working)
    if working:
        require(os.statvfs(root).f_flag & os.ST_RDONLY)
        mount = _mount(root)
        working_metadata["."] = (mount, _stamp(root))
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
                if working:
                    require(_mount(path) == mount)
                    working_metadata[name] = _stamp(path)
                    if DIAGNOSTIC.fullmatch(name):
                        require(child.is_file(follow_symlinks=False))
                        continue  # Never read or copy log contents or the instance lock.
                if child.is_dir(follow_symlinks=False):
                    require(
                        DIRECTORY.fullmatch(name)
                        or (not plaintext and VAULT_DIRECTORY.fullmatch(name))
                        or (working and WORKING_DIR.fullmatch(name))
                        or (plaintext and disposable_download_cache(name, directory=True))
                    )
                    visit(path)
                    continue
                if plaintext and disposable_download_cache(name, directory=False):
                    regular(path, MAX_BYTES)  # Check the entry without reading it.
                    continue
                require(len(files) < MAX_FILES)
                require(
                    name == DATABASE
                    or BLOB.fullmatch(name)
                    or (not plaintext and VAULT_FILE.fullmatch(name))
                    or (working and WORKING_CACHE.fullmatch(name))
                )
                size = regular(path, MAX_BYTES - total)
                total += size
                with path.open("rb") as stream:
                    if name == DATABASE:
                        require(size >= 4096 and (stream.read(16) == b"SQLite format 3\0") == plaintext)
                        stream.seek(0)
                    files[name] = (size, transfer(stream, None, size))
                    require(not stream.read(1))
                    if durable:
                        os.fsync(stream.fileno())
        if durable:
            sync_directory(directory)

    visit(root)
    require(DATABASE in files)
    return files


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
        require(name == DATABASE or BLOB.fullmatch(name) or VAULT_FILE.fullmatch(name))
        require(0 < size <= remaining and block == header(name, size))
        remaining -= size
        path = root / name
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags, 0o600), "wb") as output:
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


def _check_database(db) -> None:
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


def check_contents(root: Path, keys: CoreKeys, files, *, retained: bool = False) -> None:
    store = EncryptedBlobs(root / "archive", keys.attachment_version, keys.attachment_key)
    with closing(keys.open_existing(root / DATABASE)) as db:
        _check_database(db)
        if retained:
            require_retained_media(db)
        require(not db.execute("SELECT 1 FROM archive_media_cache").fetchone())
        vault = {path.relative_to(root).as_posix() for path in vault_files(root)}
        if vault:
            for directory in ("", "control", "witness", "archive", "archive/objects"):
                folder = root / "private-vault" / directory
                folder.mkdir(mode=0o700, exist_ok=True)
                folder.chmod(0o700)
        remaining = set(files) - {DATABASE} - vault
        require(store.verify_existing(db) == len(remaining))
        for owner, identifier, size in db.execute(
            "SELECT owner_id,id,size FROM archive_media WHERE local_path IS NOT NULL"
        ):
            ref = BlobRef(owner, identifier, size)
            remaining.remove("archive/" + ref.relative)
            require(sum(map(len, store.read_range(ref))) == size)
        require(not remaining)


def require_retained_media(db) -> None:
    """Reject stale permanent files and promotions before copying any attachments.

    This is a working-tree policy, not a retroactive change to signed restore verification.
    Never mutate the source or silently discard a file that needs offline reconciliation.
    """
    require(
        not db.execute(
            f"""SELECT 1 FROM archive_media a
                LEFT JOIN archive_messages m ON m.id=a.message_id AND m.owner_id=a.owner_id
                LEFT JOIN archive_media_cache p ON p.media_id=a.id
                WHERE (a.local_path IS NOT NULL OR p.pinned=1) AND NOT ({RETAINED_MESSAGE})
                LIMIT 1"""
        ).fetchone()
    )


def _prepare_copy(source: Path, root: Path, files: dict, keys: CoreKeys) -> int:
    remaining = set(files)
    store = EncryptedBlobs(source / "archive", keys.attachment_version, keys.attachment_key)

    def copy(name, target):
        remaining.remove(name)
        size, expected = files[name]
        with local_path(source, name).open("rb") as stream, new_blob(local_path(root, target)) as output:
            require(transfer(stream, output, size) == expected and not stream.read(1))

    copy(DATABASE, DATABASE)
    for path in vault_files(source):
        name = path.relative_to(source).as_posix()
        copy(name, name)
    promoted = 0
    with closing(keys.open_existing(root / DATABASE)) as db:
        _check_database(db)
        require_retained_media(db)
        require(store.verify_existing(db) == len(remaining))
        for owner, identifier, size in db.execute(
            "SELECT owner_id,id,size FROM archive_media WHERE local_path IS NOT NULL"
        ):
            name = "archive/" + BlobRef(owner, identifier, size).relative
            copy(name, name)
        # Reconcile the copy only. Never let a trigger mutate the queue or other unrelated records.
        db.set_authorizer(
            lambda op, table, column, schema, origin: sqlcipher3.SQLITE_DENY if origin else sqlcipher3.SQLITE_OK
        )
        rows = db.execute(
            """SELECT a.owner_id,a.id,p.size,p.pinned,a.status FROM archive_media_cache p
               JOIN archive_media a ON a.id=p.media_id"""
        ).fetchall()
        with db:
            for owner, identifier, size, pinned, status in rows:
                ref = BlobRef(owner, identifier, size)
                cached = store.encrypted_path(ref, cached=True)
                name = cached.relative_to(source).as_posix()
                target = "archive/" + ref.relative
                if pinned == 1 and status == "pending":
                    # verify_existing excludes a missing or double publication, even after an interrupted rename.
                    copy(name if name in remaining else target, target)
                    updated = db.execute(
                        """UPDATE archive_media SET local_path=?,size=?,status='ready'
                           WHERE owner_id=? AND id=? AND local_path IS NULL AND status='pending'""",
                        (ref.relative, ref.size, owner, identifier),
                    )
                    require(updated.rowcount == 1)
                    promoted += 1
                else:
                    # An unretained prefetch must not enter the sealed inventory, even temporarily.
                    require(pinned == 0 and status == "staged")
                    remaining.remove(name)
                    require(sum(map(len, store._read(ref, cached, 0, size))) == size)
                deleted = db.execute("DELETE FROM archive_media_cache WHERE media_id=?", (identifier,))
                require(deleted.rowcount == 1)
            require(not remaining)
    # Includes the full AEAD payloads, not just the headers checked on the stopped volume.
    check_contents(root, keys, inventory(root))
    with (root / DATABASE).open("rb") as database:
        os.fsync(database.fileno())
    sync_directory(root)
    return promoted


def seal(args) -> dict:
    """A read-only mount is necessary but cannot prove that other writers are stopped."""
    import fcntl

    src, dest = args.source, args.destination
    require(args.stopped and dest.is_absolute() and dest.name not in ("", ".."))
    private(src)
    private(dest.parent)
    private(args.key_directory)
    require(not dest.is_relative_to(src) and not dest.is_relative_to(args.key_directory))
    provider = FileKeyProvider(args.key_directory, src)
    provider.require_only(KeyID("database", args.database_version), KeyID("attachments", args.attachment_version))
    keys = CoreKeys.load(
        provider,
        database_version=args.database_version,
        attachment_version=args.attachment_version,
        expected_generation=args.storage_generation,
    )
    before, after = {}, {}
    with ExitStack() as stack:
        files = _inventory(src, working_metadata=before)
        if "app.lock" in before:
            lock = stack.enter_context(local_path(src, "app.lock").open("rb"))
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        dest.mkdir(mode=0o700)  # No overwrite; even a failed attempt reserves this name.
        sync_directory(dest.parent)
        with tempfile.TemporaryDirectory(dir=dest, prefix=".pending-") as work:
            root = Path(work)
            promoted = _prepare_copy(src, root, files, keys)
            tree = fingerprint(inventory(root))
            require(files == _inventory(src, working_metadata=after) and before == after)
            root.rename(dest / "sealed")
            sync_directory(dest)
    return {"storage_generation": args.storage_generation, "tree_sha256": tree, "promoted": promoted}


@contextmanager
def _pinned(path: Path, limit: int):
    """Read one canonical regular file. Reject even an in-place metadata change or a new alias."""
    size = regular(path, limit)
    before = _stamp(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    with _private_directory(path.parent) as parent, os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and size == info.st_size)
        require(before == _stamp(path, stream.fileno()))
        yield stream
        require(before == _stamp(path, stream.fileno()) == _stamp(path))


def _identity(path: Path, public: bytes) -> bytes:
    # Never invoke a plugin, authorize a second identity or reopen the identity by name.
    with _pinned(path, 16 * 1024) as identity:
        info = os.fstat(identity.fileno())
        require(stat.S_IMODE(info.st_mode) in (0o400, 0o600) and info.st_uid in (0, os.geteuid()))
        lines = [line for line in identity.read(16 * 1024 + 1).split(b"\n") if line and not line.startswith(b"#")]
    require(len(lines) == 1 and re.fullmatch(rb"AGE-SECRET-KEY-1[023456789ACDEFGHJKLMNPQRSTUVWXYZ]{58}", lines[0]))
    value = lines[0] + b"\n"
    check = subprocess.run(
        ["age-keygen", "-y"], env=age_environment(), input=value, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    require(check.returncode == 0 and check.stdout.rstrip(b"\n") == public.rstrip(b"\n"))
    return value


def _recover(args, key, signature, root: Path, *, public: bytes | None = None) -> str:
    quarantine = public is not None
    size = regular(args.source, MAX_BYTES)
    regular(args.identity, 16 * 1024)
    require(stat.S_IMODE(args.identity.stat().st_mode) in (0o400, 0o600))
    require(args.identity.stat().st_uid in (0, os.geteuid()))
    # Authenticate the unlinked copy before decryption. Keep the source descriptor
    # pinned through extraction; neither archive nor identity is ever a working file.
    source = _pinned(args.source, MAX_BYTES) if quarantine else args.source.open("rb")
    with source as stream, tempfile.TemporaryFile(dir=root) as encrypted:
        digest = transfer(stream, encrypted, size)
        require(not stream.read(1) and hmac.compare_digest(args.sha256, digest.hex()))
        require(hmac.compare_digest(args.mac, authenticate(key, signature, digest)))
        encrypted.seek(0)
        if quarantine:
            identity = _identity(args.identity, public)
            command = ["age", "--decrypt", "-i", "-", f"/proc/self/fd/{encrypted.fileno()}"]
        else:
            command = ["age", "--decrypt", "-i", str(args.identity)]
        with subprocess.Popen(
            command,
            env=age_environment(),
            stdin=subprocess.PIPE if quarantine else encrypted,
            pass_fds=(encrypted.fileno(),) if quarantine else (),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            if quarantine:
                with process.stdin as pipe:
                    require(pipe.write(identity) == len(identity))
            with process.stdout as output:
                unpack(output, root)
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
    check_contents(root, keys, files, retained=quarantine)
    if quarantine:
        # Even the FTS integrity transaction must leave the exact signed pages,
        # job states and receipts untouched. Flush files and directories bottom-up.
        require(_inventory(root, durable=True) == files)
    return digest.hex()


def verify(args, key, signature) -> dict:
    private(args.scratch)
    require(not args.identity.is_relative_to(args.scratch) and not args.source.is_relative_to(args.scratch))
    with tempfile.TemporaryDirectory(dir=args.scratch) as work:
        digest = _recover(args, key, signature, Path(work))
    return {
        "storage_generation": args.storage_generation,
        "snapshot_generation": args.generation,
        "restored_sha256": digest,
    }


def unpack_refresh(stream, root: Path) -> dict[str, tuple[int, bytes]]:
    """Read the fixed-header maintenance tar (including USTAR prefixes), never extensions."""
    files = {}
    seen = set()
    remaining = min(MAX_BYTES, max(0, shutil.disk_usage(root).free - 256 * 1024**2))
    empty = bytes(tarfile.BLOCKSIZE)
    for index in range(MAX_FILES * 2 + 2):
        block = stream.read(tarfile.BLOCKSIZE)
        if block == empty:
            require(index > 0 and stream.read(tarfile.BLOCKSIZE) == empty and DATABASE in files)
            # GNU tar pads to a finite blocking factor. Drain the authenticated
            # age stream to EOF, rejecting concatenated or trailing payloads.
            trailing = stream.read(1024**2 + 1)
            require(len(trailing) <= 1024**2 and not any(trailing) and not stream.read(1))
            return files
        entry = tarfile.TarInfo.frombuf(block, "ascii", "strict")
        require(not entry.linkname and entry.sparse is None and 0 <= entry.size <= remaining)
        if index == 0:
            require(entry.name == "." and entry.type == tarfile.DIRTYPE and entry.size == 0)
            continue
        name = entry.name.removeprefix("./")
        require(
            name != entry.name and name not in seen and all(part not in ("", ".", "..") for part in name.split("/"))
        )
        seen.add(name)
        if entry.type == tarfile.DIRTYPE:
            require(
                entry.size == 0
                and (
                    DIRECTORY.fullmatch(name)
                    or VAULT_DIRECTORY.fullmatch(name)
                    or WORKING_DIR.fullmatch(name)
                    or disposable_download_cache(name, directory=True)
                )
            )
            # Diagnostics and generated download artifacts never need extraction.
            if not disposable_download_cache(name, directory=True):
                (root / name).mkdir(mode=0o700)
            continue
        require(entry.type == tarfile.REGTYPE)
        remaining -= entry.size
        if DIAGNOSTIC.fullmatch(name) or disposable_download_cache(name, directory=False):
            transfer(stream, None, entry.size)
        else:
            require(
                len(files) < MAX_FILES
                and entry.size > 0
                and (
                    name == DATABASE
                    or BLOB.fullmatch(name)
                    or VAULT_FILE.fullmatch(name)
                    or WORKING_CACHE.fullmatch(name)
                )
            )
            path = root / name
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as out:
                files[name] = (entry.size, transfer(stream, out, entry.size))
        padding = bytes(-entry.size % tarfile.BLOCKSIZE)
        require(stream.read(len(padding)) == padding)
    raise ValueError("Excessive members")


def _verify_refresh_vault(root: Path, keys: CoreKeys, independent: bytes | None) -> str | None:
    """Prove the account Vault copy matches an independently retained erasure head."""
    with closing(keys.open_existing(root / DATABASE, readonly=True)) as core:
        binding = core.execute("SELECT value FROM state WHERE key='private_vault_lineage'").fetchone()
        pending = core.execute(
            """SELECT 1 FROM state WHERE key GLOB 'privacy_erase/*'
            OR key GLOB 'privacy_history_erasure_pending/*' LIMIT 1"""
        ).fetchone()
    base = root / "private-vault"
    if not base.exists():
        require(binding is None and independent is None and pending is None)
        return None
    require(independent is not None and binding is not None and pending is None)

    from archive.private_vault import AGE_MAGIC
    from prototypes.private_vault.backup import DATABASE as VAULT_DATABASE
    from prototypes.private_vault.backup import OBJECTS, ErasureCheckpoint, _read_file
    from prototypes.private_vault.backup import _inventory as vault_inventory
    from prototypes.private_vault.erasure_authority import SQLiteErasureWitness

    archive, authority, control = (base / name for name in ("archive", "witness", "control"))
    require(not any(control.glob("import-*")))
    with _read_file(control / "latest.json") as source:
        require(hmac.compare_digest(source.read(513), independent))
    checkpoint = ErasureCheckpoint(**json.loads(independent, object_pairs_hook=_unique))
    with _read_file(control / "routing.bin") as source:
        material = source.read(113)
    with _read_file(control / "account.bin") as source:
        account = source.read(33)
    with _read_file(control / "bot") as source:
        bot = source.read(17)
    require(
        len(material) == 112
        and len(account) == 32
        and len({material[:32], material[32:64], material[64:96], account}) == 4
        and re.fullmatch(rb"[1-9][0-9]{0,15}", bot)
        and int(bot) < 2**52
        and material[96:].hex() == binding[0] == checkpoint.lineage
    )

    witness = SQLiteErasureWitness(authority, archive, lineage=checkpoint.lineage, authority_key=material[32:64])
    uri = (archive / VAULT_DATABASE).as_uri() + "?mode=ro&immutable=1"
    with (
        witness.read_guard(expected=checkpoint) as guard,
        guard.fence() as head,
        closing(sqlite3.connect(uri, uri=True)) as db,
    ):
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        head.require_applied(db, material[:32])
        for item in vault_inventory(db).attachments:
            # vault_files already checked the full size/digest for this object.
            with _read_file(archive / OBJECTS / item.object_name) as source:
                require(source.read(len(AGE_MAGIC)) == AGE_MAGIC and source.read(1))
    return hashlib.sha256(independent).hexdigest()


def verify_refresh(args) -> dict:
    """Verify an offline refresh copy. Never admit writes or restore a working database."""
    private(args.scratch)
    current_checkpoint = getattr(args, "current_checkpoint", None)
    paths = (args.source, args.identity, args.recipients)
    if current_checkpoint is not None:
        paths += (current_checkpoint,)
    require(len(set(paths)) == len(paths) and args.source.name.endswith(".tar.age"))
    for path in paths:
        require(not path.is_relative_to(args.scratch) and not path.is_relative_to(args.key_directory))
        require(not args.scratch.is_relative_to(path.parent))
    independent = None
    if current_checkpoint is not None:
        with _pinned(current_checkpoint, 512) as stream:
            independent = stream.read(513)
    require(re.fullmatch(r"[0-9a-f]{64}", args.sha256) and re.fullmatch(r"[0-9a-f]{64}", args.recipient_sha256))
    public = recipient(args.recipients, pinned=True)
    require(hmac.compare_digest(hashlib.sha256(public).hexdigest(), args.recipient_sha256))
    provider = FileKeyProvider(args.key_directory, args.scratch)
    provider.require_only(KeyID("database", args.database_version), KeyID("attachments", args.attachment_version))
    keys = CoreKeys.load(
        provider,
        database_version=args.database_version,
        attachment_version=args.attachment_version,
        expected_generation=args.storage_generation,
    )
    size = regular(args.source, MAX_BYTES)
    # The uncompressed age stream bounds the extracted ciphertext bytes. Budget
    # the encrypted temporary file, both restored/canonical copies, SQLCipher
    # journal space and a reserve before creating any temporary files.
    reserve = max(256 * 1024**2, size // 5)
    require(shutil.disk_usage(args.scratch).free >= 4 * size + reserve)
    with (
        _pinned(args.source, MAX_BYTES) as source,
        tempfile.TemporaryDirectory(dir=args.scratch, prefix="refresh-") as stage,
        tempfile.TemporaryFile(dir=stage) as encrypted,
    ):
        digest = transfer(source, encrypted, size)
        require(not source.read(1) and hmac.compare_digest(digest.hex(), args.sha256))
        encrypted.seek(0)
        identity = _identity(args.identity, public)
        original = Path(stage) / "original"
        original.mkdir(mode=0o700)
        with subprocess.Popen(
            ["age", "--decrypt", "-i", "-", f"/proc/self/fd/{encrypted.fileno()}"],
            env=age_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=(encrypted.fileno(),),
        ) as process:
            with process.stdin as pipe:
                require(pipe.write(identity) == len(identity))
            with process.stdout as out:
                files = unpack_refresh(out, original)
            require(process.wait() == 0)
        # Space may have changed since capture; refuse before duplicating any
        # recovered data if there is not room for the copy, journal and reserve.
        copy_size = sum(entry_size for entry_size, _ in files.values())
        require(shutil.disk_usage(args.scratch).free >= copy_size + files[DATABASE][0] + reserve)
        canonical = Path(stage) / "sealed"
        canonical.mkdir(mode=0o700)
        # Do not open the freshly restored DB in place. _prepare_copy verifies
        # SQLCipher and FTS on a separate copy; it authenticates every permanent
        # and cached attachment, rejecting unknown/orphaned files. Cache promotion
        # happens only on that disposable copy, never on the backup or writer.
        promoted = _prepare_copy(original, canonical, files, keys)
        checkpoint_sha256 = _verify_refresh_vault(canonical, keys, independent)
        for name, (entry_size, entry_digest) in files.items():
            path = original / name
            require(regular(path, entry_size) == entry_size)
            with path.open("rb") as stream:
                require(transfer(stream, None, entry_size) == entry_digest and not stream.read(1))
        report = {
            "schema": REFRESH_REPORT,
            "snapshot_sha256": digest.hex(),
            "source_sha256": fingerprint(files),
            "storage_generation": args.storage_generation,
            "database_version": args.database_version,
            "attachment_version": args.attachment_version,
            "promoted": promoted,
        }
        if checkpoint_sha256 is not None:
            report.update(schema=VAULT_REFRESH_REPORT, vault_checkpoint_sha256=checkpoint_sha256)
        return report


def _quarantine_inputs(args) -> bytes:
    output = args.destination.parent
    inputs = (args.source, args.identity, args.recipients)
    require(len(set(inputs)) == len(inputs) and args.source.name.endswith(".tar.age"))
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", args.destination.name))
    for directory in (output, args.key_directory, *(path.parent for path in inputs)):
        require(directory.anchor == "/" and ".." not in directory.parts)
        with _private_directory(directory):
            pass
    require(not any(output.iterdir()) and not output.is_relative_to(args.key_directory))
    for path in inputs:
        require(path.name not in ("", "..") and not path.is_relative_to(args.key_directory))
        require(not output.is_relative_to(path.parent))
    return recipient(args.recipients, pinned=True)


def _publish_once(work: Path, destination: Path) -> None:
    """Linux RENAME_NOREPLACE. A plain rename can silently overwrite an empty directory."""
    import ctypes

    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    require(rename is not None and work.parent == destination.parent)
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    with _private_directory(work.parent) as parent:
        if rename(parent, os.fsencode(work.name), parent, os.fsencode(destination.name), 1) != 0:
            raise OSError(ctypes.get_errno(), "Quarantine publication failed")
    sync_directory(destination.parent)


def _quarantine(args, key, signature, public) -> dict:
    # A wrapper rather than a data-volume root: never activate it or write a selector.
    with tempfile.TemporaryDirectory(dir=args.destination.parent, prefix=".pending-") as work:
        root = Path(work) / "quarantined"
        root.mkdir(mode=0o700)
        digest = _recover(args, key, signature, root, public=public)
        require_current_checkpoint(root, getattr(args, "current_checkpoint", None))
        sync_directory(Path(work))
        _publish_once(Path(work), args.destination)
    return {
        "status": "quarantined",
        "storage_generation": args.storage_generation,
        "snapshot_generation": args.generation,
        "snapshot_sha256": digest,
        "tree_sha256": args.tree_sha256,
    }


def run(args) -> None:
    require(sys.platform == "linux")
    if args.command == "verify-refresh":
        # The local verifier handles keys and plaintext chunks in process memory;
        # never enable a core dump. The caller must enforce offline/no-swap
        # execution (or trusted encrypted swap) on the operator's machine.
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        print(json.dumps(verify_refresh(args), sort_keys=True))
        return
    if args.command == "seal":
        print(json.dumps(seal(args), sort_keys=True))
        return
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
    quarantine = args.command == "restore-quarantine"
    public = _quarantine_inputs(args) if quarantine else recipient(args.recipients)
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
    if quarantine:
        data = args.destination.parent
    else:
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
    if quarantine:
        result = _quarantine(args, key, signature, public)
    elif args.command == "snapshot":
        result = snapshot(args, key, signature, public)
    else:
        result = verify(args, key, signature)
    print(json.dumps(result, sort_keys=True))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser(
        "seal", allow_abbrev=False, help="Prepare a new candidate from a stopped read-only copy"
    )
    prepare.add_argument("source", type=Path)
    prepare.add_argument("destination", type=Path)
    prepare.add_argument(
        "--stopped", action="store_true", help="All writers stopped and checkpoint confirmed externally"
    )
    prepare.add_argument("--key-directory", type=Path, required=True)
    for option in ("storage-generation", "database-version", "attachment-version"):
        prepare.add_argument("--" + option, type=int, required=True)
    refresh = commands.add_parser(
        "verify-refresh", allow_abbrev=False, help="Verify only a fresh offline protected refresh tar, never activate"
    )
    refresh.add_argument("source", type=Path)
    refresh.add_argument(
        "--current-checkpoint", type=Path, help="Independently retained current Account Vault checkpoint"
    )
    for option in ("identity", "recipients", "key-directory", "scratch"):
        refresh.add_argument("--" + option, type=Path, required=True)
    for option in ("sha256", "recipient-sha256"):
        refresh.add_argument("--" + option, required=True)
    for option in ("storage-generation", "database-version", "attachment-version"):
        refresh.add_argument("--" + option, type=int, required=True)
    for name in ("inventory", "snapshot", "verify", "restore-quarantine"):
        options = {}
        if name == "restore-quarantine":
            options["help"] = "Recover to a new quarantine under an empty private parent; never activate"
        command = commands.add_parser(name, allow_abbrev=False, **options)
        if name == "restore-quarantine":
            command.add_argument("--current-checkpoint", type=Path)
        command.add_argument("source", type=Path)
        for option in ("generation", "storage-generation", "database-version", "attachment-version", "backup-version"):
            command.add_argument("--" + option, type=int, required=True)
        command.add_argument("--recipients", type=Path, required=True)
        if name != "inventory":
            command.add_argument("--key-directory", type=Path, required=True)
            command.add_argument("--public-key", required=True, help="Externally pinned raw Ed25519 public key, hex")
            command.add_argument("--signature", required=True, help="Detached Ed25519 signature, hex")
            command.add_argument("--tree-sha256", required=True)
        if name in ("snapshot", "restore-quarantine"):
            command.add_argument("destination", type=Path)
        if name in ("verify", "restore-quarantine"):
            command.add_argument("--identity", type=Path, required=True)
            if name == "verify":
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
        sqlite3.Error,
        InvalidSignature,
        InvalidTag,
    ):
        parser.exit(1, "Protected backup failed. No eligibility; check custody, generation, integrity and space.\n")


if __name__ == "__main__":
    main()
