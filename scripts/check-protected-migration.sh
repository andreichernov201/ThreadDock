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
for size in 32m 128m; do
  volume=$(docker volume create --driver local --opt type=tmpfs --opt device=tmpfs \
    --opt "o=size=$size,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec,noswap")
  volumes+=("$volume")
  # Only keep the driver tmpfs alive. The fixture writer exits before the read-only migration.
  holder=$("${run[@]}" -d --mount "type=volume,src=$volume,dst=/held,readonly,volume-nocopy" \
    --entrypoint python "$core" -B -c 'import time; time.sleep(300)')
  holders+=("$holder")
done
source_mount="type=volume,src=${volumes[0]},dst=/fixture,volume-nocopy"
output_mount="type=volume,src=${volumes[1]},dst=/output,volume-nocopy"
pin=$("${run[@]}" -i --mount "$source_mount" --entrypoint python "$core" -B - <<'PY'
import hashlib
import os
from contextlib import closing
from pathlib import Path

from archive.repository import ArchiveRepository
from core.models import Destination
from storage.database import Database

assert os.geteuid() == 10001
os.umask(0o077)
source = Path("/fixture/source")
source.mkdir()
path = source / "threaddock.sqlite3"
with closing(Database(path, source)) as db:
    repo = ArchiveRepository(db)
    for owner in (10, 20):
        repo.ensure_owner(owner)
        repo.update_owner(owner, {"enabled": True})
        repo.save_connection(str(owner), owner, True, {"can_reply": True})
    db.enqueue([("job", "https://example.invalid/synthetic", "key")], Destination(10, 1, 20), "video", 100)
    job = db.claim()
    db.delivered_piece(job.id, 0, [99])
    db.status(job.id, "uncertain")
assert list(source.iterdir()) == [path]
print(hashlib.sha256(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest()).hexdigest())
PY
)
[[ $pin =~ ^[0-9a-f]{64}$ ]]
"${run[@]}" -i --mount "$source_mount,readonly" --mount "$output_mount" \
  --entrypoint python "$backup" -B - "$pin" <<'PY'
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
for role in (KeyID("database", 5), KeyID("attachments", 3)):
    path = keys / role.filename
    path.write_bytes(os.urandom(32))
    path.chmod(0o400)
cli = [sys.executable, "-B", "-m", "scripts.protected_migrate"]
source = "/fixture/source"
assert json.loads(subprocess.check_output([*cli, "inspect", source, "--stopped"])) == {"source_sha256": sys.argv[1]}
receipt = json.loads(subprocess.check_output([
    *cli, "prepare", source, base / "attempt", "--stopped", "--source-sha256", sys.argv[1],
    "--key-directory", keys, "--database-version", "5", "--attachment-version", "3", "--storage-generation", "17",
]))
assert receipt["storage_generation"] == 17 and receipt["compared_rows"] > 0 and receipt["promoted"] == 0
assert receipt["source_sha256"] == sys.argv[1] and len(receipt["tree_sha256"]) == 64
PY
"${run[@]}" -i --mount "$source_mount,readonly" --mount "$output_mount" \
  --entrypoint python "$core" -B - "$pin" <<'PY'
import hashlib
import json
import os
import sys
from contextlib import closing
from pathlib import Path

from archive.repository import ArchiveRepository
from storage.database import Database
from storage.keys import CoreKeys, FileKeyProvider

assert os.geteuid() == 10001
source = Path("/fixture/source/threaddock.sqlite3")
assert hashlib.sha256(source.name.encode() + b"\0" + hashlib.sha256(source.read_bytes()).digest()).hexdigest() == sys.argv[1]
candidate = Path("/output/attempt/candidate")
keys = CoreKeys.load(
    FileKeyProvider(Path("/output/pins"), candidate), database_version=5, attachment_version=3, expected_generation=17
)
with closing(Database(candidate / source.name, candidate, cipher=keys)) as db:
    repo = ArchiveRepository(db)
    assert repo.owner(10)["enabled"] and repo.owner(20)["enabled"]
    assert db.recover() == 0
    assert [row[0] for row in db.connection.execute("SELECT status FROM jobs")] == ["uncertain"]
    assert [json.loads(row[0]) for row in db.connection.execute("SELECT message_ids FROM deliveries")] == [[99]]
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
print("Read-only offline migration verified: encrypted Core reopened two owners, uncertain job and delivery receipt.")
PY
