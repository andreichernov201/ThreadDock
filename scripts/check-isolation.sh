#!/usr/bin/env bash
# Run only on ephemeral CI runners. Never import the operator's environment.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true ]]
mode=${1:-legacy}
[[ $# -le 1 && ("$mode" == legacy || "$mode" == candidate) ]]
cookie=$(mktemp)
overrides=$(mktemp)
chmod 444 "$cookie"
export WORKER_COOKIE_PATH="$cookie" MEDIA_AUTH_PROFILE=fixture COOKIES_ALLOWED_USER_IDS=123
compose=(docker compose -p "isolation-$GITHUB_RUN_ID-${GITHUB_RUN_ATTEMPT:-1}" -f compose.yaml -f ops/compose/compose.isolated.yaml -f ops/compose/compose.authorized.yaml)
trap '"${compose[@]}" down -v || true; rm -f "$cookie" "$overrides"' EXIT
up_options=(--build)
run_options=(--build)
if [[ "$mode" == candidate ]]; then
  # Test the exact images built in the same CI job; never pull or rebuild them.
  cat > "$overrides" <<'YAML'
services:
  bot:
    image: threaddock:core-isolated
    build: !reset null
    pull_policy: never
  egress:
    image: threaddock:egress
    build: !reset null
    pull_policy: never
  media:
    image: threaddock:media-worker-minimal
    build: !reset null
    pull_policy: never
  media-auth:
    image: threaddock:media-worker-minimal
    build: !reset null
    pull_policy: never
  preview:
    image: threaddock:media-worker-minimal
    build: !reset null
    pull_policy: never
YAML
  compose+=(-f "$overrides")
  up_options=(--no-build)
  run_options=()
  "${compose[@]}" config --format json | python -c '
import json, sys
services = json.load(sys.stdin)["services"]
expected = {"bot": "core-isolated", "egress": "egress",
            "media": "media-worker-minimal", "media-auth": "media-worker-minimal",
            "preview": "media-worker-minimal"}
assert services.keys() == expected.keys()
for role, target in expected.items():
    service = services[role]
    assert service["image"] == "threaddock:" + target and service["pull_policy"] == "never"
    assert "build" not in service
'
fi
"${compose[@]}" config --quiet
"${compose[@]}" up "${up_options[@]}" --wait --wait-timeout 150 media media-auth preview
"${compose[@]}" exec -T preview python -c '
import os, socket
assert [n for _, n in socket.if_nameindex()] == ["lo"]
assert not {"BOT_TOKEN","MEDIA_EGRESS_SOCKET","WORKER_COOKIES_FILE","DATA_DIR"} & os.environ.keys()
assert not any(os.path.exists(p) for p in ("/run/egress/connect.sock","/app/archive","/app/data","/run/secrets/cookies.txt"))
'
for service in media media-auth; do
  "${compose[@]}" exec -T "$service" python -c '
import os, socket, sys
assert not {"BOT_TOKEN", "DATA_DIR", "COOKIES_FILE"} & os.environ.keys()
assert not any(os.path.exists(p) for p in ("/app/data","/app/archive","/app/storage"))
assert os.path.isfile("/run/secrets/cookies.txt") == (sys.argv[1]=="media-auth")
assert [n for _, n in socket.if_nameindex()] == ["lo"]
assert os.getuid() == 10002
with socket.socket(socket.AF_UNIX) as gateway:
    gateway.settimeout(3)
    gateway.connect("/run/egress/connect.sock")
    if sys.argv[1]=="media-auth":
        gateway.sendall(b"example.org\n")
        assert gateway.recv(1)==b""
' "$service"
done
"${compose[@]}" run "${run_options[@]}" --rm --no-deps --entrypoint python bot -c '
import socket, os
assert os.getgid() == 10001
assert not os.path.exists("/run/secrets/cookies.txt")
for path in ("/run/preview/offline.sock", "/run/media/public.sock", "/run/media-auth/authorized.sock"):
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(path)
'
