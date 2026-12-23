#!/usr/bin/env bash
set -euo pipefail
# Resolve an index once. All later pulls, scans and signatures use digests.
platform_check() {
  docker buildx imagetools inspect --raw "$1" | jq -e '
    [.manifests[].platform | select(.os=="linux") | .architecture] |
    (index("amd64") != null and index("arm64") != null)' >/dev/null
}
case "$1" in
  native)
    arch=$(go env GOARCH)
    mkdir -p refs
    for role in frontend backend; do
      name="ghcr.io/cookienom/kaedechat/$role"
      tag="$name:$GITHUB_REF_NAME-$arch-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
      docker buildx build --platform "linux/$arch" --target runtime --push \
        --sbom=true --provenance=mode=max --metadata-file metadata.json \
        --build-arg "KAEDE_SOFTWARE_VERSION=${GITHUB_REF_NAME#server-v}" -t "$tag" "$role"
      pin="$name@$(jq -er '."containerimage.digest"' metadata.json)"
      echo "$pin" > "refs/$role-$arch"
      docker pull "$pin"
      if [[ "$role" == backend ]]; then
        docker run --rm --network none "$pin" ffmpeg -version
        docker run --rm --network none "$pin" python -c 'import pyvips, rembg, onnxruntime; assert pyvips.version(0) and onnxruntime.get_available_providers()'
      else
        docker run --rm --network none "$pin" caddy validate --config /etc/caddy/Caddyfile
      fi
      echo "$role=$pin" >> "$GITHUB_OUTPUT"
    done
    ;;
  index)
    : > image-pins
    for role in frontend backend; do
      name="ghcr.io/cookienom/kaedechat/$role"
      docker buildx imagetools create --tag "$name:$GITHUB_REF_NAME" \
        "$(cat "refs/$role-amd64")" "$(cat "refs/$role-arm64")"
      digest=$(docker buildx imagetools inspect "$name:$GITHUB_REF_NAME" --format '{{.Manifest.Digest}}')
      [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
      pin="$name@$digest"
      platform_check "$pin"
      cosign sign --yes "$pin"
      cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$pin" >/dev/null
      printf '%s %s\n' "$role" "$pin" >> image-pins
    done
    while read -r role ref; do
      digest=$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')
      [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
      [[ "$ref" == *@"$digest" ]]
      pin="${ref%@*}@$digest"
      platform_check "$pin"
      printf '%s %s\n' "$role" "$pin" >> image-pins
    done < <(jq -r 'to_entries[]|[.key,.value]|@tsv' deploy/server-images.json)
    jq -Rn '[inputs | split(" ") | {(.[0]): .[1]}] | add' image-pins > images.json
    ;;
  *) exit 2 ;;
esac
