#!/usr/bin/env bash
# Build only; this deliberately never starts an archive or publishes an image.
set -euo pipefail
[[ $# == 3 ]] || { echo 'Expected verified archive, generated client directory and manifest pin.' >&2; exit 64; }
archive=$(realpath "$1")
client=$(realpath "$2")
pin=$3
[[ "$pin" =~ ^[0-9a-f]{64}$ ]] || exit 64
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
python3 -B -m scripts.vault_candidate_inputs prepare-age "$archive" "$work/age"
docker build --target core-vault-candidate --tag threaddock:core-vault-candidate \
  --build-context "vault-age=$work/age" --build-context "vault-client=$client" \
  --build-arg "VAULT_CLIENT_MANIFEST_SHA256=$pin" .
