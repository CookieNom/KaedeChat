#!/usr/bin/env bash
# Run in a private working directory with the verified Trivy executable.
set -euo pipefail
inventory=$1
arch=$2
exceptions="$(dirname "$0")/../server-image-exceptions.json"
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
  [[ "$VENDORS" == false && -n "$BACKEND" && -n "$FRONTEND" && -n "$CAPACITY" && -n "$CLAMAV" &&
      -n "$LIVEKIT" && -n "$PROMETHEUS" ]]
  printf '%s\t%s\n' backend "$BACKEND" frontend "$FRONTEND" capacity "$CAPACITY" clamav "$CLAMAV" \
    livekit "$LIVEKIT" prometheus "$PROMETHEUS" > images.tsv
  if [[ -n "${CNPG:-}" || "${SERVER_CNPG_BUILD_PATCHED:-}" == true ]]; then
    printf 'cnpg\t%s\n' "${CNPG:?missing patched controller}" >> images.tsv
  fi
fi
# Garage ships one static binary without embedded Cargo metadata. These are
# the sole layer DiffIDs whose /garage matched the vendor's v2.6.0 musl
# binaries byte for byte. Scan the full upstream lock, including build deps.
garage_inventory() {
  local layer
  case "$arch" in
    amd64) layer=6a267b5d66555c552053ac07cefd685c9466e372f9df189402a9c2bac3879a0e ;;
    arm64) layer=cef41d94591ee44d06d6d2e0b88f32b09615e044f6e9f64a9e54546ec0c6bba5 ;;
  esac
  jq -e --arg layer "sha256:$layer" '
    .Metadata.DiffIDs == [$layer] and .Metadata.ImageConfig.config.Cmd == ["/garage","server"]
    and (.Results == null or (.Results | type) == "array")' "$report" >/dev/null || return 1
  cargo_inventory garage 2.6.0 garage_rpc \
    https://git.deuxfleurs.fr/Deuxfleurs/garage/raw/commit/9a4a1a2bdb0641f859f4458ff1e19f00a378e25c/Cargo.lock \
    7dd882d49e7cb72e06e19d0cc4d1fdcaea1cbece42053dea9a2c7422c3ac1478
}

meilisearch_inventory() {
  local revision=d53dc89c573471dacbc6e4d4d95cdac19b47507e
  [[ "$image" == getmeili/meilisearch:v1.60.2@sha256:b157ba34b1b66bd0a9bfe88a67b50bcd75048a33eea23d5b3a421b42de9fcc64 ]] || return 1
  jq -e --arg revision "$revision" '
    .Metadata.ImageConfig.config.Labels["org.opencontainers.image.revision"] == $revision
    and any(.Results[]?; .Class == "os-pkgs" and (.Packages | length) > 0)' "$report" >/dev/null || return 1
  cargo_inventory meilisearch 1.60.2 milli \
    "https://raw.githubusercontent.com/meilisearch/meilisearch/$revision/Cargo.lock" \
    9dc13a4284a21b470417208c4133d3307fd273a2c9177c48152e16ef45ea2580
}

