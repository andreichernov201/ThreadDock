#!/bin/sh
# Build the disposable official Local Bot API outside the application checkout.
set -eu
commit=5df614c91dab8662cfbb24a501ec89949fdcfebb
td_commit=f10611ee1f03f91ddae8185483a1ccfd3d664668
recipe=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
source_dir="${XDG_CACHE_HOME:-$HOME/.cache}/threaddock-test/api-${commit}"
image=localhost/threaddock-local-api-test:10.5-5df614c
if [ ! -e "$source_dir" ]; then
    mkdir -p "$(dirname "$source_dir")"
    git clone --filter=blob:none --no-checkout https://github.com/tdlib/telegram-bot-api.git "$source_dir"
    git -C "$source_dir" checkout --detach "$commit"
fi
test "$(git -C "$source_dir" rev-parse HEAD)" = "$commit"
test -z "$(git -C "$source_dir" status --porcelain --untracked-files=all --ignore-submodules=all)"
git -C "$source_dir" submodule update --init --recursive --depth 1
test "$(git -C "$source_dir/td" rev-parse HEAD)" = "$td_commit"
test -z "$(git -C "$source_dir" status --porcelain --untracked-files=all)"
nice -n 10 podman build --memory=10g --memory-swap=10g \
    --tag "$image" --file "$recipe/Dockerfile" --ignorefile "$recipe/.containerignore" "$source_dir"
podman run --rm --network none --read-only "$image" --version
