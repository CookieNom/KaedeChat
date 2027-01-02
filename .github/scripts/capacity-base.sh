#!/usr/bin/env bash
# Reuse only digests covered by the preceding protected release. A missing
# signature or a moved tag is a hard failure, never a cache miss.
set -euo pipefail
prior=$(head -n 1 "$RUNNER_TEMP/server-baselines")
[[ -n "$prior" ]] || exit 0
[[ "$prior" =~ ^server-v[0-9]+\.[0-9]+\.[0-9]+$ ]]
manifest=
for role in capacity livekit prometheus; do
  if [[ "$role" == capacity ]]; then
    inputs=(backend/{Dockerfile.capacity,Dockerfile.capacity.dockerignore,.dockerignore,app/core/credential_file.py,app/core/capacity.py})
  else
    inputs=("deploy/vendor-fixes/$role.Dockerfile")
  fi
  if git diff --quiet "$prior" HEAD -- .github/scripts/server-images.sh "${inputs[@]}"; then
    if [[ -z "$manifest" ]]; then
      folder=$(mktemp -d "$RUNNER_TEMP/helpers.XXXXXXXX")
      gh release download "$prior" --pattern 'release.json*' --dir "$folder"
      manifest="$folder/release.json"
      cosign verify-blob --certificate-identity "${IDENTITY%/*}/$prior" \
        --certificate-oidc-issuer "$ISSUER" --bundle "$manifest.sigstore.json" "$manifest"
      jq -e --arg source "$(git rev-parse "$prior^{commit}")" --arg version "${prior#server-v}" \
        '.format==1 and .source==$source and .version==$version' "$manifest" >/dev/null
    fi
    ref=$(jq -er --arg role "$role" '.images[$role]' "$manifest")
    [[ "$ref" =~ ^ghcr\.io/cookienom/kaedechat/$role@sha256:[0-9a-f]{64}$ ]]
    jq -e --arg hash "${ref##*:}" 'index($hash)==null' deploy/revoked.json >/dev/null
    echo "$role=$ref" >> "$GITHUB_OUTPUT"
  else
    # A change to a build input requires a fresh multi-architecture build.
    [[ $? == 1 ]] || exit 1
  fi
done
