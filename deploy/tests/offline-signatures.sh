#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
work=$(mktemp -d "$RUNNER_TEMP/offline-signatures.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
bash .github/scripts/install-server-cosign.sh "$work/bin"
(
    cd "$work"
    fetch() {
        curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 "$1" -o "$2"
        echo "$3  $2" | sha256sum -c -
    }
    # This historical public trust snapshot is for the test fixture only.
    fetch https://raw.githubusercontent.com/sigstore/sigstore-go/v1.4.2/pkg/testing/data/trusted-roots/public-good.json \
        root.json 4364d7724c04cc912ce2a6c45ed2610e8d8d1c4dc857fb500292738d4d9c8d2c
    source_url=https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_checksums.txt
    fetch "$source_url" checksums 8bae635124385ea8e63dfbf5308ea30df8de6326a01be38368360b67de65977a
    fetch "$source_url.sigstore.json" checksums.sigstore.json fa4c49dec3a798c2591ed415fba8da6c1391f731c9d0748fd5a17eb1227e7521
)
cd deploy
CGO_ENABLED=0 go test -c -o "$work/verify" ./internal/release
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --tmpfs /tmp:rw,noexec,nosuid,nodev --user "$(id -u):$(id -g)" -v "$work:/test:ro" \
    -e KAEDE_TEST_SIGNATURES=/test -e PATH=/test/bin --entrypoint /test/verify \
    "$(jq -er .postgres server-images.json)" -test.v -test.run '^TestOfflineSignatures$'
# Both native scan jobs must use exactly the signed archive hashes.
grep -E '  trivy_0\.77\.0_Linux-(64bit|ARM64)\.tar\.gz$' "$work/checksums" |
    cmp - ../.github/actions/server-image-scan/trivy.sha256
