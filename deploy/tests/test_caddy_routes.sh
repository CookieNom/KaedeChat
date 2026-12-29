#!/bin/sh
# Exercise the internal Caddy routes with network-isolated HTTP fixtures.
set -eu
cd "$(dirname "$0")/.."
docker run --rm --network=none --add-host api:127.0.0.1 --add-host garage:127.0.0.1 \
  -v "$PWD/Caddyfile:/etc/caddy/Caddyfile:ro" \
  -e KAEDE_DOMAIN=ci.localhost \
  -e KAEDE_EDGE_SECRET=synthetic-edge-credential \
  -e KAEDE_PROXY_SECRET=synthetic-proxy-credential \
  --entrypoint /bin/sh caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0 -ec '
    mkdir -p /srv/frontend/current
    echo "healthy SPA" >/srv/frontend/current/index.html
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
    check 200 ci.localhost / --header "X-Kaede-Edge-Secret: $KAEDE_EDGE_SECRET"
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
    check 200 ci.localhost /api/test --header "X-Kaede-Edge-Secret: $KAEDE_EDGE_SECRET" \
      --header "X-Kaede-Media-Gate-Secret: synthetic-client-header" \
      --header "X-Kaede-Media-Path: /wrong"
    if grep -qi "^X-Kaede-Media-" /tmp/upstream; then
      echo "Client media headers reached the regular API"
      exit 1
    fi
    grep -q synthetic-proxy-credential /tmp/upstream
    # Check both sides of a signed media read, then revoke the same URL.
    cat >/tmp/api <<"EOF"
#!/bin/sh
while IFS= read -r line && [ "$line" != "$(printf "\r")" ]; do
  echo "$line" >>/tmp/authorization
done
if [ -e /tmp/revoked ]; then
  printf "HTTP/1.1 404 Not Found\r\n"
else
  printf "HTTP/1.1 204 No Content\r\n"
fi
printf "Content-Length: 0\r\nConnection: close\r\n\r\n"
EOF
    cat >/tmp/garage <<"EOF"
#!/bin/sh
while IFS= read -r line && [ "$line" != "$(printf "\r")" ]; do
  echo "$line" >>/tmp/storage
  case "$line" in PUT\ *) upload=yes ;; esac
done
if [ "$upload" = yes ]; then
  dd bs=1 count=4 of=/tmp/upload 2>/dev/null
fi
printf "HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
EOF
    chmod +x /tmp/api /tmp/garage
    nc -lk -s 127.0.0.1 -p 8000 -e /tmp/api &
    nc -lk -s 127.0.0.1 -p 3900 -e /tmp/garage &
    for attempt in $(seq 1 50); do
      grep -q ":1F40 .* 0A " /proc/net/tcp && grep -q ":0F3C .* 0A " /proc/net/tcp && break
      sleep 0.1
    done
    media() {
      check "$1" media.ci.localhost "$2" --header "X-Kaede-Edge-Secret: $KAEDE_EDGE_SECRET" \
        --header "X-Kaede-Media-Gate-Secret: synthetic-client-header" \
        --header "X-Kaede-Proxy-Secret: synthetic-client-header" \
        --header "X-Kaede-Media-Path: /wrong" --header "Cookie: synthetic-cookie" \
        --header "Authorization: Bearer synthetic-authorization"
    }
    media 404 /bucket/evidence/private
    test ! -f /tmp/authorization
    test ! -f /tmp/storage
    media 200 /bucket/file
    grep -qi "Access-Control-Allow-Origin: [*]" /tmp/result
    grep -qi "Cache-Control: private, no-store" /tmp/result
    grep -q "^GET /api/v1/safety/media-access HTTP/" /tmp/authorization
    grep -qi "^X-Kaede-Media-Path: /bucket/file" /tmp/authorization
    grep -qi "^X-Kaede-Media-Gate-Secret: $KAEDE_PROXY_SECRET" /tmp/authorization
    if grep -Eqi "synthetic-(query|cookie|authorization|edge|client)|/wrong" /tmp/authorization; then
      echo "Unexpected credentials or path on media check"
      exit 1
    fi
    grep -q "^GET /bucket/file?code=synthetic-query-token HTTP/" /tmp/storage
    if grep -Eqi "^(X-Kaede-|Cookie:)" /tmp/storage; then
      echo "Internal headers or cookies reached object storage"
      exit 1
    fi
    touch /tmp/revoked
    media 404 /bucket/file
    test "$(grep -c "^GET " /tmp/authorization)" = 2
    test "$(grep -c "^GET " /tmp/storage)" = 1
    # Browser upload preflight terminates at Caddy. A signed PUT goes to
    # storage unchanged and never uses the read authorization endpoint.
    # Keep the client write side open until the server closes the response.
    mkfifo /tmp/request
    exec 3<>/tmp/request
    upload() {
      printf "%s /bucket/staging?code=synthetic-upload HTTP/1.1\r\nHost: media.ci.localhost\r\nX-Kaede-Edge-Secret: %s\r\nOrigin: https://ci.localhost\r\nConnection: close\r\nContent-Length: %s\r\n\r\n%s" \
        "$1" "$KAEDE_EDGE_SECRET" "${#2}" "$2" >&3
      nc -w 1 127.0.0.1 80 <&3 >/tmp/result
      grep -qi "Access-Control-Allow-Origin: [*]" /tmp/result
    }
    upload OPTIONS ""
    grep -q "^HTTP/1.1 204 " /tmp/result
    upload PUT data
    grep -q "^HTTP/1.1 200 " /tmp/result
    grep -q "^PUT /bucket/staging?code=synthetic-upload HTTP/" /tmp/storage
    test "$(cat /tmp/upload)" = data
    test "$(grep -c " HTTP/" /tmp/storage)" = 2
    test "$(grep -c " HTTP/" /tmp/authorization)" = 2
    grep -q "http.log.access" /tmp/log || { echo "Missing access log"; exit 1; }
    if grep -Eq "synthetic-|resp_headers" /tmp/log; then
      echo "Caddy logged a test credential"
      exit 1
    fi
  '
