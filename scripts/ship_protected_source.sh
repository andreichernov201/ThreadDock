#!/usr/bin/env bash
# Called only by the owner-gated release runner after verifying the private packet.
set -euo pipefail
umask 077

refuse() { printf '%s\n' 'Protected release staging refused. No service was changed.' >&2; exit 1; }
file_hash() {
  local sum
  sum=$(sha256sum -- "$1") || return
  printf '%s\n' "${sum%% *}"
}

receive_protected() {
  set -euo pipefail
  umask 077
  local base=/opt/threaddock/staged-protected
  local sha=$1 src_hash=$2 manifest_hash=$3 bundle_hash=$4
  local src_size=$5 manifest_size=$6 bundle_size=$7 incoming stage
  [[ "$sha" =~ ^[a-f0-9]{40}$ ]]
  for part in "$src_hash" "$manifest_hash" "$bundle_hash"; do
    [[ "$part" =~ ^[a-f0-9]{64}$ ]]
  done
  for part in "$src_size" "$manifest_size" "$bundle_size"; do
    [[ "$part" =~ ^[1-9][0-9]{0,8}$ ]]
  done
  (( src_size <= 67108864 && manifest_size <= 1048576 && bundle_size <= 1048576 ))
  [[ -d "$base" && "$(realpath -- "$base")" == "$base" ]]
  [[ "$(stat -c '%u:%a' -- "$base")" == "$EUID:700" ]]
  stage="$base/$sha"
  # A separate staging lock never reaches the service lock or its metadata.
  [[ ! -L "$base/staging.lock" ]]
  exec 9>>"$base/staging.lock"
  flock -w 15 9
  [[ ! -e "$stage" && ! -L "$stage" ]]
  incoming=$(mktemp -d "$base/.incoming.XXXXXXXX")
  trap "$(printf 'chmod 700 -- %q && rm -rf -- %q' "$incoming" "$incoming")" EXIT
  trap 'exit 130' INT
  trap 'exit 143' HUP TERM
  head -c "$src_size" >"$incoming/source.tar.gz"
  head -c "$manifest_size" >"$incoming/release-images.json"
  head -c "$bundle_size" >"$incoming/release-images.sigstore.json"
  [[ "$(stat -c %s -- "$incoming/source.tar.gz")" == "$src_size" ]]
  [[ "$(stat -c %s -- "$incoming/release-images.json")" == "$manifest_size" ]]
  [[ "$(stat -c %s -- "$incoming/release-images.sigstore.json")" == "$bundle_size" ]]
  [[ "$(file_hash "$incoming/source.tar.gz")" == "$src_hash" ]]
  [[ "$(file_hash "$incoming/release-images.json")" == "$manifest_hash" ]]
  [[ "$(file_hash "$incoming/release-images.sigstore.json")" == "$bundle_hash" ]]
  # Keep the archive inert. A separate host-side preflight owns extraction.
  python3 -c '
import json, sys
p, release = sys.argv[1:]
with open(p, "rb") as f:
    data = json.load(f)
if data.get("profile") != "isolated" or data.get("commit") != release:
    raise SystemExit(1)
' "$incoming/release-images.json" "$sha"
  chmod 400 -- "$incoming/"*
  chmod 500 -- "$incoming"
  sync -f "$incoming"
  mv -T -- "$incoming" "$stage"
  trap - EXIT
  sync -f "$base"
  printf '%s\n' 'protected-source-staged'
}

[[ $# == 4 ]] || refuse
sha=$1 expected_manifest_hash=$2 manifest=$3 bundle=$4
[[ "$sha" =~ ^[a-f0-9]{40}$ && "$expected_manifest_hash" =~ ^[a-f0-9]{64}$ ]] || refuse
[[ "${GITHUB_SHA:-}" == "$sha" && "$(git rev-parse --verify HEAD)" == "$sha" ]] || refuse
[[ -f "$manifest" && ! -L "$manifest" && -f "$bundle" && ! -L "$bundle" ]] || refuse
[[ "${VPS_HOST:-}" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || refuse
[[ "${VPS_USER:-}" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ && "$VPS_USER" != root ]] || refuse
port=${VPS_PORT:-22}
[[ "$port" =~ ^[0-9]{1,5}$ ]] || refuse
(( 10#$port > 0 && 10#$port <= 65535 )) || refuse
[[ -n "${SSH_KNOWN_HOSTS:-}" && -n "${SSH_PRIVATE_KEY:-}" ]] || refuse

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 130' INT
trap 'exit 143' HUP TERM
cp -- "$manifest" "$scratch/release-images.json"
cp -- "$bundle" "$scratch/release-images.sigstore.json"
[[ "$(file_hash "$scratch/release-images.json")" == "$expected_manifest_hash" ]] || refuse
git archive --format=tar.gz "$sha" >"$scratch/source.tar.gz"
bundle_hash=$(file_hash "$scratch/release-images.sigstore.json")
source_hash=$(file_hash "$scratch/source.tar.gz")
source_size=$(stat -c %s -- "$scratch/source.tar.gz")
manifest_size=$(stat -c %s -- "$scratch/release-images.json")
bundle_size=$(stat -c %s -- "$scratch/release-images.sigstore.json")
(( source_size > 0 && source_size <= 67108864 && manifest_size > 0 && manifest_size <= 1048576
    && bundle_size > 0 && bundle_size <= 1048576 )) || refuse
printf '%s\n' "$SSH_KNOWN_HOSTS" >"$scratch/known_hosts"
printf '%s\n' "$SSH_PRIVATE_KEY" >"$scratch/key"
unset SSH_PRIVATE_KEY SSH_KNOWN_HOSTS
remote="$(declare -f file_hash receive_protected)"$'\n''receive_protected "$@"'
# POSIX single-quote the fixed program for the login shell. Parameters are validated hashes/lengths.
remote=${remote//\'/\'\\\'\'}
reply=$(
  cat -- "$scratch/source.tar.gz" "$scratch/release-images.json" "$scratch/release-images.sigstore.json" |
    timeout 240s ssh -F /dev/null -T -p "$port" -l "$VPS_USER" -i "$scratch/key" \
      -o "UserKnownHostsFile=$scratch/known_hosts" -o GlobalKnownHostsFile=/dev/null \
      -o StrictHostKeyChecking=yes -o UpdateHostKeys=no -o IdentitiesOnly=yes -o IdentityAgent=none \
      -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
      -- "$VPS_HOST" "bash -c '$remote' bash $sha $source_hash $expected_manifest_hash $bundle_hash $source_size $manifest_size $bundle_size" \
      2>/dev/null
) || refuse
[[ "$reply" == protected-source-staged ]] || refuse
printf '%s\n' "$reply"
