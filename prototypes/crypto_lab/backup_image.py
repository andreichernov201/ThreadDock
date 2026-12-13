"""Small, disposable Backup Image drill. No production paths, keys or provisioning CLI."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import sqlcipher3 as sql
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from archive.blobs import BLOCK_BYTES, BlobRef
from archive.encrypted_blobs import EncryptedBlobs, verify_tmpfs
from scripts.backup import DATABASE, age_environment
from scripts.protected_backup import fingerprint, inventory, unpack
from storage.keys import STORAGE_BINDING, CoreKeys, FileKeyProvider, KeyID

VERSION = 3
STORAGE_GENERATION = 7
GENERATION = 11
LIMIT = 4 * 1024**2  # Hard cap for this two-file synthetic fixture, not a production transfer limit.
MARKER = b"threaddocksyntheticvault"
CONTENT = MARKER + bytes(range(256)) * (BLOCK_BYTES // 256)
REF = BlobRef(10, "a" * 32, len(CONTENT))
BLOB = "archive/" + REF.relative
DB_KEY = KeyID("database", VERSION)
BLOB_KEY = KeyID("attachments", VERSION)
BACKUP_KEY = KeyID("backup", VERSION)


def require(ok: bool) -> None:
    if not ok:
        raise ValueError("Synthetic vault verification failed")


def age(args, data=b""):
    return subprocess.run(args, input=data, capture_output=True, check=True, timeout=15, env=age_environment()).stdout


def generate_classic_fixture_identity(path: Path) -> None:
    # New age versions default to a hybrid recipient. This drill intentionally
    # generates the same single X25519 format supported by the sealed profile.
    help_output = subprocess.run(["age-keygen", "-help"], capture_output=True, timeout=15, env=age_environment())
    classic = ["-pq=false"] if b"-pq=false" in help_output.stdout + help_output.stderr else []
    age(["age-keygen", *classic, "-o", path])


def write_key(directory: Path, role: KeyID, data: bytes) -> None:
    with (directory / role.filename).open("xb") as file:
        os.fchmod(file.fileno(), 0o400)
        file.write(data)


def core_keys(directory: Path, root: Path) -> CoreKeys:
    return CoreKeys.load(
        FileKeyProvider(directory, root),
        database_version=VERSION,
        attachment_version=VERSION,
        expected_generation=STORAGE_GENERATION,
    )


def cli(command, *args, fail=False):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.protected_backup", command, *args],
        capture_output=True,
        timeout=30,
        env=age_environment(),
    )
    if fail:
        require(result.returncode == 1 and not result.stdout and result.stderr.startswith(b"Protected backup failed."))
    else:
        require(result.returncode == 0)
    return result.stdout


def arguments(shared: Path, generation=GENERATION):
    return [
        "--generation",
        str(generation),
        "--storage-generation",
        str(STORAGE_GENERATION),
        "--database-version",
        str(VERSION),
        "--attachment-version",
        str(VERSION),
        "--backup-version",
        str(VERSION),
        "--recipients",
        shared / "recipients",
    ]


def seal(shared: Path, private: Path):
    # This custodian creates all public pins. Never derive them from the backup.
    source = shared / "source"
    files = inventory(source)
    require(set(files) == {DATABASE, BLOB} and sum(v[0] for v in files.values()) < LIMIT // 2)
    require(all(MARKER not in (source / name).read_bytes() for name in files))
    declaration = cli("inventory", source, *arguments(shared))
    require(json.loads(declaration)["tree_sha256"] == fingerprint(files))
    signer = Ed25519PrivateKey.generate()
    pins = [
        "--tree-sha256",
        fingerprint(files),
        "--public-key",
        signer.public_key().public_bytes_raw().hex(),
        "--signature",
        signer.sign(declaration).hex(),
    ]
    for root in (private, shared):
        (root / "pins").write_text(json.dumps(pins))


def prepare(shared: Path, private: Path) -> None:
    verify_tmpfs(shared.parent)
    verify_tmpfs(private.parent)
    source, keys = shared / "source", private / "keys"
    for path in (shared, private, source, keys, shared / "auth"):
        path.mkdir(mode=0o700)
    generate_classic_fixture_identity(private / "identity")
    age(["age-keygen", "-y", "-o", shared / "recipients", private / "identity"])
    for role in (DB_KEY, BLOB_KEY, BACKUP_KEY):
        write_key(keys, role, os.urandom(32))
    provider = FileKeyProvider(keys, source)
    require(len({provider.read(role) for role in (DB_KEY, BLOB_KEY, BACKUP_KEY)}) == 3)
    write_key(shared / "auth", BACKUP_KEY, provider.read(BACKUP_KEY))
    core = core_keys(keys, source)
    with closing(sql.connect(str(source / DATABASE))) as db:
        db.set_key(core.cipher.key.hex())
        db.execute("PRAGMA cipher_log_level=NONE")
        require(bool(db.execute("PRAGMA cipher_version").fetchone()))
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript("""
            CREATE TABLE state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE jobs(id INTEGER PRIMARY KEY, status TEXT);
            CREATE TABLE deliveries(job_id INTEGER REFERENCES jobs(id), piece INTEGER, message_ids TEXT);
            INSERT INTO jobs VALUES (1,'queued'),(2,'uncertain');
            INSERT INTO deliveries VALUES (2,0,'[99]');
            CREATE VIRTUAL TABLE archive_search USING fts5(owner_id UNINDEXED, body);
            CREATE TABLE archive_messages(id TEXT PRIMARY KEY, owner_id INTEGER);
            INSERT INTO archive_messages VALUES ('message', 10);
            CREATE TABLE archive_media(owner_id INTEGER, id TEXT, size INTEGER, local_path TEXT,
                message_id TEXT REFERENCES archive_messages(id), status TEXT);
            CREATE TABLE archive_media_cache(media_id TEXT, size INTEGER, pinned INTEGER);
        """)
        db.execute("INSERT INTO state VALUES(?,?)", (STORAGE_BINDING, core.binding))
        db.execute("INSERT INTO archive_search VALUES(10,?)", (MARKER.decode(),))
        db.execute(
            "INSERT INTO archive_media VALUES(?,?,?,?,'message','ready')",
            (REF.owner_id, REF.identifier, REF.size, REF.relative),
        )
        db.commit()
    EncryptedBlobs(source / "archive", VERSION, core.attachment_key).write_stream(REF, [CONTENT])
    seal(shared, private)


def snapshot(shared: Path) -> bytes:
    """Only ciphertext, a backup MAC key, the public recipient and detached public evidence."""
    pins = json.loads((shared / "pins").read_bytes())
    with tempfile.TemporaryDirectory() as work:
        destination = Path(work) / "snapshot.tar.age"
        params = [shared / "source", destination, *arguments(shared), *pins, "--key-directory", shared / "auth"]
        receipt = json.loads(cli("snapshot", *params))
        cli("snapshot", *params, fail=True)  # Existing ciphertext cannot be replaced.
        encrypted = destination.read_bytes()
    require(receipt["snapshot_generation"] == GENERATION and receipt["storage_generation"] == STORAGE_GENERATION)
    require(encrypted.startswith(b"age-encryption.org/v1\n") and MARKER not in encrypted and len(encrypted) < LIMIT)
    require(receipt["snapshot_sha256"] == hashlib.sha256(encrypted).hexdigest())
    # Only the bounded CI pipe prepends the detached MAC. The underlying .tar.age is unmodified.
    return bytes.fromhex(receipt["mac"]) + encrypted


def verify_contents(root: Path, keys: Path) -> None:
    core = core_keys(keys, root)
    store = EncryptedBlobs(root / "archive", VERSION, core.attachment_key, scratch=root)
    with closing(core.open_existing(root / DATABASE)) as db:
        require(store.verify_existing(db) == 1)
        require(not db.execute("PRAGMA cipher_integrity_check").fetchall())
        require([row[0] for row in db.execute("PRAGMA integrity_check")] == ["ok"])
        require(not db.execute("PRAGMA foreign_key_check").fetchall())
        db.execute("BEGIN")
        db.execute("INSERT INTO archive_search(archive_search) VALUES('integrity-check')")
        db.rollback()
        require(
            [tuple(r) for r in db.execute("SELECT id,status FROM jobs ORDER BY id")]
            == [(1, "queued"), (2, "uncertain")]
        )
        require([tuple(r) for r in db.execute("SELECT * FROM deliveries")] == [(2, 0, "[99]")])
        owners = db.execute("SELECT owner_id FROM archive_search WHERE archive_search MATCH ?", (MARKER.decode(),))
        require([r[0] for r in owners] == [REF.owner_id])
        rows = [tuple(r) for r in db.execute("SELECT owner_id,id,size,local_path FROM archive_media")]
        require(rows == [(REF.owner_id, REF.identifier, REF.size, REF.relative)])
    require(b"".join(store.read_range(REF)) == CONTENT)
    start, stop = BLOCK_BYTES - 4, BLOCK_BYTES + 4
    require(b"".join(store.read_range(REF, start=start, stop=stop)) == CONTENT[start:stop])


def verify(shared: Path, private: Path, frame: bytes) -> None:
    keys, identity = private / "keys", private / "identity"
    pins = json.loads((private / "pins").read_bytes())
    tag, encrypted = frame[:32], frame[32:]
    require(0 < len(encrypted) <= LIMIT)
    scratch = private / "scratch"
    scratch.mkdir(mode=0o700)
    path = private / "copy.tar.age"
    with path.open("xb") as file:
        file.write(encrypted)
    sha = hashlib.sha256(encrypted).hexdigest()

    def trial(keydir=keys, use_identity=identity, generation=GENERATION, mac=tag, *, fail=True):
        result = cli(
            "verify",
            path,
            *arguments(shared, generation),
            *pins,
            "--key-directory",
            keydir,
            "--scratch",
            scratch,
            "--identity",
            use_identity,
            "--sha256",
            sha,
            "--mac",
            mac.hex(),
            fail=fail,
        )
        require(not list(scratch.iterdir()))
        if not fail:
            require(
                json.loads(result)
                == {"storage_generation": STORAGE_GENERATION, "snapshot_generation": GENERATION, "restored_sha256": sha}
            )

    trial(fail=False)
    # Independently compare exact values, FTS, receipts and a cross-block range.
    with tempfile.TemporaryDirectory(dir=scratch) as root:
        data = age(["age", "--decrypt", "-i", identity], encrypted)
        require(len(data) <= LIMIT and MARKER not in data)
        unpack(io.BytesIO(data), Path(root))
        require(fingerprint(inventory(Path(root))) == pins[1])
        verify_contents(Path(root), keys)
    generate_classic_fixture_identity(private / "wrong-identity")
    trial(use_identity=private / "wrong-identity")
    trial(generation=GENERATION - 1)
    trial(mac=bytes([tag[0] ^ 1]) + tag[1:])
    for bad in (DB_KEY, BLOB_KEY, BACKUP_KEY):
        other = private / ("wrong-" + bad.purpose)
        other.mkdir(mode=0o700)
        for role in (DB_KEY, BLOB_KEY, BACKUP_KEY):
            write_key(
                other, role, os.urandom(32) if bad == role else FileKeyProvider(keys, shared / "source").read(role)
            )
        trial(keydir=other)
    require(
        fingerprint(inventory(shared / "source")) == pins[1] and hashlib.sha256(path.read_bytes()).hexdigest() == sha
    )
    print("Encrypted vault OK: SQLCipher, FTS, queue, receipt, two-block attachment; six invalid restores rejected.")


def main():
    os.umask(0o077)
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as work:
            shared, private = Path(work) / "fixture", Path(work) / "offline"
            prepare(shared, private)
            verify(shared, private, snapshot(shared))
        return
    # CI pipes this file to python inside disposable networkless containers.
    require(sys.argv[0] == "-" and len(sys.argv) == 2 and os.getuid() == 10001)
    shared, private = Path("/fixture/vault"), Path("/tmp/offline")
    if sys.argv[1] == "prepare":
        prepare(shared, private)
    elif sys.argv[1] == "snapshot":
        require(not private.exists())
        sys.stdout.buffer.write(snapshot(shared))
    elif sys.argv[1] == "verify":
        verify(shared, private, (private / "frame").read_bytes())
    else:
        raise ValueError("Unknown synthetic phase")


if __name__ == "__main__":
    main()
