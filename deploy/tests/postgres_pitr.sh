#!/usr/bin/env bash
# Test the planner's timestamp against real WAL without touching a cluster or archive.
set -euo pipefail
images=$1
pg=$(jq -er '."cnpg-postgres"' "$images")
[[ "$pg" =~ @sha256:[0-9a-f]{64}$ ]]
id=$(docker run --rm -d --network none --read-only --tmpfs /tmp:mode=1777,size=512m \
    --entrypoint sleep "$pg" 180)
trap 'docker stop -t 1 "$id" >/dev/null' EXIT
db() {
    docker exec -i -e PGHOST=/tmp -e PGDATABASE=postgres "$id" "$@"
}
db bash -se <<'SOURCE'
mkdir /tmp/archive
initdb -D /tmp/source --no-locale --auth=trust >/dev/null
cat >> /tmp/source/postgresql.conf <<'CONF'
listen_addresses = ''
unix_socket_directories = '/tmp'
archive_mode = on
archive_command = 'cp %p /tmp/archive/%f'
CONF
pg_ctl -D /tmp/source -l /tmp/source.log -w start
psql -X -v ON_ERROR_STOP=1 -c 'CREATE TABLE markers (id int primary key)'
pg_basebackup -D /tmp/base -X stream -c fast
pg_verifybackup /tmp/base
psql -X -v ON_ERROR_STOP=1 -c 'INSERT INTO markers VALUES (1)'
SOURCE
stamp=$(db psql -XAt -c "SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')")
db psql -X -v ON_ERROR_STOP=1 -c 'INSERT INTO markers VALUES (2)' -c 'SELECT pg_switch_wal()'
db pg_ctl -D /tmp/source -m fast -w stop
target=$(.kaede-tools/bin/kaedectl backup plan-pitr --local-images "$images" \
    --namespace rehearsal --object-store readonly --storage-class local-path \
    --size 1Gi --target-time "$stamp" --output json |
    jq -er --arg pg "$pg" 'select(.spec.imageName == $pg) | .spec.bootstrap.recovery.recoveryTarget.targetTime')
db bash -se -- "$target" <<'RECOVER'
for mode in missing complete; do
    dir=/tmp/$mode
    cp -a /tmp/base "$dir"
    touch "$dir/recovery.signal"
    restore=false
    if [[ $mode == complete ]]; then restore='cp /tmp/archive/%f %p'; fi
    cat >> "$dir/postgresql.conf" <<CONF
archive_mode = off
hot_standby = off
restore_command = '$restore'
recovery_target_time = '$1'
recovery_target_action = 'promote'
CONF
    if [[ $mode == missing ]]; then
        if pg_ctl -D "$dir" -l /tmp/missing.log -w start >/dev/null 2>&1; then
            echo 'Recovery unexpectedly succeeded without archived WAL' >&2
            exit 1
        fi
        grep -Fq 'recovery ended before configured recovery target was reached' /tmp/missing.log
        echo 'Missing WAL prevented recovery as expected'
    else
        pg_ctl -D "$dir" -l /tmp/complete.log -w start
        test "$(psql -XAt -c 'SELECT id FROM markers ORDER BY id')" = 1
        test "$(psql -XAt -c 'SELECT pg_is_in_recovery()')" = f
        pg_ctl -D "$dir" -m fast -w stop
        echo 'Recovered the pre-target transaction and excluded the later one'
    fi
done
RECOVER
