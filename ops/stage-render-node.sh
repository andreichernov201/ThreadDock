#!/usr/bin/env bash
# Build unprivileged from a reviewed checkout. Never copy a checkout or its secrets.
set -euo pipefail
cd "$(dirname "$0")/.."
dest=${1:?Supply an empty absolute staging directory}
[[ "$dest" == /* && ! -e "$dest" ]]
mkdir -p "$dest"
root="$dest/usr/local/lib/threaddock-public"
mkdir -p "$root"
uv venv --python /usr/bin/python3 --relocatable "$root/venv"
UV_PROJECT_ENVIRONMENT="$root/venv" uv sync --locked --extra media --no-dev --no-install-project --python /usr/bin/python3
install -m755 "$(command -v deno)" "$root/venv/bin/deno"
git ls-files -z -- core services worker config.py | while IFS= read -r -d '' file; do
    [[ "$file" == *.py ]] || continue
    install -Dm644 "$file" "$root/$file"
done
install -Dm644 ops/render_node.py "$dest/usr/local/libexec/threaddock-render-node.py"
install -Dm644 ops/systemd/threaddock-render-node.service "$dest/etc/systemd/system/threaddock-render-node.service"
printf '%s\n' 'u threaddock-render - "ThreadDock public media" /nonexistent /usr/bin/nologin' > "$dest/usr/local/lib/threaddock-render.conf"
mkdir -p "$dest/usr/lib/sysusers.d"
mv "$dest/usr/local/lib/threaddock-render.conf" "$dest/usr/lib/sysusers.d/"
"$root/venv/bin/python" -I -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import worker.public_node' "$root"
