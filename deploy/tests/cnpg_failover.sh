#!/usr/bin/env bash
# Run via TestDisposableNodeFailover. Only stop agents created by this run.
set -euo pipefail
umask 077
export PATH="$PWD/.kaede-tools/bin:$PATH" PYTHONPATH="$PWD/deploy/kubernetes" PYTHONDONTWRITEBYTECODE=1
work=$(mktemp -d /tmp/kaede-node.XXXXXXXX)
name="kaede-node-$(openssl rand -hex 6)"
export KUBECONFIG="$work/config"
created=false
imports=()
cleanup() {
    local result=$?
    if $created; then
        if [[ -n ${frozen:-} ]]; then docker unpause "$frozen" || true; fi
        if (( result != 0 )); then
            kubectl -n chat get pods -o wide || true
            kubectl -n chat get events --sort-by=.lastTimestamp | tail -8 || true
        fi
        k3d cluster delete "$name" || { echo "Cleanup failed for $name" >&2; result=1; }
    fi
    for tag in "${imports[@]}"; do
        docker image rm "$tag" >/dev/null || result=1
    done
    rm -rf -- "$work"
    exit "$result"
}
trap cleanup EXIT
cat > "$work/input.json"
manifest="$PWD/.kaede-tools/cnpg-1.31.0.yaml"
pg=$(jq -er '.items[1].spec.imageName' "$work/input.json")
client=$(jq -er '.postgres' deploy/server-images.json)
operator=ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0
# k3d imports tags. Resolve each catalog digest directly, even when the
# upstream tag has moved, and keep the version tag CNPG parses at startup.
stage_image() {
    local pinned=$1 ref=${1%@*} tag id
    [[ "$pinned" =~ @sha256:[0-9a-f]{64}$ ]]
    tag="localhost/$name/${ref##*/}"
    id=$(docker image inspect "$pinned" --format '{{.Id}}')
    docker image tag "$id" "$tag"
    imports+=("$tag")
}
stage_image "$pg"
stage_image "$client"
pg=${imports[0]}
client=${imports[1]}
stage_image "$(jq -er .dragonfly deploy/server-images.json)"
broker=${imports[2]}
backend="localhost/$name/backend:drill"
docker build -q --target runtime -t "$backend" backend
imports+=("$backend")
image=$(python3 -c 'from dev import K3S_IMAGE; print(K3S_IMAGE)')
address=$(python3 -c 'from dev import api_address; print(api_address())')
docker image inspect "$image" "$operator" >/dev/null
digest=$(docker image inspect "$operator" --format '{{json .RepoDigests}}' | jq -er '.[]|select(startswith("ghcr.io/cloudnative-pg/cloudnative-pg@"))|split("@")[1]')
(
    cd deploy
    go run -mod=readonly ./cmd/stage-platform "$work" "$(go env GOMODCACHE)/sigs.k8s.io/gateway-api@v1.4.1" "$manifest" "$digest"
)
k3d cluster create "$name" ${KAEDE_TEST_SUBNET:+--subnet "$KAEDE_TEST_SUBNET"} --agents 3 --image "$image" --no-lb --api-port "$address" \
    --kubeconfig-update-default=false --kubeconfig-switch-context=false \
    --k3s-arg '--disable=traefik,servicelb,metrics-server@server:0' \
    --k3s-arg '--kubelet-arg=feature-gates=KubeletInUserNamespace=true@all'
created=true
k3d kubeconfig get "$name" > "$KUBECONFIG"
test "$(kubectl config current-context)" = "k3d-$name"
server="k3d-$name-server-0"
kubectl wait nodes --all --for=condition=Ready --timeout=120s
for i in 0 1 2; do
    kubectl label node "k3d-$name-agent-$i" kaede.chat/test=database
