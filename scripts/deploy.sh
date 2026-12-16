#!/usr/bin/env bash
# stdin contains a short-lived read-only GHCR token, never a persistent PAT.
set -euo pipefail
umask 077

sha=${1:?Expected tested commit SHA}
image=${2:?Expected immutable image reference}
registry_user=${3:?Expected registry username}
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || exit 2
[[ "$image" =~ ^ghcr\.io/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$ ]] || exit 2
[[ "$registry_user" =~ ^[a-zA-Z0-9_-]+(\[bot\])?$ ]] || {
  echo 'Invalid GitHub registry username.' >&2
  exit 2
}
base=/opt/threaddock
release=$(pwd -P)
[[ "$release" == "$base/releases/$sha" ]] || exit 2
test -s "$base/shared/.env"
mkdir -p "$base/backups"
exec 9>"$base/deploy.lock"
flock -w 1800 9
# Protected cutover owns this path from the start of maintenance. Never
# resume legacy writes when that state exists, including an incomplete file.
cutover="$base/shared/protected-cutover"
if [[ -e "$cutover" || -L "$cutover" ]]; then
  echo 'Protected cutover is in progress or already active; legacy deployment is disabled.' >&2
  exit 1
fi
old_release=$(readlink -f "$base/current" 2>/dev/null || true)
[[ "$old_release" != "$release" ]] || {
  echo 'This commit is already the current release.' >&2
  exit 1
}
[[ ! -L "$base/shared/.env" && $(stat -c '%a' "$base/shared/.env") == 600 ]] || exit 1
ln -sfn "$base/shared/.env" "$release/.env"
printf 'THREDDOCK_IMAGE=%s\n' "$image" > "$release/image.env"
unset THREDDOCK_IMAGE

# Pull and verify while the existing bot is still serving requests.
DOCKER_CONFIG=$(mktemp -d /tmp/threaddock-registry.XXXXXXXX)
export DOCKER_CONFIG
cleanup() {
  case "$DOCKER_CONFIG" in /tmp/threaddock-registry.*) rm -rf -- "$DOCKER_CONFIG";; esac
}
trap cleanup EXIT
docker login ghcr.io --username "$registry_user" --password-stdin >/dev/null
docker pull "$image"
# This is an update path, never provisioning or changing ownership of a data volume.
docker volume inspect threaddock_threaddock-data >/dev/null

# Every deployment must create a full encrypted snapshot; the separate restore
# drill must already have been accepted before the workflow is dispatched.
backup="$base/backups/$(date -u +%Y%m%dT%H%M%SZ)-$sha.full.tar.age"
age_config="$base/shared/backup-age"
age_required="$base/shared/backup-age.enabled"
recipients="$age_config/recipients.txt"
[[ -r "$base/backups" && -x "$base/backups" && ! -L "$age_required" ]] || exit 1
if [[ ! -d "$age_config" || -L "$age_config" || ! -f "$recipients" || ! -s "$recipients" || -L "$recipients" ]]; then
  echo 'Full encrypted backups required. Check public recipients before deploying.' >&2
  exit 1
fi
backup_command=(docker run --rm --user 0:0 --network none
  -v threaddock_threaddock-data:/source:ro -v "$base/backups:/backups"
  --mount "type=bind,src=$recipients,dst=/recipients.txt,readonly"
  "$image" python scripts/backup.py --recipients /recipients.txt /source "/backups/${backup##*/}")
"${backup_command[@]}" --check --require-space
compose=(docker compose -p threaddock --env-file "$base/shared/.env" --env-file "$release/image.env" -f "$release/compose.production.yaml")
cookie_options=()
rollback_cookie_options=()
if [[ -s "$base/shared/instagram.cookies.txt" ]]; then
  export COOKIES_HOST_FILE="$base/shared/instagram.cookies.txt"
  compose+=(-f "$release/compose.cookies.yaml")
  cookie_options=(-v "$COOKIES_HOST_FILE:/run/secrets/cookies.txt:ro" -e COOKIES_FILE=/run/secrets/cookies.txt)
  rollback_cookie_options=(-f "$release/compose.cookies.yaml")
fi
if [[ ! -f "$base/shared/web.enabled" ]] &&
    ! grep -Eq '^ARCHIVE_DOMAIN=[^[:space:]#]+' "$base/shared/.env"; then
  echo 'The production web profile must be prepared before this release.' >&2
  exit 1
fi
public_url=$(cat "$base/shared/web-origin")
[[ "$public_url" =~ ^https://[a-zA-Z0-9][a-zA-Z0-9.-]*(:443)?$ ]] || exit 1
compose+=(--profile web)
"${compose[@]}" config --quiet
docker run --rm --env-file "$base/shared/.env" --read-only \
  "${cookie_options[@]}" \
  --tmpfs /tmp:size=128m,mode=1777 --cap-drop ALL --security-opt no-new-privileges:true \
  "$image" python main.py --check
"${compose[@]}" pull caddy

[[ "$old_release" =~ ^/opt/threaddock/releases/[0-9a-f]{40}$ && -f "$old_release/image.env" ]] || {
  echo 'A previous controlled release is required; initialize new hosts separately.' >&2
  exit 1
}
old_image=$(sed -n 's/^THREDDOCK_IMAGE=//p' "$old_release/image.env")
[[ "$old_image" =~ ^ghcr\.io/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$ ]] || exit 1
docker image inspect "$old_image" >/dev/null

"${compose[@]}" stop -t 35 bot
stage=backup
on_failure() {
  printf 'Deployment failed during %s. Inspect service logs on the host.\n' "$stage" >&2
  "${compose[@]}" stop -t 35 bot || true
  if [[ "$stage" == backup && "$old_release" == "$base/releases/"* && -f "$old_release/image.env" ]]; then
    # No new application has run yet, so its database cannot have migrated.
    (cd "$old_release" && docker compose -p threaddock \
      --env-file "$base/shared/.env" --env-file "$old_release/image.env" \
      -f compose.production.yaml "${rollback_cookie_options[@]}" up -d --no-build --pull never bot) || true
  fi
  printf '%s\n' 'Deployment failed. Inspect logs and backups before retrying; no database was restored automatically.' >&2
}
trap on_failure ERR
"${backup_command[@]}"
if [[ ! -e "$age_required" ]]; then
  (set -o noclobber; : > "$age_required")
fi

stage=starting
"${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 180

if ! curl --fail --silent --show-error --retry 12 --retry-delay 3 --retry-all-errors \
  --max-time 10 "$public_url/healthz" --output /dev/null; then
  printf '%s\n' 'The archive HTTPS check failed. Check ports 80/443 and DNS.' >&2
  on_failure
  exit 1
fi
"${compose[@]}" exec -T bot python scripts/check_web.py
printf '\nArchive: %s\n' "$public_url"
ln -sfn "$release" "$base/current"
trap - ERR

# Keep previous images and snapshots for rollback. Retention is separate.
printf 'Healthy release: %s\nImage: %s\nEncrypted full backup: %s\n' "$sha" "$image" "$backup"
