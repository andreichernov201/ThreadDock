#!/usr/bin/env bash
# Hosted Linux CI: rehearse a disposable encrypted backup and offline restore.
# No host binds, operator environment files, registry access or production data.
set -euo pipefail
umask 077
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]] || exit 2
docker() {
  env -i PATH=/usr/bin:/bin HOME=/nonexistent DOCKER_CONFIG=/nonexistent \
    /usr/bin/docker --host=unix:///var/run/docker.sock "$@"
}
[[ $# -le 1 ]] || exit 2
tag=${1:-threaddock:backup}
[[ "$tag" != -* ]] || exit 2
image=$(docker image inspect --format '{{.Id}}' "$tag")
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 1
[[ $(docker image inspect --format '{{.Config.User}}' "$image") == 10001:10001 ]] || exit 1

volume=
stopped=
handoff=
custodian=
cleanup() {
  local result=$?
  trap - EXIT INT TERM
  if [[ -n $custodian ]]; then docker rm -f "$custodian" >/dev/null || result=1; fi
  if [[ -n $stopped ]]; then docker volume rm "$stopped" >/dev/null || result=1; fi
  if [[ -n $handoff ]]; then docker volume rm "$handoff" >/dev/null || result=1; fi
  if [[ -n $volume ]]; then docker volume rm "$volume" >/dev/null || result=1; fi
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Keep the fixture tmpfs mounted between runs. The disposable age identity lives
# only on the offline custodian's PRIVATE tmpfs, never on this shared volume.
volume=$(docker volume create --driver local --opt type=tmpfs --opt device=tmpfs \
  --opt o=size=16m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec)
stopped=$(docker volume create --driver local --opt type=tmpfs --opt device=tmpfs \
  --opt o=size=8m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec)
handoff=$(docker volume create --driver local --opt type=tmpfs --opt device=tmpfs \
  --opt o=size=8m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec,noswap)
stopped_mount="type=volume,src=$stopped,dst=/stopped,volume-nocopy"
handoff_mount="type=volume,src=$handoff,dst=/handoff,volume-nocopy"
run=(docker run --rm --pull never --network none --read-only --log-driver none
  --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 32
  --memory 128m --memory-swap 128m)
mount="type=volume,src=$volume,dst=/fixture,volume-nocopy"
custodian=$("${run[@]}" -d --mount "$mount" --mount "$stopped_mount" --mount "$handoff_mount" \
  --tmpfs /tmp:size=16m,mode=1777,nosuid,nodev,noexec \
  "$image" python -B -c 'import time; time.sleep(300)')
docker exec -i "$custodian" python -B - <<'PY'
import hashlib
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

assert (os.getuid(), os.getgid()) == (10001, 10001)
os.umask(0o077)
subprocess.run(["age-keygen", "-o", "/tmp/identity"], check=True, capture_output=True)
subprocess.run(["age-keygen", "-y", "-o", "/fixture/recipients.txt", "/tmp/identity"], check=True, capture_output=True)
source = Path("/fixture/source")
source.mkdir()
blob = "blobs/10/" + "a" * 32
file = source / "archive" / blob
file.parent.mkdir(parents=True)
file.write_bytes(b"synthetic")
database = source / "threaddock.sqlite3"
with closing(sqlite3.connect(database)) as conn:
    conn.executescript("CREATE VIRTUAL TABLE archive_search USING fts5(value);"
                       "CREATE TABLE archive_media(owner_id,id,local_path,size);")
    conn.execute("INSERT INTO archive_media VALUES(?,?,?,?)", (10, "a" * 32, blob, 9))
    conn.commit()
Path("/tmp/before").write_bytes(hashlib.sha256(database.read_bytes()).digest())
PY

snapshot=("${run[@]}" --mount "$mount,readonly" "$image" python -B -m scripts.backup
  --recipients /fixture/recipients.txt /fixture/source)
estimate=$("${snapshot[@]}" --check -)
[[ "$estimate" =~ ^[1-9][0-9]*$ ]] || exit 1
"${snapshot[@]}" - | docker exec -i "$custodian" python -B -c '
import sys
from pathlib import Path
data = sys.stdin.buffer.read(8 * 1024**2 + 1)
assert len(data) <= 8 * 1024**2 and data.startswith(b"age-encryption.org/v1\n")
Path("/tmp/full.tar.age").write_bytes(data)'
docker exec "$custodian" python -B -m scripts.restore --identity /tmp/identity /tmp/full.tar.age /tmp/restored
docker exec -i "$custodian" python -B - <<'PY'
import hashlib
from pathlib import Path

digest = Path("/tmp/before").read_bytes()
for root in (Path("/fixture/source"), Path("/tmp/restored")):
    assert (root / "archive/blobs/10" / ("a" * 32)).read_bytes() == b"synthetic"
assert hashlib.sha256(Path("/fixture/source/threaddock.sqlite3").read_bytes()).digest() == digest
PY

# Repeat with a sealed SQLCipher + encrypted-attachment working fixture. The
# fixture and provisioning code are injected only by this test, not shipped.
drill=prototypes/crypto_lab/backup_image.py
docker exec -i "$custodian" python -B - prepare < "$drill"
# Only this read-only synthetic sealer can see the extra volume with disposable Core keys.
# Neither the writer nor the offsite transport receives this mount.
docker exec -i "$custodian" python -B - prepare-seal < "$drill"
"${run[@]}" -i --mount "$stopped_mount,readonly" --mount "$handoff_mount" \
  "$image" python -B - seal < "$drill"
docker exec -i "$custodian" python -B - sign-sealed < "$drill"
"${run[@]}" -i --mount "$mount,readonly" --mount "$handoff_mount,readonly" \
  --tmpfs /tmp:size=16m,mode=1777,nosuid,nodev,noexec \
  "$image" python -B - snapshot < "$drill" \
  | docker exec -i "$custodian" python -B -c '
import sys
from pathlib import Path
frame = sys.stdin.buffer.read(4 * 1024**2 + 33)
if not 32 < len(frame) <= 4 * 1024**2 + 32:
    raise SystemExit("Incorrect synthetic backup length")
with Path("/tmp/offline/frame").open("xb") as output:
    output.write(frame)'
docker exec -i "$custodian" python -B - verify < "$drill"