done
k3d image import --mode direct --cluster "$name" "$operator" "$pg" "$client"
for node in "$server" "k3d-$name-agent-"{0,1,2}; do
    docker exec "$node" crictl inspecti "$operator" >/dev/null
    for tag in "$pg" "$client"; do
        test "$(docker exec "$node" crictl inspecti "$tag" | jq -er '.status.id')" = "$(docker image inspect "$tag" --format '{{.Id}}')"
    done
done
# The pooled writer runs only on the server, outside the failure set.
docker save "$backend" "$broker" | docker exec -i "$server" ctr --namespace k8s.io images import -
kubectl create namespace cnpg-system
sed -e 's/imagePullPolicy: Always/imagePullPolicy: IfNotPresent/g' -e "s/@$digest//g" \
    "$work/platform-cloudnative-pg-ha-1.31.0.yaml" | kubectl apply --server-side -f - >/dev/null
kubectl -n cnpg-system rollout status deployment/cnpg-controller-manager --timeout=150s
test "$(kubectl -n cnpg-system get pods -o json | jq '[.items[]|select(.status.phase=="Running")|.spec.nodeName]|unique|length')" = 2
# Keep DNS independent of the simulated database failures.
kubectl -n kube-system patch deployment coredns --type merge -p "{\"spec\":{\"template\":{\"spec\":{\"nodeSelector\":{\"kubernetes.io/hostname\":\"$server\"}}}}}"
kubectl -n kube-system rollout status deployment/coredns --timeout=120s
kubectl create namespace chat
kubectl -n chat wait --for=create serviceaccount/default --timeout=60s
# k3d's direct importer loads tags, without the upstream manifest-list digests.
jq --arg image "$pg" '.items[1].spec.imageName=$image | .items[1].spec.imagePullPolicy="Never"' "$work/input.json" | kubectl create -f -
db() { kubectl -n chat get cluster.postgresql.cnpg.io kaede-pg -o "jsonpath={.status.$1}"; }
wait_members() {
    for _ in {1..100}; do
        if [[ $(db readyInstances) == 3 && $(db currentPrimary) == "$(db targetPrimary)" ]]; then return; fi
        sleep 3
    done
    return 1
}
wait_members
old=$(db currentPrimary)
node=$(kubectl -n chat get pod "$old" -o jsonpath='{.spec.nodeName}')
[[ "$node" =~ ^k3d-${name}-agent-[012]$ ]]
test "$(kubectl -n chat get pods -l cnpg.io/cluster=kaede-pg -o json | jq '[.items[].spec.nodeName]|unique|length')" = 3
# Only the disposable client Pod sees the application credentials.
{
    printf 'KAEDE_DOMAIN=cold.example.org\nKAEDE_ENVIRONMENT=production\nKAEDE_APP_URL=https://cold.example.org\nKAEDE_EMAIL_BACKEND=disabled\nKAEDE_DRAGONFLY_URL=redis://127.0.0.1:6379/0\n'
    printf 'KAEDE_SECRET_KEY=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_')"
    for key in PROXY_SECRET MEDIA_S3_ACCESS_KEY MEDIA_S3_SECRET_KEY; do
        printf 'KAEDE_%s=%s\n' "$key" "$(openssl rand -hex 32)"
    done
} > "$work/app.env"
kubectl -n chat create secret generic drill-app --from-env-file="$work/app.env"
kubectl -n chat create -f - <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: writer
spec:
  nodeName: $server
  restartPolicy: Never
  enableServiceLinks: false
  automountServiceAccountToken: false
  initContainers:
  - name: broker
    image: $broker
    imagePullPolicy: Never
    restartPolicy: Always
    args: ["--bind=127.0.0.1", "--force_epoll", "--proactor_threads=2", "--maxmemory=512mb", "--dbfilename="]
  - name: migrate
    image: $backend
    imagePullPolicy: Never
    command: [sh, -ec, "python -m alembic upgrade head && kaede bootstrap"]
    envFrom: &settings
    - secretRef: {name: drill-app}
    env: &application
    - &password
      name: PGPASSWORD
      valueFrom:
        secretKeyRef: {name: kaede-pg-owner, key: password}
    - {name: KAEDE_DATABASE_URL, value: "postgresql+asyncpg://kaede:\$(PGPASSWORD)@kaede-pg-rw/kaede"}
  containers:
  - name: writer
    image: $client
    imagePullPolicy: Never
    command: [sleep, "1800"]
    env:
    - {name: PGHOST, value: kaede-pg-rw}
    - {name: PGUSER, value: kaede}
    - {name: PGDATABASE, value: kaede}
    - {name: PGCONNECT_TIMEOUT, value: "2"}
    - *password
  - name: backend
    image: $backend
    imagePullPolicy: Never
    command: [sleep, "1800"]
    envFrom: *settings
    env: *application
  - name: api
    image: $backend
    imagePullPolicy: Never
    command: [uvicorn, app.main:app, --port, "8000", --no-access-log]
    envFrom: *settings
    env: *application
  - name: gateway
    image: $backend
    imagePullPolicy: Never
    command: [uvicorn, app.gateway:app, --port, "8001", --no-access-log]
    envFrom: *settings
    env: *application
