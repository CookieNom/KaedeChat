#!/usr/bin/env bash
set -euo pipefail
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
        digest=$(jq -er '."containerimage.digest"' metadata.json)
        [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
        pin="$name@$digest"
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
import io, os, sys, rembg, onnxruntime
from PIL import Image
from app.media.processing import image_derivatives
assert os.environ["KAEDE_SOFTWARE_VERSION"] == sys.argv[1]
for codec in ("JPEG", "PNG", "GIF", "WEBP"):
    source = io.BytesIO()
    Image.new("RGB", (64, 32), "red").save(source, format=codec)
    previews, *_ = image_derivatives(source.getvalue(), sizes=(32,))
    with Image.open(io.BytesIO(previews[0].content)) as preview:
        preview.load()
        assert preview.format == "WEBP" and preview.size == (32, 16)
assert "CPUExecutionProvider" in onnxruntime.get_available_providers()
assert callable(rembg.remove)
' "$version"
      else
        docker run --rm --network none --read-only --tmpfs /tmp "$pin" nginx -t
        (
          web=$(docker run -d --network none --read-only --tmpfs /tmp "$pin")
          trap 'docker rm -f "$web" >/dev/null' EXIT
          for attempt in {1..45}; do
            case "$(docker inspect -f '{{.State.Status}}/{{.State.Health.Status}}' "$web")" in
              running/healthy)
                docker exec "$web" sh -ec '
                  wget -qO /tmp/route http://127.0.0.1:8080/channels/1/2
                  cmp /tmp/route /srv/frontend/index.html
                '
                exit 0 ;;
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
      amd64=$(cat "refs/$role-amd64")
      arm64=$(cat "refs/$role-arm64")
      for ref in "$amd64" "$arm64"; do
        [[ "${ref%@*}" == "$name" && "${ref##*@}" =~ ^sha256:[0-9a-f]{64}$ ]]
      done
      if [[ "$role" == capacity && -n "${CAPACITY_IMAGE:-}" ]]; then
        pin=$CAPACITY_IMAGE
        [[ "$pin" == "$amd64" && "$pin" == "$arm64" ]]
        digest=${pin##*@}
      else
        docker buildx imagetools create --metadata-file "$role-index.json" --tag "$name:$GITHUB_REF_NAME" \
          "$amd64" "$arm64"
        digest=$(jq -er '."containerimage.descriptor".digest' "$role-index.json")
        [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
        pin="$name@$digest"
      fi
      PYTHONPATH=.github/scripts python3 - "$name" "$digest" "$amd64" "$arm64" <<'PYVERIFY'
import sys
from server_mirrors import verify_application
verify_application(*sys.argv[1:])
PYVERIFY
      echo "$role=$digest" >> "$GITHUB_OUTPUT"
      printf '%s %s\n' "$role" "$pin" >> image-pins
    done
    # Check every assembled role before requesting the first signature.
    while read -r role pin <&3; do
      cosign sign --yes "$pin"
      cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$pin" >/dev/null
    done 3< image-pins
    python3 .github/scripts/server_mirrors.py >> image-pins
    jq -Rn '[inputs | split(" ") | {(.[0]): .[1]}] | add' image-pins > images.json
    ;;
  *) exit 2 ;;
esac
