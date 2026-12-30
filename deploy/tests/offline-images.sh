#!/usr/bin/env bash
# Hosted CI only. Use a fresh containerd store with no route to a registry.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d "$RUNNER_TEMP/offline.XXXXXXXX")
export KAEDE_TEST_OCI_REF KAEDE_TEST_OCI_LAYOUT="$work/image"
KAEDE_TEST_OCI_REF=$(jq -er .garage server-images.json)
oras cp --to-oci-layout "docker.io/${KAEDE_TEST_OCI_REF%%:*}@${KAEDE_TEST_OCI_REF##*@}" "$work/image:kaede"
bash tests/offline-mirror.sh

echo '{"features":{"containerd-snapshotter":true}}' > "$work/daemon.json"
sudo unshare --net dockerd --config-file="$work/daemon.json" \
    --data-root="$work/data" --exec-root="$work/exec" --pidfile="$work/daemon.pid" \
    --host="unix://$work/docker.sock" --bridge=none --iptables=false --ip6tables=false \
    >"$work/daemon.log" 2>&1 &
trap 'if [[ -f "$work/daemon.pid" ]]; then sudo kill "$(cat "$work/daemon.pid")"; fi' EXIT

# Scope all Docker calls, including kaedectl's default context, to this socket.
cat > "$work/docker" <<SCRIPT
#!/bin/sh
unset DOCKER_CONTEXT
exec "$(command -v docker)" --host="unix://$work/docker.sock" "\$@"
SCRIPT
chmod +x "$work/docker"
export PATH="$work:$PATH"
for _ in {1..30}; do
    docker info >/dev/null 2>&1 && break
    sleep 1
done
docker info >/dev/null || { cat "$work/daemon.log"; exit 1; }
go test -count=1 -run '^TestDockerOfflineLoad$' -v ./internal/distribution