YAML
kubectl -n chat wait pod/writer --for=condition=Ready --timeout=180s
chat_check() {
    kubectl -n chat exec -i writer -c backend -- python - cnpg "$1" < deploy/internal/backup/testdata/cold_restart.py
}
chat_check before
sql() { kubectl -n chat exec writer -c writer -- timeout 10 psql -XAtqw -v ON_ERROR_STOP=1 -c "$1"; }
sql 'CREATE TABLE drill(id int PRIMARY KEY)'
quorum_ready() {
    local uid
    uid=$(kubectl get namespace kube-system -o jsonpath='{.metadata.uid}')
    ( cd deploy && KAEDE_TEST_QUORUM_CLUSTER="$name" KAEDE_TEST_QUORUM_UID="$uid" \
        go test -timeout=3m -count=1 -run '^TestDisposableQuorumReadiness$' ./internal/kubernetes )
}
quorum_ready
# Keep the same backend pool across both failures. Require fresh acknowledgements
# from the elected PostgreSQL Pod, even if old replies arrive after a stop.
kubectl -n chat exec -i writer -c backend -- python - < deploy/tests/cnpg_writer.py > "$work/acks" &
probe=$!
wait_writes() {
    local primary=$1 address
    address=$(kubectl -n chat get pod "$primary" -o jsonpath='{.status.podIP}')
    test -n "$address"
    for _ in {1..60}; do
        kill -0 "$probe"
        if awk -v ip="$address" -v start="$before" 'NR > start && $2 == ip {n++} END {exit n < 10}' "$work/acks"; then return; fi
        sleep 1
    done
    echo "Backend pool did not resume on $primary" >&2
    return 1
}
before=0
wait_writes "$old"
begin_outage() {
    local bytes
    bytes=$(sql "SELECT pg_database_size(current_database())")
    pre_failure=$(wc -l < "$work/acks")
    echo "CNPG drill: 3 k3d database workers, 5 writers, $bytes database bytes, $pre_failure confirmed writes before failure"
    outage=$SECONDS
}
echo "Stopping primary worker $node ($old)"
begin_outage
docker stop --timeout 1 "$node"
before=$(wc -l < "$work/acks")
for _ in {1..150}; do
    new=$(db currentPrimary)
    if [[ -n "$new" && "$new" != "$old" ]]; then break; fi
    sleep 2
