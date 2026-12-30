#!/usr/bin/env bash
# Run with the pinned Garage layout from offline-images.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
registry=$(docker run --rm -d --tmpfs /var/lib/registry -p 127.0.0.1::5000 \
    registry:3@sha256:b16f50434f3fc0f545c4b340b166b0d80f229c027859729bff1407396d006586)
trap 'docker stop "$registry" >/dev/null' EXIT
address=$(docker port "$registry" 5000/tcp)
curl --noproxy '*' --retry 5 --retry-connrefused -fsS "http://$address/v2/" >/dev/null
KAEDE_TEST_REGISTRY_PORT="${address##*:}" go test -count=1 -run '^TestOfflineMirror$' -v ./internal/distribution
