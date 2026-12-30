#!/usr/bin/env bash
# Run in a private working directory with the verified Trivy executable.
set -euo pipefail
inventory=$1
arch=$2
[[ "$arch" == amd64 || "$arch" == arm64 ]]
if [[ "$VENDORS" == true ]]; then
  export TRIVY_IMAGE_SRC=remote
  jq -e 'type == "object" and length > 0 and all(to_entries[];
    (.key | test("^[a-z][a-z0-9-]*$")) and
    (.value | test("^[a-z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}$")))' "$inventory" >/dev/null
  jq -r 'to_entries[] | [.key, .value] | @tsv' "$inventory" > images.tsv
  # The optional controller ships in signed platform manifests, outside the
  # application image catalog. Scan the same approved index on both runners.
  if [[ -n "${SERVER_CNPG_IMAGE_DIGEST:-}" ]]; then
    [[ "$SERVER_CNPG_IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
    printf 'cnpg-controller\tghcr.io/cloudnative-pg/cloudnative-pg:1.31.0@%s\n' "$SERVER_CNPG_IMAGE_DIGEST" >> images.tsv
  fi
else
  [[ "$VENDORS" == false && -n "$BACKEND" && -n "$FRONTEND" && -n "$CAPACITY" ]]
  printf '%s\t%s\n' backend "$BACKEND" frontend "$FRONTEND" capacity "$CAPACITY" > images.tsv
fi
failed=0
while IFS=$'\t' read -r role image; do
  report="$role-$arch.json"
  echo "Scanning $role on linux/$arch"
  if ! ./trivy image --platform "linux/$arch" --skip-version-check \
    --timeout 12m --format json --output "$report" --list-all-pkgs \
    --scanners vuln,secret --exit-code 0 "$image"; then
    echo "Scan failed for $role on $arch" >&2
    failed=1
    continue
  fi
  # Static vendor binaries may have no OS packages. Application images
  # must also expose their actual runtime, not just a bundled tool like pip.
  runtime=""
  runtime_class=lang-pkgs
  if [[ "$VENDORS" == false ]]; then
    case "$role" in
      backend) runtime=uvicorn ;;
      frontend) runtime=nginx; runtime_class=os-pkgs ;;
      capacity) runtime=redis ;;
    esac
  fi
  if ! jq -se --arg arch "$arch" --arg runtime "$runtime" --arg runtime_class "$runtime_class" '
    length == 1 and (.[0] |
      .Metadata.ImageConfig.os == "linux" and .Metadata.ImageConfig.architecture == $arch
      and (.Results | type) == "array"
      and any(.Results[]; (.Packages | type) == "array" and (.Packages | length) > 0)
      and ($runtime == "" or (
        any(.Results[]; .Class == "os-pkgs" and (.Packages | length) > 0)
        and any(.Results[]; .Class == $runtime_class and any(.Packages[]?; .Name == $runtime))
        and ($runtime != "uvicorn" or
          ([.Results[] | select(.Class == "os-pkgs") | .Packages[]?.Name] |
            (["ffmpeg", "libvips42"] - .) == []))
      )))' "$report" >/dev/null; then
    echo "Missing inventory or incorrect platform for $role on $arch (required package: ${runtime:-any})" >&2
    if [[ "$runtime" == uvicorn ]]; then
      echo "Backend OS inventory must also include ffmpeg and libvips42" >&2
    fi
    failed=1
  fi
  # Filter vulnerabilities here so severity never suppresses secret matches.
  jq -r '.Results[]?.Vulnerabilities[]? |
    select(.Severity == "HIGH" or .Severity == "CRITICAL") |
    [.Severity, .VulnerabilityID, .PkgName, .InstalledVersion, .FixedVersion] | @tsv' "$report" > findings.tsv
  if [[ -s findings.tsv ]]; then
    cat findings.tsv
    failed=1
  fi
  if ! jq -e 'all(.Results[]?; (.Secrets | length) == 0)' "$report" >/dev/null; then
    echo "Secret scan failed for $role on $arch (matches withheld)" >&2
    jq -r '[.Results[]?.Secrets[]? | .RuleID // "unknown" |
      select(test("^[a-zA-Z0-9_.-]{1,80}$"))] | group_by(.)[] |
      "Rule \(.[0]): \(length) match(es)"' "$report" >&2
    failed=1
  fi
done < images.tsv
exit "$failed"
