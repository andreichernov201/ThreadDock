#!/usr/bin/env bash
# Use the same scanner and release thresholds for CI and promotion.
set -euo pipefail

case "${1:-}" in
  fetch)
    [[ $# == 2 ]]
    cd -- "$2"
    curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' \
      https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz -o trivy.tgz
    printf '%s  trivy.tgz\n' c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6 | sha256sum --strict -c -
    tar xzf trivy.tgz trivy
    ;;
  strict)
    [[ $# == 3 ]]
    extra=()
    if [[ "$2" == isolated ]]; then
      extra+=(--with-chat-tools)
    fi
    plan=$(python3 "$(dirname -- "$0")/release_images.py" plan "$2" "${extra[@]}")
    while read -r _role target _rest; do
      "$3" image --image-src docker --scanners vuln --severity CRITICAL --exit-code 1 --no-progress "threaddock:$target"
      "$3" image --image-src docker --scanners vuln --severity HIGH --ignore-unfixed --exit-code 1 --no-progress "threaddock:$target"
    done <<< "$plan"
    ;;
  *) printf 'Use release-trivy.sh fetch DIRECTORY or strict PROFILE TRIVY\n' >&2; exit 2 ;;
esac
