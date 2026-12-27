#!/usr/bin/env bash
# GitHub-hosted CI only: legacy Core fixture -> Backup CLI on a read-only mount -> protected Core.
set -euo pipefail
[[ $# == 0 && ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
docker() {
  env -i PATH=/usr/bin:/bin HOME=/nonexistent DOCKER_CONFIG=/nonexistent \
    /usr/bin/docker --host=unix:///var/run/docker.sock "$@"
}
core=$(docker image inspect --format '{{.Id}}' threaddock:core-isolated)
backup=$(docker image inspect --format '{{.Id}}' threaddock:backup)
[[ $core =~ ^sha256:[0-9a-f]{64}$ && $backup =~ ^sha256:[0-9a-f]{64}$ && $core != "$backup" ]]
holders=()
volumes=()
cleanup() {
  local result=$?
  trap - EXIT INT TERM
  for holder in "${holders[@]}"; do docker rm -f "$holder" >/dev/null || result=1; done
  for volume in "${volumes[@]}"; do docker volume rm "$volume" >/dev/null || result=1; done
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
run=(docker run --rm --pull never --network none --read-only --log-driver none --no-healthcheck
  --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 32 --memory 384m --memory-swap 384m)
for size in 32m 128m 128m; do
  volume=$(docker volume create --driver local --opt type=tmpfs --opt device=tmpfs \
    --opt "o=size=$size,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec,noswap")
  volumes+=("$volume")
  # Only keep the driver tmpfs alive. The fixture writer exits before the read-only migration.
  holder=$("${run[@]}" -d --mount "type=volume,src=$volume,dst=/held,readonly,volume-nocopy" \
    --entrypoint python "$core" -B -c 'import time; time.sleep(300)')
  holders+=("$holder")
done
source_mount="type=volume,src=${volumes[0]},dst=/fixture,volume-nocopy"
previous_mount="type=volume,src=${volumes[1]},dst=/output,volume-nocopy"
output_mount="type=volume,src=${volumes[2]},dst=/output,volume-nocopy"
pin=$("${run[@]}" -i --mount "$source_mount" --entrypoint python "$core" -B - <<'PY'
import hashlib
import os
import time
from contextlib import closing
from pathlib import Path

from archive.blobs import BLOCK_BYTES, BlobRef, LocalBlobStore
from archive.config import ArchiveSettings
from archive.service import ArchiveService
from config import Settings
from core.models import Destination
from storage.database import Database

assert os.geteuid() == 10001
os.umask(0o077)
source = Path("/fixture/source")
source.mkdir()
path = source / "threaddock.sqlite3"
payload = b"R" * BLOCK_BYTES + b"\x00synthetic tail"
attachment = {
    "file_id": "synthetic", "unique_id": "synthetic", "kind": "document",
    "filename": "fixture.bin", "mime_type": "application/octet-stream", "size": len(payload),
}
with closing(Database(path, source)) as db:
    service = ArchiveService(Settings(token="", data_dir=source, media_mode="isolated"), db, None, ArchiveSettings())
    repo = service.repository
    assert isinstance(service.blob_store, LocalBlobStore)
    sent = time.time() - 10
    for owner in (10, 20):
        repo.ensure_owner(owner)
        repo.update_owner(owner, {"enabled": True})
        repo.save_connection(str(owner), owner, True, {"can_reply": True})
        for label, sequence in (("original", 1), ("edited", 1), ("hidden", 2)):
            text = f"synthetic{label}{owner}"
            repo.ingest(
                owner_id=owner, connection_id=str(owner), source_chat_id=30, title="Synthetic",
                username="fixture", telegram_id=sequence, sent_at=sent,
                changed_at=sent + int(label == "edited"), outgoing=False, sender_id=30, media_group=None,
                payload={"body": text, "protected": False, "ephemeral": False, "reply_to": None,
                         "media": [attachment] if owner == 10 and sequence == 1 else []},
            )
        for label in ("original", "edited", "hidden"):
            query = f"synthetic{label}{owner}"
            assert len(repo.search(owner, query)["items"]) == int(label != "hidden")
            assert len(repo.search(owner, query, events_only=False)["items"]) == 1
            assert not repo.search(30 - owner, query, events_only=False)["items"]
    identifier, = db.connection.execute("SELECT id FROM archive_media WHERE owner_id=10").fetchone()
    media = repo.media(10, identifier)
    assert media and media["status"] == "pending" and repo.media(20, identifier) is None
    ref = BlobRef(10, identifier, len(payload))
    service.blob_store.write_stream(ref, [payload])
    service._store_archive_file(media, service.root / ref.relative)
    assert b"".join(service.blob_store.read_range(ref)) == payload
    db.enqueue([("job", "https://example.invalid/synthetic", "key")], Destination(10, 1, 20), "video", 100)
    job = db.claim()
    db.delivered_piece(job.id, 0, [99])
    db.status(job.id, "uncertain")
files = sorted(p for p in source.rglob("*") if p.is_file())
assert set(files) == {path, service.root / ref.relative}
digest = hashlib.sha256()
for file in files:
    digest.update(file.relative_to(source).as_posix().encode() + b"\0" + hashlib.sha256(file.read_bytes()).digest())
print(digest.hexdigest())
PY
)
[[ $pin =~ ^[0-9a-f]{64}$ ]]
prepare() {
  "${run[@]}" -i --mount "$source_mount,readonly" --mount "$1" \
    --entrypoint python "$backup" -B - "$pin" "$2" <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path

from storage.keys import KeyID

assert os.geteuid() == 10001 and os.statvfs("/fixture/source").f_flag & os.ST_RDONLY
os.umask(0o077)
base = Path("/output")
keys = base / "pins"
keys.mkdir()
versions = {"16": (4, 2), "17": (5, 3)}
database_version, attachment_version = versions[sys.argv[2]]
for role in (KeyID("database", database_version), KeyID("attachments", attachment_version)):
    path = keys / role.filename
    path.write_bytes(os.urandom(32))
    path.chmod(0o400)
cli = [sys.executable, "-B", "-m", "scripts.protected_migrate"]
source = "/fixture/source"
assert json.loads(subprocess.check_output([*cli, "inspect", source, "--stopped"])) == {"source_sha256": sys.argv[1]}
receipt = json.loads(subprocess.check_output([
    *cli, "prepare", source, base / "attempt", "--stopped", "--source-sha256", sys.argv[1],
    "--key-directory", keys, "--database-version", str(database_version),
    "--attachment-version", str(attachment_version), "--storage-generation", sys.argv[2],
]))
assert receipt["storage_generation"] == int(sys.argv[2]) and receipt["compared_rows"] > 0 and receipt["promoted"] == 0
assert receipt["source_sha256"] == sys.argv[1] and len(receipt["tree_sha256"]) == 64
print(receipt["tree_sha256"])
PY
}

# These pins and the writer admission fence live outside both volumes.
# A lost controller is NOT a reason to reset the fence; a new run creates new fixtures.
previous_pin=$(prepare "$previous_mount" 16)
selected_pin=$(prepare "$output_mount" 17)
readonly previous_pin selected_pin
[[ $previous_pin =~ ^[0-9a-f]{64}$ && $selected_pin =~ ^[0-9a-f]{64}$ && $previous_pin != "$selected_pin" ]]
observe() {
  "${run[@]}" -i --mount "type=volume,src=${volumes[1]},dst=/previous,readonly,volume-nocopy" \
    --mount "type=volume,src=${volumes[2]},dst=/selected,readonly,volume-nocopy" \
    --entrypoint python "$backup" -B - "$1" "$writer_fence" "$previous_pin" "$selected_pin" \
    < prototypes/crypto_lab/rollback_rehearsal.py
}
writer_fence=closed
observe before
readonly writer_fence=issued
observe fenced
"${run[@]}" -i --mount "$source_mount,readonly" --mount "$output_mount" \
  --entrypoint python "$core" -B - "$pin" <<'PY'
import hashlib
import json
import os
import sys
from contextlib import closing
from pathlib import Path

from archive.blobs import BLOCK_BYTES, BlobRef
from archive.encrypted_blobs import EncryptedBlobs
from archive.repository import ArchiveRepository
from core.models import Destination
from storage.database import Database
from storage.keys import CoreKeys, FileKeyProvider

assert os.geteuid() == 10001
source = Path("/fixture/source/threaddock.sqlite3")
digest = hashlib.sha256()
for file in sorted(p for p in source.parent.rglob("*") if p.is_file()):
    digest.update(file.relative_to(source.parent).as_posix().encode() + b"\0" + hashlib.sha256(file.read_bytes()).digest())
assert digest.hexdigest() == sys.argv[1]
candidate = Path("/output/attempt/candidate")
keys = CoreKeys.load(
    FileKeyProvider(Path("/output/pins"), candidate), database_version=5, attachment_version=3, expected_generation=17
)
with closing(Database(candidate / source.name, candidate, cipher=keys)) as db:
    repo = ArchiveRepository(db)
    assert repo.owner(10)["enabled"] and repo.owner(20)["enabled"]
    assert db.recover() == 0
    assert [row[0] for row in db.connection.execute("SELECT status FROM jobs")] == ["uncertain"]
    # Retain delivery position and job linkage, never the recipient's Telegram message IDs.
    assert [(row[0], row[1], json.loads(row[2])) for row in db.connection.execute(
        "SELECT d.piece,j.progress,d.message_ids FROM deliveries d JOIN jobs j ON d.job_id=j.id"
    )] == [(0, 1, [])]
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    for owner in (10, 20):
        for label in ("original", "edited", "hidden"):
            query = f"synthetic{label}{owner}"
            assert len(repo.search(owner, query)["items"]) == int(label != "hidden")
            hits = repo.search(owner, query, events_only=False)["items"]
            assert len(hits) == 1 and hits[0]["match_text"] == query
            assert not repo.search(30 - owner, query, events_only=False)["items"]
    identifier, = db.connection.execute("SELECT id FROM archive_media WHERE owner_id=10").fetchone()
    item = repo.media(10, identifier)
    assert item["status"] == "ready" and repo.media(20, identifier) is None
    ref = BlobRef(10, identifier, item["size"])
    store = EncryptedBlobs(candidate / "archive", keys.attachment_version, keys.attachment_key)
    assert store.verify_existing(db.connection) == 1
    assert b"".join(store.read_range(ref)) == b"R" * BLOCK_BYTES + b"\x00synthetic tail"
    # The prior generation is not even mounted in this writer.
    count = db.enqueue(
        [("synthetic-after-cutover", "https://example.invalid/new", "key2")], Destination(10, 2, 20), "video", 100
    )
    assert count == 1
print("Read-only offline migration verified: encrypted Core reopened two owners, isolated FTS, hidden history,"
      " two-block attachment, uncertain job and delivery receipt.")
PY
observe after