done
[[ -n "$new" && "$new" != "$old" ]]
echo "Primary changed to $new after $((SECONDS-outage)) seconds"
wait_writes "$new"
echo "Backend pool writing on $new after $((SECONDS-outage)) seconds"
check_chat_recovery() {
    chat_check "$1"
    echo "$1: gateway delivery and message history verified $((SECONDS-outage)) seconds after fault injection"
}
check_chat_recovery promoted
verify_writes() {
    # Snapshot only complete lines while the writer is still appending.
    local count
    count=$(wc -l < "$work/acks")
    test "$count" -gt "$pre_failure"
    head -n "$count" "$work/acks" | cut -d' ' -f1 > "$work/confirmed"
    sql "SELECT id FROM drill ORDER BY id" > "$work/rows"
    grep -Fxvf "$work/rows" "$work/confirmed" > "$work/missing" || test "$?" = 1
    echo "Missing $(wc -l < "$work/missing") of $count acknowledged writes ($pre_failure acknowledged before fault injection)"
    test ! -s "$work/missing"
}
verify_writes
docker start "$node"
wait_members
test "$(db currentPrimary)" = "$new"
test "$(kubectl -n chat exec "$old" -c postgres -- psql -XAtw -U postgres -d kaede -c 'SELECT pg_is_in_recovery()')" = t
quorum_ready
echo "All three members ready and old primary rejoined as a standby"

# Keep a controller online while the current primary and one standby are
# absent. Require the controller's explicit refusal, not merely a timeout.
primary_node=$(kubectl -n chat get pod "$new" -o jsonpath='{.spec.nodeName}')
[[ "$primary_node" =~ ^k3d-${name}-agent-[012]$ ]]
controllers=$(kubectl -n cnpg-system get pods -o json)
keep=$(jq -er --arg node "$primary_node" '[.items[]|select(.spec.nodeName!=$node and .status.phase=="Running")][0] | .spec.nodeName' <<< "$controllers")
for i in 0 1 2; do
    peer="k3d-$name-agent-$i"
    if [[ "$peer" != "$primary_node" && "$peer" != "$keep" ]]; then break; fi
done
remaining=$(kubectl -n chat get pods -l cnpg.io/cluster=kaede-pg -o json |
    jq -er --arg a "$primary_node" --arg b "$peer" '.items[]|select(.spec.nodeName!=$a and .spec.nodeName!=$b)|.metadata.name')
mapfile -t active < <(jq -r --arg a "$primary_node" --arg b "$peer" \
    '.items[]|select(.spec.nodeName!=$a and .spec.nodeName!=$b)|.metadata.name' <<< "$controllers")
test "${#active[@]}" -ge 1
echo "Testing quorum with only $remaining available"
since=$(date -u +%FT%TZ)
# Keep the standby IP allocated. Stopping both containers can cause
# Docker to assign the old primary's address to the returning standby.
frozen=$peer
begin_outage
docker pause "$frozen"
docker stop --timeout 1 "$primary_node"
refused=no
for _ in {1..75}; do
    test "$(db currentPrimary)" = "$new"
    for controller in "${active[@]}"; do
        if kubectl -n cnpg-system logs "$controller" --since-time="$since" | grep -F 'Strong consistency check failed. Preventing failover.' >/dev/null; then
            refused=yes
            break 2
        fi
    done
    sleep 2
done
test "$refused" = yes
test "$(kubectl -n chat exec "$remaining" -c postgres -- psql -XAtw -U postgres -d kaede -c 'SELECT pg_is_in_recovery()')" = t
echo "Quorum blocked unsafe promotion"
before=$(wc -l < "$work/acks")
started=$SECONDS
docker unpause "$frozen"
frozen=''
for _ in {1..100}; do
    if [[ $(db currentPrimary) != "$new" ]] && [[ $(sql 'SELECT NOT pg_is_in_recovery()' 2>/dev/null) == t ]]; then break; fi
    sleep 2
done
test "$(db currentPrimary)" != "$new"
wait_writes "$(db currentPrimary)"
echo "Backend pool writing again $((SECONDS-started)) seconds after quorum restoration"
check_chat_recovery restored
kubectl -n chat exec writer -c backend -- touch /tmp/finish
wait "$probe"
test "$(sql 'INSERT INTO drill VALUES (-1) RETURNING id')" = -1
verify_writes
docker start "$primary_node"
wait_members
quorum_ready
echo "Quorum and writes recovered"
