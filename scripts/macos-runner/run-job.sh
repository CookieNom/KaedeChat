#!/bin/bash
# Run one GitHub Actions job in a throwaway Tart VM, then delete the VM.
# launchd restarts this script for the next job.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

repository="${KAEDE_RUNNER_REPOSITORY:-CookieNom/KaedeChat}"
base="${KAEDE_RUNNER_BASE:-kaede-ci-base}"
# The GitHub App needs "Administration: Read and write" on the repository.
app_id="${KAEDE_RUNNER_APP_ID:-6275630}"
installation_id="${KAEDE_RUNNER_INSTALLATION_ID:-194282881}"
app_key="${KAEDE_RUNNER_APP_KEY:-$HOME/.kaede-ci/app.pem}"
slot="${1:-1}"
# Keep jobs away from the tailnet and local networks.
blocked="100.64.0.0/10,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12"
vm="kaede-job-$slot"
vm_pid=""

cleanup() {
  tart stop "$vm" >/dev/null 2>&1 || true
  if [[ -n $vm_pid ]]; then wait "$vm_pid" 2>/dev/null || true; fi
  tart delete "$vm" >/dev/null 2>&1 || true
}

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

# Sends a POST with the bearer token on stdin, keeping it out of the process list.
github() {
  printf 'Authorization: Bearer %s\n' "$1" |
    curl -fsS -H @- -H 'Accept: application/vnd.github+json' -d "$3" "https://api.github.com$2"
}

caffeinate -is -w $$ & # Keep the Mac awake while this script runs.

cleanup # A power cut or forced stop can leave the previous VM behind.
trap cleanup EXIT
trap 'exit 1' INT TERM

tart clone "$base" "$vm"
tart run --no-graphics --net-softnet --net-softnet-block="$blocked" "$vm" &
vm_pid=$!

ready=""
for _ in $(seq 90); do
  if tart exec "$vm" true >/dev/null 2>&1; then ready=1; break; fi
  kill -0 "$vm_pid"
  sleep 2
done
[[ -n $ready ]] || { echo "$vm did not start" >&2; exit 1; }

# The app key and tokens stay on the host. The VM only receives a single-use runner config.
now="$(date +%s)"
header="$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)"
payload="$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' $((now - 60)) $((now + 540)) "$app_id" | b64url)"
signature="$(printf '%s.%s' "$header" "$payload" | openssl dgst -sha256 -sign "$app_key" | b64url)"
token="$(github "$header.$payload.$signature" "/app/installations/$installation_id/access_tokens" \
  "{\"repositories\":[\"${repository#*/}\"],\"permissions\":{\"administration\":\"write\"}}" |
  jq -er .token)"
config="$(github "$token" "/repos/$repository/actions/runners/generate-jitconfig" \
  "{\"name\":\"$vm-$now\",\"runner_group_id\":1,\"labels\":[\"self-hosted\",\"macOS\",\"ARM64\",\"kaede-mac\"],\"work_folder\":\"_work\"}" |
  jq -er .encoded_jit_config)"

# Run in the background so a stop signal is handled straight away.
printf '%s\n' "$config" | tart exec -i "$vm" /bin/zsh -lc \
  'read -r config; export LANG=en_US.UTF-8 PATH="$HOME/.cargo/bin:/opt/homebrew/bin:$PATH"; cd "$HOME/actions-runner" && exec ./run.sh --jitconfig "$config"' &
wait $!
