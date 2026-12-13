#!/usr/bin/env bash
# Only an already built isolated Core on CI, with synthetic disposable tmpfs.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true && $# -eq 0 ]]
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --tmpfs /fixture:size=32m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec,noswap \
  --tmpfs /run/td-crypto-ci:size=32m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec,noswap \
  -i --entrypoint python threaddock:core-isolated -B - <<'PY'
import hashlib
import os
import secrets
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import sqlcipher3

from archive.repository import ArchiveRepository
from storage.database import Database
from storage.keys import STORAGE_BINDING, CoreKeys, FileKeyProvider

os.umask(0o077)
root = Path("/fixture")
data, pins = root / "data", root / "pins"
data.mkdir()
(data / "archive").mkdir()
pins.mkdir()
for identifier in ("database-v7", "attachments-v2"):
    path = pins / (identifier + ".key")
    path.write_bytes(secrets.token_bytes(32))
    path.chmod(0o400)
pair = CoreKeys.load(FileKeyProvider(pins, data), database_version=7, attachment_version=2, expected_generation=11)

source = root / "synthetic-legacy.sqlite3"
with closing(Database(source, root)) as original:
    ArchiveRepository(original)
    original.set_state("synthetic_fixture", "offline")
target = data / "threaddock.sqlite3"
target.touch(exist_ok=False)
with closing(sqlcipher3.connect(target.as_uri() + "?mode=rw", uri=True)) as db:
    db.set_key(pair.cipher.key.hex())
    db.execute("PRAGMA cipher_log_level=NONE")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("ATTACH DATABASE ? AS legacy KEY ''", (source.as_uri() + "?mode=ro&immutable=1",))
    version = int(db.execute("PRAGMA legacy.user_version").fetchone()[0])
    db.execute("SELECT sqlcipher_export('main', 'legacy')").fetchall()
    db.execute(f"PRAGMA main.user_version={version}")
    db.execute("DETACH DATABASE legacy")
    with db:
        db.execute("INSERT INTO state(key, value) VALUES (?, ?)", (STORAGE_BINDING, pair.binding))
source.unlink()
assert target.read_bytes()[:16] != b"SQLite format 3\x00"

environment = {
    **os.environ,
    "DATA_DIR": str(data),
    "MEDIA_MODE": "isolated",
    "STORAGE_MODE": "sqlcipher",
    "STORAGE_EXPECTED_GENERATION": "11",
    "STORAGE_KEY_DIRECTORY": str(pins),
    "STORAGE_MEDIA_SCRATCH": "/run/td-crypto-ci",
    "DATABASE_KEY_VERSION": "7",
    "ATTACHMENT_KEY_VERSION": "2",
    "MAX_DOWNLOAD_MB": "1",
    "MIN_FREE_DISK_MB": "1",
    "PYTHON_DOTENV_DISABLED": "1",
}
command = [sys.executable, "-B", "main.py", "--check", "--no-token"]
before = hashlib.sha256(target.read_bytes()).digest()
good = subprocess.run(command, env=environment, timeout=30)
assert good.returncode == 0
for bad_pin in ({"ATTACHMENT_KEY_VERSION": "3"}, {"STORAGE_EXPECTED_GENERATION": "12"}):
    bad = subprocess.run(command, env={**environment, **bad_pin}, timeout=30)
    assert bad.returncode != 0 and hashlib.sha256(target.read_bytes()).digest() == before
assert not (data / "app.lock").exists() and not (data / "work").exists()
print("Verified exact Core image with SQLCipher, FTS, dedicated no-swap tmpfs and key/generation refusal")
PY
