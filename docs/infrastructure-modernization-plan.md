# Infrastructure modernization plan

**Proposed design, revised 2026-12-21.** This plan describes future work. For
the system as it runs today, see the [operator guide](operator.md). The
original research dates from 2026-10-27, so treat version numbers as
candidates until the release tests pass.

The goal is **one release that covers everything a single region needs**. A
self-hoster should be able to run `kaedectl init` and `kaedectl deploy` on a
Docker host. A production operator can bring a cluster or have Kaede provision
one, and developers keep `make dev` and Tilt. [Multi-region
operation](#13-multi-region-production-future) comes later, as an extension of
Production.

The main decisions are:

- Community, Development and Production ship together. Production supports one
  node or high availability (HA) within a region.
- `kaede_deploy` alone is responsible for application releases. It reuses the
  Python renderer and the upgrade safeguards in `manage.py`. Pulumi is limited
  to two optional projects, for provisioning and cluster services.
- Compose gets one plaintext `.env` with mode `0600`. Setup generates the
  secrets, each service receives only its own values, and backups are
  encrypted.
- Images are signed and not tied to an instance, and `kaedectl` is written in
  Python. Every kind of installation shares the same configuration rules,
  release metadata and recovery procedures.
- Optional services are supported from the first release, but installed only
  when selected. On an existing cluster, suitable services are reused.
- Nothing ships until upgrade, recovery and migration drills succeed. The
  [release criteria](#12-single-region-release) apply to the whole system.

[Profiles](#2-profiles-and-ownership) · [Worker pools](#worker-pools-and-scanners) ·
[Providers](#3-infrastructure-providers) ·
[Platform](#4-provisioning-and-kubernetes-platform) · [Rollouts](#5-shared-deployment-engine) ·
[Existing instances](#migrating-existing-instances) ·
[Compose](#6-community-with-docker-compose) · [Tilt](#7-development-and-tilt) ·
[Images](#8-release-images-and-distribution) · [Networking](#9-single-region-networking) ·
[Recovery](#10-data-availability-and-recovery) · [Installer](#11-installer-and-updates)

## 1. Current state

Production already runs on Kubernetes; commit `d837614` removed the old Compose
deployment. Today's tools use Python and kubectl, with host nginx and Certbot
outside the cluster.

| Area | Existing behavior to account for |
|---|---|
| Manifests | [stack.py](../deploy/kubernetes/stack.py) renders a Kubernetes `List` for production and Tilt. [Third-party images](../deploy/kubernetes/stack.py#L23-L34) use tags. |
| Configuration | [Role mapping](../deploy/kubernetes/stack.py#L179-L197) combines [key lists](../deploy/kubernetes/environment-keys.json), aliases and derived values. Preflight receives the entire environment. |
| Background work | One [worker Deployment](../deploy/kubernetes/stack.py#L425-L458) serves a shared Taskiq stream. Each process also starts a [video poller](../backend/app/tasks.py#L273-L278) when encoding is enabled. ClamAV already runs separately. |
| Edge and voice | [Caddy](../deploy/Caddyfile) trusts a header from [host nginx](../deploy/nginx/kaede.conf.example). The renderer [rewrites routes and builds loopback bridges](../deploy/kubernetes/stack.py#L510-L594). [LiveKit](../deploy/kubernetes/stack.py#L596-L658) uses host networking and host TURN certificates. |
| Storage | PostgreSQL runs in a `postgres:16.14-alpine` StatefulSet. All claims share a class and size, typically on one node with `local-path`. [Backups are manual](operator.md#backup-and-restore-boundary). |
| Images | [manage.py](../deploy/kubernetes/manage.py#L153-L202) builds, imports into K3s or pushes to a registry. Image tags include a digest of the environment. The [frontend build](../frontend/Dockerfile#L41-L62) embeds media origins, addressing, bucket, landing and legal settings. |
| Setup | [setup.sh](../setup.sh) needs a terminal and a ready cluster. It writes `.env`, `.kaede-kubernetes.json` and optional nginx configuration. It [preserves unrecognized settings](../setup.sh#L1509-L1527) and removes selected credentials for disabled features. |
| Updates | [auto-update.sh](../deploy/auto-update.sh) checks a clean Git branch and can rebuild from source. A systemd user timer also supports [notification-only checks](operator.md#scheduling-and-notices). |
| CI and development | [CI](../.github/workflows/ci.yml) uses disposable k3d clusters. The [Tiltfile](../Tiltfile) calls [dev.py](../deploy/kubernetes/dev.py) for local builds, imports, live updates and an optional federation pair. [check.py](../deploy/kubernetes/check.py) uses the same renderer. |

[Current deployments](../deploy/kubernetes/manage.py#L241-L450) verify the
cluster UID, classify migrations, require maintenance for infrastructure
changes, run jobs in order and roll back compatible application failures. The
shared engine has to keep all of these guarantees.

Two constraints apply even to a one-node install. First, Dragonfly holds
Taskiq streams, access grants, gateway sessions and [worker-ID
leases](../backend/app/core/snowflake.py). Second, the database contains a
federation identity protected by `KAEDE_SECRET_KEY`. While the original
instance can still act for that identity, a restored copy must stay isolated
from public peers.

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
managed clusters. The platform project installs whatever is cluster-wide:
operators, controllers, storage drivers and selected shared services.
`kaede_deploy` manages the instance namespace, which includes application
resources, the CNPG `Cluster` and backup declarations, routes, jobs,
application credentials and release history. Controllers then reconcile the
children of those declarations. If Infisical sync is enabled, only its
operator writes the corresponding Secrets.

Compose, Tilt and application operations on a prepared cluster all work
without a Pulumi installation, state backend or cloud account. Platform
changes get their own preview and approval, so an application upgrade can
never change the CNI, recreate nodes or destroy provider resources.

### Shared configuration

[Settings and StorageSettings](../backend/app/core/settings.py#L102-L534) are
the source for application fields. Versioned metadata about those fields is
exported at build time, so the installer doesn't have to import the backend or
its dependencies. Infrastructure inputs and deployment-only fields stay
separate.

- A typed service catalog describes each image, command, port, health check,
  mount, writer status and environment mapping. For each role it records the
  input key, the name inside the container, how the value is derived and how
  sensitive it is. `environment-keys.json` is generated from it during the
  transition.
- For example, only the gateway's own `KAEDE_GATEWAY_SECRET_KEY` becomes
  `KAEDE_SECRET_KEY` inside that container. The API learns whether VoIP is
  available without ever receiving the worker's APNs key, and the scheduler
  gets just the broker URL and log level. [The existing isolation
  tests](../deploy/tests/test_kubernetes.py#L299-L400) must keep passing.
- CI rejects unmapped settings. Using synthetic inputs, it compares the actual
  role environments, mounts, commands, health checks and images on both
  runtimes. The Compose topology stays hand-written, while Kubernetes objects
  are generated.
- Both runtimes share signed `release.json` metadata and the Caddy application
  routes. TLS, trusted proxies, network policy, RBAC, storage and scheduling
  remain specific to each.

### Worker pools and scanners

Worker pools are part of the first single-region release. A **role** is a kind
of work a process can do. A **pool** groups roles into one Kubernetes
Deployment, using the shared backend image. Operators name the pools and can
move any role into its own pool without rebuilding the image.

Small installations default to one combined pool, and [adopted
instances](#migrating-existing-instances) keep their current layout. For new
multi-node installations, setup recommends separate media and video pools so
that encoding jobs can't tie up the workers handling chat. When image matching
is enabled, a dedicated PhotoDNA service is offered too. Every layout has
exactly one scheduler per instance.

#### Worker roles

Each [Taskiq task](../backend/app/tasks.py) maps to one role in the service
catalog. The table also covers work that currently runs inside another task or
in a background loop.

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

[RTC webhooks, voice coordination and extension
callbacks](../backend/app/main.py#L142-L157) stay in the API, and [presence
cleanup](../backend/app/gateway.py#L890-L894) stays in the gateway. Assigning
the `voice` role moves only its queued tasks.

#### Example Production configuration

This excerpt from a proposed `kaede.yaml` assumes all optional roles are
enabled. To combine encoding with other media work, add `video` to
`media.roles` and remove the `encoders` pool. Scanners are placed
independently of the pools.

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

- Without a `workers` override, every enabled role goes into one pool.
  Explicit layouts are validated: unknown roles, duplicate or missing
  assignments, empty pools and replica counts below one are all rejected.
  `kaedectl plan` shows the resolved assignments, and upgrades flag any new
  roles.
- Each pool has its own replicas, process concurrency, CPU, memory, temporary
  storage requests and limits, node selectors and tolerations. Planning
  verifies node capacity and required mounts, including access to the model on
  every eligible node. Scratch space should be sized per [concurrent
  encode](operator.md#video-playback-copies).
- A pool's startup checks, Secrets, mounts and NetworkPolicies are the union
  of what its roles need. Grouping roles therefore widens access, and the plan
  shows by how much. Isolate roles that must not share credentials. On relay
  hosts, provider keys are mounted only in the container running `push`.

#### Routing and media processing

- Each Taskiq role gets a stable Dragonfly stream with a single consumer
  group, and a pool consumes the streams assigned to it. Direct sends,
  retries, sweeps and scheduled work all route through the same catalog.
  Independent groups can't safely share a stream, because the
  [broker](../backend/app/core/task_worker.py) deletes acknowledged entries.
  Pending work must survive cancellation and be reclaimed on restart.
- Only processes assigned `video` poll the
  [PostgreSQL queue](../backend/app/media/video_queue.py).
  `KAEDE_MEDIA_VIDEO_ENCODE_SLOTS` is the instance-wide cap, so producers and
  consumers need the same value; zero also disables enqueueing. Claim expiry,
  stale-result checks and completion notifications work as they do now.
- The [inline image transformations](../backend/app/media/jobs.py#L488-L511)
  move into retryable stages. Each stage receives immutable object references
  and the digest of the scanned bytes. A detached transform must never reread
  a writable staging key. Before publishing a result, it rechecks deletion,
  moderation and digest revocation. Retries preserve shared blob references.

#### Scanner placement

[ClamAV](../deploy/kubernetes/stack.py#L336-L343) stays a private service on
TCP 3310 with its own resources and signature storage. It scans eligible
plaintext from both [local uploads](../backend/app/media/jobs.py#L359-L403)
and [federated fetches](../backend/app/api/media.py#L2423-L2487). Its
readiness and signature freshness are checked separately from worker health.

PhotoDNA can run embedded in combined installations or as a dedicated service.
In dedicated mode, both callers go through an authenticated internal service,
and only the scanner pods get the subscription key and the licensed SDK,
mounted read-only. SDK preflight runs there as well. The [still-image and
animation limits](../backend/app/media/photodna.py#L411-L463) must hold across
replicas.

In either mode, only hashes go to the provider, and case handling and evidence
storage stay with Kaede. If a required verdict is unavailable, uploads stay
inaccessible until a retry succeeds, and remote delivery is blocked.

## 3. Infrastructure providers

All six entry points arrive with the single-region release. Host inventories
and provisioned VMs share the same SSH bootstrap. A provider adapter's job
ends once it has produced a node inventory or a Kubernetes connection, which
keeps cloud-specific branches out of the application renderer.

| Target | Provisioning | Network and storage checks |
|---|---|---|
| Existing Kubernetes | Direct kubeconfig and context. Skip both Pulumi projects on a prepared cluster. | Detect the existing ingress, load balancer, network policies and storage. Report missing capabilities before changing anything. |
| Bare metal | Supply hosts, users, disks and pinned SSH host keys. Use `pulumi-command` for bootstrap. | Check routable addresses, firewall, media ports, failure domains and disk layout. |
| Proxmox VE | `pulumi-proxmoxve` with a tested [bpg provider](https://github.com/bpg/terraform-provider-proxmox) version. | Test clone and cloud-init support, snippet storage and SSH upload. Use the bare-metal network path. Separate replicas across physical hosts. |
| Hetzner Cloud | `pulumi-hcloud` for servers and networks. Dedicated hosts use the SSH path. | Use the [cloud load balancer](https://docs.hetzner.com/networking/load-balancers/faq/) for web traffic, node IPs for voice and hcloud CSI for volumes. |
| OpenStack including OVHcloud Public Cloud | `pulumi-openstack` with a tested cloud-specific configuration. | Probe Octavia, floating IPs, UDP reachability and Cinder support per deployment. |
| AWS | `pulumi-aws` for infrastructure, `pulumi-eks` for managed clusters. | Verify [NLB listeners](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-listeners.html), EBS CSI, zones and media egress cost. |

Provider packages and plugins are pinned together using the [Pulumi
Registry](https://www.pulumi.com/registry/). The provisioning plan shows
billable resources and likely [bandwidth
charges](https://aws.amazon.com/ec2/pricing/on-demand/).

Other clouds, including Google Cloud, Azure and DigitalOcean, can use the
existing cluster or host path. Each has its own limits to check, such as
[DigitalOcean UDP payload
sizes](https://docs.digitalocean.com/products/networking/load-balancers/details/limits/).
A cloud gets a dedicated adapter only once its provision, upgrade and teardown
path is tested.

### Capability checks

What an operator asks for and what a cluster can actually do are recorded
separately. Versioned Pydantic records carry the observed capabilities from
provisioning to deployment.

| Record | Required fields |
|---|---|
| Node inventory | Host identity, verified SSH key, addresses, disks, zone and server, agent or media roles |
| Cluster | Context, `kube-system` UID, namespace, Kubernetes version, permissions, node count and failure domains |
| Storage offers | Class, node locality, capacity enforcement, expansion and snapshot support |
| Networking | Pod and service CIDRs, IP families, CNI, kube-proxy mode, effective NetworkPolicy, reachable load-balancer and media addresses, client IP preservation |
| Platform | Gateway classes and API versions where needed, certificate issuers, CNPG and backup plugin versions, registry mirror and enabled services |

Discovery is read-only to begin with. Active tests are identified separately,
because some create temporary Services that may cost money, and their
resources are removed if a test fails.

Results distinguish unsupported, unknown and verified capabilities. If the
prerequisites for a requested feature can't be verified, the feature is
blocked with an explanation of how to fix it. Three database pods on a single
host, for example, don't count as HA.

## 4. Provisioning and Kubernetes platform

### Two optional Pulumi projects

Both projects use Python `ComponentResource` classes and the [Automation
API](https://www.pulumi.com/docs/iac/concepts/automation-api/) with packaged
`LocalWorkspace` projects. Their dependencies stay out of the base CLI, and
the same programs back both `pulumi preview` and the installer's previews.
Stack outputs are resolved before the inventory is validated. Credential
references travel separately from capability reports, which may be printed.

1. **Provisioning** creates provider resources and exports an inventory or
   managed cluster connection. Operators with existing hosts supply the
   inventory directly.
2. **Platform** bootstraps K3s when required and installs selected shared
   services. On existing clusters it manages only explicitly selected
   components. Check ownership, custom resource definitions (CRDs) and
   controller versions before installing anything.

New managed K3s clusters get
[Cilium](https://docs.cilium.io/en/stable/installation/k3s/) at first boot,
with `flannel-backend: none`, `disable-network-policy`, and
`disable-kube-proxy` for kube-proxy replacement. The bundled Traefik and
ServiceLB are disabled when the managed gateway and load balancer take over.
Secrets encryption at rest is enabled, as is the embedded registry mirror
where it's useful.

Networking has to come up before the storage, gateway and database
controllers, and later steps wait for API discovery, webhooks and controllers
to be ready. Chart versions are pinned, and installations, upgrade hooks and
CRD changes are tested.

An existing cluster keeps its working CNI and ingress. Moving from Flannel to
Cilium is a cluster migration with its own rehearsal and cutover, and a
routine Kaede install must never attempt it.

### Bootstrap and infrastructure recovery

- Pin [SSH host
  keys](https://www.pulumi.com/registry/packages/command/api-docs/remote/command/)
  and transfer credentials into `0600` files. Tokens stay out of cloud-init,
  provider user data, command arguments and logs.
- With the default self-signed CA, the first K3s server starts with a
  generated short token, or K3s creates one. Subsequent servers use the secure
  token, which contains the CA hash. Agents join with a different credential
  and short-lived [bootstrap tokens](https://docs.k3s.io/cli/token).
- For HA, spread the embedded etcd quorum across three independent server
  nodes, or verify the managed control plane's recovery procedure. Back up
  [the matching server token and
  datastore](https://docs.k3s.io/datastore/backup-restore) together, using
  off-cluster etcd snapshots or the SQLite procedure as appropriate. Rehearse
  rebuilding onto clean hosts.
- Keep [Pulumi
  state](https://www.pulumi.com/docs/iac/concepts/state-and-backends/) outside
  the managed cluster: in versioned external S3-compatible storage, in a
  backed-up local backend for a single administrator, or in Pulumi Cloud.
  Protect infrastructure secrets with a separately stored passphrase or a
  cloud KMS. The operator must be able to recover both the state and its
  decryption key after losing the host.
- Persistent resources are protected against deletion and
  replacement. Previews inspect updates and deletes as well as replacements,
  including their effect on volumes and network access. Permission for app
  maintenance never authorizes platform destruction.
- After an interruption, check who still holds the lock, reconcile the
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

Kaede can use an existing Infisical service, or deploy one in its own
namespace with a separate CNPG database and a supported Redis-compatible
store. An HA setup follows the [HA reference
architecture](https://infisical.com/docs/self-hosting/reference-architectures/on-prem-k8s-ha).
Either way it's budgeted and backed up independently of Kaede, and licensing
for the requested features is checked before provisioning.

Infisical's operator syncs one `InfisicalStaticSecret` per role. Key selection
must be verified on the pinned version; otherwise, isolate keys by folder.
Affected pods roll only after the expected secret revision arrives. Two
controllers must never write the same Secret. Tests cover rotation, failed
sync, restart during an outage and a controlled handover to native Secrets.

`ENCRYPTION_KEY` and `AUTH_SECRET` live outside Infisical, with a protected
offline copy. Recovery from the independent database backup and those keys has
to be rehearsed. Community needs no secrets service at all, even after a
reboot.

## 5. Shared deployment engine

The Python package stays under `deploy/`, with `deploy/pyproject.toml` and a
locked uv environment. Templates and configuration assets are packaged with
it, so a release works outside a Git checkout.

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

`kaedectl plan` shows the application diff, migration classification, affected
services, backup requirements and expected interruption. Any requested
infrastructure previews appear separately. The diff compares live resources
with both the last successful release and the target, including deletions and
in-place updates.

StatefulSets, claims, bridges, LiveKit and other persistent or disruptive
changes stay behind the existing [maintenance
boundary](../deploy/kubernetes/manage.py#L205-L217). An upgrade never prunes
volumes or deletes the namespace.

Every operation holds a lock, whether it was started by hand, by a timer or
through a legacy entry point. Compose uses a host lock. Kubernetes uses a
renewable cluster lease, so two management hosts can't deploy at once, and
changes stop if ownership is lost. Progress is recorded separately from the
last successful release. After an interruption, live state and the database
revision are verified before resuming.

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

Use the [existing inspection and export
procedure](operator.md#migrate-an-existing-compose-instance) with the exact
project name. The export stops the source. It produces `backup.json`,
`operator.env`, a database dump and volume archives, none of which are
encrypted, so protect the staging directory. Back up external S3 separately,
and verify checksums and component versions.

What happens next depends on the destination:

- **Kubernetes.** The current [legacy
  restore](../deploy/kubernetes/legacy.py#L175-L214) requires a fresh
  namespace and matching images. Complete the documented `make deploy` and
  verify `kaede-release` before adopting that namespace.
- **Community.** The new importer must convert the export to the portable
  format in isolation, before anything is restored into empty Compose volumes.

Either way, preserve the original `.env` with mode `0600` and keep the source
stopped during cutover.

#### Verify the handover and recover from failure

During a move, the target stays private and external delivery is blocked. Run
`kaedectl status` and `kaedectl doctor`, then verify the original domain and
signing key, owner login, message history, attachments, queued work, gateway
reconnection and enabled voice features. Open traffic only after these checks
pass and the source can no longer resume writes or contact peers. Verify
backup scheduling as well. The previous update policy is restored on the
target alone, including notification-only or fully disabled operation.

If adoption fails before the first upgrade, verify that the live state is
unchanged, release the lock and return management to `manage.py`. Disable any
new updater before restoring the original update policy.

If a move fails, the unchanged source can restart only after the target is
isolated and confirmed to have accepted no new writes. After new writes or an
incompatible schema change, keep writers stopped, follow the [recovery
procedure](#portable-encrypted-recovery-set) and reconcile changes before
switching back. Retain the old volumes until recovery is proven.

## 6. Community with Docker Compose

All a fresh Linux host needs is Docker with Compose, and `kaedectl`. The
installation uses signed release assets, persistent volumes and automatic
container restarts, with no local checkout, Kubernetes, Pulumi or secrets
service.

```sh
kaedectl init
kaedectl deploy
```

`init` asks for the domain, storage, email and optional features, checks DNS,
ports and disk, and writes the configuration. `deploy` verifies and pulls the
selected release, follows the [rollout
procedure](#rollout-and-failure-handling) and, once everything is ready,
prints the command that creates the owner account. Both commands must be safe
to rerun.

### One operator file

**`.env` is the only Compose configuration file an operator maintains.** It
holds ordinary settings and secrets in plaintext, so rebooting the host needs
no decryption prompt. Mode `0600` limits file access, but administrators of
the host or the Docker daemon can still read runtime credentials.

- First setup generates independent random credentials, including the
  application, gateway and safety evidence keys, and derives matching database
  and broker URLs. Reruns preserve established values. If a durable key is
  missing on an existing install, setup stops so it can be recovered.
- The file is parsed as data, using the [existing literal
  rules](../deploy/validate_deploy_env.py#L135-L177). Duplicate names, unsafe
  ownership or permissions, symlinks and hard links are refused. Writes are
  locked, staged with mode `0600`, validated and swapped in atomically.
  Unknown settings are preserved but never exposed to containers. The file
  stays out of source control, image builds, logs and support bundles.
- Compose runs with a sanitized environment and [implicit file loading
  disabled](https://docs.docker.com/compose/how-tos/environment-variables/envvars/#compose_disable_env_file).
  Validated values fill an explicit `environment` mapping for each service,
  with no blanket `env_file` imports, whole-file mounts or persistent per-role
  copies. The preflight job gets only its declared inputs, and the [preflight
  checks](../backend/app/cli.py#L38-L155) are adapted to the actual proxy and
  certificate arrangement.
- [Compose
  interpolation](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)
  is tested with dollar signs, quotes, spaces, hashes, equals signs, JSON,
  empty values and conflicting shell variables. Synthetic credentials are
  inspected inside each service. Configuration diffs never print resolved
  secrets.
- Every backup archive is encrypted, including its copy of the original
  `.env`. Backup setup accepts an existing public key or walks the operator
  through generating one and exporting the private key offline. Only the
  public key is saved in `.env`, and scheduled backups and normal restarts
  never need the private key.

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

- Database, broker, scanner, bundled search and Garage ports are never public.
  Roles get outbound access only if they need it, for ACME, scanner updates,
  external storage, federation, email and push. Tests confirm that unrelated
  services can't reach private data endpoints.
- PostgreSQL uses the official Debian image. Garage or external S3,
  Meilisearch, LiveKit and monitoring come from the selected configuration.
  Host mounts for [PhotoDNA](operator.md#installing-the-sdk) and vendor
  extensions are validated when those are enabled.
- Caddy either takes ports 80 and 443 with ACME, or binds to loopback behind
  an existing trusted proxy. It must meet the edge requirements in section 9.
  LiveKit's host networking needs explicit control-plane connectivity from the
  containers and restricted public media ports. It receives just the TURN
  certificate and key, read-only. Issuance, renewal and controlled reload are
  tested.
- `preflight`, `migrate` and `storage-init` are one-shot services, and a
  configuration change recreates only the affected containers. API and worker
  startup budgets include at least the [60-second lease
  quarantine](../backend/app/core/snowflake.py#L75-L104). The actual
  interruption for single-replica upgrades and WebSocket reconnections is
  measured.
- `kaedectl backup schedule` schedules encrypted backups. Restore and
  Compose-to-Kubernetes migration use the same recovery format, described in
  section 10. The [legacy Compose
  export](operator.md#migrate-an-existing-compose-instance) stays available
  for installations that predate the Kubernetes conversion.

## 7. Development and Tilt

Day-to-day development shouldn't change. `make dev`, `make dev-federation`,
`make dev-down` and the existing acceptance targets keep working throughout,
as do per-checkout k3d names, loopback ports, custom CIDRs, Flannel and the
optional alpha/beta pair. Stopping the cluster must preserve its data.

- Tilt keeps `custom_build`, `skips_local_docker`, `live_update` syncs,
  `fall_back_on` lists and the uvicorn, Taskiq and watchfiles reload paths.
  `make tools` installs a pinned uv alongside kubectl, k3d and Tilt, and the
  Tiltfile runs `uv run --project deploy deploy/kubernetes/dev.py`.
- CNPG is installed once per dev cluster, with one `Cluster` per namespace and
  `enablePDB: false`. Migrations wait for the database to be ready.
  `k8s_kind('Cluster', pod_readiness='wait')` needs testing against the pinned
  versions. `kaedectl dev migrate-db` performs a verified dump and import,
  keeping the old StatefulSet and data available during the transition.
- The normal loop doesn't depend on Pulumi, published Kaede images,
  monitoring, Infisical or the production backup plugin. Managed networking
  and gateway options are exercised in dedicated parity runs. Before
  `CNI=cilium` is offered, the required bpffs mounts must be validated on the
  pinned k3d version.
- To accept the change, run `tilt ci` on a fresh cluster, verify frontend and
  backend live updates, and keep the [disposable acceptance
  checks](development.md#acceptance-checks) passing.

## 8. Release images and distribution

### Instance-independent builds

1. The landing variant, legal fields, browser media and upload origins,
   attachment bucket and addressing style move out of the build and into
   validated runtime settings, sharing validation with
   [validate_deploy_env.py](../deploy/validate_deploy_env.py). A same-origin
   API serves an explicit allowlist of public values. The settings object
   itself must never be serialized, and a cached configuration must never be
   served for a different host. One image is tested against two different
   instances.
2. SvelteKit's hash-based script policy and an explicit `connect-src` stay in
   [vite.config.ts](../frontend/vite.config.ts#L29-L62). Removing
   `connect-src` would activate the [default-src
   fallback](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy/connect-src),
   and an additional [edge policy can only restrict access
   further](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy#multiple_content_security_policies).
   Federation still needs HTTPS and WSS, so exact upload origins are validated
   at runtime, and local HTTP origins are handled in the dev profile.
   [verify-csp.mjs](../frontend/scripts/verify-csp.mjs) and
   [media-csp.mjs](../frontend/scripts/media-csp.mjs) need updating. Uploads,
   remote media, voice and Turnstile are tested in a browser through each
   edge.
3. Images carry version tags but deploy by digest, and the environment hash
   disappears from image names. A configuration change reaches only the
   affected services, through versioned Secrets, ConfigMaps or Compose
   environment changes.
   [KAEDE_SOFTWARE_VERSION](../backend/Dockerfile#L39-L40) is set explicitly
   to the server release version.

With the API approach, custom legal text is rendered client-side. If crawlers
need to see it on first load, test startup HTML templating with the same
script hashes and public field allowlist before changing the default.

### Publishing and verification

`server-release.yml` runs on protected `server-vX.Y.Z` tags. It publishes
GitHub releases with
[`--latest=false`](https://cli.github.com/manual/gh_release_create), as the
[SDK workflow](../.github/workflows/sdk-publish.yml#L102-L105) does, and
server releases have their own signed channel index. A server-only release
must leave the [desktop updater
URL](../desktop/tauri/src-tauri/tauri.conf.json#L63-L66) serving the current
client manifest.

| Step | Required result |
|---|---|
| Build | Buildx runtime images for Linux amd64 and arm64. Smoke-test ffmpeg, libvips, rembg and ONNX dependencies on both architectures. |
| Scan | Scan each platform image and dependency locks. Fail on unapproved high-severity findings. Verify scanner coverage for the selected bases. |
| Attest | Generate BuildKit SBOMs and provenance, plus [GitHub attestations](https://github.com/actions/attest). Keep instance credentials out of builds and provenance. |
| Mirror | Pin third-party image digests, retain upstream provenance and mirror permitted artifacts to a separate GHCR namespace. Check each platform manifest. |
| Sign | Use short-lived publishing credentials and keyless cosign signatures bound to the repository, workflow and release ref. Verify artifacts against an independently distributed trust policy before use. |
| Publish | Sign `release.json`, CLI binaries, deployment assets and checksums. Include source revision, image digests, minimum installer and upgrade versions, migration paths, hashes and ordered parents. Update the signed channel index only after verification. |

Release images are public by default; private registries use scoped pull
credentials. Every supported release is preserved along with its platform
manifests, signatures, attestations and rollback dependencies. Disposable
development builds are kept apart, so that age-based cleanup can't remove
something a release refers to. Retention is tested on a copy before deletion
is enabled.

Untrusted signatures, revoked digests, incompatible paths and stale channel
updates are all rejected. Rehearse withdrawing a compromised release and
replacing it from a known good source. Signed artifacts are verified on a
clean host, including the exact cosign bundle format against the pinned
Kyverno `ImageValidatingPolicy` in audit and enforcement modes.

### Image distribution

- Managed multi-node K3s uses [embedded
  Spegel](https://docs.k3s.io/installation/registry-mirror). Set
  `embedded-registry: true` and configure `registries.yaml` mirrors on all
  nodes. Restrict peer TCP 5001 and 6443 to the cluster and management paths
  as appropriate, and share private images only within the intended trust
  boundary.
- Other clusters use their existing registry or cache, and Community uses the
  local Docker image store. Kaede doesn't install another registry server.
- `kaedectl images export` and `images import` support offline installs. They
  transfer a bundle of pinned images, release assets and verification
  material. A registry outage is tested with both a warm cache and a new node.
  Missing digests are reported before a healthy service is stopped.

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

- **Community.** Public Caddy terminates TLS and serves the shared routes. It
  must provide every control below, including pre-authentication limits, so
  the selected build's capabilities need verifying. If a single proxy can't
  pass the tests, a tested front proxy and internal Caddy stay in place until
  it can.
- **Existing Production.** Host nginx and internal Caddy stay during adoption.
  Alternatively, validate the cluster's existing ingress against the same
  tests.
- **New managed Production.** Envoy Gateway handles TLS, connection and
  request limits. Behind it, internal Caddy handles application routing and
  media authorization. This setup uses cert-manager and pinned, compatible
  Gateway API CRDs, with Cilium's Gateway controller disabled. A single edge
  can be evaluated against the same tests. Consolidate only when all controls
  pass, and then remove the redundant controller from the managed
  installation.

Use a provider load balancer when there is one. On bare metal or Proxmox, use
[Cilium LB IPAM](https://docs.cilium.io/en/stable/network/lb-ipam/) with BGP
where available, or [L2
announcements](https://docs.cilium.io/en/stable/network/l2-announcements/) on
suitable networks.

L2 announcements conflict with `externalTrafficPolicy: Local`, so test
`Cluster` with client IP preservation across nodes. If the topology loses
client addresses, choose a verified alternative, such as BGP with `Local` or a
trusted load balancer with PROXY protocol. An unsafe combination is rejected.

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

A multi-node [LiveKit
deployment](https://docs.livekit.io/transport/self-hosting/distributed/) needs
shared Redis-compatible state, and each room must fit on one node. Dragonfly
is an option for that state only once its compatibility and isolation are
verified. Call interruption during media node loss is measured separately from
API readiness.

### Address allocation

Before bootstrap, proposed ranges are checked against existing node, LAN,
provider, VPN, pod and service networks. Existing clusters keep the ranges
they have. For new networks, the examples below use region number `n` from 1
to 9, with a dedicated, routable load-balancer pool outside the pod and
service CIDRs.

| Range | Production example for region 1 | Rule | Development |
|---|---|---|---|
| Pods | `10.101.0.0/16` | Second octet `100 + n` | `10.52.0.0/16` |
| Services | `10.201.0.0/16` | Second octet `200 + n` | `10.53.0.0/16` |
| Private load balancers | `10.240.1.0/24` | Third octet `n` in `10.240.0.0/16` | None |

Dual-stack has to be chosen at cluster creation, with both CIDRs and the CNI
configured consistently. Private IPv6 uses a random ULA /48 per installation
and a /56 per region. Publish AAAA records only after testing public
reachability. If Cilium is used, reserve a unique cluster ID per region.

## 10. Data availability and recovery

Each supported topology needs two targets: the most data it can afford to lose
(RPO) and how long restoring usable service may take (RTO). Agree on them
before testing, then publish the measured results with the hardware, data size
and workload. Measurements include reconnects and pending work, because a
promoted database doesn't by itself mean the service has recovered.

### PostgreSQL and object storage

PostgreSQL stays at version 16 through the migration. The chosen CNPG, Barman,
cert-manager and Kubernetes versions are tested together. A major upgrade is
scheduled separately, after validating [the upgrade
path](https://cloudnative-pg.io/docs/1.30/postgres_upgrades/).

| Profile | Database and objects | Recovery |
|---|---|---|
| Community | Plain PostgreSQL, single-node Garage or external S3 | Restore the latest verified archive on a clean host. Host loss interrupts service. |
| Development | One CNPG instance, disposable Garage | Recreate from fixtures or import a developer export. |
| Production on one node | One CNPG instance, Garage or external S3 | Off-host base backups, WAL archive and object versions. Rebuild the node or restore elsewhere. |
| Production with HA | Three CNPG instances spread across failure domains, three-node Garage with replication factor three or resilient external storage | Test database promotion, object quorum, replacement of lost replicas and whole-service recovery after node loss. |

- For HA, test [synchronous
  replication](https://cloudnative-pg.io/docs/1.30/replication/) with `method:
  any`, `number: 1` and `dataDurability: required`. Writes may block without
  an eligible standby, and acknowledgement by one standby doesn't guarantee
  that the surviving promotion candidate is current. Test [failover
  quorum](https://cloudnative-pg.io/docs/1.30/failover/#failover-quorum-quorum-based-failover)
  too, and refuse unsafe promotion during partitions. Measure detection,
  shutdown, promotion and application reconnection under load.
- Migrations connect directly to the `-rw` Service. If connection
  pressure warrants PgBouncer, start in session mode and test asyncpg prepared
  statements and [advisory locks](../backend/app/db/partitions.py#L58).
- Class and size are chosen per volume. `local-path` suits single-node and dev
  installs, with free-space alerts. For HA, use tested node-local LVM or ZFS
  with database replication, or a provider CSI driver, and avoid introducing
  Ceph or Longhorn. Verify capacity limits, expansion, snapshots and actual
  placement. Replicas on the same physical host share its failure risk, and
  backups belong in a separate failure domain.
- The Alpine StatefulSet moves by [logical
  import](https://cloudnative-pg.io/docs/1.31/database_import/) with
  `initdb.import` and `type: microservice`, or by a rehearsed dump and
  restore. Allow for musl/glibc collation differences. Verify extensions,
  indexes, row counts, sequences and schema head, and measure the outage on a
  realistic copy. Keep the original volume offline. Once writes begin,
  switching back requires reconciliation.
- Rehearse recovery from corruption into a new cluster at a chosen time, and
  reconcile attachment references against object versions from that time.
  Replication and snapshots don't replace independent copies.

### Dragonfly and application recovery

In an HA installation, edge, frontend, API, gateway and worker replicas are
spread across nodes, with enough spare capacity to run after losing one. While
the scheduler is being rescheduled, only one may enqueue periodic work.
Scanner availability, search reindexing and voice recovery are checked
separately, and the results should say which features stay unavailable when a
dependency fails.

[Today's single Dragonfly replica](../deploy/kubernetes/stack.py#L291-L306) is
a failure point for all writers. Community and single-node Production keep
using snapshots. HA requires a replicated service with a stable endpoint and
verified isolation of the old primary. An existing service or the [Dragonfly
operator](https://github.com/dragonflydb/dragonfly-operator) should be
evaluated only for this topology. If two independent stores can issue active
leases during a partition, the setup isn't HA and must be rejected.

1. On uncertain renewal, the
   [worker lease](../backend/app/core/snowflake.py#L150-L193) stays lost. Stop
   affected consumers and restart or safely reacquire leases in the
   [API](../backend/app/main.py#L125-L150) and
   [workers](../backend/app/tasks.py#L247-L278). Preserve the full quarantine.
   A successful ping or liveness probe alone cannot restore readiness.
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

Scheduled backups, maintenance and moves from Community to Production all use
the same versioned archive. Continuous PostgreSQL backup complements it. The
[existing backup boundary](operator.md#backup-and-restore-boundary) applies to
the whole instance.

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

The installer uses Python, Typer and Rich. Prompts are line-based with hidden
secret entry, and plain output works over SSH, in scripts and with screen
readers. Prompts stay separate from the validated commands underneath, so
interactive setup, unattended use and the optional infrastructure projects all
share the same models.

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

- Community uses one `.env`. Production uses a versioned `kaede.yaml` for
  non-secret topology and references to credentials. Importing existing files
  must not lose operator settings or silently change an established domain.
  The compatibility environment is kept during migration.
- `--config` selects an input file, `--non-interactive` reports all missing
  fields together, and `--yes` confirms an otherwise valid plan. `--output
  json` and distinct exit codes tell apart validation, preflight, failed
  rollouts, successful rollback and manual recovery. Every output mode redacts
  sensitive data, including `--debug`.
- Only keys with a tested transition can be rotated. `KAEDE_SECRET_KEY` and
  `KAEDE_SAFETY_EVIDENCE_KEY` are preserved through upgrades. Root material
  can be exported only through a protected recovery procedure.
- `doctor` checks DNS, reachability, certificates, disk, clock skew, actual
  readiness, schema head, backup age, queue health and voice connectivity. It
  also reports ready replicas per pool, backlog and oldest pending job per
  role, active video slots and scanner health. A failed check comes with an
  explanation and the next command to run. `logs <role>` finds the right pool
  by itself. Support bundles exclude credentials, private media and signed
  URLs.

### Packaging and update channels

`kaedectl` is distributed as signed
[PyApp](https://ofek.dev/pyapp/latest/config/installation/) binaries for Linux
amd64 and arm64, with macOS and Windows management clients, and through `uv
tool install kaedectl`. A pinned bootstrap script verifies the CLI before
running it. The binaries bundle the interpreter, locked base dependencies and
runtime assets.

Measure the download size and the first run on a clean machine. Before
claiming offline startup, test outside Git with empty caches and networking
disabled. Docker, kubectl and optional Pulumi requirements are documented
separately, and verified provider tools are fetched only for infrastructure
operations.

A signed release channel replaces Git fast-forwards. [Notification-only
operation](operator.md#scheduling-and-notices), intervals, jitter, backup
hooks and one local notice per revision all carry over. Signed metadata is
inspected without running candidate code. The source hash is kept for [notice
deduplication](../backend/app/admin/system_notices.py#L128-L140), while the
version and the correct operator commands are shown separately. `upgrade
--auto` applies compatible releases only, and everything else produces a
maintenance or review notice. Forks can keep using `deploy --build` and local
K3s imports.

## 12. Single-region release

These eight workstreams run in parallel against one release candidate. The
service catalog, signed release format, capability records and backup format
have to be agreed first. Until real artifacts exist, each workstream uses
fixtures. Everything is then integrated and tested together before
publication.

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

- Record minimum and recommended CPU, memory, disk and bandwidth per topology,
  using representative concurrent clients, message rates, uploads and calls.
  Report latency, resource headroom, reconnect time and upgrade interruption
  with the measured load, and account for optional services.
- The tests in sections 9 and 10 settle the edge implementation, HA broker
  isolation and task recovery rules. Publish the supported combinations of
  provider, storage, networking, add-ons and versions, and block unsupported
  ones during planning.
- Review the threat model and recovery instructions alongside each feature.
  Exercise compromised signing credentials, registry loss, a lost host,
  corrupt storage, leaked or missing secrets and interrupted upgrades. An
  offline root-key recovery drill is required, because losing every copy of a
  required decryption key can make data permanently unreadable.
- Update the README, operator, setup, development and architecture guides
  before release, with limits and recovery steps for each profile. The old
  scripts and Make wrappers stay for a deprecation cycle. They're retired
  after verified migration coverage and a documented fallback, regardless of
  multi-region work.

## 13. Multi-region Production (future)

This work starts when a second region has a defined recovery goal and an
operator who can run a failover drill. The design keeps one independent
cluster per region, with **one region accepting writes** and the others as
warm standbys. Application requests always travel to the active region, so
distant users still pay for that round trip. Regional voice can be evaluated
separately.

Nothing in the first release needs the cross-region services below. Future
`kaedectl region add`, `region status` and `region promote` commands should
reuse the same platform and deployment engine per region, but they stay out of
the initial CLI.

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

Use an existing private link where there is one. For independent providers,
test [NetBird site-to-site
networks](https://docs.netbird.io/use-cases/remote-access/site-to-site) with
two routing peers per region, advertising only the private load-balancer pools
from section 9. Pods need no NetBird client. Database replication, optional
Garage RPC, secret-store replication, voice control, webhooks and metrics each
get an explicit rule. Masquerading hides the original address, so replication
authenticates with TLS client certificates.

Test peer loss in both directions, route priorities, large transfers and TCP
MSS clamping at the measured tunnel MTU. Then take management offline and test
existing tunnels, fresh handshakes and route changes. Compare hosted and
self-hosted management, including current licensing for redundant management
servers. Cluster Mesh is worth revisiting only if direct node reachability is
available.

DNS can start as an operator-controlled change at the current provider. For
more routing control, evaluate two or more PowerDNS authoritative servers in
separate failure domains. `chat.example.com` should only ever resolve to the
active region. Health checks may choose among that region's addresses, but
they must never promote a standby, even when all addresses fail. Test what
happens when everything is down.

The active record is updated through the DNS provider API only as part of the
controlled switch below. Include media and enabled push hostnames in the
cutover, and check every authoritative server.

- With [PowerDNS Lua records](https://doc.powerdns.com/authoritative/lua-records/index.html),
  enable Lua only for trusted zones. DNSSEC for these dynamic records
  requires live signing. Rehearse key rotation, delegation and fallback to
  static records with a valid chain.
- Probe each ingress directly with the production host and TLS name. Route
  `/health/ready` explicitly to the [API](../backend/app/main.py#L366-L382)
  before the [SPA fallback](../deploy/Caddyfile#L60-L62). Require the expected
  readiness response. Test a failed API while the frontend still serves HTML.
- Try `ifurlup` for ingress and `ifportup` for voice signaling alongside
  real media probes. Test 30–60 second TTLs across authoritative servers,
  resolvers and client caches. Measure time to reconnect. Evaluate GeoIP,
  MMDB data and EDNS Client Subnet for voice only if needed. Resolver
  location can differ from user location.

### State and recovery limits

PostgreSQL uses [CloudNativePG replica
clusters](https://cloudnative-pg.io/docs/1.31/replica_cluster/) with a
distributed `spec.replica` topology. Start with three database instances in
the active region and one to three per standby. Match roles and credentials,
test streaming and recovery from the WAL archive, and give each region a
separate archive destination. Backups must be reachable after losing the
source region. Replicas can copy corruption, so independent backups and
rehearsed point-in-time recovery are still needed.

For objects, compare external S3 replication with Garage spread across regions
before choosing a design. Measure write latency, quorum after region loss,
replication lag and delete propagation, and check database references against
recoverable object versions, including private media. For Infisical, test
restoring its own database and offline root keys into an inactive standby.
Check licensing before using [Infisical multi-region
replication](https://infisical.com/docs/self-hosting/guides/replication).

Recovery time and allowable data loss are set separately for PostgreSQL,
objects, secrets and queued work. Database lag alone can't tell you how much
application data might be lost. Section 10's Dragonfly recovery checks apply
here too: verify worker leases, pending jobs and duplicate handling before
resuming delivery.

### Switching regions

Promotion stays manual. Kaede has one federation identity, so a second live
sender can affect peers even while the old region is absent from public DNS. A
link failure should therefore raise an alert and leave the writer unchanged.
Deployments and promotions are serialized across management hosts, and the
active region, last completed step and evidence are recorded outside both
clusters.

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

Start the target in maintenance mode and verify that there's one writable
database and one authorized sender. Through the target edge, test logins, a
write, attachment access, worker processing and gateway reconnection. If
Dragonfly is cold, also test fresh identification and full state
synchronization. Only after all of this passes, switch DNS and open traffic.

Keep former writers and outbound delivery disabled at the old site. After a
disaster promotion, rebuild it as a replica before reconnecting it. Once the
new region has accepted writes, moving back takes a fresh planned switchover.
Rehearse failure mid-promotion, stale clients, an isolated writer returning,
and failback with a federation peer checking for duplicates.

### Regional voice

Kaede already supports [regional Cinnamon
endpoints](administration-and-developer-portals.md#voice-and-video-rtc). For
built-in voice there are two options to compare: independent LiveKit
deployments with regional Redis and `lk-<region>` names, or [LiveKit's
distributed
routing](https://docs.livekit.io/transport/self-hosting/distributed/). Each
room must be sized for one node. Don't assume any media relay or latency
benefit until signaling, TURN and media paths have been verified across
regions.

The built-in [production
settings](../backend/app/core/settings.py#L1206-L1216) and [federation
validation](../backend/app/voice/service.py#L173-L204) currently require the
authority host. Before issuing grants for regional names, define how to
authenticate regional endpoints and reject arbitrary URLs.

[Room placement](../backend/app/voice/livekit.py#L205-L221) persists the endpoint
and credentials, so rejoining can fail when the saved endpoint is unreachable.
The design has to say how to isolate an old room, reassign it once, issue
fresh tokens and ignore late webhooks. Test concurrent rejoins, moderation,
encrypted calls and recovery after losing a voice region. Measure heartbeat
detection, DNS refresh, backoff and full reconnects on web, desktop and mobile
clients.
