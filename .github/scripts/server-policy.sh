#!/usr/bin/env bash
# Check the exact signed application indexes with the same image policies
# used by the installer. Kubernetes admission is also probed on the target.
set -euo pipefail
work=$(mktemp -d "$RUNNER_TEMP/kaede-policy-XXXXXX")
curl -fLsS --retry 3 -o "$work/kyverno.tgz" \
  https://github.com/kyverno/kyverno/releases/download/v1.20.0/kyverno-cli_v1.20.0_linux_x86_64.tar.gz
echo "06b8f3ca7b5626473be8fb4d343ad54ab84e317142766f72420e7d44b80942e2  $work/kyverno.tgz" | sha256sum -c -
tar -xzf "$work/kyverno.tgz" -C "$work" kyverno
chmod +x assets/kaedectl-linux-amd64
cat > "$work/values.yaml" <<'YAML'
apiVersion: cli.kyverno.io/v1alpha1
kind: Values
metadata:
  name: kaede
namespaceSelector:
  - name: kaede
    labels:
      kubernetes.io/metadata.name: kaede
YAML

check_image() {
  local app=$1 role=$2 result=$3 code=0
  jq -e --arg app "$app" --arg role "$role" '
    {apiVersion:"v1",kind:"Pod",
      metadata:{name:"kaede-policy-check",namespace:"kaede",
        labels:{app:$app,"app.kubernetes.io/part-of":"kaede"}},
      spec:{containers:[{name:$app,image:.images[$role]}]}}
  ' assets/release.json > "$work/pod.yaml"
  "$work/kyverno" apply "$work/policy.yaml" --resource "$work/pod.yaml" \
    --registry --values-file "$work/values.yaml" --policy-report --output-format json \
    > "$work/report.json" || code=$?
  if [[ "$result" == pass ]]; then
    test "$code" = 0
  else
    test "$code" = 1
  fi
  jq -e --arg result "$result" '
    (.results | length) == 1 and
    (.results[0] | .source == "KyvernoImageValidatingPolicy" and
     .policy == "kaede-images-kaede" and .result == $result and
     ($result == "pass" or .message == "kaede-release-pin"))
  ' "$work/report.json"
}

for mode in audit enforce; do
  assets/kaedectl-linux-amd64 infra image-policy --mode "$mode" --namespace kaede \
    --release assets/release.json --server-version "${GITHUB_REF_NAME#server-v}" \
    > "$work/policy.yaml"
  check_image api backend pass
  check_image frontend frontend pass
  check_image clamav clamav pass
  check_image livekit livekit pass
  check_image prometheus prometheus pass
  check_image livekit prometheus fail
  check_image prometheus livekit fail
  check_image clamav backend fail
  check_image api clamav fail
  check_image api frontend fail
done
