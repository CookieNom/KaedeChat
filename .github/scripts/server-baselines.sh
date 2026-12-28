#!/usr/bin/env bash
# Only published releases establish channel order. Unrelated tags may
# belong to abandoned builds, but the selected tag must still be intact.
set -euo pipefail
ref="refs/tags/$GITHUB_REF_NAME"
test "$(git rev-parse "$ref^{commit}")" = "$GITHUB_SHA"
remote=$(git ls-remote --exit-code --refs origin "$ref")
test "$remote" = "$(git rev-parse "$ref")"$'\t'"$ref"

file="$RUNNER_TEMP/server-baselines"
gh api --paginate --slurp "repos/$GITHUB_REPOSITORY/releases?per_page=100" |
  python3 .github/scripts/server_history.py "$GITHUB_REF_NAME" > "$file"
history=$(sha256sum "$file" | cut -d' ' -f1)
case "$1" in
  record) echo "history=$history" >> "$GITHUB_OUTPUT" ;;
  verify) test "$history" = "${HISTORY:?missing initial release history}" ;;
  *) exit 2 ;;
esac
