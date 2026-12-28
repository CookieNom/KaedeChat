#!/usr/bin/env bash
set -euo pipefail

retry="$GITHUB_WORKSPACE/.github/scripts/retry-network.sh"
# Fresh Mac runner images may lack rustup or its Cargo proxies on PATH.
if ! command -v rustup >/dev/null 2>&1; then
  export PATH="$HOME/.cargo/bin:$PATH"
  if ! command -v rustup >/dev/null 2>&1; then
    bash "$retry" curl --proto '=https' --tlsv1.2 -fsS https://sh.rustup.rs -o "$RUNNER_TEMP/rustup-init.sh"
    bash "$retry" sh "$RUNNER_TEMP/rustup-init.sh" -y --default-toolchain none --profile minimal
  fi
  echo "$HOME/.cargo/bin" >> "$GITHUB_PATH"
fi
bash "$retry" rustup toolchain install "$RUST_VERSION" --profile minimal
