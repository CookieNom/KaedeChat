#!/usr/bin/env bash
# Use only fixtures so a broken exclusion never sends real credentials to Docker.
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

git -C "$tmp" init -q
cp .gitignore "$tmp/"
for context in . backend frontend desktop deploy/clamav deploy/vendor-fixes official-bots/jellyfin; do
    src=$(mktemp -d "$tmp/context.XXXXXXXX")
    out=$(mktemp -d "$tmp/export.XXXXXXXX")
    base=.
    if [[ $context == official-bots/jellyfin ]]; then
        # Dockerfile-specific ignores replace the repository's defaults.
        cp "$context/Dockerfile.dockerignore" "$src/"
        base=sdk/python/kaede_bot
    else
        cp "$context/.dockerignore" "$src/"
    fi
    for location in "$base" "$base/ops/site"; do
        mkdir -p "$src/$location/.kaede/revisions/sample/secrets"
        touch "$src/$location"/{kaede.yaml,kaede.schema.json,.kaede/revisions/sample/secrets/key,control}
        for item in kaede.yaml kaede.schema.json .kaede/revisions/sample/secrets/key; do
            git -C "$src" check-ignore -q "$location/$item"
        done
    done
    printf 'FROM scratch\nCOPY . /\n' > "$src/Dockerfile"
    docker build -q --network none --output "type=local,dest=$out" "$src" >/dev/null
    for location in "$base" "$base/ops/site"; do
        test -f "$out/$location/control"
        for item in kaede.yaml kaede.schema.json .kaede; do
            if [[ -e "$out/$location/$item" ]]; then
                echo "$context includes $location/$item in the build" >&2
                exit 1
            fi
        done
    done
done
