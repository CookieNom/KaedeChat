#!/usr/bin/env bash
# Only install the audited release archive for this host.
set -euo pipefail
[[ $TAURI_CLI_VERSION == 2.11.4 ]]
target=$(rustc +"$RUST_VERSION" -vV | tr -d '\r' | awk '/^host:/{print $2}')
extension=zip
binary=cargo-tauri
case "$target" in
  x86_64-unknown-linux-gnu)
    extension=tgz
    digest=6864602a34292aa6f2ad40ae019eebe5c1064d6c623fe20696a8a8974067e60b ;;
  x86_64-pc-windows-msvc)
    binary=cargo-tauri.exe
    digest=0743e30a661a35d63339b24cf63828f97ba5389a1d7f13b368a542794dd0a3f3 ;;
  x86_64-apple-darwin)
    digest=f10dfcc103ccb79248ca27cb9aff7b8a65499d1b0df79fe0465e8aa0a8e7cbef ;;
  aarch64-apple-darwin)
    digest=82bdcb9ae7f407882321680ae50750f11623fae22445f8b00b096e10f815d604 ;;
  *) echo "Unsupported Tauri host: $target" >&2; exit 1 ;;
esac
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
url="https://github.com/tauri-apps/tauri/releases/download/tauri-cli-v$TAURI_CLI_VERSION/cargo-tauri-$target.$extension"
curl --proto '=https' -fsSL --retry 4 "$url" -o "$work/archive"
bin_dir="${CARGO_HOME:-$HOME/.cargo}/bin"
python - "$work/archive" "$digest" "$binary" "$bin_dir" <<'PY'
import hashlib
from pathlib import Path
import sys
import tarfile
import zipfile

archive, digest, binary, directory = sys.argv[1:]
with open(archive, 'rb') as source:
    if hashlib.file_digest(source, 'sha256').hexdigest() != digest:
        raise SystemExit('Tauri CLI checksum mismatch')
if zipfile.is_zipfile(archive):
    with zipfile.ZipFile(archive) as package:
        data = package.read(binary)
else:
    with tarfile.open(archive) as package:
        data = package.extractfile(binary).read()
path = Path(directory) / binary
path.parent.mkdir(parents=True, exist_ok=True)
path.write_bytes(data)
path.chmod(0o755)
PY
# Hosted Macs can provide rustup without a user Cargo bin directory on PATH.
export PATH="$(cd "$bin_dir" && pwd):$PATH"
version=$(cargo +"$RUST_VERSION" tauri --version | tr -d '\r')
echo "$version"
[[ $version == "tauri-cli $TAURI_CLI_VERSION" || $version == "tauri $TAURI_CLI_VERSION" ]]
if [[ -n ${GITHUB_PATH:-} ]]; then
  python -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve())' "$bin_dir" >> "$GITHUB_PATH"
fi

if [[ $target == x86_64-unknown-linux-gnu ]]; then
  # Tauri 2.11.4 otherwise bundles the root-owned AppImage launcher as 0770.
  curl --proto '=https' -fsSL --retry 4 \
    https://github.com/tauri-apps/binary-releases/releases/download/apprun-old/AppRun-x86_64 \
    -o "$work/AppRun"
  echo "f30140a43a0a59e46db21bdefdf749b9e9f2c6946e92afabbacf98b8ae73fb4f  $work/AppRun" | sha256sum -c -
  install -Dm755 "$work/AppRun" "${XDG_CACHE_HOME:-$HOME/.cache}/tauri/AppRun-x86_64"
fi
