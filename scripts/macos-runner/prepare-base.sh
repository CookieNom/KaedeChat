#!/bin/bash
# Update the tools in the base VM. Stop the runner service before running this.
set -euo pipefail

base="${KAEDE_RUNNER_BASE:-kaede-ci-base}"

tart run --no-graphics --net-softnet --net-softnet-block=100.64.0.0/10,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12 "$base" &
vm_pid=$!
trap 'tart stop "$base" >/dev/null 2>&1 || true; wait "$vm_pid" 2>/dev/null || true' EXIT

ready=""
for _ in $(seq 90); do
  if tart exec "$base" true >/dev/null 2>&1; then ready=1; break; fi
  kill -0 "$vm_pid"
  sleep 2
done
[[ -n $ready ]] || { echo "$base did not start" >&2; exit 1; }

tart exec -i "$base" /bin/zsh -l -s <<'GUEST'
set -euo pipefail
export PATH="$HOME/.cargo/bin:$PATH"

version="$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest | jq -er .tag_name)"
version="${version#v}"
rm -rf "$HOME/actions-runner"
mkdir "$HOME/actions-runner"
curl -fsSL "https://github.com/actions/runner/releases/download/v$version/actions-runner-osx-arm64-$version.tar.gz" |
  tar xz -C "$HOME/actions-runner"

command -v rustup >/dev/null ||
  curl --proto '=https' --tlsv1.2 -fsS https://sh.rustup.rs | sh -s -- -y --default-toolchain none --profile minimal
# Keep in step with RUST_VERSION in the workflows. Some build scripts call plain rustc.
rustup toolchain install 1.97.1 --profile minimal
rustup default 1.97.1
# GitHub's hosted Macs include these; the Tart image does not.
command -v nasm >/dev/null || brew install nasm
command -v pkg-config >/dev/null || brew install pkgconf

echo "--- checks"
for tool in python3 curl make patch pkg-config nasm cmake jq rustup; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done
sudo -n true
arch -x86_64 /usr/bin/true
xcodebuild -version
sdk="$(xcrun --sdk iphoneos --show-sdk-version)"
(( ${sdk%%.*} >= 27 )) || { echo "iOS jobs need the iOS 27 SDK; found $sdk" >&2; exit 1; }
[[ -d /Applications/Xcode_26.3.app ]] ||
  echo "WARNING: Xcode_26.3.app is missing. Rebuilding desktop WebRTC will fail until you add it."
df -h /
sync
GUEST
