#!/usr/bin/env bash
# The owner-gated verified workflow calls this entry point; no arbitrary remote commands.
set -euo pipefail
umask 077
refuse() { printf '%s\n' 'Protected maintenance request failed. Check host state before retrying.' >&2; exit 1; }

[[ $# == 3 ]] || refuse
operation=$1 sha=$2 manifest_hash=$3
[[ ( "$operation" == begin || "$operation" == finish ) && "$sha" =~ ^[a-f0-9]{40}$ && "$manifest_hash" =~ ^[a-f0-9]{64}$ ]] || refuse
[[ "${GITHUB_SHA:-}" == "$sha" && "$(git rev-parse --verify HEAD)" == "$sha" ]] || refuse
if [[ "$operation" == begin ]]; then
  [[ "${REGISTRY_USER:-}" == andreichernov201 && -n "${REGISTRY_TOKEN:-}" ]] || refuse
fi

begin_on_host() {
  set -euo pipefail
  umask 077
  local sha=$1 manifest_hash=$2 registry_user=$3 cfg
  [[ "$sha" =~ ^[a-f0-9]{40}$ && "$manifest_hash" =~ ^[a-f0-9]{64}$ && "$registry_user" == andreichernov201 ]]
  cd "/opt/threaddock/releases/$sha"
  [[ "$(pwd -P)" == "/opt/threaddock/releases/$sha" ]]
  cfg=$(mktemp -d /tmp/threaddock-pull.XXXXXXXX)
  trap 'rm -rf -- "$cfg"' EXIT
  export DOCKER_CONFIG=$cfg
  unset DOCKER_CONTEXT
  docker --host unix:///var/run/docker.sock login ghcr.io --username "$registry_user" --password-stdin >/dev/null 2>&1
  python3 -B -m scripts.host_maintenance "$sha" "$manifest_hash" >/dev/null
  rm -rf -- "$cfg"
  trap - EXIT
  unset DOCKER_CONFIG
  python3 -B -m scripts.resume_protected_release preflight "$sha" "$manifest_hash" >/dev/null
  python3 -B -m scripts.begin_protected_release "$sha" "$manifest_hash" >/dev/null
  printf '%s\n' protected-maintenance-begun
}

finish_on_host() {
  set -euo pipefail
  umask 077
  local sha=$1 manifest_hash=$2
  [[ "$sha" =~ ^[a-f0-9]{40}$ && "$manifest_hash" =~ ^[a-f0-9]{64}$ ]]
  cd "/opt/threaddock/releases/$sha"
  [[ "$(pwd -P)" == "/opt/threaddock/releases/$sha" ]]
  python3 -B -m scripts.resume_protected_release finish "$sha" "$manifest_hash"
}

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 130' INT
trap 'exit 143' HUP TERM
# shellcheck source=scripts/protected_ssh.sh
source "$(dirname -- "$0")/protected_ssh.sh"
protected_ssh_setup "$scratch" || refuse
if [[ "$operation" == finish ]]; then
  unset REGISTRY_TOKEN
  remote="$(declare -f finish_on_host)"$'\n''finish_on_host "$@"'
  remote=${remote//\'/\'\\\'\'}
  reply=$(timeout 1800s "${SSH_TARGET[@]}" "bash -c '$remote' bash $sha $manifest_hash" </dev/null 2>/dev/null) || refuse
  [[ "$reply" == protected-release-active ]] || refuse
else
  token=$REGISTRY_TOKEN
  unset REGISTRY_TOKEN
  remote="$(declare -f begin_on_host)"$'\n''begin_on_host "$@"'
  remote=${remote//\'/\'\\\'\'}
  reply=$(printf '%s' "$token" |
    timeout 1800s "${SSH_TARGET[@]}" "bash -c '$remote' bash $sha $manifest_hash $REGISTRY_USER" 2>/dev/null
  ) || refuse
  [[ "$reply" == protected-maintenance-begun ]] || refuse
fi
printf '%s\n' "$reply"
