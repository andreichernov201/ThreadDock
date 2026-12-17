#!/usr/bin/env bash
# Build and verify Cobalt locally; optionally export the verified bytes for CI.
set -euo pipefail

export_dir=
if (( $# )); then
  [[ $# == 2 && $1 == --export && $2 == /* && ! -e $2 ]]
  export_dir=$2
fi

root=$(cd -- "$(dirname -- "$0")/.." && pwd)
source_rev=a636575b09de1fc55d9b8cd98cac88f5f2f16b42
trivy_sha=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
trivy_release=https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz
work=$(mktemp -d)
container=
tag=
transfer_tag=
cleanup() {
  if [[ -n $container ]]; then docker rm -f "$container" >/dev/null 2>&1 || true; fi
  if [[ -n $tag ]]; then docker image rm "$tag" >/dev/null 2>&1 || true; fi
  if [[ -n $transfer_tag ]]; then docker image rm "$transfer_tag" >/dev/null 2>&1 || true; fi
  rm -rf -- "$work"
}
trap cleanup EXIT

git -C "$work" init -q
git -C "$work" remote add origin https://github.com/imputnet/cobalt.git
git -C "$work" fetch --no-tags --depth=1 origin "$source_rev"
git -C "$work" checkout -q --detach FETCH_HEAD
test "$(git -C "$work" rev-parse HEAD)" = "$source_rev"
git -C "$work" apply --unidiff-zero --check "$root/ops/cobalt/upstream.patch"
git -C "$work" apply --unidiff-zero "$root/ops/cobalt/upstream.patch"
git -C "$work" diff --check
candidate="threaddock-cobalt-rehearsal:${work##*/}"
docker build --platform linux/amd64 --target api -t "$candidate" "$work"
tag=$candidate
image=$(docker image inspect --format '{{.Id}}' "$tag")
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]]

scanner=$(mktemp -d "$work/check.XXXXXXXX")
curl -fsSL --retry 3 "$trivy_release" -o "$scanner/trivy.tgz"
printf '%s  %s\n' "$trivy_sha" "$scanner/trivy.tgz" | sha256sum -c
tar -xzf "$scanner/trivy.tgz" -C "$scanner" trivy
"$scanner/trivy" image --image-src docker --scanners vuln --severity CRITICAL --exit-code 1 --no-progress "$tag"
"$scanner/trivy" image --image-src docker --scanners vuln --severity HIGH --ignore-unfixed --exit-code 1 --no-progress "$tag"

disabled=bilibili,bsky,dailymotion,facebook,loom,newgrounds,ok,pinterest,reddit,rutube,snapchat,soundcloud,streamable,tiktok,tumblr,twitch,twitter,vimeo,vk,youtube
container=$(docker run -d --pull never --network none --read-only --init --cap-drop ALL \
    --security-opt no-new-privileges:true --user 1000:1000 \
    --memory=192m --memory-swap=192m --pids-limit=64 \
    --tmpfs /tmp:rw,size=32m,mode=1777,nosuid,nodev,noexec \
    -e API_LISTEN_ADDRESS=127.0.0.1 -e API_URL=http://127.0.0.1:9000/ -e API_PORT=9000 \
    -e "DISABLED_SERVICES=$disabled" "$image")
for _ in {1..15}; do
  if docker exec "$container" node -e '
    fetch("http://127.0.0.1:9000/", {signal: AbortSignal.timeout(2000)})
      .then(async r => { if (!r.ok || JSON.stringify((await r.json()).cobalt.services) !== "[\"instagram\"]")
        process.exitCode = 1; })
      .catch(() => { process.exitCode = 1; });
  '; then
    docker exec -i \
      -e HTTP_PROXY=http://127.0.0.1:9001 -e HTTPS_PROXY=http://127.0.0.1:9001 \
      -e http_proxy=http://127.0.0.1:9001 -e https_proxy=http://127.0.0.1:9001 \
      -e NO_PROXY=127.0.0.1 -e no_proxy=127.0.0.1 \
      "$container" node --input-type=module - < "$root/ops/cobalt/check-loopback.mjs"
    docker exec -i "$container" node --input-type=module - < "$root/ops/cobalt/check-instagram-share.mjs"
    if [[ -n $export_dir ]]; then
      mkdir -m 700 -- "$export_dir"
      transfer_tag=threaddock:cobalt-verified
      docker tag "$image" "$transfer_tag"
      "$scanner/trivy" image --image-src docker --format cyclonedx --output "$export_dir/cobalt.cdx.json" "$image"
      docker save "$transfer_tag" -o "$export_dir/cobalt.tar"
      printf '%s\n' "$image" > "$export_dir/image-id"
    fi
    echo 'cobalt-rehearsal-ok: local image scan and isolated startup'
    exit 0
  fi
  test "$(docker inspect --format '{{.State.Running}}' "$container")" = true || break
  sleep 2
done
docker logs --tail 20 "$container" >&2
exit 1
