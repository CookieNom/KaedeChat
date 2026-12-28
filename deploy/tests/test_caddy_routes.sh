#!/bin/sh
# Verify authentication precedes proxying even when the upstream is offline.
set -eu
cd "$(dirname "$0")/.."
docker run --rm --network=none --add-host api:127.0.0.1 \
  -v "$PWD/Caddyfile:/etc/caddy/Caddyfile:ro" \
  -e KAEDE_DOMAIN=ci.localhost \
  -e KAEDE_EDGE_SECRET=synthetic-edge-credential \
  -e KAEDE_PROXY_SECRET=synthetic-proxy-credential \
  --entrypoint /bin/sh caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0 -ec '
    caddy run --config /etc/caddy/Caddyfile >/tmp/log 2>&1 &
    server=$!
    trap "kill $server" EXIT
    for attempt in $(seq 1 50); do
      wget -qO- http://127.0.0.1:2019/config/ >/dev/null 2>&1 && break
      sleep 0.1
    done
    check() {
      expected=$1 host=$2 route=$3
      shift 3
      wget -T 5 -S -O /dev/null --header "Host: $host" "$@" \
        "http://127.0.0.1$route?code=synthetic-query-token" 2>/tmp/result || true
      grep -q "HTTP/1.1 $expected " /tmp/result || {
        echo "Expected HTTP $expected for $host$route"
        exit 1
      }
    }
    check 403 ci.localhost /health/ready
    check 403 media.ci.localhost /files
    check 403 push.ci.localhost /push/v1/notify
    check 502 ci.localhost /health/ready --header "X-Kaede-Edge-Secret: $KAEDE_EDGE_SECRET"
    check 502 push.ci.localhost /push/v1/notify --header "X-Kaede-Edge-Secret: $KAEDE_EDGE_SECRET"
    # Close a response after its headers. The proxy warning can include
    # the outbound URI and headers even though access logs are filtered.
    cat >/tmp/truncate <<"EOF"
#!/bin/sh
while IFS= read -r line && [ "$line" != "$(printf "\r")" ]; do
  echo "$line" >>/tmp/upstream
done
printf "HTTP/1.1 200 OK\r\nContent-Length: 65536\r\nConnection: close\r\n\r\npartial"
EOF
    chmod +x /tmp/truncate
    nc -l -s 127.0.0.1 -p 8000 -e /tmp/truncate &
    for attempt in $(seq 1 50); do
      grep -q ":1F40 .* 0A " /proc/net/tcp && break
      sleep 0.1
    done
    check 200 ci.localhost /api/test --header "X-Kaede-Edge-Secret: $KAEDE_EDGE_SECRET"
    grep -q synthetic-proxy-credential /tmp/upstream
    grep -q "http.log.access" /tmp/log || { echo "Missing access log"; exit 1; }
    if grep -Eq "synthetic-|resp_headers" /tmp/log; then
      echo "Caddy logged a test credential"
      exit 1
    fi
  '
