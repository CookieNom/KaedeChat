#!/usr/bin/env bash
# Smoke-test the exact release image without depending on the update mirrors.
set -euo pipefail
scanner=$(docker run -d --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --tmpfs /tmp:rw,noexec,nodev,nosuid,mode=1777,size=512m \
    -v /var/lib/clamav "${1:?expected a local scanner image}")
cleanup() {
    if [[ $? != 0 ]]; then docker logs --tail 40 "$scanner" >&2; fi
    docker rm -fv "$scanner" >/dev/null
}
trap cleanup EXIT

docker exec -i "$scanner" bash -eu <<'CHECK'
test "$(id -u)" = 1000
clamdscan --ping=120:1 >/dev/null 2>&1
# Verify the TCP interface used by Kaede as well as the reload socket.
exec 3<>/dev/tcp/127.0.0.1/3310
printf 'nPING\n' >&3
read -r -t 5 reply <&3
test "$reply" = PONG
printf 'Kaede scanner test' | clamdscan --stream -
status=0
printf '%s' 'X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*' | clamdscan --stream - || status=$?
test "$status" = 1
clamdscan --reload
CHECK
