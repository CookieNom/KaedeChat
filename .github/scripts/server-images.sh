#!/usr/bin/env bash
set -euo pipefail
# Resolve an index once. All later pulls, scans and signatures use digests.
platform_check() {
  docker buildx imagetools inspect --raw "$1" | jq -e '
    [.manifests[].platform | select(.os=="linux") | .architecture] |
    (index("amd64") != null and index("arm64") != null)' >/dev/null
}
case "$1" in
  native|rehearse)
    case "$(uname -m)" in x86_64) arch=amd64 ;; aarch64) arch=arm64 ;; *) exit 2 ;; esac
    if [[ "$1" == native ]]; then
      mkdir -p refs
      version=${GITHUB_REF_NAME#server-v}
    else
      version=0.0.0
    fi
    for role in frontend backend capacity; do
      build=(docker buildx build --platform "linux/$arch" --target runtime --build-arg "KAEDE_SOFTWARE_VERSION=$version")
      context=$role
      if [[ "$role" == capacity ]]; then
        context=backend
        build=(docker buildx build --platform "linux/$arch" -f backend/Dockerfile.capacity)
      fi
      if [[ "$role" == capacity && "$1" == native && -n "${CAPACITY_IMAGE:-}" ]]; then
        pin=$CAPACITY_IMAGE
        docker pull "$pin"
        echo "$pin" > "refs/$role-$arch"
      elif [[ "$1" == native ]]; then
        name="ghcr.io/cookienom/kaedechat/$role"
        tag="$name:$GITHUB_REF_NAME-$arch-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
        "${build[@]}" --push --sbom=true --provenance=mode=max --metadata-file metadata.json -t "$tag" "$context"
        pin="$name@$(jq -er '."containerimage.digest"' metadata.json)"
        echo "$pin" > "refs/$role-$arch"
        docker pull "$pin"
      else
        pin="kaede-rehearsal-$role:$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
        "${build[@]}" --load -t "$pin" "$context"
      fi
      if [[ "$role" == capacity ]]; then
        docker run --rm --network none --read-only "$pin" python -m app.core.capacity --help
      elif [[ "$role" == backend ]]; then
        docker run --rm --network none "$pin" ffmpeg -version
        docker run --rm --network none "$pin" python -c '
import os, sys, pyvips, rembg, onnxruntime
assert os.environ["KAEDE_SOFTWARE_VERSION"] == sys.argv[1]
assert pyvips.Image.black(4, 4).pngsave_buffer().startswith(b"\x89PNG")
assert "CPUExecutionProvider" in onnxruntime.get_available_providers()
assert callable(rembg.remove)
' "$version"
      else
        docker run --rm --network none "$pin" caddy validate --config /etc/caddy/Caddyfile
        (
          web=$(docker run -d --network none "$pin")
          trap 'docker rm -f "$web" >/dev/null' EXIT
          for attempt in {1..45}; do
            case "$(docker inspect -f '{{.State.Status}}/{{.State.Health.Status}}' "$web")" in
              running/healthy) exit 0 ;;
              running/starting) sleep 1 ;;
              *) break ;;
            esac
          done
          echo "Frontend did not serve its homepage on linux/$arch" >&2
          exit 1
        )
      fi
      echo "$role=$pin" >> "$GITHUB_OUTPUT"
    done
    ;;
  index)
    : > image-pins
    for role in frontend backend capacity; do
      name="ghcr.io/cookienom/kaedechat/$role"
      if [[ "$role" == capacity && -n "${CAPACITY_IMAGE:-}" ]]; then
        pin=$CAPACITY_IMAGE
        test "$(cat refs/capacity-amd64)" = "$pin"
        test "$(cat refs/capacity-arm64)" = "$pin"
        digest=${pin##*@}
      else
        docker buildx imagetools create --tag "$name:$GITHUB_REF_NAME" \
          "$(cat "refs/$role-amd64")" "$(cat "refs/$role-arm64")"
        digest=$(docker buildx imagetools inspect "$name:$GITHUB_REF_NAME" --format '{{.Manifest.Digest}}')
        [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
        pin="$name@$digest"
      fi
      platform_check "$pin"
      echo "$role=$digest" >> "$GITHUB_OUTPUT"
      cosign sign --yes "$pin"
      cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$pin" >/dev/null
      printf '%s %s\n' "$role" "$pin" >> image-pins
    done
    python3 .github/scripts/server_mirrors.py >> image-pins
    jq -Rn '[inputs | split(" ") | {(.[0]): .[1]}] | add' image-pins > images.json
    ;;
  *) exit 2 ;;
esac
