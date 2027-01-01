#!/usr/bin/env bash
# Stage exactly one reviewed Git tree; never copy the developer's working tree.
set -euo pipefail
cd "$(dirname "$0")/.."
dest=${1:?Supply an empty absolute staging directory}
rev=${2:?Supply the full reviewed commit}
[[ "$dest" == /* && ! -e "$dest" && "$rev" =~ ^[0-9a-f]{40}$ ]]
[[ $(git rev-parse --verify "$rev^{commit}") == "$rev" ]]
work=$(mktemp -d)
container=
cleanup() {
    if [[ -n "$container" ]]; then podman rm -f "$container" >/dev/null; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
git archive --format=tar "$rev" -- core services worker config.py README.md Dockerfile pyproject.toml uv.lock ops/render_node.py ops/deno_oci.py ops/systemd/threaddock-render-node.service | tar -xf - -C "$work"
mkdir -p "$dest"
base="$dest/usr/local/lib/threaddock-node"
release="$base/releases/$rev"
root="$release/public"
mkdir -p "$root"
cd "$work"
uv venv --python /usr/bin/python3 --relocatable "$root/venv"
UV_PROJECT_ENVIRONMENT="$root/venv" uv sync --locked --extra media --no-dev --no-install-project --python /usr/bin/python3
# Use the same reviewed Deno image as the release, without executing it.
mapfile -t image < <(sed -nE 's#^FROM (denoland/deno:bin-[0-9.]+@sha256:[0-9a-f]{64}) AS deno$#docker.io/\1#p' Dockerfile)
[[ ${#image[@]} == 1 ]]
if [[ -n ${THREADDOCK_DENO_OCI_DIR:-} ]]; then
    [[ "$THREADDOCK_DENO_OCI_DIR" == /* ]]
    /usr/bin/python3 -I -B ops/deno_oci.py "$THREADDOCK_DENO_OCI_DIR" "${image[0]##*@}" "$root/venv/bin/deno"
else
    if ! podman image exists "${image[0]}"; then
        podman pull --quiet --platform linux/amd64 "${image[0]}" >/dev/null
    fi
    container=$(podman create --platform linux/amd64 --network none --entrypoint /deno "${image[0]}" --version)
    podman cp "$container:/deno" "$root/venv/bin/deno"
    chmod 755 "$root/venv/bin/deno"
    podman rm "$container" >/dev/null
    container=
fi
find core services worker -type f -name '*.py' -print0 | while IFS= read -r -d '' file; do
    install -Dm644 "$file" "$root/$file"
done
install -m644 config.py "$root/config.py"
install -m644 ops/render_node.py "$release/node.py"
install -m644 ops/systemd/threaddock-render-node.service "$release/threaddock-render-node.service"
printf '%s\n' "$rev" > "$release/COMMIT"
( cd "$release"; find . -type f ! -name SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS )
ln -s "releases/$rev" "$base/current"
"$root/venv/bin/python" -I -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import worker.public_node' "$root"
