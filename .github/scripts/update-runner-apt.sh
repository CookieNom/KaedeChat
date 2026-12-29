#!/usr/bin/env bash
set -euo pipefail

# Hosted runners include this unrelated feed; its 403s block Ubuntu package installs.
# Keep Ubuntu and LLVM sources, and their signature verification, intact.
rm -f /etc/apt/sources.list.d/microsoft-prod.list /etc/apt/sources.list.d/microsoft-prod.sources
apt-get update

# Bound slow mirror downloads without ever interrupting dpkg. Only the
# backend jobs pass packages. Other callers just refresh the index.
if (( $# )); then
  install=(apt-get install --no-install-recommends -y)
  if timeout 120s "${install[@]}" --download-only "$@"; then
    "${install[@]}" --no-download "$@"
  else
    status=$?
    [[ $status == 124 ]] || exit "$status"
    echo "Ubuntu download timed out. Retrying from the main archive." >&2
    for file in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.{list,sources}; do
      if [[ -f "$file" ]] && grep -Fq "azure.archive.ubuntu.com/" "$file"; then
        sources=$(sed -E 's|https?://azure\.archive\.ubuntu\.com/|https://archive.ubuntu.com/|g' "$file")
        printf '%s\n' "$sources" > "$file"
      fi
    done
    apt-get update
    "${install[@]}" "$@"
  fi
fi
