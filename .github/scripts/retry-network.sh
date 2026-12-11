#!/usr/bin/env bash
# Retry only recognizable transient network failures; preserve the final exit status.
set -euo pipefail

log_file="$(mktemp)"
trap 'rm -f "$log_file"' EXIT
max_attempts="${RETRY_MAX_ATTEMPTS:-5}"
delay="${RETRY_BASE_DELAY_SECONDS:-15}"
max_delay="${RETRY_MAX_DELAY_SECONDS:-120}"
for ((attempt = 1; attempt <= max_attempts; attempt++)); do
  if "$@" 2>&1 | tee "$log_file"; then
    exit 0
  else
    status=${PIPESTATUS[0]}
  fi
  if (( attempt == max_attempts )) || ! grep -Eiq \
    'dns error:|failed to lookup address information|Could not resolve host|Could not resolve hostname|Temporary failure in name resolution|Connection (timed out|reset)|Failed to connect|HTTP[^[:cntrl:]]* (429|502|503|504)|requested URL returned error: (429|502|503|504)|Received status code (429|502|503|504) from server|Gradle threw an error while downloading artifacts from the network' "$log_file"; then
    exit "$status"
  fi
  echo "Dependency download failed; retrying in ${delay} seconds (${attempt}/${max_attempts})." >&2
  sleep "$delay"
  delay=$((delay * 2))
  if (( delay > max_delay )); then
    delay="$max_delay"
  fi
done