# Supplement the image scan with the full source lock, including build dependencies.
cargo_inventory() {
  local package=$1 version=$2 dependency=$3 url=$4 checksum=$5
  local dir="$package-source"
  mkdir -p "$dir" || return 1
  curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 --max-time 60 \
    "$url" -o "$dir/Cargo.lock" || return 1
  echo "$checksum  $dir/Cargo.lock" | sha256sum -c - || return 1
  ./trivy fs --skip-version-check --timeout 12m --scanners vuln --list-all-pkgs \
    --format json --output "$package-lock.json" "$dir" || return 1
  jq -e --slurpfile lock "$package-lock.json" --arg package "$package" --arg checksum "$checksum" \
    --arg version "$version" --arg dependency "$dependency" '
    select(($lock | length) == 1 and any($lock[0].Results[]?;
      .Type == "cargo" and any(.Packages[]?; .Name == $package and .Version == $version)
      and any(.Packages[]?; .Name == $dependency))) |
    .Results += ($lock[0].Results | map(.KaedeLockSHA256 = $checksum))' "$report" > combined.json || return 1
  mv combined.json "$report"
}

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
  if [[ "$role" == garage ]] && ! garage_inventory; then
    echo "Cannot verify Garage layer and dependency inventory on $arch" >&2
    failed=1
  fi
  if [[ "$role" == meilisearch ]] && ! meilisearch_inventory; then
    echo "Cannot verify Meilisearch revision and dependency inventory on $arch" >&2
    failed=1
  fi
  # Static vendor binaries may have no OS packages. Application images
  # must also expose their actual runtime, not just a bundled tool like pip.
  runtime=""
  runtime_class=lang-pkgs
  recipe=""
  if [[ "$VENDORS" == false ]]; then
    case "$role" in
      backend) runtime=uvicorn; recipe=backend/Dockerfile ;;
      frontend) runtime=nginx; runtime_class=os-pkgs ;;
      capacity) runtime=redis ;;
      clamav) runtime=clamav-daemon; runtime_class=os-pkgs; recipe=deploy/clamav/Dockerfile ;;
      livekit|prometheus|cnpg) runtime=$role; runtime_class=gobinary ;;
    esac
    if [[ -n "$recipe" ]]; then
      recipe=$(sha256sum < "$(dirname "$0")/../../$recipe" | cut -d' ' -f1)
    fi
  fi
  if ! jq -se --arg arch "$arch" --arg runtime "$runtime" --arg runtime_class "$runtime_class" '
    length == 1 and (.[0] |
      .Metadata.ImageConfig.os == "linux" and .Metadata.ImageConfig.architecture == $arch
      and (.Results | type) == "array"
      and any(.Results[]; (.Packages | type) == "array" and (.Packages | length) > 0)
      and (if $runtime_class == "gobinary" then
        (if $runtime == "livekit" then ["livekit-server"]
         elif $runtime == "cnpg" then ["operator/manager_amd64","operator/manager_arm64"] else ["bin/prometheus","bin/promtool"] end) as $tools |
        ($tools - [.Results[] | select(.Type == "gobinary" and
          any(.Packages[]?; .Name == "stdlib" and (.Version | startswith("v1.")))) | .Target]) == []
      else $runtime == "" or (
        any(.Results[]; .Class == "os-pkgs" and (.Packages | length) > 0)
        and any(.Results[]; .Class == $runtime_class and any(.Packages[]?; .Name == $runtime))
        and ($runtime != "clamav-daemon" or any(.Results[];
          .Class == "os-pkgs" and .Type == "ubuntu" and
          (["clamav-daemon", "clamav-freshclam", "libxml2-16"] - [.Packages[]?.Name] == [])))
        and ($runtime != "uvicorn" or
          ([.Results[] | select(.Class == "os-pkgs") | .Packages[]?.Name] |
            (["ffmpeg", "libvips42"] - .) == []) and
          ([.Results[] | select(.Class == "lang-pkgs") | .Packages[]?.Name | ascii_downcase] |
            (["onnxruntime", "pillow", "pyvips", "rembg"] - .) == []))
      ) end))' "$report" >/dev/null; then
    echo "Missing inventory or incorrect platform for $role on $arch (required package: ${runtime:-any})" >&2
    if [[ "$runtime" == uvicorn ]]; then
      echo "Backend inventory requires ffmpeg and libvips42 OS packages plus onnxruntime, pillow, pyvips and rembg Python packages" >&2
    elif [[ "$runtime" == clamav-daemon ]]; then
      echo "Scanner inventory requires Ubuntu clamav-daemon, clamav-freshclam and libxml2-16 packages" >&2
    fi
    failed=1
  fi
  if [[ "$runtime" == clamav-daemon ]]; then
    # CVE-2026-6653 affects the old XML parser. Require Ubuntu's newer ABI
    # and fail closed on missing or ambiguous package versions.
    if ! jq -e '[.Results[]? | select(.Class == "os-pkgs" and .Type == "ubuntu") |
        .Packages[]? | select(.Name == "libxml2-16") | .Version] |
        select(length == 1) | .[0] | strings | select(contains("really") | not) |
        capture("^(?<major>[0-9]+)[.](?<minor>[0-9]+)[.][0-9]+([+-]|$)") |
        ([.major, .minor] | map(tonumber)) >= [2, 11]' "$report" >/dev/null; then
      echo "ClamAV requires libxml2-16 >= 2.11.0 on $arch" >&2
      failed=1
    fi
  fi
  # Match the OSV audit's strict threshold using the highest reported
  # base score across providers and CVSS versions. Secrets are independent.
  # Keep reviewed matches visible. Only the verified supplemental lock can
  # carry KaedeLockSHA256, even if the image contains another Cargo.lock.
  jq -r --slurpfile rules "$exceptions" --arg role "$role" --arg image "$image" \
    --arg arch "$arch" --argjson vendor "$VENDORS" --arg recipe "$recipe" '
    $rules[0][$role] as $rule |
    $rules[0]._temporary as $temp |
    $temp.images[$role] as $pin |
    $temp.builds[$role] as $build |
    (now < ($temp.expires | fromdateiso8601)) as $current |
    ($vendor and $pin.image == $image and $current) as $active |
    # Application tags vary per build. Only reviewed OS packages from an
    # unchanged Dockerfile can qualify, never Python, Go or other libraries.
    ($current and ($vendor | not) and $recipe != "" and $build.dockerfile_sha256 == $recipe
      and .Metadata.OS.Family == $build.type and .Metadata.OS.Name == $build.release) as $built |
    .Results[]? | . as $result |
    # Both kinds of acceptance expire on score or fix changes.
    (if $built and .Class == "os-pkgs" and .Type == $build.type then $build.matches
    else [ $pin.targets[]? | select($active and .type == $result.Type
        and (.target | split("{arch}") | join($arch)) == $result.Target
        and .lock_sha256 == $result.KaedeLockSHA256) | .matches[] ] end) as $accepted |
    (if .Type == "cargo" then "Cargo.lock" else "image" end) as $source |
    .Vulnerabilities[]? |
    ([.CVSS | select(. != null) | to_entries[] | .value | to_entries[] |
      select(.key | endswith("Score")) | .value |
      if type == "number" and . >= 0 and . <= 10 then .
      else error("invalid CVSS score") end] | max) as $score |
    .VulnerabilityID as $id |
    [.PkgName, .InstalledVersion, $id, $score, (.FixedVersion // "")] as $match |
    (if $rule.image == $image and $rule.type == $result.Type and $rule.target == $result.Target
        and $rule.lock_sha256 == $result.KaedeLockSHA256
        and ($rule.packages[.PkgName + "@" + .InstalledVersion] // [] | index($id)) != null
     then ["REVIEWED"]
     elif any($accepted[]; . == $match) then ["TEMPORARY until " + $temp.expires]
     elif $score > 6 then ["BLOCKING"] else ["INFO"] end) +
    [.Severity, $id, .PkgName, .InstalledVersion, .FixedVersion, $source, ($score // "unscored")] |
    @tsv' "$report" > findings.tsv
  awk -F '\t' '{print; if ($1 == "BLOCKING") blocked=1} END {exit blocked}' findings.tsv || failed=1
  # cnpg_pitr.sh checks the active TLS configuration before and after recovery.
  # Accept exactly one Debian placeholder. Never print the matched material.
  if ! secret_status=$(jq -er --slurpfile rules "$exceptions" --arg role "$role" --arg image "$image" \
    --argjson vendor "$VENDORS" '
    $rules[0]["cnpg-postgres"] as $pin |
    [.Results[]? | . as $result |
      if .Secrets == null then empty
      elif (.Secrets | type) == "array" then .Secrets[]
      else error("invalid secret inventory") end |
      {class: $result.Class, target: $result.Target, rule: .RuleID}] as $hits |
    if $hits == [] then "clean"
    elif $vendor and $role == "cnpg-postgres" and $image == $pin.image
      and $hits == [($pin.secret + {class: "secret"})]
    then "reviewed"
    else false end' "$report"); then
    echo "Secret scan failed for $role on $arch (matches withheld)" >&2
    jq -r '[.Results[]?.Secrets[]? | .RuleID // "unknown" |
      select(test("^[a-zA-Z0-9_.-]{1,80}$"))] | group_by(.)[] |
      "Rule \(.[0]): \(length) match(es)"' "$report" >&2
    failed=1
  elif [[ "$secret_status" == reviewed ]]; then
    echo "Reviewed Debian placeholder key in cnpg-postgres on $arch"
  fi
done < images.tsv
exit "$failed"
