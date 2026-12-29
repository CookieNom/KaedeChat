#!/usr/bin/env bash
# Run in a private working directory with the verified Trivy executable.
set -euo pipefail
inventory=$1
arch=$2
[[ "$arch" == amd64 || "$arch" == arm64 ]]
jq -e 'type == "object" and length > 0 and all(to_entries[];
  (.key | test("^[a-z][a-z0-9-]*$")) and
  (.value | test("^[a-z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}$")))' "$inventory" >/dev/null
jq -r 'to_entries[] | [.key, .value] | @tsv' "$inventory" > vendors.tsv
# The optional controller ships in signed platform manifests, outside the
# application image catalog. Scan the same approved index on both runners.
if [[ -n "${SERVER_CNPG_IMAGE_DIGEST:-}" ]]; then
  [[ "$SERVER_CNPG_IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
  printf 'cnpg-controller\tghcr.io/cloudnative-pg/cloudnative-pg:1.31.0@%s\n' "$SERVER_CNPG_IMAGE_DIGEST" >> vendors.tsv
fi
failed=0
while IFS=$'\t' read -r role image; do
  report="vendor-$role-$arch.json"
  echo "Scanning $role on linux/$arch"
  if ! ./trivy image --image-src remote --platform "linux/$arch" --skip-version-check \
    --timeout 12m --format json --output "$report" --list-all-pkgs \
    --severity HIGH,CRITICAL --exit-code 0 "$image"; then
    echo "Scan failed for $role on $arch" >&2
    failed=1
    continue
  fi
  # Minimal vendor images can contain just a static binary. Require an
  # actual package inventory and the exact requested platform.
  if ! jq -e --arg arch "$arch" '
    .Metadata.ImageConfig.os == "linux" and .Metadata.ImageConfig.architecture == $arch
    and (.Results | type) == "array"
    and any(.Results[]; (.Packages | type) == "array" and (.Packages | length) > 0)' "$report" >/dev/null; then
    echo "Missing inventory or incorrect platform for $role on $arch" >&2
    failed=1
  fi
  jq -r '.Results[]?.Vulnerabilities[]? |
    [.Severity, .VulnerabilityID, .PkgName, .InstalledVersion, .FixedVersion] | @tsv' "$report"
  jq -e 'all(.Results[]?; (.Vulnerabilities | length) == 0)' "$report" >/dev/null || failed=1
  if ! jq -e 'all(.Results[]?; (.Secrets | length) == 0)' "$report" >/dev/null; then
    echo "Secret scan failed for $role on $arch (matches withheld)" >&2
    failed=1
  fi
done < vendors.tsv
exit "$failed"
