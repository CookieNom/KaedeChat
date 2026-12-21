# Infrastructure modernization plan

**Proposed design, revised 2026-12-21.** This plan describes future work.
The [operator guide](operator.md) covers the running system. The original
research dates from 2026-10-27. Treat version numbers as candidates until
the release tests pass.

**Ship all single-region capabilities in one release.** A self-hoster can
run `kaedectl init` and `kaedectl deploy` on a Docker host. A production
operator can bring a cluster or have Kaede provision one. Developers keep
`make dev` and Tilt. [Multi-region operation](#13-multi-region-production-future)
is a future extension of Production.

- Ship Community, Development and Production together. Production supports
  one node and high availability (HA) within a region.
- Give `kaede_deploy` sole responsibility for application releases. Reuse
  the Python renderer and the upgrade safeguards in `manage.py`. Limit
  Pulumi to two optional projects for provisioning and cluster services.
- Give Compose one plaintext `.env` with mode `0600`. Generate secrets at
  setup, pass each service only its own values and encrypt backups.
- Publish signed, instance-independent images and a Python `kaedectl`.
  Use the same configuration rules, release metadata and recovery procedures
  across installations.
- Support optional services in the first release. Install them only when
  selected, and reuse suitable services on existing clusters.
- Require successful upgrade, recovery and migration drills before release.
  The [release criteria](#12-single-region-release) apply to the whole system.

[Profiles](#2-profiles-and-ownership) · [Worker pools](#worker-pools-and-scanners) ·
[Providers](#3-infrastructure-providers) ·
[Platform](#4-provisioning-and-kubernetes-platform) · [Rollouts](#5-shared-deployment-engine) ·
[Existing instances](#migrating-existing-instances) ·
[Compose](#6-community-with-docker-compose) · [Tilt](#7-development-and-tilt) ·
[Images](#8-release-images-and-distribution) · [Networking](#9-single-region-networking) ·
[Recovery](#10-data-availability-and-recovery) · [Installer](#11-installer-and-updates)

## 1. Current state

Production already runs on Kubernetes. Commit `d837614` removed the old
Compose deployment. The current tools use Python and kubectl, with host
nginx and Certbot outside the cluster.

| Area | Existing behavior to account for |
|---|---|
| Manifests | [stack.py](../deploy/kubernetes/stack.py) renders a Kubernetes `List` for production and Tilt. [Third-party images](../deploy/kubernetes/stack.py#L23-L34) use tags. |
| Configuration | [Role mapping](../deploy/kubernetes/stack.py#L179-L197) combines [key lists](../deploy/kubernetes/environment-keys.json), aliases and derived values. Preflight receives the entire environment. |
| Background work | One [worker Deployment](../deploy/kubernetes/stack.py#L425-L458) serves a shared Taskiq stream. Each process also starts a [video poller](../backend/app/tasks.py#L273-L278) when encoding is enabled. ClamAV already runs separately. |
| Edge and voice | [Caddy](../deploy/Caddyfile) trusts a header from [host nginx](../deploy/nginx/kaede.conf.example). The renderer [rewrites routes and builds loopback bridges](../deploy/kubernetes/stack.py#L494-L553). [LiveKit](../deploy/kubernetes/stack.py#L591-L643) uses host networking and host TURN certificates. |
| Storage | PostgreSQL runs in a `postgres:16.14-alpine` StatefulSet. All claims share a class and size, typically on one node with `local-path`. [Backups are manual](operator.md#backup-and-restore-boundary). |
| Images | [manage.py](../deploy/kubernetes/manage.py#L153-L202) builds, imports into K3s or pushes to a registry. Image tags include a digest of the environment. The [frontend build](../frontend/Dockerfile#L41-L62) embeds media origins, addressing, bucket, landing and legal settings. |
| Setup | [setup.sh](../setup.sh) needs a terminal and a ready cluster. It writes `.env`, `.kaede-kubernetes.json` and optional nginx configuration. It [preserves unrecognized settings](../setup.sh#L1509-L1527) and removes selected credentials for disabled features. |
| Updates | [auto-update.sh](../deploy/auto-update.sh) checks a clean Git branch and can rebuild from source. A systemd user timer also supports [notification-only checks](operator.md#scheduling-and-notices). |
| CI and development | [CI](../.github/workflows/ci.yml) uses disposable k3d clusters. The [Tiltfile](../Tiltfile) calls [dev.py](../deploy/kubernetes/dev.py) for local builds, imports, live updates and an optional federation pair. [check.py](../deploy/kubernetes/check.py) uses the same renderer. |

[Current deployments](../deploy/kubernetes/manage.py#L241-L450) verify the
cluster UID, classify migrations, require maintenance for infrastructure
changes, run ordered jobs and roll back compatible application failures.
Keep these guarantees while extracting the shared engine.

Two constraints apply even to a one-node install. Dragonfly holds Taskiq
streams, access grants, gateway sessions and [worker-ID leases](../backend/app/core/snowflake.py).
Also, the database contains a federation identity protected by
`KAEDE_SECRET_KEY`. A restored copy must stay isolated from public peers
while the original can still act for that identity.

## 2. Profiles and ownership

| | Community | Development | Production |
|---|---|---|---|
| Purpose | Self-hosting on one server | Local development and federation tests | Single-region service on one or several nodes |
| Runtime | Docker Compose | K3s in k3d with Tilt | Kubernetes, managed K3s or an existing cluster |
| Workers | One combined pool | Combined by default, split for testing | Configurable pools with independent placement and scaling |
| Images | Signed releases by digest | Local builds with hot reload | Signed releases by digest |
| PostgreSQL | Official PostgreSQL container | One CloudNativePG instance | CloudNativePG (CNPG), one instance or three for HA |
| Objects | Garage or external S3 | Fixture Garage | Garage or external S3 |
| Edge | Caddy with automatic HTTPS | Loopback Caddy NodePort | Managed gateway and internal Caddy, or a validated existing edge |
| Secrets | One local `.env` | Disposable fixtures | Per-role Kubernetes Secrets, optionally synced by Infisical |
| Recovery | Scheduled encrypted archives | Disposable data or explicit export | Encrypted recovery sets, continuous WAL archiving and point-in-time recovery |
| Entry point | `kaedectl` | `make dev`, Tilt | `kaedectl` |

```mermaid
flowchart TB
  CLI[kaedectl] --> APP[kaede_deploy release engine]
  CLI -. optional .-> PROV[Pulumi provisioning]
  PROV -->|inventory or managed cluster| PLAT[Pulumi cluster platform]
  CLI -. optional .-> PLAT
  EXIST[Existing Kubernetes] --> CHECK[Capability checks]
  PLAT --> CHECK
  CHECK --> APP
  APP --> DC[Docker Compose]
  APP --> R[Shared Kubernetes renderer]
  R --> K[kubectl server-side apply]
  T[Tilt and CI] --> R
```

**Each resource has one owner.** Provisioning creates hosts, networks or
managed clusters. The platform installs cluster-wide operators, controllers,
storage drivers and selected shared services. `kaede_deploy` manages the
instance namespace, application resources, CNPG `Cluster` and backup
declarations, routes, jobs, application credentials and release history.
Controllers reconcile the children of those declarations. When Infisical
sync is enabled, its operator alone writes the corresponding Secrets.

Compose, Tilt and application operations on a prepared cluster work without
a Pulumi installation, state backend or cloud account. A platform change gets
its own explicit preview and approval. An application upgrade cannot change
the CNI, recreate nodes or destroy provider resources.

### Shared configuration

Use [Settings and StorageSettings](../backend/app/core/settings.py#L100-L265)
as the source for application fields. Export versioned field metadata at
build time so the installer need not import the backend or its dependencies.
Keep infrastructure inputs and deployment-only fields separate.

- A typed service catalog describes each image, command, port, health check,
  mount, writer status and environment mapping. Record the input key,
  destination name, derivation and sensitivity for each role. Generate
  `environment-keys.json` during the transition.
- For example, only the gateway's own `KAEDE_GATEWAY_SECRET_KEY` becomes
  `KAEDE_SECRET_KEY` inside that container. Derive the API's VoIP availability
  flag without sending it the worker's APNs key. The scheduler receives the
  broker URL and log level. Preserve [the existing isolation tests](../deploy/tests/test_kubernetes.py#L303-L319).
- CI rejects unmapped settings and compares actual role environments, mounts,
  commands, health checks and images on both runtimes with synthetic inputs.
  Keep the Compose topology hand-written and generate Kubernetes objects.
- Share signed `release.json` metadata and Caddy application routes. Keep TLS,
  trusted proxies, network policy, RBAC, storage and scheduling specific to
  the runtime.

### Worker pools and scanners

Ship configurable worker pools in the first single-region release. A **role**
defines the work a process can do. A **pool** groups roles into one Kubernetes
Deployment using the shared backend image. Operators name the pools and can
move any role into its own pool without rebuilding the image.

Default to one combined pool on small installations. Preserve the current
layout when [adopting existing instances](#migrating-existing-instances).
For new multi-node installations, recommend separate media and video pools
so encoding jobs cannot occupy the workers handling chat. Offer a dedicated
PhotoDNA service when matching is enabled. Keep one scheduler per instance
across all layouts.

#### Worker roles

Map each [Taskiq task](../backend/app/tasks.py) to one role in the service
catalog. The table also includes work that currently runs inside another
task or in a background loop.

| Role | Responsibility |
|---|---|
| `chat` | Profiles, presence updates, mentions, polls, message projections, threads, scheduled events and announcements |
| `maintenance` | Account cleanup, moderation expiry, cache warming, database partitions and general retention |
| `federation` | Peer delivery, outbox retries, history and guild sync, profile refresh and playback notifications |
| `bots` | Bot interaction dispatch, expiry, lease recovery and tracker dispatch |
| `voice` | Room cleanup, replication and stage lifecycle |
| `push` | Mobile notification fanout, relay outbox and enabled provider delivery |
| `email` | Email outbox and retries |
| `search` | Index updates, backfill and reconciliation with Meilisearch |
| `media` | Uploads, scan coordination, video posters, retries, blob deduplication and backfill, object and cache cleanup |
| `image` | Image renditions, thumbnails and sticker transformations |
| `animation` | Deferred multi-frame image processing |
| `background-removal` | Optional ONNX sticker processing with the rembg model |
| `video` | FFmpeg playback encoding from the PostgreSQL queue |
| `safety` | Evidence retries, confirmed removals and evidence retention |

Keep [RTC webhooks, voice coordination and extension callbacks](../backend/app/main.py#L142-L157)
in the API and [presence cleanup](../backend/app/gateway.py#L890-L894) in the
gateway. Assigning the `voice` role only moves its queued tasks.

#### Example Production configuration

This proposed `kaede.yaml` excerpt assumes all optional roles are enabled.
To combine encoding with other media work, add `video` to `media.roles` and
remove the `encoders` pool. Scanner placement is independent.

```yaml
workers:
  general:
    roles: [chat, maintenance, bots, voice, email, search]
    replicas: 2
  media:
    roles: [media, image, animation, background-removal]
    replicas: 2
  encoders:
    roles: [video]
    replicas: 2
  federation:
    roles: [federation]
    replicas: 2
  notifications:
    roles: [push]
    replicas: 1
  safety:
    roles: [safety]
    replicas: 1

scanners:
  clamav:
    replicas: 1
  photodna:
    mode: dedicated
    replicas: 1
```

- With no `workers` override, assign every enabled role to one pool. For
  explicit layouts, reject unknown roles, duplicate or missing assignments,
  empty pools and replica counts below one. Show the resolved assignments
  in `kaedectl plan`. Flag new roles during upgrades.
- Configure replicas, process concurrency, CPU, memory, temporary storage
  requests and limits, node selectors and tolerations per pool. Verify node
  capacity and required mounts, including model access on every eligible
  node. Size scratch space per [concurrent encode](operator.md#video-playback-copies).
- Derive startup checks, Secrets, mounts and NetworkPolicies from the union
  of a pool's roles. Show the access added by grouping roles. Isolate roles
  that must not share credentials. On relay hosts, mount provider keys only
  in the container running `push`.

#### Routing and media processing

- Give each Taskiq role a stable Dragonfly stream with a single consumer
  group. A pool consumes its assigned streams. Route direct sends, retries,
  sweeps and scheduled work through the same catalog. The [broker](../backend/app/core/task_worker.py)
  deletes acknowledged entries, so independent groups cannot safely share
  one stream. Preserve pending work on cancellation and reclaim it on restart.
- Only processes assigned `video` poll the [PostgreSQL queue](../backend/app/media/video_queue.py).
  Keep `KAEDE_MEDIA_VIDEO_ENCODE_SLOTS` consistent across producers and
  consumers as the instance-wide cap. Zero also disables enqueueing. Preserve
  claim expiry, stale-result checks and completion notifications.
- Extract the [inline image transformations](../backend/app/media/jobs.py#L488-L511)
  into retryable stages. Pass immutable object references and the digest of
  the scanned bytes. Never reread a writable staging key for a detached
  transform. Recheck deletion, moderation and digest revocation before
  publishing results. Preserve shared blob references during retries.

#### Scanner placement

Keep [ClamAV](../deploy/kubernetes/stack.py#L336-L343) as a private service
on TCP 3310 with its own resources and signature storage. Scan eligible
plaintext on both [local uploads](../backend/app/media/jobs.py#L359-L403)
and [federated fetches](../backend/app/api/media.py#L2423-L2487). Check
readiness and signature freshness independently of worker health.

Support embedded PhotoDNA for combined installations. In dedicated mode,
route both callers through an authenticated internal service. Mount the
licensed SDK read-only and supply the subscription key only to scanner
pods. Run SDK preflight there. Preserve [still-image and animation limits](../backend/app/media/photodna.py#L411-L463)
across replicas. Only hashes go to the provider. Keep case handling and
evidence storage with Kaede. If a required verdict is unavailable, keep
uploads inaccessible for retry and block remote delivery.

## 3. Infrastructure providers

Deliver all six entry points with the single-region release. Reuse the
same SSH bootstrap for host inventories and provisioned VMs. A provider
adapter ends at a node inventory or a Kubernetes connection. The application
renderer has no cloud-specific branches.

| Target | Provisioning | Network and storage checks |
|---|---|---|
| Existing Kubernetes | Direct kubeconfig and context. Skip both Pulumi projects on a prepared cluster. | Detect the existing ingress, load balancer, network policies and storage. Report missing capabilities before changing anything. |
| Bare metal | Supply hosts, users, disks and pinned SSH host keys. Use `pulumi-command` for bootstrap. | Check routable addresses, firewall, media ports, failure domains and disk layout. |
| Proxmox VE | `pulumi-proxmoxve` with a tested [bpg provider](https://github.com/bpg/terraform-provider-proxmox) version. | Test clone and cloud-init support, snippet storage and SSH upload. Use the bare-metal network path. Separate replicas across physical hosts. |
| Hetzner Cloud | `pulumi-hcloud` for servers and networks. Dedicated hosts use the SSH path. | Use the [cloud load balancer](https://docs.hetzner.com/networking/load-balancers/faq/) for web traffic, node IPs for voice and hcloud CSI for volumes. |
| OpenStack including OVHcloud Public Cloud | `pulumi-openstack` with a tested cloud-specific configuration. | Probe Octavia, floating IPs, UDP reachability and Cinder support per deployment. |
| AWS | `pulumi-aws` for infrastructure, `pulumi-eks` for managed clusters. | Verify [NLB listeners](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-listeners.html), EBS CSI, zones and media egress cost. |

Pin provider packages and plugins together using the [Pulumi Registry](https://www.pulumi.com/registry/).
Show billable resources and likely [bandwidth charges](https://aws.amazon.com/ec2/pricing/on-demand/)
in the provisioning plan. Other clouds, including Google Cloud, Azure and
DigitalOcean, can use the existing cluster or host path. A dedicated adapter
needs a tested provision, upgrade and teardown path. Check provider-specific
limits such as [DigitalOcean UDP payload sizes](https://docs.digitalocean.com/products/networking/load-balancers/details/limits/).

### Capability checks

Separate desired configuration from observed capabilities. Use versioned
Pydantic records at the boundary between provisioning and deployment.

| Record | Required fields |
|---|---|
| Node inventory | Host identity, verified SSH key, addresses, disks, zone and server, agent or media roles |
| Cluster | Context, `kube-system` UID, namespace, Kubernetes version, permissions, node count and failure domains |
| Storage offers | Class, node locality, capacity enforcement, expansion and snapshot support |
| Networking | Pod and service CIDRs, IP families, CNI, kube-proxy mode, effective NetworkPolicy, reachable load-balancer and media addresses, client IP preservation |
| Platform | Gateway classes and API versions where needed, certificate issuers, CNPG and backup plugin versions, registry mirror and enabled services |

Use read-only discovery first. Identify active tests separately, including
temporary Services that may incur charges. Remove test resources on failure.
Distinguish unsupported, unknown and verified capabilities. Block a requested
feature if its prerequisites cannot be verified. Explain how to fix it.
For example, three database pods on a single host cannot satisfy HA.

## 4. Provisioning and Kubernetes platform

### Two optional Pulumi projects

Use Python `ComponentResource` classes and the [Automation API](https://www.pulumi.com/docs/iac/concepts/automation-api/)
with packaged `LocalWorkspace` projects. Keep these dependencies separate
from the base CLI. Use the same programs for `pulumi preview` and installer
previews. Resolve stack outputs before validating the inventory. Pass
credential references separately from printable capability reports.

1. **Provisioning** creates provider resources and exports an inventory or
   managed cluster connection. Operators with existing hosts supply the
   inventory directly.
2. **Platform** bootstraps K3s when required and installs selected shared
   services. On existing clusters it manages only explicitly selected
   components. Check ownership, custom resource definitions (CRDs) and
   controller versions before installing anything.

On new managed K3s clusters configure [Cilium](https://docs.cilium.io/en/stable/installation/k3s/)
at first boot with `flannel-backend: none`, `disable-network-policy` and
`disable-kube-proxy` for kube-proxy replacement. Disable bundled Traefik and
ServiceLB when the managed gateway and load balancer take over. Enable
Secrets encryption at rest and the embedded registry mirror where useful.
Bring up networking before the storage, gateway and database controllers.
Wait for API discovery, webhooks and controllers to be ready. Pin chart
versions and test installations, upgrade hooks and CRD changes.

Preserve a working CNI and ingress on existing clusters. Moving from
Flannel to Cilium requires a separately rehearsed cluster migration and
cutover. A routine Kaede install must never attempt it.

### Bootstrap and infrastructure recovery

- Pin [SSH host keys](https://www.pulumi.com/registry/packages/command/api-docs/remote/command/)
  and transfer credentials into `0600` files. Keep tokens out of cloud-init,
  provider user data, command arguments and logs.
- With the default self-signed CA, bootstrap the first K3s server with a
  generated short token or let K3s create it. Retrieve the secure token
  containing the CA hash for subsequent servers. Use a distinct agent
  credential and short-lived [bootstrap tokens](https://docs.k3s.io/cli/token)
  for joining agents.
- For HA, spread the embedded etcd quorum across three independent server
  nodes or verify the managed control plane's recovery procedure. Back up
  [the matching server token and datastore](https://docs.k3s.io/datastore/backup-restore)
  together. Use off-cluster etcd snapshots or the SQLite backup procedure
  as appropriate. Rehearse rebuilding onto clean hosts.
- Store [Pulumi state](https://www.pulumi.com/docs/iac/concepts/state-and-backends/)
  outside the managed cluster. Use versioned external S3-compatible storage,
  a backed-up local backend for one administrator or Pulumi Cloud. Protect
  infrastructure secrets with a passphrase kept separately or a cloud KMS.
  Ensure the operator can recover state and the decryption key after host loss.
- Protect persistent resources against deletion and replacement. Inspect
  updates and deletes as well as replacements, including effects on volumes
  and network access. App maintenance permission never authorizes platform
  destruction. After interruption, check who still holds the lock, reconcile
  observed state and require a fresh preview before continuing.

### What gets installed

| Service | Default and scope |
|---|---|
| CNPG | One instance for Development. Production also uses cert-manager and the [Barman Cloud plugin](https://cloudnative-pg.io/plugin-barman-cloud/docs/installation/). Community uses plain PostgreSQL. |
| Networking | Cilium on new managed K3s. Use the provider load balancer or Cilium address allocation and advertisement. Hubble is optional. Respect an existing load balancer such as MetalLB. |
| Edge | Use the tested paths in section 9. Run one Gateway API controller on a managed cluster. |
| Secrets | Per-role Kubernetes Secrets by default. Infisical and its operator are optional in Production. |
| Image policy | Verify releases in the CLI on every install. Offer Kyverno in Production, audit first and enforce after testing. |
| Monitoring | Offer Prometheus, Grafana and Loki as one bundle for Community and Production. Recommend it or equivalent external monitoring for Production. Keep existing dashboards, add a scoped log collector if requested and redact credentials. |
| Tracing | Optional OpenTelemetry export to Tempo or an existing collector for instrumented services. Verify trace propagation before declaring coverage. |

### Optional Infisical integration

Use an existing Infisical service or deploy it in its own namespace with a
separate CNPG database and a supported Redis-compatible store. Follow the
[HA reference architecture](https://infisical.com/docs/self-hosting/reference-architectures/on-prem-k8s-ha)
when HA is selected. Budget and back up this service independently of Kaede.
Check licensing for the requested features before provisioning.

Sync one `InfisicalStaticSecret` per role using Infisical's operator.
Verify key selection on the pinned version or isolate keys by folder.
Wait for the expected secret revision before rolling affected pods. Test
rotation, failed sync, restart during an outage and a controlled handover to
native Secrets. Never let two controllers write the same Secret.

Store `ENCRYPTION_KEY` and `AUTH_SECRET` outside Infisical and export a
protected offline copy. Rehearse recovery from the independent database
backup and keys. Community needs no secrets service, even after a reboot.

## 5. Shared deployment engine

Keep the Python package under `deploy/` with `deploy/pyproject.toml` and a
locked uv environment. Package templates and configuration assets so a
release works outside a Git checkout.

```text
deploy/
  kaede_deploy/
    config/                 Settings metadata, validation and import
    catalog.py              Role mappings and service definitions
    render/                 Shared Kubernetes renderer from stack.py
    release/                Release verification, planning, rollout and recovery
    compose/                Docker Compose operations
    kubernetes/             kubectl operations, cluster checks and rollout waits
    providers/              Optional provisioning adapters
    platform/               Optional cluster components
    cli/                    Typer commands and prompts
  pulumi/
    provision/Pulumi.yaml
    platform/Pulumi.yaml
  compose/compose.yaml
  caddy/                    Shared routes and edge-specific site blocks
  kubernetes/               Compatibility entry points for dev, CI and operators
  tests/                    Existing checks plus runtime parity and recovery tests
.github/workflows/
  server-release.yml
```

### Planning and ownership

`kaedectl plan` shows the application diff, migration classification,
affected services, backup requirements and expected interruption. Separate
any requested infrastructure previews. Compare live resources with the
last successful release and target, including deletions and in-place
updates. Preserve the [maintenance boundary](../deploy/kubernetes/manage.py#L205-L217)
for StatefulSets, claims, bridges, LiveKit and other persistent or disruptive
changes. Never prune volumes or delete the namespace during an upgrade.

Keep a lock across each operation, including manual, timer and legacy entry
points. Use a host lock for Compose and a renewable cluster lease for
Kubernetes so two management hosts cannot deploy concurrently. Stop changes
if ownership is lost. Record progress and release identifiers separately
from the last successful release. After interruption, verify live state and
the database revision before resuming.

### Rollout and failure handling

1. Verify the target, release signatures, supported upgrade path and
   configuration. On Kubernetes recheck the pinned context, namespace and
   [cluster UID](../deploy/kubernetes/manage.py#L79-L92). Pull images, stage
   configuration and run preflight before disturbing running services.
2. For upgrades, run the verified target image's `kaede migration-plan`
   against the recorded [migration manifest](../deploy/kubernetes/migration_safety.py#L242-L278).
   Preserve hashes and canonical paths across source and packaged releases.
   Inspect every intervening revision. Require review for changed history,
   missing baselines or uncertain application compatibility.
3. Choose the path below. A failing backup hook stops the operation. A hook
   run while writers are active cannot substitute for a consistent recovery
   set.
4. Wait for required data services, run the approved migrations, then
   `storage-init`. Bootstrap a new identity only on a fresh install.
   Online upgrades retain the [advisory lock, timeouts and live head checks](../backend/migrations/env.py#L55-L81)
   and omit bootstrap writes.
5. Verify scanners and roll out all worker pools before API producers, then
   gateway, a single scheduler, edge and frontend. Wait for readiness at
   each step. Check discovery and the edge through the maintenance bypass
   before reopening traffic. Record success in `kaede-release` or equivalent
   local release metadata. Keep previous images and configuration revisions
   available for recovery. Exercise login, message delivery and uploads with
   test accounts in release rehearsals.

| Path | Preconditions and recovery |
|---|---|
| Fresh install | Verify empty targets. If interrupted, inspect completed jobs and any existing identity before retrying. |
| Compatible upgrade | Require a recent verified backup and prove the old application can read the new schema and queued payloads. On rollout failure restore only the previous compatible application specifications and configuration. Recheck readiness. Leave applied additive migrations in place. |
| Maintenance upgrade | Require explicit `--maintenance`. Block new writes, drain active work and uploads, stop writers and wait for termination. Take and verify the section 10 recovery set **before** incompatible changes. Keep public traffic closed during validation. |
| Failed maintenance | Stop any newly started writers and stay in maintenance. Repair forward or restore the matching recovery set to an empty isolated target and verify it before cutover. Never automatically start old code or downgrade a schema. |

If new writes have been accepted since the backup, identify and reconcile
them before any restore cutover. `rollback` applies the same compatibility
checks as automatic recovery. It must refuse an unsafe rollback even with
`--yes`.

### Changing worker pools

1. Preview [role assignments](#worker-pools-and-scanners), placement,
   resource changes and credential access. Use the service catalog and
   workload labels to find every pool during rollout, backup and recovery.
2. When leaving the legacy shared stream, start the new consumers before
   switching producers, including the scheduler and workers that publish
   follow-up tasks. Keep a compatible consumer for the old stream until
   queued, pending and retried work has drained. Require maintenance if
   old and new handlers cannot coexist safely.
3. For later splits or merges, start the destination consumers on the
   existing role streams, verify readiness, then stop new claims on the
   retiring replicas. Finish active jobs or let their leases expire for
   retry. Moving a role leaves its backlog in place. Remove obsolete
   workloads and access only after verifying delivery.
4. On failure, restore the previous compatible assignment. Keep consumers
   for any streams that still hold work. Verify that retries cannot repeat
   external effects and that only one scheduler is active.

### Migrating existing instances

**Keep the existing instance identity and data.** Reserve `kaedectl init`
for new installations. The commands below describe the proposed migration
workflow. Until it ships, follow the [current operator guide](operator.md).

| Starting point | Migration path | Expected interruption |
|---|---|---|
| K3s or Kubernetes managed by `setup.sh` and `manage.py` | Adopt the running namespace with `kaedectl migrate from-setup`. Keep the current hosts, images, PostgreSQL StatefulSet, storage, networking and nginx. | No workload restart during adoption. Plan the first signed upgrade separately. |
| Older Docker Compose project | Inspect the named project and [import its legacy export](#move-a-legacy-compose-installation). | Maintenance during final export, restore and verification. |
| Changing clusters or moving between Community and Production | Use `kaedectl backup create` and `kaedectl restore` with an [encrypted recovery set](#portable-encrypted-recovery-set) and an empty target. For Community to Production, `kaedectl migrate compose-to-kubernetes` coordinates the move. | Measure the copy and restore time in rehearsal. Include outstanding uploads and service startup. |
| Existing Tilt environment | Use [the development database migration](#7-development-and-tilt) for each namespace that needs its data preserved. | Stop the affected development workloads during import. |

#### Adopt an existing Kubernetes instance

1. **Inspect before changing anything.** Read `.env`, `.kaede-kubernetes.json`
   and the [live release record](../deploy/kubernetes/manage.py#L432-L449).
   Verify the cluster UID, context, namespace, bound volumes, running images
   and database revision. Compare the migration hashes with the deployed
   source. A [failed source update](../deploy/auto-update.sh#L192-L211) can
   leave Git ahead of the running instance. If the baseline is missing or
   inconsistent, stop for reconciliation and establish it under maintenance.
2. **Preview the import.** Show a redacted mapping to Production's
   `kaede.yaml` and per-role Secrets. Preserve the domain, federation
   identity, application, gateway and safety evidence keys, storage
   credentials, optional features and unknown settings. Flag unresolved
   values and ownership conflicts. Never generate replacements for missing
   durable keys. Keep the original files, checkout and images available.
3. **Rehearse and pause automation.** Restore a verified backup in isolation
   and rehearse the handover there before touching the live instance.
   Record the update mode, schedule, jitter and backup hook before stopping
   the old timer or cron job. `make auto-update-disable` keeps notifications
   running. [`deploy/install-auto-update.sh stop`](../deploy/install-auto-update.sh#L149-L159)
   stops the timer and changes `.env`. Wait for active jobs to finish,
   acquire the deployment lock and recheck the preview against live state.
4. **Transfer management only.** After confirmation, record the imported
   configuration and release history. Retain the [`kaede` field manager](../deploy/kubernetes/manage.py#L95-L106)
   and existing Secret references. Require unchanged workloads and volume
   bindings, healthy services and an empty `kaedectl plan` against the
   imported release. Preserve the combined worker, current queue and scanner
   placement. Skip Pulumi, schema migrations and cluster changes.
5. **Move to signed releases.** Match the deployed revision and migration
   history to a supported upgrade path. Identify any intermediate releases
   and [release-specific prerequisites](operator.md#release-specific-migrations)
   before scheduling downtime. Run the first `kaedectl upgrade` manually
   using the [rollout procedure](#rollout-and-failure-handling). Schedule
   [worker pool changes](#changing-worker-pools), [CNPG import](#postgresql-and-object-storage)
   and any edge or network changes as separate operations with their own
   recovery points.

#### Move a legacy Compose installation

Use the [existing inspection and export procedure](operator.md#migrate-an-existing-compose-instance)
with the exact project name. The export stops the source. Its `backup.json`,
`operator.env`, database dump and volume archives are unencrypted. Protect
the staging directory, back up external S3 separately and verify checksums
and component versions. The current [legacy restore](../deploy/kubernetes/legacy.py#L175-L214)
requires a fresh Kubernetes namespace and matching images. Complete the
documented `make deploy` and verify `kaede-release` before adopting that
namespace. For a Community destination, the new importer must convert the
export in isolation to the portable format before restoring into empty
Compose volumes. Preserve the original `.env` with mode `0600`. Keep the
source stopped during cutover.

#### Verify the handover and recover from failure

For a move, keep the target private and block external delivery. Run
`kaedectl status` and `kaedectl doctor`. Verify the original domain and
signing key, owner login, message history, attachments, queued work, gateway
reconnection and enabled voice features. Open traffic only after these
checks pass and the source cannot resume writes or contact peers. Verify
backup scheduling. Restore the previous update policy on the target alone,
including notification-only or fully disabled operation.

If adoption fails before the first upgrade, verify that the live state is
unchanged, release the lock and return management to `manage.py`. Restore
the original update policy only after disabling any new updater.
For a failed move, restart the unchanged source only after isolating the
target and confirming it accepted no new writes. After new writes or an
incompatible schema change, keep writers stopped and follow the
[recovery procedure](#portable-encrypted-recovery-set). Reconcile changes
before switching back. Retain the old volumes until recovery is proven.

## 6. Community with Docker Compose

A fresh Linux host needs Docker with Compose and `kaedectl`. The supported
installation uses signed release assets, persistent volumes and automatic
container restarts. No local checkout, Kubernetes, Pulumi or secrets
service is required.

```sh
kaedectl init
kaedectl deploy
```

`init` collects the domain, storage, email and optional features, checks
DNS, ports and disk, and creates configuration. `deploy` verifies and pulls
the selected release, follows the [rollout procedure](#rollout-and-failure-handling)
and prints the owner-account command after readiness. Rerunning either
command must be safe.

### One operator file

**`.env` is the only operator-maintained Compose configuration file.** It
contains ordinary settings and secrets in plaintext. Mode `0600` limits
file access. Administrators of the host or Docker daemon can read runtime
credentials. Rebooting the host requires no decryption prompt.

- Generate independent random credentials on first setup, including the
  application, gateway and safety evidence keys. Derive matching database
  and broker URLs. Preserve established values on reruns. If a durable key
  is missing on an existing install, stop and recover it.
- Parse the file as data using the [existing literal rules](../deploy/validate_deploy_env.py#L135-L177).
  Refuse duplicate names, unsafe ownership or permissions, symlinks and
  hard links. Lock, stage with mode `0600`, validate and atomically replace.
  Preserve unknown settings without exposing them to containers. Keep the
  file out of source control, image builds, logs and support bundles.
- Pass a sanitized environment to Compose with [implicit file loading disabled](https://docs.docker.com/compose/how-tos/environment-variables/envvars/#compose_disable_env_file).
  Populate explicit per-service `environment` mappings from validated values.
  Avoid blanket `env_file` imports, whole-file mounts and persistent copies
  per role. The preflight job gets only its declared validation inputs.
  Adapt [preflight checks](../backend/app/cli.py#L38-L155) to the actual
  proxy and certificate arrangement.
- Test [Compose interpolation](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)
  with dollar signs, quotes, spaces, hashes, equals signs, JSON, empty values
  and conflicting shell variables. Inspect synthetic credentials inside
  each service. Never print resolved secrets in configuration diffs.
- Encrypt every backup archive, including the original `.env`. At backup
  setup accept an existing public key or guide the operator through key
  generation and offline export. Save only the public key in `.env`.
  Scheduled backups and normal restarts never need the recovery private key.

### Services and networking

```mermaid
flowchart LR
  U[Users] -->|HTTPS| E[Caddy]
  U -->|TCP and UDP media| LK[Optional LiveKit]
  E --> FE[Frontend]
  E --> API[API]
  E --> GW[Gateway]
  E --> G[Optional Garage]
  E -.->|Signaling| LK
  API --> PG[(PostgreSQL)]
  GW --> PG
  W[Worker] --> PG
  API --> DF[(Dragonfly)]
  GW --> DF
  W --> DF
  S[Scheduler] --> DF
  W --> CL[ClamAV]
  API --> CL
```

- Keep database, broker, scanner, bundled search and Garage ports private.
  Grant outbound connectivity to the roles that need it, including ACME,
  scanner updates, external storage, federation, email and push. Test that
  unrelated services cannot reach private data endpoints.
- Use the official Debian PostgreSQL image. Offer Garage or external S3,
  Meilisearch, LiveKit and monitoring through the selected configuration.
  Validate required host mounts for [PhotoDNA](operator.md#installing-the-sdk)
  and vendor extensions when enabled.
- Caddy takes ports 80 and 443 with ACME or binds to loopback behind an
  existing trusted proxy. Meet the edge requirements in section 9. Host
  networking for LiveKit requires explicit control-plane connectivity from
  the containers and restricted public media ports. Deliver just the TURN
  certificate and key read-only. Test issuance, renewal and controlled reload.
- Use one-shot `preflight`, `migrate` and `storage-init` services. Recreate
  only affected containers on configuration changes. Include at least the
  [60-second lease quarantine](../backend/app/core/snowflake.py#L75-L104)
  in API and worker startup budgets. Measure actual interruption for
  single-replica upgrades and WebSocket reconnections.
- Schedule encrypted backups via `kaedectl backup schedule`. Restore and
  Compose-to-Kubernetes migration use the same recovery format in section 10.
  Preserve [legacy Compose export](operator.md#migrate-an-existing-compose-instance)
  for installations predating the Kubernetes conversion.

## 7. Development and Tilt

Keep `make dev`, `make dev-federation`, `make dev-down` and the existing
acceptance targets working throughout. Retain per-checkout k3d names,
loopback ports, custom CIDRs, Flannel and the optional alpha/beta pair.
Stopping the cluster must preserve its data.

- Keep Tilt `custom_build`, `skips_local_docker`, `live_update` syncs,
  `fall_back_on` lists and the uvicorn, Taskiq and watchfiles reload paths.
  Install pinned uv alongside kubectl, k3d and Tilt with `make tools`.
  Run `uv run --project deploy deploy/kubernetes/dev.py` from the Tiltfile.
- Install CNPG once per dev cluster and use one `Cluster` per namespace
  with `enablePDB: false`. Gate migrations on database readiness. Test
  `k8s_kind('Cluster', pod_readiness='wait')` against the pinned versions.
  Offer `kaedectl dev migrate-db` for a verified dump and import, keeping
  the old StatefulSet and data available during the transition.
- Keep the normal loop independent of Pulumi, published Kaede images,
  monitoring, Infisical and the production backup plugin. Exercise managed
  networking and gateway options in dedicated parity runs. Validate required
  bpffs mounts on the pinned k3d version before offering `CNI=cilium`.
- Run `tilt ci` on a fresh cluster, verify frontend and backend live updates,
  and retain the [disposable acceptance checks](development.md#acceptance-checks).

## 8. Release images and distribution

### Instance-independent builds

1. Move the landing variant, legal fields, browser media and upload origins,
   attachment bucket and addressing style into validated runtime settings.
   Share validation with [validate_deploy_env.py](../deploy/validate_deploy_env.py).
   Provide an explicit allowlist of public values through a same-origin API.
   Never serialize the settings object. Avoid serving a cached configuration
   for a different host. Test one image against two different instances.
2. Keep SvelteKit's hash-based script policy and an explicit `connect-src`
   in [vite.config.ts](../frontend/vite.config.ts#L29-L62). Removing it
   activates the [default-src fallback](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy/connect-src).
   An additional [edge policy can only restrict access further](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy#multiple_content_security_policies).
   Preserve HTTPS and WSS for federation and validate exact upload origins
   at runtime. Handle local HTTP development origins in the dev profile.
   Update [verify-csp.mjs](../frontend/scripts/verify-csp.mjs) and
   [media-csp.mjs](../frontend/scripts/media-csp.mjs). Test uploads, remote
   media, voice and Turnstile in a browser through each edge.
3. Use version tags and deploy by digest. Configuration changes trigger
   only the affected services through versioned Secrets, ConfigMaps or
   Compose environment changes. Remove the environment hash from image
   names. Explicitly set [KAEDE_SOFTWARE_VERSION](../backend/Dockerfile#L39-L40)
   to the server release version.

The API approach renders custom legal text client-side. If crawlers must see
it on first load, test startup HTML templating with the same script hashes
and public field allowlist before changing the default.

### Publishing and verification

Run `server-release.yml` on protected `server-vX.Y.Z` tags. Publish GitHub
releases with [`--latest=false`](https://cli.github.com/manual/gh_release_create),
as the [SDK workflow](../.github/workflows/sdk-publish.yml#L102-L105) does.
Keep a separate signed server channel index. Verify that a server-only
release leaves the [desktop updater URL](../desktop/tauri/src-tauri/tauri.conf.json#L63-L66)
serving the current client manifest.

| Step | Required result |
|---|---|
| Build | Buildx runtime images for Linux amd64 and arm64. Smoke-test ffmpeg, libvips, rembg and ONNX dependencies on both architectures. |
| Scan | Scan each platform image and dependency locks. Fail on unapproved high-severity findings. Verify scanner coverage for the selected bases. |
| Attest | Generate BuildKit SBOMs and provenance, plus [GitHub attestations](https://github.com/actions/attest). Keep instance credentials out of builds and provenance. |
| Mirror | Pin third-party image digests, retain upstream provenance and mirror permitted artifacts to a separate GHCR namespace. Check each platform manifest. |
| Sign | Use short-lived publishing credentials and keyless cosign signatures bound to the repository, workflow and release ref. Verify artifacts against an independently distributed trust policy before use. |
| Publish | Sign `release.json`, CLI binaries, deployment assets and checksums. Include source revision, image digests, minimum installer and upgrade versions, migration paths, hashes and ordered parents. Update the signed channel index only after verification. |

Make release images public by default. Private registries use scoped pull
credentials. Preserve every supported release, its platform manifests,
signatures, attestations and rollback dependencies. Isolate disposable
development builds so that age-based cleanup cannot remove referenced
objects. Test retention on a copy before enabling deletion.

Reject untrusted signatures, revoked digests, incompatible paths and stale
channel updates. Rehearse withdrawal of a compromised release and replacement
from a known good source. Verify signed artifacts on a clean host, including
the exact cosign bundle format against the pinned Kyverno
`ImageValidatingPolicy` in audit and enforcement modes.

### Image distribution

- Use [embedded Spegel](https://docs.k3s.io/installation/registry-mirror)
  on managed multi-node K3s. Set `embedded-registry: true` and configure
  `registries.yaml` mirrors on all nodes. Restrict peer TCP 5001 and 6443
  to the cluster and management paths as appropriate. Enable sharing for
  private images only within the intended trust boundary.
- Use the cluster's existing registry or cache elsewhere. No additional
  registry server is installed. Community uses the local Docker image store.
- `kaedectl images export` and `images import` transfer an offline bundle of
  pinned images, release assets and verification material. Test a registry
  outage with both a warm cache and a new node. Report missing digests
  before stopping a healthy service.

## 9. Single-region networking

```mermaid
flowchart LR
  C[Clients] -->|HTTPS| LB[Load balancer or node address]
  LB --> EG[Managed gateway or existing edge]
  EG --> CE[Internal Caddy]
  CE --> API[API]
  CE --> GW[Gateway]
  CE --> FE[Frontend]
  CE --> GA[Garage when bundled]
  C -->|UDP and TCP media| LK[LiveKit on media nodes]
  API --> RW[CNPG read-write service] --> PG[(PostgreSQL)]
```

### One supported path per environment

- **Community.** Public Caddy terminates TLS and serves shared routes.
  It must provide the controls below, including pre-authentication limits.
  Verify the selected build's capabilities. If a single proxy cannot pass
  the tests, retain a tested front proxy and internal Caddy until it can.
- **Existing Production.** Keep host nginx and internal Caddy during adoption,
  or validate the cluster's existing ingress against the same tests.
- **New managed Production.** Start with Envoy Gateway for TLS, connection
  and request limits, then internal Caddy for application routing and media
  authorization. Use cert-manager and pin compatible Gateway API CRDs. Leave
  Cilium's Gateway controller disabled here. Evaluate a single edge against
  the same tests. Consolidate only when all controls pass and remove the
  redundant controller from the managed installation.

Use a provider load balancer when available. On bare metal or Proxmox,
use [Cilium LB IPAM](https://docs.cilium.io/en/stable/network/lb-ipam/)
with BGP where available or [L2 announcements](https://docs.cilium.io/en/stable/network/l2-announcements/)
on suitable networks. L2 announcements conflict with
`externalTrafficPolicy: Local`. Test `Cluster` with client IP preservation
across nodes. If the topology loses client addresses, choose a verified
alternative such as BGP with `Local` or a trusted load balancer with PROXY
protocol. Reject an unsafe combination.

### Edge acceptance tests

| Control | What must pass before switching traffic |
|---|---|
| Forwarding | The public hop discards untrusted forwarding and Kaede headers and supplies one client IP. Only authenticated internal hops may forward it. Exercise [HTTP and WebSocket address resolution](../backend/app/core/proxy.py#L20-L48) with direct, spoofed, proxied and multi-node traffic. |
| Isolation | Restrict internal Caddy to the gateway. Keep edge credentials in Secrets and out of route objects. Test a Secret-backed authenticated hop or mutual TLS before retiring the existing edge secret. Keep the independent API proxy credential. |
| Limits | Match [nginx limits](../deploy/nginx/kaede.conf.example#L20-L32) for user and bot gateways, federation links, LiveKit and media, including connection counts, request bodies and timeouts. [Envoy local limits](https://gateway.envoyproxy.io/docs/tasks/traffic/local-rate-limit/) apply per replica. Measure aggregate behavior under scaling and reconnect load. |
| Media and privacy | Preserve [media authorization](../deploy/Caddyfile#L76-L120), private evidence denial, CORS, presigned upload behavior, push routes, security headers and query-free credential-safe logs. Test denied reads and revoked access. |
| Readiness | Route `/health/ready` to the API before the SPA fallback. Verify status and response body through the public edge. An unavailable API with a healthy frontend must fail the probe. |
| Connections | Test WebSocket idle and stream timeouts against heartbeats. Drain existing connections on rollout. Check resume with retained sessions and fresh identification after state loss. |
| Voice | Use [host networking](https://docs.livekit.io/transport/self-hosting/kubernetes/) on media nodes with reachable advertised IPs. Send signaling through the web edge and TCP/UDP media directly. Test TURN/TLS, renewal and restart, real media flow and restrictive client networks. |

A multi-node [LiveKit deployment](https://docs.livekit.io/transport/self-hosting/distributed/)
needs shared Redis-compatible state and each room must fit on one node.
Verify compatibility and isolation before considering Dragonfly for this
role. Measure call interruption during media node loss independently of API
readiness.

### Address allocation

Validate proposed ranges against existing node, LAN, provider, VPN, pod
and service networks before bootstrap. For new networks, these examples use
region number `n` from 1 to 9. Reserve a dedicated, routable load-balancer
pool outside pod and service CIDRs. Existing clusters retain their ranges.

| Range | Production example for region 1 | Rule | Development |
|---|---|---|---|
| Pods | `10.101.0.0/16` | Second octet `100 + n` | `10.52.0.0/16` |
| Services | `10.201.0.0/16` | Second octet `200 + n` | `10.53.0.0/16` |
| Private load balancers | `10.240.1.0/24` | Third octet `n` in `10.240.0.0/16` | None |

When selecting dual-stack at cluster creation, configure both CIDRs and the
CNI consistently. Allocate a random ULA /48 per installation with a /56 per
region for private IPv6. Publish AAAA only after testing public reachability.
Reserve a unique Cilium cluster ID per region if used.

## 10. Data availability and recovery

Define the maximum tolerable data loss (RPO) and time to restore usable
service (RTO) for each supported topology. Agree on targets before testing
and publish measured results with the hardware, data size and workload.
Include reconnects and pending work in the measurements. A database
promotion alone does not establish service recovery.

### PostgreSQL and object storage

Keep PostgreSQL 16 through the migration. Test the chosen CNPG, Barman,
cert-manager and Kubernetes versions together. Schedule a separate major
upgrade after validating [the upgrade path](https://cloudnative-pg.io/docs/1.30/postgres_upgrades/).

| Profile | Database and objects | Recovery |
|---|---|---|
| Community | Plain PostgreSQL, single-node Garage or external S3 | Restore the latest verified archive on a clean host. Host loss interrupts service. |
| Development | One CNPG instance, disposable Garage | Recreate from fixtures or import a developer export. |
| Production on one node | One CNPG instance, Garage or external S3 | Off-host base backups, WAL archive and object versions. Rebuild the node or restore elsewhere. |
| Production with HA | Three CNPG instances spread across failure domains, three-node Garage with replication factor three or resilient external storage | Test database promotion, object quorum, replacement of lost replicas and whole-service recovery after node loss. |

- For HA, test [synchronous replication](https://cloudnative-pg.io/docs/1.30/replication/)
  with `method: any`, `number: 1` and `dataDurability: required`.
  Writes may block without an eligible standby. Acknowledgement by one
  standby cannot guarantee that the surviving promotion candidate is current.
  Test [failover quorum](https://cloudnative-pg.io/docs/1.30/failover/#failover-quorum-quorum-based-failover)
  and refuse unsafe promotion during partitions. Measure detection,
  shutdown, promotion and application reconnection under load.
- Connect migrations directly to the `-rw` Service. If connection pressure
  warrants PgBouncer, start in session mode and test asyncpg prepared
  statements and [advisory locks](../backend/app/db/partitions.py#L58).
- Select class and size per volume. Use `local-path` for single-node or dev
  with free-space alerts. For HA select tested node-local LVM or ZFS with
  database replication, or a provider CSI driver. Avoid introducing Ceph or
  Longhorn. Verify capacity limits, expansion, snapshots and actual placement.
  Replicas on the same physical host share its failure risk. Keep backups in
  a separate failure domain.
- Migrate the current Alpine StatefulSet by [logical import](https://cloudnative-pg.io/docs/1.31/database_import/)
  with `initdb.import` and `type: microservice` or a rehearsed dump and
  restore. Allow for musl/glibc collation differences. Verify extensions,
  indexes, row counts, sequences and schema head. Measure the outage on a
  realistic copy. Retain the original volume offline. Switching back after
  writes begin requires reconciliation.
- Rehearse recovery from corruption into a new cluster at a chosen time.
  Reconcile attachment references against object versions at that time.
  Keep independent copies even with replication and snapshots.

### Dragonfly and application recovery

Spread HA edge, frontend, API, gateway and worker replicas across nodes.
Reserve enough capacity to run after losing one node. Verify that only one
scheduler can enqueue periodic work during rescheduling. Check scanner
availability, search reindexing and voice recovery separately. Identify
which features remain unavailable when a dependency fails.

[Today's single Dragonfly replica](../deploy/kubernetes/stack.py#L291-L306)
is a failure point for all writers. Keep snapshots for Community and
single-node Production. For HA, require a replicated service with a stable
endpoint and verified isolation of the old primary. Evaluate an existing
service or the [Dragonfly operator](https://github.com/dragonflydb/dragonfly-operator)
only for this topology. Reject HA if two independent stores can issue active
leases during a partition.

1. On uncertain renewal, the [worker lease](../backend/app/core/snowflake.py#L150-L193)
   stays lost. Stop affected consumers and restart or safely reacquire leases
   in the [API](../backend/app/main.py#L125-L150) and [workers](../backend/app/tasks.py#L240-L260).
   Preserve the full quarantine. A successful ping or liveness probe alone
   cannot restore readiness.
2. Inventory each Taskiq task's durable source, retry and deduplication rules.
   Add reconciliation for work that cannot be lost. Exercise pending,
   published and partially completed tasks, including email, media scans,
   federation, push and voice. Verify that replay cannot duplicate side effects.
3. Treat restored grants, replay protection, locks and sessions as potentially
   stale. Define which keys can be reused, rebuilt or invalidated. Test
   [gateway resume](../backend/app/gateway.py#L2932-L2953) with intact state
   and token refresh or sign-in, fresh identification and full resync with
   an empty store. Measure the reconnect surge.
4. Test restart, lost disk, partition and primary loss under sustained ID
   generation. Require unique IDs, recovered queues, working login and
   message delivery before marking the instance healthy.

### Portable encrypted recovery set

Use a versioned archive for scheduled backups, maintenance and moving from
Community to Production. Continuous PostgreSQL backup complements this
archive. The [existing backup boundary](operator.md#backup-and-restore-boundary)
applies to the whole instance.

1. For a consistent set, enter maintenance, block new requests and uploads,
   drain or expire outstanding presigned writes, stop the scheduler, API,
   gateway and every worker pool, and verify all writers have stopped.
   A scheduled online alternative must demonstrate the same cross-store
   consistency. Show any required interruption when scheduling.
2. Capture a custom-format `pg_dump`, Dragonfly snapshot, S3 API copy or
   recoverable version inventory of the attachment, derived and remote-cache
   buckets, release identity, configuration and credentials. Include the
   original Community `.env` or equivalent Production settings and secrets,
   including the domain, application, gateway, evidence and storage keys.
   Preserve object metadata and a checksum manifest. Test independent access
   to referenced object versions after loss of the source.
3. Encrypt with [age](https://github.com/FiloSottile/age) using the operator's
   public key. Store the private key offline, outside the archive. Verify
   completion, checksums and off-host retention, alert on stale or failed
   backups and periodically decrypt and restore on an isolated system.
   Local-only storage leaves the installation exposed to host loss.
4. Restore only to empty, isolated targets. Validate the archive, supported
   release and keys before changing data. Restore the original configuration
   with restricted permissions and translate service endpoints for the target.
   Verify the stored domain and [federation keypair](../backend/app/bootstrap.py#L108-L137)
   before bootstrap can create anything. Reject missing keys, incomplete
   archives and nonempty destinations.
5. Check schema, objects, evidence access, job recovery and credentials.
   Test through a private edge with external delivery blocked. For cutover,
   establish that the source cannot resume writes or federation, then enable
   the target. Keep drill copies isolated for their entire lifetime.

## 11. Installer and updates

Use Python, Typer and Rich with line-based prompts, hidden secret entry
and plain output suitable for SSH, scripts and screen readers. Keep prompts
separate from validated commands. Share the models between interactive
setup, unattended use and optional infrastructure projects.

| Area | Proposed commands |
|---|---|
| Setup | `init`, `config validate`, `config show`, `config set`, `config import` |
| Application | `plan`, `deploy [--maintenance]`, `upgrade [--to VERSION] [--maintenance]`, `rollback`, `status` |
| Operations | `logs <role>`, `exec`, `doctor`, `support-bundle` |
| Data | `backup create`, `backup list`, `backup schedule`, `restore` |
| Credentials | `secrets generate`, `secrets rotate <name>`, `secrets export-root` |
| Infrastructure | `provider list`, `infra plan`, `infra apply` |
| Migration | `migrate from-setup`, `migrate compose-to-kubernetes`, `dev migrate-db` |
| Distribution | `images export`, `images import`, `upgrade --auto` |

- Community uses one `.env`. Production uses versioned `kaede.yaml` for
  non-secret topology and references to credentials. Import existing files
  without losing operator settings or silently changing an established
  domain. Retain the compatibility environment during migration.
- `--config` selects an input file. `--non-interactive` reports all missing
  fields together. `--yes` confirms an otherwise valid plan. `--output json`
  and distinct exit codes identify validation, preflight, failed rollouts,
  successful rollback and manual recovery. Redact sensitive data in every
  output mode, including `--debug`.
- Allow rotation only for keys with a tested transition. Preserve
  `KAEDE_SECRET_KEY` and `KAEDE_SAFETY_EVIDENCE_KEY` through upgrades.
  Export root material only through a protected recovery procedure.
- `doctor` checks DNS, reachability, certificates, disk, clock skew, actual
  readiness, schema head, backup age, queue health and voice connectivity.
  Report ready replicas per pool, backlog and oldest pending job per role,
  active video slots and scanner health. Resolve `logs <role>` to its pool.
  Explain a failed check and name the next command. Support bundles exclude
  credentials, private media and signed URLs.

### Packaging and update channels

Distribute signed [PyApp](https://ofek.dev/pyapp/latest/config/installation/)
binaries for Linux amd64 and arm64, macOS and Windows management clients,
plus `uv tool install kaedectl`. Provide a pinned bootstrap script that
verifies the CLI before execution. Bundle the interpreter, locked base
dependencies and runtime assets. Measure download size and clean first-run
time. Test outside Git with empty caches and networking disabled before
claiming offline startup. Document Docker, kubectl and optional Pulumi
tool requirements separately. Fetch verified provider tools only for
infrastructure operations.

Replace Git fast-forwards with the signed release channel. Preserve
[notification-only operation](operator.md#scheduling-and-notices), intervals,
jitter, backup hooks and one local notice per revision. Inspect signed
metadata without running candidate code. Keep the source hash for
[notice deduplication](../backend/app/admin/update_notices.py#L16-L22) and
show the version and correct operator commands separately. `upgrade --auto`
applies compatible releases only. Send maintenance or review notices for
everything else. Keep `deploy --build` and local K3s imports for forks.

## 12. Single-region release

Run these eight workstreams in parallel against one release candidate.
Agree first on the service catalog, signed release format, capability
records and backup format. Use fixtures until real artifacts are available.
Integrate and test them together before publication.

| Workstream | Deliverable and acceptance criteria |
|---|---|
| Application portability | Prove equivalent production, dev and federation renders before changing behavior. Pass role isolation tests and run one image on two differently configured instances. Preserve Tilt hot reload and all acceptance targets. |
| Worker pools | Verify every task has a route. [Split and merge pools](#changing-worker-pools) with pending work, interrupt the handover and check retries, scheduling, role access and rollback. Saturate encoders while measuring chat latency. Test scanner outages on local uploads and remote fetches, and revocation during delayed processing. |
| Release engineering | Build both architectures, verify signatures and attestations on a clean host, test tampering and retention, and keep desktop updates functional. |
| Deployment engine | Install via prompts and unattended input. Test import, concurrent invocations, interruption, failed migrations, safe rollback and unsafe rollback refusal on Compose and Kubernetes. |
| Infrastructure | Exercise all section 3 targets. Test fresh provisioning, readiness, a second unchanged plan, upgrade and teardown of disposable resources. Test on real infrastructure before declaring support. Keep paid runs opt-in. |
| Data reliability | Restore encrypted archives after host loss, test point-in-time recovery, inject node and Dragonfly failures, verify objects, identity and pending work. Record RPO and RTO by topology. |
| Operations | Run edge and certificate tests, verify redaction, alerts, optional Infisical outage and rotation, monitoring, trace export and Kyverno audit and enforcement. Include a minimal install with all optional services off. |
| Migration | Rehearse the [existing instance paths](#migrating-existing-instances) and every supported upgrade source. Interrupt adoption and restore, retry safely and verify fallback before new writes. Check that the update policy survives without duplicate timers and a second adoption makes no changes. |

### Release decisions and evidence

- Record minimum and recommended CPU, memory, disk and bandwidth per
  topology. Use representative concurrent clients, message rates, uploads
  and calls. Report latency, resource headroom, reconnect time and upgrade
  interruption with the measured load. Account for optional services.
- Resolve the edge implementation, HA broker isolation and task recovery
  rules from the tests in sections 9 and 10. Publish a supported combination
  matrix for provider, storage, networking, add-ons and versions. Block
  unsupported combinations during planning.
- Review the threat model and recovery instructions alongside each feature.
  Exercise compromised signing credentials, registry loss, lost host,
  corrupt storage, leaked or missing secrets and interrupted upgrades.
  Require an offline root-key recovery drill. Loss of all copies of a
  required decryption key can make data permanently unreadable.
- Update the README, operator, setup, development and architecture guides
  with the corresponding workflows before release. Document limits and
  recovery steps for each profile. Keep the old scripts and Make wrappers
  for a deprecation cycle. Retire them after verified migration coverage and
  a documented fallback. Multi-region work has no bearing on retirement.

## 13. Multi-region Production (future)

Start this work when a second region has a defined recovery goal and an
operator who can run a failover drill. Keep one independent cluster per
region, **one region accepting writes** and warm standbys. Application
requests travel to the active region. Distant users still pay that round trip.
Regional voice can be evaluated separately. No first-release installation
needs the cross-region services below. Future `kaedectl region add`,
`region status` and `region promote` commands should reuse the same platform
and deployment engine per region. Keep them out of the initial CLI.

```mermaid
flowchart TB
  DNS[Authoritative DNS]
  subgraph A[Active region]
    EA[Edge] --> AA[API, gateway, workers, scheduler]
    AA --> PA[(CNPG primary cluster)]
    AA --> DA[(Dragonfly)]
    LA[Optional LiveKit A]
  end
  subgraph B[Warm standby]
    EB[Edge in maintenance] --> AB[Application replicas at zero]
    PB[(CNPG replica cluster)]
    LB[Optional LiveKit B]
  end
  DNS -->|chat.example.com| EA
  PA -->|WAL over private link| PB
  DNS -->|lk-a| LA
  DNS -->|lk-b| LB
  LB -.->|Signed webhooks| AA
```

### Private links and traffic steering

Use an existing private link where available. For independent providers,
test [NetBird site-to-site networks](https://docs.netbird.io/use-cases/remote-access/site-to-site)
with two routing peers per region. Advertise only the private load-balancer
pools from section 9. Route database replication, optional Garage
RPC, secret-store replication, voice control, webhooks and metrics through
explicit rules. Masquerading hides the original address, so authenticate
replication with TLS client certificates. Pods need no NetBird client.

Test peer loss in both directions, route priorities, large transfers and TCP
MSS clamping at the measured tunnel MTU. Compare hosted and self-hosted
management, including current licensing for redundant management servers.
Test existing tunnels, fresh handshakes and route changes during a management
outage. Revisit Cluster Mesh only if direct node reachability is available.

Start with an operator-controlled DNS change at the current provider. For
more routing control, evaluate two or more PowerDNS authoritative servers in
separate failure domains. Limit `chat.example.com` answers to the active
region. Health checks may choose among its addresses. They must never promote
a standby, even when all addresses fail. Test the all-down response.
Update the active record through the DNS provider API only as part of the
controlled switch below. Include media and enabled push hostnames in the
cutover and check every authoritative server.

- With [PowerDNS Lua records](https://doc.powerdns.com/authoritative/lua-records/index.html),
  enable Lua only for trusted zones. DNSSEC for these dynamic records
  requires live signing. Rehearse key rotation, delegation and fallback to
  static records with a valid chain.
- Probe each ingress directly with the production host and TLS name. Route
  `/health/ready` explicitly to the [API](../backend/app/main.py#L354)
  before the [SPA fallback](../deploy/Caddyfile#L60). Require the expected
  readiness response. Test a failed API while the frontend still serves HTML.
- Try `ifurlup` for ingress and `ifportup` for voice signaling alongside
  real media probes. Test 30–60 second TTLs across authoritative servers,
  resolvers and client caches. Measure time to reconnect. Evaluate GeoIP,
  MMDB data and EDNS Client Subnet for voice only if needed. Resolver
  location can differ from user location.

### State and recovery limits

Use [CloudNativePG replica clusters](https://cloudnative-pg.io/docs/1.31/replica_cluster/)
with a distributed `spec.replica` topology. Start with three database
instances in the active region and one to three per standby. Match roles
and credentials, test streaming and recovery from the WAL archive, and
give each region a separate archive destination. Verify backup access
after losing the source region. Replicas can copy corruption, so retain
independent backups and rehearse point-in-time recovery.

Before choosing the storage design, compare external S3 replication with
Garage spread across regions. Measure write latency, quorum after region
loss, replication lag and delete propagation. Check database references
against recoverable object versions, including private media. For Infisical,
test restoring its own database and offline root keys into an inactive
standby. Check licensing before using [Infisical multi-region replication](https://infisical.com/docs/self-hosting/guides/replication).

Set recovery time and allowable data loss separately for PostgreSQL, objects,
secrets and queued work. Apply section 10's Dragonfly recovery checks. Verify
worker leases, pending jobs and duplicate handling before resuming delivery.
Database lag alone cannot establish how much application data might be lost.

### Switching regions

Keep promotion manual. Serialize deployments and promotions across management
hosts. Record the active region, last completed step and evidence outside
both clusters. A link failure should raise an alert and leave the writer
unchanged. Kaede has one federation identity, so a second live sender can
affect peers even while the old region is absent from public DNS.

**Planned switchover**

1. Enter maintenance, drain sessions and work, stop all writers and scheduled
   jobs, and block federation egress. Verify that no controller can restart
   them. Confirm the target has caught up on objects, secrets and queued work.
2. Point the source cluster's `spec.replica.primary` and replication source
   at the target. Confirm demotion and retrieve `status.demotionToken`.
3. In one update, set the target's `spec.replica.primary` to itself and
   `spec.replica.promotionToken` to that token. Verify promotion, the final
   checkpoint and replication from the new primary. Keep ingress closed.

**Disaster promotion**

1. Require independent evidence of fencing. The old region must be unable
   to write or send federation traffic. For example, power off the old
   writer nodes through the provider and prevent replacements and automatic
   restarts. Check managed databases and external workers separately.
   Removing DNS answers and NetBird routes leaves local writers and public
   egress possible. **Stop if isolation cannot be verified.**
2. Check the newest recoverable WAL, object versions, keys and queue state.
   Record any uncertainty and obtain operator acceptance of potential loss
   before promoting without a token. Preserve the old data for reconciliation.

**Returning to service and failback**

Start the target in maintenance mode, verify one writable database and one
authorized sender, then test logins, a write, attachment access, worker
processing and gateway reconnection through the target edge. With cold
Dragonfly, test fresh identification and full state synchronization.
Switch DNS and open traffic only after these checks pass. Keep former
writers and outbound delivery disabled at the old site. After disaster
promotion, rebuild it as a replica before reconnecting it.
Once the new region has accepted writes, use a fresh planned switchover
to move back. Rehearse failure mid-promotion, stale clients, an isolated
writer returning and failback with a federation peer checking for duplicates.

### Regional voice

Kaede already supports [regional Cinnamon endpoints](administration-and-developer-portals.md#voice-and-video-rtc).
For built-in voice, compare independent LiveKit deployments with regional
Redis and `lk-<region>` names against [LiveKit's distributed routing](https://docs.livekit.io/transport/self-hosting/distributed/).
Size each room for one node. Verify signaling, TURN and media paths across
regions before assuming any media relay or latency benefit. Built-in
[production settings](../backend/app/core/settings.py#L1206-L1216) and
[federation validation](../backend/app/voice/service.py#L173-L204) currently
require the authority host. Define how to authenticate regional endpoints
and reject arbitrary URLs before issuing grants for these names.

[Room placement](../backend/app/voice/livekit.py#L151) persists the endpoint
and credentials. Rejoining can fail when the saved endpoint is unreachable.
Define how to isolate an old room, reassign it once, issue fresh tokens and
ignore late webhooks. Test concurrent rejoins, moderation, encrypted calls
and recovery after losing a voice region. Measure heartbeat detection, DNS
refresh, backoff and full reconnects on web, desktop and mobile clients.
