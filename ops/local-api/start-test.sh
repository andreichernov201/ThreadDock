#!/bin/sh
# Start only the separately configured Local Bot API. This never logs out a bot.
set -eu
config="${XDG_CONFIG_HOME:-$HOME/.config}/threaddock-test/api.env"
state="${XDG_DATA_HOME:-$HOME/.local/share}/threaddock-test/api"
network=threaddock-large-media-api
name=threaddock-test-local-api
image=localhost/threaddock-local-api-test:10.5-5df614c
test -f "$config" && test ! -L "$config"
test "$(stat -c '%u:%a' "$config")" = "$(id -u):600"
test "$(stat -c '%u:%a' "$(dirname "$config")")" = "$(id -u):700"
if podman container exists "$name"; then
    echo "Test API container already exists; inspect/start it rather than replacing its state." >&2
    exit 1
fi
podman image exists "$image"
umask 077
mkdir -p "$state/tmp"
chmod 700 "$state" "$state/tmp"
podman network exists "$network" || podman network create "$network" >/dev/null
podman run -d --name "$name" --network "$network" --network-alias telegram-api \
    --userns=keep-id:uid=10001,gid=10001 \
    --publish 127.0.0.1:18081:8081 --env-file "$config" \
    --volume "$state:/var/lib/telegram-bot-api" --read-only --tmpfs /tmp:size=64m,mode=1777 \
    --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
    --memory 512m --memory-swap 512m --cpus 1 --log-driver none "$image" >/dev/null
podman inspect --format 'local-api-test running={{.State.Running}}' "$name"
