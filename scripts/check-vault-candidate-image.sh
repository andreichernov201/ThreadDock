#!/usr/bin/env bash
# A synthetic, hosted PR-only image proof. Never export as production evidence.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_EVENT_NAME:-}" == pull_request && "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${RUNNER_ARCH:-}" == X64 ]] || exit 64
[[ "${GITHUB_SHA:-}" =~ ^[a-f0-9]{40}$ && "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]*$ ]] || exit 64
[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]] || exit 64
umask 077
work=$(mktemp -d "$RUNNER_TEMP/vault-image-inputs.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
archive="$work/age-v1.4.0-linux-amd64.tar.gz"
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
  --connect-timeout 10 --max-time 60 --retry 2 --retry-max-time 120 --max-filesize 25165824 \
  'https://github.com/FiloSottile/age/releases/download/v1.4.0/age-v1.4.0-linux-amd64.tar.gz' -o "$archive"
client=prototypes/private_vault/client
npm --prefix "$client" ci --ignore-scripts --include=dev --include=optional --no-audit --no-fund
npm --prefix "$client" run build:candidate -- "$work/client"
pin=$(sha256sum "$work/client/manifest.json" | cut -d' ' -f1)
# Preserve the existing locally checked base and require its precise layers in the variant.
base_id=$(docker image inspect --format '{{.Id}}' threaddock:core-isolated)
bash scripts/build-vault-candidate.sh "$archive" "$work/client" "$pin"
[[ "$base_id" == "$(docker image inspect --format '{{.Id}}' threaddock:core-isolated)" ]]
base_layers=$(docker image inspect --format '{{json .RootFS.Layers}}' "$base_id")
image_id=$(docker image inspect --format '{{.Id}}' threaddock:core-vault-candidate)
image_layers=$(docker image inspect --format '{{json .RootFS.Layers}}' "$image_id")
python3 -B -c 'import json,sys; b,i=map(json.loads,sys.argv[1:]); assert b and len(i)>len(b) and i[:len(b)]==b' "$base_layers" "$image_layers"
run=(docker run --rm --pull never --network none --read-only --memory 384m --memory-swap 384m --cap-drop ALL --security-opt no-new-privileges:true --ulimit core=0 --user 10001:10001 --log-driver none --tmpfs /tmp:size=64m,mode=1777)
"${run[@]}" "$image_id" python -B -m scripts.vault_candidate_inputs verify-image "$pin"
"${run[@]}" "$image_id" python main.py --check --no-token
if "${run[@]}" -e MEDIA_MODE=local "$image_id" python main.py --check --no-token; then
  echo 'Vault candidate unexpectedly accepted local media mode' >&2
  exit 1
fi
# Test only a locally generated synthetic age recipient. The private key never enters Docker.
age=$(python3 -B -m tests.private_vault_pilot --extract-age "$archive" "$work/age-bin")
"${age%/*}/age-keygen" -o "$work/synthetic.agekey" 2>/dev/null
recipient=$("${age%/*}/age-keygen" -y "$work/synthetic.agekey")
printf 'synthetic ciphertext only\n' > "$work/fake.txt"
"${run[@]}" -i "$image_id" /opt/threaddock-vault/bin/age -r "$recipient" < "$work/fake.txt" > "$work/fake.age"
"$age" -d -i "$work/synthetic.agekey" "$work/fake.age" > "$work/cmp.txt"
cmp "$work/fake.txt" "$work/cmp.txt"
# Render both models with synthetic non-secret placeholders. Never start or mount either.
export VAULT_REHEARSAL_ROOT="$work/threaddock-vault-test-synthetic"
export ISOLATED_PROTECTED_VOLUME=threaddock-vault-test-data
export ISOLATED_CORE_ENV_FILE="$VAULT_REHEARSAL_ROOT/core.env" ISOLATED_KEY_DIRECTORY="$VAULT_REHEARSAL_ROOT/core-keys"
export BACKUP_RECIPIENTS_PATH="$VAULT_REHEARSAL_ROOT/public.txt"
export STORAGE_EXPECTED_GENERATION=synthetic DATABASE_KEY_VERSION=1 ATTACHMENT_KEY_VERSION=1
export CORE_SHA256=$(printf '1%.0s' {1..64}) MEDIA_SHA256=$(printf '2%.0s' {1..64})
export EGRESS_SHA256=$(printf '3%.0s' {1..64}) BACKUP_SHA256=$(printf '4%.0s' {1..64})
export VAULT_CORE_SHA256=$(printf '5%.0s' {1..64}) VAULT_PROFILE_SHA256=$(printf '6%.0s' {1..64})
base=(docker compose --env-file /dev/null -p threaddock-vault-test -f ops/compose/release/compose.isolated-candidate.yaml -f ops/compose/release/compose.isolated-protected.yaml --profile isolated --profile backup)
"${base[@]}" config --format json > "$work/base.json"
"${base[@]}" -f ops/compose/release/compose.isolated-vault-rehearsal.yaml config --format json > "$work/vault.json"
python3 -B -m scripts.vault_release_profile "$work/base.json" "$work/vault.json" --digest "$VAULT_CORE_SHA256" --profile-digest "$VAULT_PROFILE_SHA256" --root "$VAULT_REHEARSAL_ROOT" --host-mib 4096 --external-mib 0
mkdir "$RUNNER_TEMP/vault-candidate-rehearsal"
python3 -B - "$base_id" "$image_id" "$pin" "$RUNNER_TEMP/vault-candidate-rehearsal/image.json" <<'PY'
import json, os, sys
base, image, pin, output = sys.argv[1:]
with open(output, "x", encoding="utf-8") as out:
    json.dump({"schema":"threaddock.vault-rehearsal-image-evidence.v1", "commit":os.environ["GITHUB_SHA"], "run_id":os.environ["GITHUB_RUN_ID"], "base_image_id":base, "image_id":image, "client_manifest_sha256":pin, "base_layer_prefix_verified":True, "production_eligibility":False}, out, sort_keys=True)
PY
