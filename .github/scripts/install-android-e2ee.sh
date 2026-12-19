#!/usr/bin/env bash
set -euo pipefail
archive="$RUNNER_TEMP/e2ee-android.tar"
[[ "$EXPECTED_SHA256" =~ ^[0-9a-f]{64}$ ]] || { echo "Missing or invalid Android E2EE digest" >&2; exit 1; }
printf '%s  %s\n' "$EXPECTED_SHA256" "$archive" | sha256sum --check -
destination="$GITHUB_WORKSPACE/mobile/android/app/src/main/jniLibs"
mkdir -p "$destination"
tar -xf "$archive" -C "$destination" {arm64-v8a,armeabi-v7a,x86_64}/libkaede_e2ee_ffi.so
echo "KAEDE_PREBUILT_ANDROID_E2EE=true" >> "$GITHUB_ENV"
