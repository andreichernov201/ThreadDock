# Source only from an owner-gated GitHub release job. The caller owns scratch cleanup.
protected_ssh_setup() {
  local dir=$1
  [[ "${VPS_HOST:-}" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || return 1
  [[ "${VPS_USER:-}" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ && "$VPS_USER" != root ]] || return 1
  local port=${VPS_PORT:-22}
  [[ "$port" =~ ^[0-9]{1,5}$ ]] || return 1
  (( 10#$port > 0 && 10#$port <= 65535 )) || return 1
  [[ -n "${SSH_KNOWN_HOSTS:-}" && -n "${SSH_PRIVATE_KEY:-}" ]] || return 1
  printf '%s\n' "$SSH_KNOWN_HOSTS" >"$dir/known_hosts"
  printf '%s\n' "$SSH_PRIVATE_KEY" >"$dir/key"
  unset SSH_PRIVATE_KEY SSH_KNOWN_HOSTS
  SSH_TARGET=(
    ssh -F /dev/null -T -p "$port" -l "$VPS_USER" -i "$dir/key"
    -o "UserKnownHostsFile=$dir/known_hosts" -o GlobalKnownHostsFile=/dev/null
    -o StrictHostKeyChecking=yes -o UpdateHostKeys=no -o IdentitiesOnly=yes -o IdentityAgent=none
    -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=10 -o ServerAliveCountMax=3
    -- "$VPS_HOST"
  )
}
