#!/usr/bin/env bash
set -euo pipefail
roles=(frontend backend capacity clamav livekit prometheus)
if [[ "$1" == rehearse || "${SERVER_CNPG_BUILD_PATCHED:-}" == true ]]; then
  roles+=(cnpg)
fi
prior_image() {
  case "$1" in
    capacity) echo "${CAPACITY_IMAGE:-}" ;;
    livekit) echo "${LIVEKIT_IMAGE:-}" ;;
    prometheus) echo "${PROMETHEUS_IMAGE:-}" ;;
  esac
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
    for role in "${roles[@]}"; do
      prior=$(prior_image "$role")
      build=(docker buildx build --platform "linux/$arch" --target runtime --build-arg "KAEDE_SOFTWARE_VERSION=$version")
      context=$role
      if [[ "$role" == capacity ]]; then
        context=backend
        build=(docker buildx build --platform "linux/$arch" -f backend/Dockerfile.capacity)
      elif [[ "$role" == livekit || "$role" == prometheus || "$role" == cnpg ]]; then
        context=deploy/vendor-fixes
        build=(docker buildx build --platform "linux/$arch" -f "$context/$role.Dockerfile")
      elif [[ "$role" == clamav ]]; then
        context=deploy/clamav
        build=(docker buildx build --platform "linux/$arch")
      fi
      if [[ "$1" == native && -n "$prior" ]]; then
        pin=$prior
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
        (
          layout=$(mktemp -d "$RUNNER_TEMP/oci.XXXXXXXX")
          trap 'rm -rf -- "$layout"' EXIT
          "${build[@]}" --sbom=true --provenance=mode=max -t "$pin" \
            --output "type=oci,tar=false,dest=$layout" "$context"
          config=$(PYTHONPATH=.github/scripts python3 - "$layout" "$arch" <<'PYVERIFY'
import sys
from pathlib import Path
from server_mirrors import verify_layout
print(verify_layout(Path(sys.argv[1]), sys.argv[2]))
PYVERIFY
          )
          skopeo copy "oci:$layout" "docker-daemon:$pin"
          test "$(docker image inspect --format '{{.Id}}' "$pin")" = "$config"
          echo "Verified SBOM, provenance and loaded image for $role on linux/$arch"
        )
      fi
      if [[ "$role" == capacity ]]; then
        docker run --rm --network none --read-only "$pin" python -m app.core.capacity --help
      elif [[ "$role" == clamav ]]; then
        bash deploy/tests/scanner.sh "$pin"
      elif [[ "$role" == cnpg ]]; then
        # Architecture discovery resolves operator/manager_* relative to the working directory.
        test "$(docker image inspect --format '{{.Config.WorkingDir}}' "$pin")" = /
        docker run --rm --network none --read-only --cap-drop ALL "$pin" version | grep -F '1.31.0'
      elif [[ "$role" == livekit || "$role" == prometheus ]]; then
        # Exercise the shell-free Kubernetes image availability probes.
        binary=/livekit-server
        if [[ "$role" == prometheus ]]; then binary=/bin/prometheus; fi
        docker run --rm --network none --read-only --user 10001:10001 --cap-drop ALL \
          --security-opt no-new-privileges --entrypoint "$binary" "$pin" --version
        if [[ "$role" == prometheus ]]; then
          docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777,size=256m \
            --entrypoint /bin/promtool \
            -v "$PWD/deploy/observability:/rules/observability:ro" \
            -v "$PWD/deploy/tests/alerts.test.yml:/rules/tests/alerts.test.yml:ro" \
            -w /rules/tests "$pin" test rules alerts.test.yml
        fi
      elif [[ "$role" == backend ]]; then
        docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777,size=512m \
          -i "$pin" python - "$version" < .github/scripts/smoke-backend.py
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
    for role in "${roles[@]}"; do
      prior=$(prior_image "$role")
      name="ghcr.io/cookienom/kaedechat/$role"
      amd64=$(cat "refs/$role-amd64")
      arm64=$(cat "refs/$role-arm64")
      for ref in "$amd64" "$arm64"; do
        [[ "${ref%@*}" == "$name" && "${ref##*@}" =~ ^sha256:[0-9a-f]{64}$ ]]
      done
      if [[ -n "$prior" ]]; then
        pin=$prior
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
      # The operator belongs to the signed platform manifests, not the app catalog.
      if [[ "$role" == cnpg ]]; then
        echo "$digest" > cnpg-digest
      else
        printf '%s %s\n' "$role" "$pin" >> image-pins
      fi
    done
    python3 .github/scripts/server_mirrors.py >> image-pins
    jq -Rn '[inputs | split(" ")] | if length != (unique_by(.[0]) | length)
      then error("duplicate image role") else map({(.[0]): .[1]}) | add end' image-pins > images.json
    ;;
  *) exit 2 ;;
esac
