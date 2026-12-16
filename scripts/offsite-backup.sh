#!/usr/bin/env bash
# Linux, one Compose bot. Never source the application environment or export the age identity.
set -euo pipefail
umask 077
base=/opt/threaddock
volume=threaddock_threaddock-data
state="$base/shared/offsite"
marker="$state/restart-pending"
pending="$state/pending.tar.age"
[[ -d "$state" && ! -L "$state" && ! -L "$marker" && ! -L "$pending" ]] || exit 1
exec 8>"$state/snapshot.lock"
flock -n 8
lock_deploy() {
  exec 9>"$base/deploy.lock"
  flock -w 1800 9
  if [[ -e "$base/shared/protected-cutover" || -L "$base/shared/protected-cutover" ]]; then
    echo 'Legacy offsite backup and recovery are disabled during protected cutover.' >&2
    exit 1
  fi
}

resume_bot() {
  [[ -f "$marker" ]] || return 0
  local id status
  read -r id < "$marker" || return 1
  [[ $id =~ ^[a-f0-9]{64}$ ]] || return 1
  # If the service was interrupted, stop its read-only snapshot before resuming writes.
  docker container rm --force "threaddock-offsite-$id" >/dev/null 2>&1 || true
  docker start "$id" >/dev/null || return 1
  for _ in {1..36}; do
    status=$(docker inspect --format '{{.State.Health.Status}}' "$id") || return 1
    if [[ "$status" == healthy ]]; then
      rm -- "$marker"
      return
    fi
    sleep 5
  done
  return 1
}

if [[ ${1:-} == --recover ]]; then
  [[ -e "$marker" ]] || exit 0
  lock_deploy
  resume_bot
  exit 0
fi
[[ $# == 0 ]] || exit 2
if [[ -e "$marker" ]]; then
  lock_deploy
  resume_bot
  echo 'Recovered an interrupted stop. Review the previous run before taking another snapshot.' >&2
  exit 1
fi

host=${OFFSITE_HOST:?Set OFFSITE_HOST}
user=${OFFSITE_USER:?Set OFFSITE_USER}
port=${OFFSITE_PORT:-22}
[[ "$host" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ && "$user" =~ ^[a-z_][a-z0-9_-]*$ ]] || exit 2
[[ "$port" =~ ^[0-9]{1,5}$ ]] && (( 10#$port > 0 && 10#$port <= 65535 )) || exit 2
recipients="$base/shared/backup-age/recipients.txt"
for file in "$state/known_hosts" "$state/id_ed25519" "$recipients"; do
  [[ -f "$file" && -s "$file" && ! -L "$file" ]] || exit 1
done
[[ ! -L "$base/shared/backup-age" ]] || exit 1
remote=(ssh -F /dev/null -T -p "$port" -o BatchMode=yes -o ConnectTimeout=15
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$state/known_hosts"
  -o GlobalKnownHostsFile=/dev/null -o UpdateHostKeys=no -o IdentitiesOnly=yes
  -o IdentityAgent=none -o ForwardAgent=no -o ClearAllForwardings=yes
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -i "$state/id_ed25519" "$user@$host")
upload() {
  local digest bytes reply
  digest=$(sha256sum "$pending")
  digest=${digest%% *}
  bytes=$(stat -c %s "$pending")
  [[ $bytes -gt 0 && "$digest" =~ ^[0-9a-f]{64}$ ]] || return 1
  reply=$("${remote[@]}" put "$digest" "$bytes" < "$pending" 2>/dev/null) || return 1
  [[ "$reply" == stored ]] || return 1
  printf 'Encrypted snapshot verified by receiver. SHA256=%s bytes=%s\n' "$digest" "$bytes"
  rm -- "$pending"
}

# Retry only a complete encrypted file. No downtime when the receiver is unavailable.
result=$("${remote[@]}" probe </dev/null 2>/dev/null)
[[ "$result" == ready ]] || exit 1
if [[ -f "$pending" ]]; then upload; fi
lock_deploy
bot=$(docker ps --no-trunc -q --filter label=com.docker.compose.project=threaddock --filter label=com.docker.compose.service=bot)
[[ "$bot" =~ ^[0-9a-f]{64}$ && "$(docker ps --no-trunc -q --filter volume="$volume")" == "$bot" ]] || exit 1
image=$(docker inspect --format '{{.Image}}' "$bot")
[[ "$image" =~ ^sha256:[a-f0-9]{64}$ ]] || exit 1
snapshot=(docker run --rm --pull never --log-driver none --name "threaddock-offsite-$bot" --network none --read-only
  --cap-drop ALL --security-opt no-new-privileges:true --user 10001:10001
  --mount "type=volume,src=$volume,dst=/source,readonly"
  --mount "type=bind,src=$recipients,dst=/recipients.txt,readonly"
  "$image" python scripts/backup.py --recipients /recipients.txt /source -)
estimate=$("${snapshot[@]}" --check)
[[ "$estimate" =~ ^[0-9]{1,12}$ ]] || exit 1

# Bound the local ciphertext and preserve at least 1 GiB for the running app.
available=$(df -B1 --output=avail "$state" | tail -n 1)
blocks=$(( (available - 1024**3) / 1024 ))
if (( blocks > 32*1024**2 )); then blocks=$((32*1024**2)); fi
if (( blocks * 1024 < estimate )); then
  echo 'Snapshot estimate exceeds local free space or the 32 GiB transfer limit.' >&2
  exit 1
fi
temporary=$(mktemp "$state/partial.XXXXXXXX")
cleanup() {
  local result=$?
  trap - EXIT INT TERM HUP
  if ! resume_bot; then
    echo 'Bot restart not confirmed. Recovery marker retained.' >&2
    result=1
  fi
  if [[ -e "$temporary" ]]; then rm -- "$temporary"; fi
  exit "$result"
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP
printf '%s\n' "$bot" > "$marker"
docker stop --time 45 "$bot" >/dev/null
writers=$(docker ps --no-trunc -q --filter volume="$volume")
[[ -z "$writers" ]] || exit 1
(ulimit -f "$blocks"; timeout --kill-after=10s 10m "${snapshot[@]}") > "$temporary"
[[ -s "$temporary" ]]
mv -T -- "$temporary" "$pending"
resume_bot
flock -u 9
upload
