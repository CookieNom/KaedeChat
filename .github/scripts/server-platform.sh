#!/usr/bin/env bash
# Package the same verified inputs in branch CI and the signing workflow.
set -euo pipefail
export GOSUMDB=sum.golang.org GOPROXY=https://proxy.golang.org
assets=$(realpath -e "${1:?expected an existing assets directory}")
go mod download -json sigs.k8s.io/gateway-api@v1.4.1 > "$RUNNER_TEMP/gateway.json"
module=$(jq -er '.Dir' "$RUNNER_TEMP/gateway.json")
jq -e 'select(.Version=="v1.4.1" and .Sum=="h1:NPxFutNkKNa8UfLd2CMlEuhIPMQgDQ6DXNKG9sHbJU8=") | {Path,Version,Sum}' \
  "$RUNNER_TEMP/gateway.json" > "$assets/gateway-api-source.json"
args=()
if [[ -n "$SERVER_CNPG_IMAGE_DIGEST" ]]; then
  [[ "$SERVER_CNPG_IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
  curl --retry 3 --max-time 90 --fail --silent --show-error --location --proto '=https' \
    https://github.com/cloudnative-pg/cloudnative-pg/releases/download/v1.31.0/cnpg-1.31.0.yaml \
    --output "$RUNNER_TEMP/cnpg.yaml"
  pin=$SERVER_CNPG_IMAGE_DIGEST
  if [[ "${SERVER_CNPG_BUILD_PATCHED:-}" == true ]]; then
    pin="ghcr.io/cookienom/kaedechat/cnpg:1.31.0@$pin"
  fi
  args+=("$RUNNER_TEMP/cnpg.yaml" "$pin")
fi
cd deploy
go run -mod=readonly ./cmd/stage-platform "$assets" "$module" "${args[@]}"
