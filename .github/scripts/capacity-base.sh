#!/usr/bin/env bash
# Reuse only a digest covered by the preceding protected release. A missing
# signature or a moved tag is a hard failure, never a cache miss.
set -euo pipefail
prior=$(git tag --list 'server-v*' --sort=-version:refname | sed -n '2p')
[[ -n "$prior" ]] || exit 0
[[ "$prior" =~ ^server-v[0-9]+\.[0-9]+\.[0-9]+$ ]]
if git diff --quiet "$prior" HEAD -- .github/scripts/server-images.sh backend/{Dockerfile.capacity,Dockerfile.capacity.dockerignore,.dockerignore,app/core/credential_file.py,app/core/capacity.py}; then
  folder=$(mktemp -d "$RUNNER_TEMP/capacity.XXXXXXXX")
  gh release download "$prior" --pattern 'release.json*' --dir "$folder"
  manifest="$folder/release.json"
  cosign verify-blob --certificate-identity "${IDENTITY%/*}/$prior" \
    --certificate-oidc-issuer "$ISSUER" --bundle "$manifest.sigstore.json" "$manifest"
  ref=$(jq -er --arg source "$(git rev-parse "$prior^{commit}")" --arg version "${prior#server-v}" \
    'select(.format==1 and .source==$source and .version==$version) | .images.capacity' "$manifest")
  [[ "$ref" =~ ^ghcr.io/cookienom/kaedechat/capacity@sha256:[0-9a-f]{64}$ ]]
  jq -e --arg hash "${ref##*:}" 'index($hash)==null' deploy/revoked.json >/dev/null
  echo "capacity=$ref" >> "$GITHUB_OUTPUT"
else
  # A change to a build input requires a fresh multi-architecture build.
  [[ $? == 1 ]] || exit 1
fi
