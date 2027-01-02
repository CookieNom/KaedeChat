#!/usr/bin/env bash
# Called by TestDisposableBarmanRecovery with a synthetic database and schedule.
set -euo pipefail
umask 077
export PATH="$PWD/.kaede-tools/bin:$PATH" PYTHONPATH="$PWD/deploy/kubernetes" PYTHONDONTWRITEBYTECODE=1
w=$(mktemp -d /tmp/kaede-barman.XXXXXXXX)
name="kaede-barman-$(openssl rand -hex 6)"
export KUBECONFIG="$w/config"
created=false
backend="localhost/$name/backend:drill"
images=()
manifest=.kaede-tools/cnpg-1.31.0.yaml
cleanup() {
    local result=$?
    if $created; then
        k3d cluster delete "$name" || result=1
    fi
    if ((${#images[@]})); then docker image rm "${images[@]}" >/dev/null || result=1; fi
    rm -rf -- "$w"
    exit "$result"
}
trap cleanup EXIT
cat > "$w/input.json"
curl -fsSL --retry 3 --max-time 60 https://github.com/cert-manager/cert-manager/releases/download/v1.22.0/cert-manager.yaml -o "$w/cert.yaml"
curl -fsSL --retry 3 --max-time 60 https://github.com/cloudnative-pg/plugin-barman-cloud/releases/download/v0.16.0/manifest.yaml -o "$w/barman.yaml"
sha256sum -c - <<EOF
31988d40b809e2a07393c3fbcb954601bc262fb50e2c6bfb394f8acf57a348fd  $w/cert.yaml
aee614683892dd4b44ff9f7afaca55254f1c28de17abbaa0552bf2e1228f7155  $w/barman.yaml
8c21ba315125dc9b32f7c7e91dd25afd417b13865d5d4b1fd924b3387a404520  .kaede-tools/cnpg-1.31.0.yaml
EOF

docker build -q --target runtime -t "$backend" backend
images+=("$backend")
if [[ "${KAEDE_TEST_PATCHED_CNPG:-}" == true ]]; then
    controller="localhost/$name/cnpg:1.31.0"
    docker build -q -t "$controller" -f deploy/vendor-fixes/cnpg.Dockerfile deploy/vendor-fixes
    images+=("$controller")
    sed "s|ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0|$controller|g; s/imagePullPolicy: Always/imagePullPolicy: IfNotPresent/g" "$manifest" > "$w/controller.yaml"
    manifest="$w/controller.yaml"
    test "$(grep -Fc "$controller" "$manifest")" = 2
fi
k3d cluster create "$name" ${KAEDE_TEST_SUBNET:+--subnet "$KAEDE_TEST_SUBNET"} \
    --image "$(python3 -c 'from dev import K3S_IMAGE; print(K3S_IMAGE)')" --no-lb \
    --api-port "$(python3 -c 'from dev import api_address; print(api_address())')" \
    --kubeconfig-update-default=false --kubeconfig-switch-context=false \
    --k3s-arg '--disable=traefik,servicelb,metrics-server@server:0' \
    --k3s-arg '--kubelet-arg=feature-gates=KubeletInUserNamespace=true@server:0'
created=true
k3d kubeconfig get "$name" > "$KUBECONFIG"
test "$(kubectl config current-context)" = "k3d-$name"
k() { kubectl --context "k3d-$name" "$@"; }
docker save "${images[@]}" | docker exec -i "k3d-$name-server-0" ctr --namespace k8s.io images import -
k apply --server-side -f "$w/cert.yaml" >/dev/null
k apply --server-side -f "$manifest" >/dev/null
for ns in chat restore archive; do k create namespace "$ns"; done
k -n cert-manager rollout status deployment/cert-manager-webhook --timeout=180s
k -n cnpg-system rollout status deployment/cnpg-controller-manager --timeout=180s
if [[ "${KAEDE_TEST_PATCHED_CNPG:-}" == true ]]; then
    k -n cnpg-system exec deployment/cnpg-controller-manager -- /manager version 2>&1 | grep -F '54fbfc4b2-kaede'
fi
k apply --server-side -f "$w/barman.yaml" >/dev/null
k -n cnpg-system rollout status deployment/barman-cloud --timeout=180s

# Keep the archive in its own namespace, with distinct writer and reader keys.
printf 'GARAGE_DEFAULT_ACCESS_KEY=GK%s\nGARAGE_DEFAULT_SECRET_KEY=%s\nGARAGE_RPC_SECRET=%s\nGARAGE_ADMIN_TOKEN=%s\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > "$w/garage.env"
k -n archive create secret generic fixture --from-env-file="$w/garage.env"
k -n archive create configmap garage --from-file=deploy/garage.toml
k -n archive create service clusterip garage --tcp=3900:3900
k -n archive apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: garage
  labels: {app: garage}
spec:
  automountServiceAccountToken: false
  containers:
  - name: garage
    image: $(jq -er .garage deploy/server-images.json)
    command: [/garage, server, --single-node, --default-bucket]
    envFrom:
    - secretRef: {name: fixture}
    env:
    - {name: GARAGE_DEFAULT_BUCKET, value: backups}
    - {name: GARAGE_RPC_PUBLIC_ADDR, value: 'garage:3901'}
    volumeMounts:
    - {name: config, mountPath: /etc/garage.toml, subPath: garage.toml}
    - {name: storage, mountPath: /var/lib/garage}
  volumes:
  - name: config
    configMap: {name: garage}
  - name: storage
    emptyDir: {}
EOF
head -2 "$w/garage.env" >"$w/s3.env"
echo 'region=kaede' >> "$w/s3.env"
k -n chat create secret generic s3 --from-env-file="$w/s3.env"
cat >"$w/store.yaml" <<'EOF'
apiVersion: barmancloud.cnpg.io/v1
kind: ObjectStore
metadata: {name: offsite}
spec:
  configuration:
    destinationPath: s3://backups/wal
    endpointURL: http://garage.archive.svc.cluster.local:3900
    s3Credentials:
      accessKeyId: {name: s3, key: GARAGE_DEFAULT_ACCESS_KEY}
      secretAccessKey: {name: s3, key: GARAGE_DEFAULT_SECRET_KEY}
      region: {name: s3, key: region}
EOF
k -n chat apply -f "$w/store.yaml"
k -n archive wait --for=condition=Ready pod/garage --timeout=120s
garage() { k -n archive exec garage -- /garage "$@"; }
for _ in {1..60}; do
    if garage bucket info backups >/dev/null 2>&1; then break; fi
    sleep 1
done
garage key create restore-reader > "$w/reader"
awk '/^Key ID:/{print "GARAGE_DEFAULT_ACCESS_KEY="$NF} /^Secret key:/{print "GARAGE_DEFAULT_SECRET_KEY="$NF}' "$w/reader" > "$w/reader.env"
test "$(wc -l < "$w/reader.env")" -eq 2
garage bucket allow backups --read --key restore-reader >/dev/null
echo 'region=kaede' >> "$w/reader.env"
k -n restore create secret generic s3 --from-env-file="$w/reader.env"
k -n restore apply -f "$w/store.yaml"

# Keep the application keys separate from the archive. Only the source can
# write media. The recovery probe has no code path that creates an identity.
garage bucket create kaede-attachments >/dev/null
{
    printf 'KAEDE_ENVIRONMENT=production\nKAEDE_DOMAIN=pitr.example.org\nKAEDE_APP_URL=https://pitr.example.org\n'
    printf 'KAEDE_EMAIL_BACKEND=disabled\nKAEDE_DRAGONFLY_URL=redis://127.0.0.1:6379/0\n'
    printf 'KAEDE_MEDIA_S3_ENDPOINT=http://garage.archive.svc.cluster.local:3900\n'
    printf 'KAEDE_SECRET_KEY=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_')"
    printf 'KAEDE_PROXY_SECRET=%s\n' "$(openssl rand -hex 32)"
} > "$w/app.env"
app_probe() {
    local ns=$1 db=$2 owner=$3
    local access=(--read)
    if [[ $ns == chat ]]; then access+=(--write); fi
    garage key create "media-$ns" > "$w/media"
    garage bucket allow kaede-attachments "${access[@]}" --key "media-$ns" >/dev/null
    awk '/^Key ID:/{print "KAEDE_MEDIA_S3_ACCESS_KEY="$NF} /^Secret key:/{print "KAEDE_MEDIA_S3_SECRET_KEY="$NF}' "$w/media" > "$w/media.env"
    k -n "$ns" create secret generic probe --from-env-file="$w/app.env" --from-env-file="$w/media.env" >/dev/null
    k -n "$ns" create -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata: {name: probe}
spec:
  automountServiceAccountToken: false
  enableServiceLinks: false
  restartPolicy: Never
  containers:
  - name: backend
    image: $backend
    imagePullPolicy: Never
    command: [sleep, "600"]
    envFrom:
    - secretRef: {name: probe}
    env:
    - name: PGPASSWORD
      valueFrom:
        secretKeyRef: {name: $owner, key: password}
    - {name: KAEDE_DATABASE_URL, value: "postgresql+asyncpg://kaede:\$(PGPASSWORD)@$db-rw/kaede"}
EOF
    k -n "$ns" wait pod/probe --for=condition=Ready --timeout=120s
    if [[ $ns == chat ]]; then
        k -n chat exec probe -- python -m alembic upgrade head
    fi
    k -n "$ns" exec -i probe -- python - "$ns" < deploy/internal/backup/testdata/pitr.py > "$w/$ns.digest"
    grep -Eq '^[0-9a-f]{64}$' "$w/$ns.digest"
    k -n "$ns" delete pod probe --grace-period=1 --wait=true
}

k create -f "$w/input.json"
verify_operator_tls() {
    local settings
    settings=$(k -n "$1" exec "$2" -c postgres -- psql -XAt -v ON_ERROR_STOP=1 -d kaede \
        -c "SELECT current_setting('ssl'), current_setting('ssl_cert_file'), current_setting('ssl_key_file')")
    if [[ "$settings" != 'on|/controller/certificates/server.crt|/controller/certificates/server.key' ]]; then
        echo "Expected operator-managed PostgreSQL TLS in $1/$2" >&2
        return 1
    fi
    echo "Verified operator-managed PostgreSQL TLS in $1/$2"
}
k -n chat wait --for=condition=Ready cluster.postgresql.cnpg.io/kaede-pg --timeout=300s
verify_operator_tls chat kaede-pg-1
sql() { k -n chat exec kaede-pg-1 -c postgres -- psql -XAt -v ON_ERROR_STOP=1 -d kaede "$@"; }
sql -c 'CREATE TABLE pitr_markers(id int PRIMARY KEY)' -c 'SELECT pg_switch_wal()'
k -n chat wait --for=jsonpath='{.status.phase}'=completed backups.postgresql.cnpg.io \
    -l cnpg.io/scheduled-backup=kaede-pg-nightly --timeout=300s
k -n chat wait --for=condition=ContinuousArchiving cluster.postgresql.cnpg.io/kaede-pg --timeout=120s
uid=$(k get namespace kube-system -o jsonpath='{.metadata.uid}')
( cd deploy && KAEDE_TEST_ARCHIVE_CLUSTER="$name" KAEDE_TEST_ARCHIVE_UID="$uid" \
    go test -count=1 -timeout=2m -run '^TestDisposableArchiveStatus$' ./internal/kubernetes )

# Both commits must be newer than the base backup, in archived WAL.
app_probe chat kaede-pg kaede-pg-owner
sql -c 'INSERT INTO pitr_markers VALUES (1)'
stamp=$(sql -c "SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')")
sql -c "UPDATE pitr_markers SET id = 2 WHERE id = 1;
    UPDATE messages SET content='after target' WHERE id=208;
    DELETE FROM search_index_outbox WHERE message_id=208;
    DELETE FROM attachments WHERE id=201"
wal=$(sql -c 'SELECT pg_walfile_name(pg_current_wal_insert_lsn())')
sql -c 'SELECT pg_switch_wal()'
[[ "$wal" =~ ^[0-9A-F]{24}$ ]]
for _ in {1..60}; do
    archived=$(sql -c 'SELECT last_archived_wal FROM pg_stat_archiver')
    if [[ "$archived" == "$wal" || "$archived" > "$wal" ]]; then break; fi
    sleep 2
done
[[ "$archived" == "$wal" || "$archived" > "$wal" ]]
test "$(sql -c 'SELECT array_agg(id ORDER BY id) FROM pitr_markers')" = '{2}'
test "$(sql -c 'SELECT count(*) FROM attachments')" = 0
test "$(sql -c 'SELECT count(*) FROM search_index_outbox')" = 0
test "$(sql -c 'SELECT content FROM messages WHERE id=208')" = 'after target'

# Prove the archive is sufficient after losing the original database and disk.
volume=$(k -n chat get pvc kaede-pg-1 -o jsonpath='{.spec.volumeName}')
test -n "$volume"
k delete namespace chat --timeout=180s
k wait --for=delete "pv/$volume" --timeout=120s
echo "Source database namespace and persistent volume removed"

jq '. + {backend:"local",frontend:"local"}' deploy/server-images.json > "$w/pins"
kaedectl backup plan-pitr --local-images "$w/pins" --namespace restore --object-store offsite \
    --storage-class local-path --size 2Gi --target-time "$stamp" --output json > "$w/recovery.json"
start=$SECONDS
k create -f "$w/recovery.json"
k -n restore wait --for=condition=Ready cluster.postgresql.cnpg.io/kaede-recovery --timeout=300s
echo "Recovery ready after $((SECONDS-start)) seconds"
verify_operator_tls restore kaede-recovery-1
recovered=$(k -n restore exec kaede-recovery-1 -c postgres -- psql -XAt -d kaede \
    -c 'SELECT array_agg(id ORDER BY id),pg_is_in_recovery() FROM pitr_markers')
test "$recovered" = '{1}|f'
app_probe restore kaede-recovery kaede-recovery-app
cmp "$w/chat.digest" "$w/restore.digest"
echo "Recovered the same signing identity, message, attachment bytes and pending search job"
k -n restore exec kaede-recovery-1 -c postgres -- pg_amcheck --database=kaede --install-missing
echo "Barman restored exactly the pre-target transaction using read-only credentials"
