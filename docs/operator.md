# Operator guide

Use this guide to configure, monitor, back up, and upgrade a Kaede instance.
For a new deployment, start with the [README setup steps](../README.md#setup).
The [setup wizard reference](deployment-wizard.md) explains each wizard choice
and generated file.

[Configuration](#secrets-and-initial-configuration) · [Storage](#object-storage) ·
[Backups](#backup-and-restore-boundary) · [Upgrades](#upgrade-and-rollback) ·
[Federation](#federation-allowlists-and-blocklists) · [Monitoring](#observability-boundary)

## Hosts, certificates, and ports

Host nginx owns public TCP 80/443. With bundled Garage, the certificate must
cover both `chat.example.com` and `media.chat.example.com`; external S3 needs
only the main name. If you change the edge port by hand, update both `.env`
and the nginx upstream.

LiveKit uses host networking and runs only when `KAEDE_VOICE_ENABLED=true`
(otherwise the edge returns 404 for `/livekit`). With kaedectl, omit both TURN
paths to disable the relay. Some restricted networks require TURN for calls.
To enable it, set `LIVEKIT_TURN_CERT_PATH` and `LIVEKIT_TURN_KEY_PATH` to
absolute host paths. For kaedectl installations, set
`settings.LIVEKIT_TURN_DOMAIN` to a dedicated DNS name such as
`turn.example.com`. The certificate must cover this name. Omitting it
preserves the existing instance hostname.

LiveKit advertises TURN over TLS on TCP 443 even when it listens on 5349.
Forward public TCP 443 for the TURN name to the media node's TLS listener.
Use a separate public IP or a TCP proxy with TLS passthrough that selects
the backend by SNI when sharing an IP with HTTPS. A DNS alias alone sends
both services to the same listener. Keep the HTTPS and TURN names distinct
for SNI routing. Label the selected Kubernetes node `kaede.media=true`.
Run `kaedectl doctor --public` to check public DNS, certificate validation
and a STUN Binding response on 443. Verify a relay-only call separately.

Compose
resolves certificate symlinks during rendering. After renewal, render again
and recreate LiveKit so it mounts the renewed files.

| Setting | Default | Exposure |
| --- | --- | --- |
| Internal Caddy edge | `127.0.0.1:18081` | Loopback only |
| API diagnostic binding | `127.0.0.1:18082` | Loopback only |
| `LIVEKIT_CONTROL_PORT` | TCP 7880 | Block externally |
| `LIVEKIT_RTC_TCP_PORT` | TCP 7881 | Public, when voice is on |
| `LIVEKIT_RTC_UDP_PORT` | UDP 7882 | Public, when voice is on |
| `LIVEKIT_TURN_TLS_PORT` | TCP 5349 | Forward public TCP 443 here when TURN is on |
| `KAEDE_TURN_UDP_PORT` | UDP 13478 | Public, when TURN is on |

Open the public voice ports in both host and provider firewalls. Each
LiveKit process on a host needs its own five ports; see
[voice ports](deployment-wizard.md#voice-ports).

## Secrets and initial configuration

The recommended path is the interactive setup wizard:

```sh
make setup
```

See the [setup wizard reference](deployment-wizard.md), then follow
`deploy/generated/README.txt`.

For a manual setup, copy the template, keep it private, never commit it, and
replace every placeholder:

```sh
cp .env.example .env
chmod 600 .env
```

You'll also need `.kaede-kubernetes.json` with `kubeconfig`, `context`,
`namespace`, `cluster_uid` (the kube-system namespace UID), and
`image_repository`.

A hand-maintained `.env` from an older setup may still carry the old defaults
`KAEDE_FEDERATION_HISTORY_MAX_MESSAGES=250000` and a 20 GiB
`KAEDE_MEDIA_REMOTE_CACHE_BYTES`. Backend defaults are 2,000,000 and 100 GiB.
Remove the old lines to inherit them, or set values that fit your PostgreSQL
and object-storage capacity.

## Public landing and operator policies

`KAEDE_LANDING_PAGE=default` keeps the project homepage. Use
`KAEDE_LANDING_PAGE=custom` only after reviewing the policy copy for your
jurisdiction and setting all six public fields:

| Variable | Value |
| --- | --- |
| `KAEDE_LEGAL_INSTANCE_NAME` | The instance name users recognize |
| `KAEDE_LEGAL_OPERATOR_NAME` | The operator's real legal identity |
| `KAEDE_LEGAL_CONTACT_EMAIL` | A monitored address for legal, privacy, and account-access requests |
| `KAEDE_LEGAL_EFFECTIVE_DATE` | A real `YYYY-MM-DD` policy date |
| `KAEDE_LEGAL_MINIMUM_AGE` | An integer from 1 through 120 |
| `KAEDE_LEGAL_JURISDICTION` | The governing jurisdiction chosen by the operator and its counsel |

The API publishes these fields at `/api/v1/public-config`. Deployment
validation rejects incomplete or malformed policies. Apply changes to the
API and reload the page. You can keep the same frontend image. Update
`KAEDE_LEGAL_EFFECTIVE_DATE` whenever the policy text changes, including
through a Kaede release.

With the fields set, signup requires agreement to the terms and privacy
policy. Without them, there's no agreement step, and `/terms` and `/privacy`
say no policy is published. Deploy the frontend and API together. The 0.1.104
mobile apps show the policies in their verification window. If loading
fails, check that `/api/v1/public-config` returns the six fields and that
`/terms.html` and `/privacy.html` serve the matching policy templates.

Check the policy against how deletion works before you publish it. Users can
delete content or their account in Settings after re-entering their password
and any MFA code; guild and developer-team owners must transfer or delete
those first. The identity row keeps the email and username reserved,
child-safety records stay until their retention ends, and removal on other
instances is best effort. The supplied policy sends privacy requests to
`KAEDE_LEGAL_CONTACT_EMAIL` and doesn't promise that contacting the operator
deletes stored or federated data. Kaede has no account export or migration.

### Support form

The custom homepage links to `/support`, which emails requests to
`KAEDE_LEGAL_CONTACT_EMAIL`. Set that address in the API runtime too, and
configure the email worker: `KAEDE_EMAIL_BACKEND=mailtrap_api` with
`KAEDE_MAILTRAP_API_TOKEN`, or `smtp` with `KAEDE_SMTP_URL`, plus
`KAEDE_EMAIL_FROM_ADDRESS`. The worker and scheduler must be running.

Requests are encrypted in the outbox, retried for up to seven days, and
cleaned up seven days after that. The form is off when the recipient is unset
or email is disabled. It uses Turnstile when configured and allows three
requests per hour per IP and 100 per hour per instance. Visitor addresses
aren't verified.

## Manual environment configuration

Before starting any service, validate the file:

```sh
make env-check
```

It rejects duplicate assignments, group- or world-readable files, placeholder
credentials, disabled malware scanning, and invalid settings. Preflight during
`make deploy` also rejects unknown `KAEDE_` settings. For another file, pass
`ENV_FILE=/absolute/path/to/kaede.env` to both validation and deployment.

Generate a different value for every line:

```sh
openssl rand -base64 32 | tr '+/' '-_'       # KAEDE_SECRET_KEY
openssl rand -hex 32                          # KAEDE_PROXY_SECRET
openssl rand -hex 32                          # KAEDE_EDGE_SECRET
openssl rand -base64 32 | tr '+/' '-_' | tr -d '=' # KAEDE_GATEWAY_SECRET_KEY
openssl rand -hex 32                          # KAEDE_ADMIN_TOKEN (optional)
openssl rand -hex 24                          # POSTGRES_PASSWORD
openssl rand -hex 32                          # DRAGONFLY_PASSWORD
openssl rand -hex 32                          # GARAGE_RPC_SECRET
openssl rand -hex 32                          # GARAGE_ADMIN_TOKEN
printf 'GK%s\n' "$(openssl rand -hex 16)"     # KAEDE_MEDIA_S3_ACCESS_KEY (Garage)
openssl rand -hex 32                          # KAEDE_MEDIA_S3_SECRET_KEY (Garage)
openssl rand -base64 32 | tr '+/' '-_' | tr -d '=' # GRAFANA_ADMIN_PASSWORD
printf 'LK%s\n' "$(openssl rand -hex 8)"      # LIVEKIT_API_KEY
openssl rand -hex 32                          # LIVEKIT_API_SECRET
openssl rand -hex 32                          # KAEDE_SEARCH_MASTER_KEY (when search is enabled)
```

Put the PostgreSQL password in both `POSTGRES_PASSWORD` and
`KAEDE_DATABASE_URL`, and the Dragonfly password in both `DRAGONFLY_PASSWORD`
and `KAEDE_DRAGONFLY_URL`. Set the public HTTPS `KAEDE_APP_URL` and the email
credentials. For voice, set `KAEDE_VOICE_ENABLED=true`,
`KAEDE_VOICE_PUBLIC_URL=wss://<domain>/livekit`, the LiveKit keys, the five
ports, and the certificate paths; the port in `KAEDE_VOICE_LIVEKIT_URL` must
match `LIVEKIT_CONTROL_PORT`.

Keep `KAEDE_SECRET_KEY` with each database backup. It decrypts the instance
signing key, pending outbox mail and other protected data in PostgreSQL.
Change it only through [isolated restore](#backup-and-restore-boundary).
Keep the separate `KAEDE_GATEWAY_SECRET_KEY` too, which lets the gateway run
without the master key.

## Optional services

### GIF search and Turnstile

`KAEDE_KLIPY_ENABLED=true` with a private `KAEDE_KLIPY_API_KEY` enables the
GIF picker. `KAEDE_TURNSTILE_ENABLED=true`, `KAEDE_TURNSTILE_SITE_KEY`, and
the private `TURNSTILE_SECRET` require Turnstile at registration and after a
failed sign-in. Signed-out reports on [public forums](#public-forums) use it
too. Keep the API key and secret in backend environments only.

### Stickers

Guild stickers go through the normal scanned media pipeline, bounded by
`KAEDE_MEDIA_STICKER_LIMIT` (per guild) and `KAEDE_MEDIA_MAX_STICKER_BYTES`
(per file). Cropping is always available and keeps GIF animation.

Background removal needs extra worker memory and a local copy of the
Bria RMBG 2.0 ONNX model. Before enabling it, place the verified model at
`/models/rembg/models/bria-rmbg/bria-rmbg.onnx` inside the worker's
`rembg-models` volume. The flat path `/models/rembg/bria-rmbg.onnx` also
works. Seed the volume separately. Workers mount it read-only and reject
cutout requests if the file is missing. They never fetch the model.

For HA, provision and seed a shared `rembg-models` claim in the application
namespace before deployment. It must be Bound with `ReadOnlyMany` or
`ReadWriteMany` access. The installer checks the claim and leaves its
contents under your control. Verify the model is readable by UID 10001 on
every eligible worker node. Set `KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED=true`
before deployment and test a static sticker on each worker pool.

### Mobile push

Closed-app notifications go through the public Kaede relay by default
(`KAEDE_PUSH_RELAY_ENABLED=true`). You don't need a Firebase credential, and
your home keeps only opaque subscriptions and wake secrets. Set it to `false`
to stop sending wakes. See [mobile push delivery](mobile-push.md) for the full
settings, custom apps, relay operation, and what each party can see.

### Verified mobile links

For a signed custom build, set `KAEDE_MOBILE_ANDROID_SHA256_CERT_FINGERPRINTS`
(comma-separated signing fingerprints) and `KAEDE_MOBILE_IOS_APP_IDS`
(comma-separated `TEAM_ID.bundle_id`). Kaede then serves Android Asset Links
and the Apple App Site Association file under `/.well-known`.

## End-to-end encryption activation

Encrypted-room activation is on by default and fails closed when a room,
client, or participating home can't support it. Before a public launch, work
through the release gates in [the E2EE guide](e2ee.md), or set
`KAEDE_E2EE_ACTIVATION_ENABLED=false` on every participating home. Mixed
settings reject new proposals but never downgrade an active room. Turning it
off later only hides new activation; rekey, recovery, disclosure reports, and
active rooms keep working.

## Reverse-proxy credentials

Set the same `KAEDE_EDGE_SECRET` in `.env` and in the nginx
`X-Kaede-Edge-Secret` header. It must differ from `KAEDE_PROXY_SECRET`.

Each role gets its own Secret rather than the whole `.env`:

- The internal edge gets only the domain, the two edge credentials, and two
  voice routing settings.
- API and worker processes get LiveKit credentials, but no Garage admin or
  host-edge secrets.
- The `public` service, which handles signed-out visitors, gets the database,
  Dragonfly, storage, search, and Turnstile credentials. It never receives
  `KAEDE_SECRET_KEY`; its placeholder key is derived from the gateway's and
  protects nothing stored. Shopping extension profiles reach it with their API
  credentials blanked out.
- The preflight Job gets the complete configuration.
- The `storage-init` Job gets only the object-store settings and credentials.

## Object storage

Kaede needs one S3-compatible object store with three private buckets.

### Bundled Garage

Keep `KAEDE_MEDIA_STORAGE_BACKEND=garage`; `storage-init` creates the buckets.
Single-node Garage has no redundancy, so back up its metadata and data
volumes.

### External S3

This covers AWS S3, Backblaze B2, and other compatible services, including
local ones. Choose it in `make setup` (no Garage workload or PVC is created),
or start from `.env.s3.example`, pre-create the buckets, and set:

- `KAEDE_MEDIA_STORAGE_BACKEND=s3`;
- the provider's HTTPS API origin in both `KAEDE_MEDIA_S3_ENDPOINT` and
  `KAEDE_MEDIA_PUBLIC_BASE_URL`;
- the exact SigV4 region in `KAEDE_MEDIA_S3_REGION` (`us-west-004` for a B2
  endpoint such as `s3.us-west-004.backblazeb2.com`);
- `KAEDE_MEDIA_S3_ADDRESSING_STYLE=path` unless the provider requires
  virtual-hosted requests;
- `KAEDE_MEDIA_S3_CREATE_BUCKETS=false`; and
- a key with read, write, delete, and bucket-HEAD access to all three
  buckets, plus the version permissions under
  [removal](#removal-and-client-caches) if you use PhotoDNA. Set
  `KAEDE_MEDIA_S3_SESSION_TOKEN` only for temporary credentials.

Configure CORS in the provider's bucket settings:

- `GET` and `HEAD` from the exact Kaede HTTPS origin on all three buckets.
- On the attachments bucket, also `PUT` from any HTTPS origin with the
  `Content-Type` header (or `*`) allowed. Remote guild members upload report
  evidence straight to the moderation authority; the presigned URL authorizes
  it.

Never make a bucket public. Kaede rejects redirects and, in production, HTTP
endpoints. The endpoint must be reachable from pods, not just the host
(`host.k3d.internal` works from k3d, but browsers need a public URL).
Virtual-hosted addressing needs bucket names without dots and a DNS endpoint.
B2 needs an S3-compatible application key and uses path-style URLs like
`https://s3.<region>.backblazeb2.com/<bucket>`. See
[AWS S3 request addressing](https://docs.aws.amazon.com/AmazonS3/latest/userguide/VirtualHosting.html)
and
[Backblaze's S3-compatible API](https://www.backblaze.com/apidocs/introduction-to-the-s3-compatible-api).

`storage-init` checks all three buckets before the API and workers start and
fails on bad credentials, missing buckets, or an unreachable provider.

Kaede deletes only the current object version. With versioning on, old
versions stay billable and recoverable. Disable versioning, or add a lifecycle
rule that expires noncurrent and hidden versions. B2 versions by default, so
it needs that rule.

### Attachment deduplication

When the same file is uploaded to messages more than once, Kaede stores a
single copy of it and its renditions. This applies to clean, unencrypted
uploads on your own instance. Encrypted files, report evidence, public assets,
and remote caches are never shared. Every upload is still scanned and still
counts toward its owner's quota.

**Upgrading to this feature:** apply the database migration and upgrade the
API, media gate, and all workers together. Stop the old workers before you
accept uploads again, because their cleanup jobs can delete a shared object
that other attachments still need.

Keep the scheduler running, since it handles cleanup and migrates older
duplicates. An object nobody references is deleted after a 15-minute grace
period, and failed deletions are retried. Every five minutes the scheduler
checks up to 2,000 local attachment records and tries to migrate up to 20
duplicates. For each one it verifies the original, copies the file and its
renditions into shared storage, and queues the old keys for cleanup. That
takes some extra space for a while and may incur read charges from your
provider. After a full pass it waits six hours before looking again for
skipped or failed files.

To get through a backlog faster, run an extra batch when traffic is low:

```sh
make exec SERVICE=api COMMAND='kaede deduplicate-media --limit 100'
```

The totals in the administration overview include active managed files and
renditions. They leave out crosspost copies, pending cleanup, and old versions
kept by the provider.

### Changing storage backends

Before the first `kaedectl` deployment, set the HTTPS storage endpoint,
region, addressing style, bucket names and public media URL with
`config set`. Leave the backend on Garage until you run
`kaedectl config credential media-s3 --file PATH --yes`. Use the same
private file format as for [S3 rotation](#service-keys-and-optional-infisical-sync).
This saves the external backend and both keys together. It disables automatic
bucket creation, so prepare the three buckets first.

After deployment, `kaedectl` blocks in-place backend changes.
Changing the backend doesn't move objects. Copy all three buckets with keys
unchanged, verify counts and hashes, stop writers for the final sync, then
switch the configuration.

### Upload staging and size limits

Browser `PUT` URLs write only to staging keys. After type validation and
malware scanning, the worker copies the bytes to a server-only clean key.
Keep the worker and ClamAV healthy, because unscanned originals stay
unavailable. Staging references are kept until more than 16 minutes after
the presigned `PUT` expires. Third-party upload clients must keep requests
under 15 minutes, or the store must expire the staging prefix equivalently.

The nginx example lets only the media host accept bodies up to the maximum
attachment size plus 1 MiB (16 MiB by default), with connection, rate, and
five-minute timeout limits; the main host stays at 2 MiB. If you raise
`KAEDE_MEDIA_MAX_ATTACHMENT_BYTES`, raise the media server's
`client_max_body_size` too.

### PostgreSQL connections

Use `kaedectl plan` to see how many connections the API, public pages and
gateway pools can open. Each process can use its pool size plus overflow. For Kubernetes
the plan also budgets one additional pod of each during a rollout. Allow
extra connections for workers, migrations, backups, terminating pods and
administration. Check `SHOW max_connections` and reserved slots on the
actual database before increasing process counts.

New Production installations use these settings under `settings` in
`kaede.yaml`. Existing configurations with no explicit limits retain five
pooled connections and ten overflow connections per web process.

```yaml
settings:
  KAEDE_API_DB_POOL_SIZE: 3
  KAEDE_API_DB_MAX_OVERFLOW: 2
  KAEDE_GATEWAY_DB_POOL_SIZE: 3
  KAEDE_GATEWAY_DB_MAX_OVERFLOW: 1
```

The public pages process shares the API pool limits. With four API
processes, one public pages process and two gateway processes these limits
allow 33 connections, or 62 with the three extra pods. Lower limits can
increase the wait for a connection under load. Check request latency after changes.

### Worker pools

A combined worker can process every role. In a split deployment, each
pool consumes the roles listed in its `workers` entry. Give the `video` pool
enough scratch space for its concurrent encodes. Only `push` workers need
relay provider keys. Keep one scheduler running.

On managed single-instance deployments, reserve space on the current node
for a replacement worker and Caddy pod during rolling updates. Each new pod
shares its predecessor's node while both use the same single-node volume.
HA uses separate temporary caches and spreads replicas across domains.

To resize the default worker without changing queues, use **Capacity →
Worker pools** in the configuration editor or set the following in
`kaede.yaml`. Save manual edits with `kaedectl config save --yes`, then
review the plan and deploy the revision. Do not combine
`combined_worker` with named `workers` pools.

```yaml
combined_worker:
  replicas: 2
  concurrency: 1
```

Each replica runs the selected number of worker processes. The defaults
are one replica with one process for Community and two processes for
Production. Account for database connections, memory and scratch space
across all processes.

Community caps the API container and each worker container at 4 GiB
of memory, including up to 2 GiB of RAM-backed `/tmp` space. All processes
in one container share both limits. Other backend containers have a
512 MiB temporary directory. With one API and one worker, allow for up
to 8 GiB combined plus the OS, PostgreSQL, antivirus, storage and other
services. These limits do not reserve host memory. Check `docker stats`
during concurrent uploads and transcodes before adding workers. If
temporary space runs low, reduce concurrency or separate video jobs
into their own worker pool.

On Kubernetes, add a `resources` block under `combined_worker` or any
`workers.<name>` pool to reserve resources and cap usage per replica.
For example, the following reserves half a CPU, 1 GiB of memory and
4 GiB of ephemeral storage for each worker container.

```yaml
combined_worker:
  resources:
    requests: {cpu_millis: 500, memory_mib: 1024, scratch_mib: 4096}
    limits: {cpu_millis: 2000, memory_mib: 4096, scratch_mib: 8192}
```

Supply all six values as positive integers. The scratch limit also caps
the `/tmp` volume. Leave room for logs and other temporary files within
the ephemeral storage limit. Check node capacity for a rolling replacement
before applying the change.

To run a pool on dedicated nodes, set `placement` alongside its
`resources`. For example, this selects nodes labeled
`example.org/pool=video` and allows the matching reservation taint.

```yaml
placement:
  node_selector:
    - {key: example.org/pool, value: video}
  tolerations:
    - {key: example.org/dedicated, value: video, effect: NoSchedule}
```

All selected labels must match. A toleration alone permits scheduling
without reserving the node. Use exact string values (quote numbers,
booleans and empty strings) and specify `NoSchedule`, `PreferNoSchedule`
or `NoExecute`. Review the assignment with `kaedectl plan`. Keep the
current volume's node eligible for rolling updates of a worker that uses
the single-writer model cache.

With custom placement or resources, `plan --cluster` and `deploy` need
permission to list nodes. They check each pool against the total allocatable
CPU, memory and temporary storage of eligible Ready nodes. This is an upper
bound. Allow for other workloads, competing pools, storage topology and
rolling replacements when estimating available space.

Run `kaede worker-status` inside the API container. It reports live consumer
counts, missing roles, queue lengths, pending claims and the most recent
scheduler route. Readiness leases expire after 30 seconds. A missing scheduler
route means no scheduled delivery was observed in the last 100 seconds.
If `unsafe_streams` lists a missing queue with live consumers, pause the
handover and check the broker restore for lost work. Restart the affected
workers to recreate the consumer group, then check readiness again.

On Community and Production installations already using named role streams,
split or merge pools in a separate settings edit. Production requires native
Kubernetes Secrets for this operation. Give **each replacement** a fresh
name. Keep the same set of enabled roles and leave all other pools and
settings unchanged. For example, replace `shared` handling `chat` and
`media` with `messages` handling `chat` and `uploads` handling `media`.
Keep enough capacity for both layouts. A change to Docker networks,
including a new outbound network, requires separate maintenance.

Run `kaedectl config save --yes` and review `kaedectl plan` with the
installed release. Check the credential references and the services marked
`start` and `retire`. Use `kaedectl deploy --yes` with the same inputs.
The installer checks worker health and consumer leases before stopping
and removing old pools. It keeps the scheduler in place. Kubernetes temporarily
allows both sets of workers through the data services’ ingress policies.
The installer verifies the final policies after retirement. If the switch
fails, it tries to restore the previous assignment. Use `--resume` with the exact saved
settings if the operation remains interrupted.

For manual changes, start the new consumers first. Confirm they can claim
and finish jobs before stopping retiring workers. Run
`kaede worker-status --require-pool chat,email --require-pool media,image`
with each destination's exact comma-separated roles. Repeat the flag once per
expected consumer process. This requires independent destination heartbeats.
A combined worker still draining the shared stream cannot satisfy the check.
Taskiq uses the same
`taskiq:role:<role>` stream and `taskiq` group across pool changes. Check
`XLEN` and `XPENDING` on each affected stream. Abandoned claims can take ten
minutes to return. Never trim these streams or add another consumer group.

To move from the default combined worker to named pools, remove
`combined_worker` if present and set `workers` in a separate edit.
Kubernetes requires native Secrets. On Community, let Docker allocate
the new outbound networks. Installations with a custom `--subnet-pool`
need separate maintenance to avoid overlapping the old worker network. Include every role, even for optional features, so queued
retries have a destination. For example, use the following layout to give
chat its own capacity.

```yaml
workers:
  messages:
    roles: [chat]
    replicas: 1
  general:
    roles: [maintenance, federation, bots, voice, push, email, search,
            media, image, animation, background-removal, video, safety]
    replicas: 1
```

Allow space for the old worker, its rolling replacement and the new pools.
Before starting, check that `kaede worker-status` reports both
`recent_legacy_activity` and `recent_role_activity`. Upgrade older backends
before changing queues. Use the same save, plan and deploy steps above.
The installer verifies new consumers before switching the combined worker,
API, gateway and scheduler. It checks the scheduler route and allows up to
15 minutes for the old queue to drain before attempting recovery.

During rollback, the installer keeps role consumers
until their queues have no entries or pending claims and no role publication
or scheduler attempt has occurred for 100 seconds. Work on the restored
shared queue can continue.
If recovery is interrupted, keep all
remaining consumers running and retry the exact revision with `--resume`.
After success, keep using named pools. To consolidate, assign every role to
a single new named pool.

For a manual handover, keep a combined consumer on `taskiq` until all
producers, including scheduler and retrying workers, publish to role streams
and the old queue and pending list are empty. A combined worker with
`KAEDE_TASK_ROUTES=roles` and `KAEDE_WORKER_DRAIN_LEGACY=true` can consume
both during this transition. Confirm that all old producers have stopped, then
run `kaede worker-status --require-legacy-drained`. It exits unsuccessfully if
any enabled role lacks a separate destination, legacy workers still publish,
scheduler routing is unconfirmed, or shared work remains. Wait at least 100
seconds after the last legacy publication or legacy scheduler attempt. Older
producers can lack the activity marker, so verify their shutdown independently. On rollback retain compatible consumers for
every stream holding work. Use maintenance if the handlers are incompatible.

### Video playback copies

Workers convert unencrypted chat videos to H.264/AAC MP4 after they've been
scanned, and store the result in the private derived bucket. People can play
and save the original while that runs. Older videos are queued the next time
someone with access opens them. Encrypted videos are never converted.

Workers need FFmpeg with libx264 and zscale, nice, and prlimit, all of which
the supplied backend image includes. They also need writable temporary
storage.

Each worker process converts one video at a time.
`KAEDE_MEDIA_VIDEO_ENCODE_SLOTS` caps how many run at once across the instance
(default 2, maximum 16; 0 pauses conversion), so set the same value on every
worker. Allow up to 356 MiB of temporary disk per active encode. Videos over
256 MiB, 4096×2304 pixels, or 20 minutes keep playing from the original, as do
any that hit a resource limit. If conversions aren't appearing, look for
`video_encode_failed` and `video_queue_poll_failed` in the worker logs.

With federation, only the instance where a video was uploaded converts it.
Peers that advertise `media-h264/1` get a signed notice when the copy is ready
and fetch it on demand through the authenticated remote media cache. Downloads
of the original carry the same information, in case a notice was missed. Older
peers keep serving originals, so conversion doesn't hold up a rolling upgrade.

## Upload quotas

| Variable | Default | Limits |
| --- | --- | --- |
| `KAEDE_MEDIA_USER_QUOTA_BYTES` | 10 GiB | Total stored bytes per user; `0` is unlimited |
| `KAEDE_MEDIA_DAILY_UPLOAD_QUOTA_BYTES` | `0` (unlimited) | Upload bytes per uploader per UTC calendar day |

The daily allowance covers all media uploads on this server, including
encrypted attachments and bot uploads, and counts from when you enable it.
Each upload ticket reserves its declared size, and cancelled, expired, or
deleted uploads aren't refunded. Deleting files does free stored-byte quota.
Per-file and concurrent-upload limits always apply.

## Microsoft PhotoDNA image matching

PhotoDNA is optional because Microsoft licenses its Edge Hash generator
confidentially. Never add the SDK, its native libraries, wrappers, builds, or
generated hashes to this repository, an image, an artifact, or a log.

### Installing the SDK

Extract the SDK on each host into an operator-owned directory whose root
contains `clientlibrary/python` and the native library. Grant access only to
the operator's primary group (directories `0750`, files `0640`), on a local
filesystem or one with working POSIX `flock`. Then set:

```env
KAEDE_PHOTODNA_ENABLED=true
KAEDE_PHOTODNA_SUBSCRIPTION_KEY=<Microsoft subscription key>
KAEDE_SAFETY_EVIDENCE_KEY=<separate 64-character hexadecimal encryption key>
PHOTODNA_EDGEHASHGENERATOR=/absolute/host/path/to/photodna-sdk
```

For embedded scanning the directory is mounted read-only at `/opt/photodna` in preflight, API, and
worker pods, which run as UID `10001` with supplemental group
`OPERATOR_ENV_GID` (default `1000`). Preflight rejects an incomplete or
incompatible SDK. Allow outbound TCP 443 to `api.microsoftmoderator.com`; the
matcher URL is fixed to
`https://api.microsoftmoderator.com/photodna/v1.0/MatchHash`.

For dedicated scanning, set `scanners.photodna.mode` to `dedicated`. Give
only the scanner the SDK and subscription key. Mount the same random
`KAEDE_PHOTODNA_SCANNER_TOKEN` (at least 32 URL-safe characters) on the
scanner, API and scanning workers. Restrict access to the private
`photodna:8310` service to those callers. Its `/ready` probe checks
Dragonfly after SDK validation. During outages affected uploads remain
unavailable and remote reads fail until scanning succeeds.

`setup.sh` generates `KAEDE_SAFETY_EVIDENCE_KEY`. Use `openssl rand -hex 32`
only for an initial key. A replacement cannot decrypt existing evidence.
Recover a missing key from the matching offline export. To rotate it,
use [isolated restore](#backup-and-restore-boundary) with `--rotate-evidence-key`.

Deploy the API, worker, media proxy, and client updates together after
migrations.

Run `kaede scanner-status` inside the API container to check ClamAV independently
of the workers. It checks connectivity and the UTC database timestamp. The
default freshness window is 48 hours. Set `--max-age-hours` to adjust it.
Missing, stale and unparseable signature dates fail the check.
With multiple ClamAV replicas, use `kaedectl doctor` to check each scanner.
An individual `kaede scanner-status` call can reach a different replica each time.
With monitoring enabled, `KaedeScannerUnavailable` reports a minute of
failed API probes. `KaedeScannerSignaturesUnhealthy` warns when stale or
unreadable signatures recur over five minutes. Check each replica’s
`freshclam` logs and loaded database version if results alternate.

The Kaede scanner runs as UID and GID 1000. Keep `/var/lib/clamav` writable
by that account. Each scanner seeds missing databases from the image and
preserves existing downloads. Allow DNS and outbound HTTPS to
`database.clamav.net` for FreshClam updates. In an isolated installation,
keep the mounted databases current and check signature freshness after
startup. A successful ping alone only confirms the daemon is responding.

ClamAV writes incoming streams to temporary files, including proxy-only
attachments. New kaedectl deployments mount a memory-backed `/tmp` capped at
512 MiB per scanner. Allow for that memory in addition to the signature
database. If you manage the scanner separately, put its temporary directory
on a memory-backed filesystem and keep signatures under `/var/lib/clamav`.
Disable swap on scanner hosts if temporary data must never reach disk.

### What gets checked

Plaintext local uploads and plaintext images fetched from federated homes are
validated, scanned with ClamAV, and hashed in an isolated process. Only the
hash goes to Microsoft. Ordinary E2EE attachments can't be checked, because
the server has only ciphertext. A decrypted copy that a recipient discloses in
a report is checked like an upload.

- Animations over 900 frames, 30 seconds, or 4 million pixels per frame, and
  still images over 100 million pixels, are rejected without a provider call.
  This is a policy rejection, not a match, and isn't retried. Large stills are
  downscaled to 25 million pixels for hashing.
- Images under 50 pixels in either dimension are rejected. Small eligible
  images are upscaled to 160 pixels for hashing only.
- Provider statuses `3206` and `3208` mark the file `rejected` and delete it.
- Other generator or provider errors fail closed and retry.

Across the API and workers, up to four stills or short animations (64 frames or
fewer) and one longer animation are hashed at once by default, coordinated
through Dragonfly.

### Matches and evidence

A match blocks delivery. The exact bytes are encrypted into the attachments
bucket under `evidence/`, and a case opens under **Administration → Child
safety** with the provider tracking ID, match flags, account details, and
message references. Perceptual hashes aren't kept. Ordinary copies are removed
only after evidence is preserved. Staff confirm removal or dismiss the case,
which releases the content. Reporter-supplied evidence is marked unverified
and doesn't prove the alleged sender uploaded those bytes. A match on it
doesn't hide the original until staff confirm.

If object storage is down, the evidence is held encrypted in the database
until the worker can copy and verify it. Back up the database, the evidence
bucket, and its key.

Keep `evidence/` out of media lifecycle expiry rules. Only the authenticated
staff endpoint serves it. It shares the bucket with ordinary media, so anyone
with the object-store credential can reach the ciphertext.

### Removal and client caches

Confirmed cases block new links and retry deletion of originals, thumbnails,
cached copies, stored versions, and delete markers. The queue shows
**Removal pending** until storage checks pass, after upload permissions and
the completion grace period expire. The media proxy rechecks safety state on
each read, but direct S3 download links may work until deletion succeeds or
they expire; use an access-gated proxy if you need instant revocation.

External S3 keys need `s3:ListBucketVersions`, `s3:DeleteObjectVersion`,
`s3:DeleteObject`, and object HEAD/read on the media buckets (on Backblaze,
list, read, and delete file capabilities). Missing permissions, retention
locks, or storage failures leave removal pending, retried every minute. Don't
put retention locks on ordinary media. Evidence can't be disposed of until
ordinary removal is verified.

Removal covers this instance's storage only, not remote origins, CDNs, device
exports, or backups. Configure any CDN not to cache private media. Updated
clients purge their caches after reconnecting; offline, older, or modified
clients and exported files can't be reached.

## Offline setup and provider checks

Run `kaedectl init` in a new directory. Choose Community for Docker Compose or
Production for Kubernetes. For an existing kubeconfig, select its pinned target
file. Save only after checking the domain, storage budgets and configured
integrations. Saving creates `kaede.yaml`, `kaede.schema.json` and a private
`.kaede/` directory. Keep these together and protect backups of the entire
directory. Services change only through a separate deployment.
If you use a custom filename with `--config`, keep it outside source and
build directories. The checkout excludes the default filenames and `.kaede/`
at any depth.

To keep data and federation identity, use `kaedectl migrate from-setup`,
`kaedectl migrate from-compose` or `kaedectl restore`. For a **new site**
only, preview `kaedectl config import FILE --profile community --dry-run`.
This copies settings and credentials without moving data. Prepare a private
copy of the file with a separate domain, empty storage, new credentials and
independent service endpoints. Review it before replacing `--dry-run` with
`--settings-only --yes`. Use `--profile production` for Kubernetes.

Community requires [Docker Compose 2.30.0 or newer](https://github.com/docker/compose/releases/tag/v2.30.0)
for raw environment files. Check `docker compose version --short` and
`docker --context default info` as the installer user.

For Community **Public HTTPS**, point DNS directly at the host and allow
ports 80 and 443. Set Cloudflare records to **DNS only**. Built-in HTTPS
uses the connecting address for rate limits, so visitors behind one proxy
share a limit of 20 gateway connections. To keep Cloudflare proxying,
choose **Existing trusted proxy on this host** and configure
[visitor addresses in nginx](#behind-cloudflare). Publish an A record
first. With [Docker port forwarding](https://docs.docker.com/engine/network/port-publishing/),
IPv6 connections to an IPv4-only bridge can share a proxy address.
Verify distinct client addresses from two IPv6 networks before adding
an AAAA record or terminate IPv6 at the trusted host proxy.

After editing `kaede.yaml` directly, run `kaedectl config save --dry-run`
to validate the changes. Run `kaedectl config save --yes` to record the
revision, then review `kaedectl plan` with your usual target and release
options. Saving leaves running services unchanged.

On a Docker host with limited default network space, choose an unused private
range before the first Community deployment. For example, pass
`--subnet-pool 10.228.224.0/21` only if it does not overlap host, VPN or
container networks. Each Compose network uses a /26. Repeat the same range
on subsequent deployments. An interrupted install requires the original
network settings even when Docker ran out of addresses.

Use `kaedectl configure integrations` to enable or disable GIF search, email,
Turnstile or mobile push. Existing credentials stay hidden. Removing an
integration key from a new revision leaves previous backups and revisions
intact. Use `--plain` for line prompts and `--dry-run` for a preview. Automation
can initialize and review without opening a terminal.

```sh
kaedectl init --non-interactive --domain chat.example.org --dry-run
kaedectl init --non-interactive --domain chat.example.org --yes
kaedectl config credential KAEDE_KLIPY_API_KEY --file /private/klipy --yes
kaedectl config set settings.KAEDE_KLIPY_ENABLED true --yes
kaedectl config validate --output json
```

The credential file must belong to the operator, have mode 0600, and contain
the exact credential without an added newline. Skip the two KLIPY commands to
leave GIF search off. Rerun `kaedectl plan` with the selected release after an
edit. Use the same release, cluster and network flags with `kaedectl deploy
--yes`. The installer compares the previous revision with the new settings,
runs preflight and restarts affected application services. Keep earlier
revisions for rollback. Changes to storage, shared internal credentials
or the deployment target need a separate migration.

After the first deployment, register and verify your own local account.
Set `LOCAL_USERNAME` in your shell to that account's username. Check the
target and run the owner grant command printed by `kaedectl deploy` in
text mode. It runs `kaede admin-grant --role owner -- "$LOCAL_USERNAME"`
inside the API container. Sign in and open `/administration` to verify access.
See [Worker pools](#worker-pools) for supported pool changes. A failed
rollout leaves the edit pending. Check `kaedectl status` before retrying.

If the first Community install stops at `preflight`, correct the settings
or mirror selection, review the plan and retry the same release and project.
Deployment verifies that no project containers or volumes remain before
accepting the change. Once storage starts, retry the exact saved revision.
Never remove data volumes to bypass a failed preflight.

For new Production installs, retry a failed preflight with the same release
and cluster. Run the live plan again before deploying corrected settings.
The installer records when storage begins and then requires the original
inputs. Older checkpoints without this marker also require the original
inputs. Under the deployment lease, a retry replaces failed Kaede-owned
`preflight` and `storage-init` Jobs. It leaves running Jobs, completed Jobs
and failed migrations alone. Inspect the failed Job logs before retrying.

To undo saved edits before a rollout starts, preview the deployed settings
with `kaedectl config discard --dry-run`, then use `kaedectl config discard
--yes`. This reselects the deployed settings and credentials, keeps both
revisions on disk and leaves services running. It refuses unsaved file edits
and interrupted operations.

For automation, `--output json` includes `exit_code` on errors. Code 2
means invalid input or a blocked operation, 3 means preflight failed, 4
means a rollout stopped, 5 means the previous application or settings were
restored, and 6 requires manual recovery. Inspect `kaedectl status` before
retrying an interrupted operation. A cutover input error while the target is
`isolated-verified` returns 2. Correct the input and
repeat the checks with the source still fenced.

On Unix, an interrupt, termination request or terminal hangup cancels the
active deploy, upgrade, rollback, migration, backup creation, restore or
cutover. Allow time for cleanup. A remote job can outlive the local client.
Check for running jobs and confirm which writers are active before retrying.
A forced kill can skip cleanup entirely.

### Service keys and optional Infisical sync

On Windows, use a local volume with protected owner-only ACLs. The installer
creates its own private files. Private inputs must have a protected DACL with
one explicit allow entry for the current user, no inherited access and no
hard links, junctions or alternate streams.

Use `kaedectl secrets rotate KEY --dry-run` to see affected services.
For provider integrations add `--file PATH` with the new private value.
Repeat without `--dry-run` and with `--yes` to stage a compatible change.
Deploy the saved revision. On an installed system the editor refuses changes
to shared proxy, gateway, LiveKit, search and scanner credentials. These need
coordinated service changes. The `--maintenance` acknowledgement alone cannot
apply them. Configure bundled services, public TLS and worker assignments
before initial deployment. Verify access before retiring previous credentials. Use
`secrets generate KEY` only for a missing optional service credential. Never
replace application or evidence keys with fresh random values on an existing
instance. These keys protect stored data.

For an existing admin token, affiliate profile or push integration, use these private
file formats with `secrets rotate KEY --file PATH --dry-run`.

- `KAEDE_ADMIN_TOKEN` takes a new random URL-safe token of 32–256 characters.
  Update admin clients when the API rolls over. During a rolling restart,
  some replicas may still accept the old token.
- `KAEDE_AFFILIATE_CREDENTIALS` takes the complete JSON object with updated
  private values. Keep all profiles, field names, providers, publisher IDs
  and channel IDs unchanged. Use the private original, since the public
  copy contains redacted values.
- `KAEDE_PUSH_FCM_SERVICE_ACCOUNT_B64` and
  `KAEDE_PUSH_RELAY_FCM_SERVICE_ACCOUNT_B64` take a single line containing
  the base64-encoded Firebase service account JSON with a PKCS#8 RSA key.
- `KAEDE_PUSH_RELAY_APNS_KEY_B64` takes two `NAME=value` lines in one file.
  Set `KAEDE_PUSH_RELAY_APNS_KEY_ID` to the new key ID and
  `KAEDE_PUSH_RELAY_APNS_KEY_B64` to the base64-encoded Apple signing key
  for the configured team.

The preview checks the file locally. After deploying, verify admin access
or send a test push to a device you control before retiring the old key.

For an existing external S3 backend with local credentials, keep the old
key active and put the replacement in a private file (mode `0600` on Unix).
Use one `NAME=value` line each for `KAEDE_MEDIA_S3_ACCESS_KEY` and
`KAEDE_MEDIA_S3_SECRET_KEY`. Include `KAEDE_MEDIA_S3_SESSION_TOKEN` for
temporary credentials. Omitting it clears the previous token.

Run `kaedectl secrets rotate media-s3 --file PATH --dry-run` to validate
the file locally. Repeat with `--yes` in place of `--dry-run`, review the
plan and deploy with the original target flags. Before restarting consumers,
the installer checks all three buckets with HeadBucket. It creates no
buckets. If this fails before rollout, correct permissions and retry or
use `config discard`. For an interrupted rollout, check status and resume
with `deploy --resume` using the same revision.

Read an existing attachment and test writing, reading and deleting a new
object in each bucket. Let outstanding requests finish and take a fresh
backup with working credentials before revoking the old key. This procedure
does not rotate bundled Garage credentials.

With a saved backup recipient, `kaedectl secrets export-root --destination
NEW.age --yes` encrypts the application, gateway and safety keys. Save the
printed revision and SHA-256 separately from the archive. Anyone with the
public recipient can encrypt a file, so a digest computed after a loss cannot
authenticate a recovered archive. Protect the private identity offline.

To rehearse recovery, use a private offline copy of `kaede.yaml` and
`.kaede/` from the exact exported revision. Set `ROOT_SHA256` to the
independently recorded digest and run from the copy.

```sh
kaedectl secrets recover-root NEW.age --identity /offline/kaede.agekey --sha256 "$ROOT_SHA256" --dry-run
```

The preview checks the export and names any missing root credentials.
Replace `--dry-run` with `--yes` to recreate only those missing files, then
run `kaedectl config validate`. Recovery refuses conflicting or unsafe
files, unsaved edits and other missing credentials. If interrupted during
a write, start from a fresh offline copy. Export again after changing the
saved revision. Keep full backups for data and whole-installation recovery.

For Production, use a separate Infisical service and a pinned operator
with the v1beta1 API. Keep an encrypted backup of Infisical's PostgreSQL
database and a separate offline copy of its encryption and authentication
keys (`ENCRYPTION_KEY` and `AUTH_SECRET` for the environment-based setup).
Kaede's root export does not include them.

Before relying on sync, rehearse restoring that database in an isolated
environment with outbound access blocked. Start the same Infisical version
with the original keys and a fresh Redis instance. Use a test identity
created before the backup to read a known test secret and compare its
value without logging it. Keep the live operator pointed at the original
service throughout the drill.

Before deployment, sync compares operator-managed Secrets with the
protected local revision. Keep that revision for verification and recovery.

1. Create an [InfisicalConnection](https://infisical.com/docs/integrations/platforms/kubernetes/infisical-connection-crd)
   with `spec.address` set to the server origin, such as
   `https://secrets.example.org`. Omit `/api` because the operator appends it.
   Reference that connection from an `InfisicalAuth` in the application namespace. Run
   `kaedectl secrets roles --output json` to list role names and filenames.
   Provision each folder independently with only those keys and the exact
   expected bytes. Use the managed writer URL for a CNPG target.
2. In a separate JSON mapping set `version` to 1, `cluster_uid`, `namespace`,
   `auth`, `project_id`, `environment`, `folder` such as `/kaede`,
   `operator_namespace`, `operator_name` and `operator_version`. Set
   `revisions` to an object mapping every role to its own immutable revision
   identifier. The provider path is `FOLDER/ROLE/REVISION`.
3. Run `kaedectl secrets sync --infisical MAP.json --cluster TARGET.json
   --release release.json --server-version X.Y.Z`, including the same
   `--platform` option used by the deployment. Add `--yes` to create missing
   sync resources. Recheck without `--yes` until every role is ready. The
   command never writes to provider folders or takes over existing Secrets.
   The operator polls every five minutes. Instant updates are disabled.
4. Pass the mapping to `plan` and `deploy`. Keep both the local revision
   and the pinned folders. An outage leaves synchronized Secrets available.
   Pending or mismatched targets block new workloads.

For a compatible service credential rotation, save the new local revision,
stage new folders for affected roles and repeat steps 3 and 4 with the new
mapping. Keep the old folders and synchronized Secrets through rollback.
The deployment record stores the previous mapping without any key material.
For an older record, first run `plan` and `deploy` with the unchanged mapping
to record it. To switch back to native Secrets, use `--native-secrets`
instead of `--infisical MAP.json` on both commands. Verify readiness before
retiring any old targets.

Change mappings separately from server upgrades. Supply the installed
mapping for a release change, including bundled database maintenance.
For bundled database, broker and storage credentials, use the isolated
[restore procedure](#backup-and-restore-boundary) with `--rotate-bundled-credentials`.

### Offline server releases

On the connected host install ORAS 1.3 and cosign with Sigstore bundle
support. Download the exact release assets, including `SHA256SUMS` and
adjacent `.sigstore.json` signatures. You can omit files starting with
`pulumi-` and `kaedectl-infra-` unless provisioning infrastructure. To
transfer and verify these optional tools, add `--include-infra` to both
commands. Export to a fresh directory. Repeat for the previous release
to retain rollback material.

```sh
kaedectl images export --server-version "$VERSION" \
  --release downloaded/release.json --bundle "server-v$VERSION"
```

Transfer the entire directory. Independently provision the expected
version, trusted installer, cosign and Sigstore trusted root JSON on the
destination. Keep the root outside the transfer and refresh it through
your trusted channel. Make the transfer read-only during verification.

```sh
kaedectl images import --server-version "$VERSION" --bundle "server-v$VERSION" \
  --trusted-root /etc/kaede/trusted_root.json --verify-only
```

Verification checks asset signatures, hashes and all image layers for
Linux amd64 and arm64 before any import. Review the destination and
replace `--verify-only` with one of the following options.

- For Community use `--docker --yes` with the default Docker context
  and containerd image store. Unset `DOCKER_HOST` and `DOCKER_CONTEXT`
  before import. The importer requires Docker to retain
  the signed index digest.
- For an internal registry use `--mirrors /etc/kaede/mirrors.json --yes`
  with ORAS and scoped write access. Supply a separate JSON object mapping
  every key in `release.json`'s `images` to a distinct repository such as
  `registry.example.org:5000/kaede/backend`. Omit credentials, tags and
  digests. The importer writes digest-specific tags. Deployment retains
  the signed digests and any required upstream version tags.

Run `plan` and `deploy` with the same `--trusted-root`, version and
`--release "server-v$VERSION/release.json"`. For a registry also pass
the same `--mirrors` file and configure pull access on every host.
Keep the map outside both release directories and the offline channel
directory so a transfer cannot supply its own registry destinations.
Keep those flags for upgrades, rollback and update checks. A failed
transfer can leave a partial cache. Resolve the reported error and
repeat the import before changing any workloads.

### Preparing server release assets

Release maintainers pin upstream image indexes in
`deploy/server-images.json`. The protected server workflow verifies both
Linux architectures and records their source digests in
`image-sources.json`. Keep `deploy/server-mirrors.json` empty of approvals
until redistribution is approved. To authorize a copy, add the exact
license identifier to `approved_licenses` and an entry under `images`
keyed by role with `license` and `source`. The source must match the entire
pinned reference. Review every digest change before renewing the approval.
Copies go to `ghcr.io/cookienom/kaedechat-upstream` and preserve the
original index digest.

LiveKit and Prometheus temporarily use [patched source builds](../TODO.md#temporary-security-fixes)
in signed releases. The upstream pins in `deploy/server-images.json` remain
development defaults. Keep these roles out of mirror approvals. Refresh their
source, module checksums and toolchain pins in `deploy/vendor-fixes/` when
updating the builds. Unchanged recipes reuse signed release digests and
rescan both architectures. Changing either service requires maintenance.

Build the scanner with `docker build --pull --no-cache -t kaede-clamav:local deploy/clamav`
and test it with `bash deploy/tests/scanner.sh kaede-clamav:local`.
Refresh both image digests in `deploy/clamav/Dockerfile` when preparing a release.
The ClamAV stage supplies only signed virus databases. The Ubuntu stage
supplies the engine, updater and XML parser. Check both architectures with
the release rehearsal and verify FreshClam separately with network access.

The `capacity` image runs beside bundled Kubernetes data services. When its
inputs are unchanged, the workflow verifies the preceding signed release,
rescans the same digest on both architectures and signs it for the new tag.
To refresh its base packages, update the pinned base in
`backend/Dockerfile.capacity`. Keep the Redis wheel version and hash aligned
with `backend/uv.lock`. A reporter change restarts the affected storage pods
and requires maintenance. An application-only change keeps their image pins.

To check server images before tagging, run CI manually on the candidate branch
and enable `rehearse_server_images`. The two Linux runners build version
`0.0.0`, run the release smoke tests and scan their local images. This
check skips registry pushes, signing and publication.

Update Linux Pulumi executable versions and archive checksums in
`deploy/pulumi/archives.json` together with `deploy/internal/infra/records.go`.
The native release jobs compare the helper's required files with both sets
of pins and package the provider licenses and archive provenance separately
from the core CLI.

### Optional infrastructure helper

Use `kaedectl provider list --output json` for the target IDs and checks.
A prepared cluster skips Pulumi. For other installations, review provisioning
separately from the platform and application. The offline command accepts a
JSON object with a `request` and matching `observed` record. This example checks
an AWS EKS request without contacting AWS. Replace each unknown observation
with the result of an independent check on that target. An unknown or
unsupported prerequisite blocks the operation.

```json
{
  "request": {
    "version": 1,
    "provider": "aws",
    "stack": "chat-lab",
    "stage": "provision",
    "region": "eu-west-1",
    "eks_version": "1.35",
    "ebs_csi_version": "v1.52.0-eksbuild.1",
    "pod_identity_version": "v1.3.10-eksbuild.1",
    "image": "ami-0123456789abcdef0",
    "eks_role_arn": "arn:aws:iam::123456789012:role/kaede-lab",
    "operator_security_group": "sg-0123456789abcdef0",
    "network": "vpc-example",
    "subnets": ["subnet-first", "subnet-second"],
    "size": "m7i.large"
  },
  "observed": {
    "version": 1,
    "provider": "aws",
    "target": "chat-lab",
    "subnet_zones": {"subnet-first": "eu-west-1a", "subnet-second": "eu-west-1b"},
    "checks": {
      "nlb": "unknown",
      "ebs_csi": "unknown",
      "zones": "unknown",
      "media_egress": "unknown"
    }
  }
}
```

Replace the example image with an EKS-optimized node AMI for the selected
Kubernetes minor version, instance architecture and region. Record each
subnet's observed availability zone. Install the AWS CLI in `/usr/bin` or
`/usr/local/bin` on the helper host.

Replace both example add-on versions with builds available for the chosen
region and Kubernetes version. Run `aws eks describe-addon-versions
--region REGION --kubernetes-version VERSION --addon-name NAME` for each
of `eks-pod-identity-agent` and `aws-ebs-csi-driver`. The creation role
needs permission to manage these add-ons, create and pass the dedicated
`<stack>-ebs` role and associate it with the controller. Review the
[EBS CSI driver permissions](https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html)
before approval. The helper attaches `AmazonEBSCSIDriverPolicyV2` and
limits [Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-role.html)
to this cluster's `kube-system/ebs-csi-controller-sa`. Keep session tags
enabled. Confirm both add-ons are active and test a disposable volume
with the intended storage class in each zone before deploying Kaede.

For EKS, choose an account-wide unique stack name of at most 46 characters
without the `sg-` prefix. The helper uses predictable names for AWS
resources so repeated previews agree. This leaves room for the generated
[IAM role suffix](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html)
and respects [security group naming rules](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html).
Check that these names are unused before creating a cluster.

For new EKS clusters, select a dedicated creation role that your source
credentials can assume. The role receives cluster administrator access
and the generated connection assumes that same role. The cluster uses EKS
API access entries. Use a security group attached only to trusted operator
hosts with private routing and DNS to the VPC. The helper grants that
group TCP 443 access to the private endpoint. Nodes launch without public
IPv4 addresses. Verify that the private subnets can reach the required AWS
services and image registries before applying the plan. The helper does
not create NAT gateways or VPC endpoints. For HA verify that the subnets
cover at least three distinct availability zones.

For VM provisioning, keep `version`, `stack` and `stage` from the example.
Set both provider fields to the same ID, omit AWS fields including
`observed.subnet_zones`, and use that provider's checks. Add a
`request.resources` array with one entry per machine. For example, a
Hetzner server might use the following entry.

```json
{
  "name": "chat1",
  "zone": "fsn1",
  "user": "root",
  "addresses": ["10.3.1.10"],
  "disks": ["/dev/sda"],
  "roles": ["server"]
}
```

Replace the login, disk and address with the intended values. Verify them
after provisioning. Use the following provider-specific request fields.

- For `hcloud`, use a network zone as `region` (e.g. `eu-central`) and a
  location as each node's `zone`. Supply `image` (e.g. `ubuntu-24.04`),
  `size` (server type), an existing `ssh_key` name and the numeric ID of
  an existing `firewall` as a string. The helper creates `network`
  (e.g. `10.3.0.0/16`) and one subnet in `subnets` (e.g. `["10.3.1.0/24"]`).
- For `openstack`, use the cloud's `region` (e.g. `RegionOne`) and a
  compute availability zone per node (e.g. `nova`). Supply existing IDs for
  `image`, `size` (flavor) and `network` (network UUID). Use existing names
  for `ssh_key` (key pair) and `firewall` (security group). Choose a free
  fixed address on that network. Omit `subnets` and `gateway`.
- For `proxmoxve`, use an existing bridge as `network` (e.g. `vmbr0`),
  `subnets` such as `["10.3.1.0/24"]` and `gateway` such as `10.3.1.1`.
  Put the SSH public key without a comment in `ssh_key`. Omit `firewall`
  and check the bridge and firewall rules separately. Include the clone
  settings below.

Run `kaedectl infra plan --input infrastructure.json`. Review bandwidth and
service charges before using `--live`. The live preview also needs
`--bundle DIR --release release.json --server-version X.Y.Z`. The bundle must
contain the helper, Pulumi CLI, Go language host and provider binaries named
and hashed by the signed release. Keep provider credentials in the standard
provider environment. Never put private keys, cloud tokens or kubeconfig
contents in the JSON. Select an existing stack in the matching
`kaede-provision` or `kaede-platform` project via `PULUMI_BACKEND_URL`. Store
its encrypted state and recovery material outside the managed cluster.
For offline signature checks, supply `--trusted-root /etc/kaede/trusted_root.json`
outside both the bundle and release directories on all live and shared
component commands.

The helper starts with an empty home directory. Use explicit credential
paths such as `AWS_SHARED_CREDENTIALS_FILE` and `OS_CLIENT_CONFIG_FILE` or
the selected provider's environment credentials. Set
`PULUMI_CONFIG_PASSPHRASE_FILE` for passphrase-backed state. S3 backends
also receive AWS credentials. For S3-compatible state storage, specify an
HTTPS endpoint trusted by the operator machine, the region and path style
in the backend URL. For example, with a separate Garage installation,

```sh
export PULUMI_BACKEND_URL='s3://kaede-state/test?endpoint=https%3A%2F%2Fobjects.example.org&region=garage&s3ForcePathStyle=true'
```

Keep credentials outside the URL. The helper accepts only `endpoint`,
`region` and `s3ForcePathStyle` as S3 query options. Use the same URL for
preview and apply. The state backend and AWS provisioning share the AWS
credential environment. If they need different keys, use a separate
backend such as Pulumi Cloud or an independently backed-up file store.

Use `SSH_AUTH_SOCK` for host bootstrap.
Provision one IPv4 address per new VM. When a Proxmox bridge requires a
provider-assigned virtual MAC, set `mac_address` on the corresponding
`request.resources` entry (for example `"02:00:00:00:00:af"`). Confirm the
old guest no longer uses that IP or MAC before booting the clone. Omit
the field for automatic MAC assignment.

For Proxmox token authentication, set `PROXMOX_VE_ENDPOINT` to the HTTPS
base URL and supply `PROXMOX_VE_API_TOKEN` privately in
`user@realm!tokenid=secret` format. For a private CA, point `SSL_CERT_FILE`
at an absolute path to a trusted PEM bundle. Include the roots needed by
the Pulumi state backend. Verify the CA through a trusted host console.

For a new Proxmox stack, omit unassigned VM IDs and run this command once
before planning. It queries the cluster for free IDs and writes a new file.
It does not reserve IDs in Proxmox or modify the cluster.

```sh
kaedectl infra assign-vm-ids --input draft.json --out infrastructure.json
```

Check the selected IDs against the token's permissions and reserve them
for this stack. Keep `infrastructure.json` for every preview, apply and
retry. If an ID becomes occupied, reconcile the stack and verify ownership
before changing the request. Never reassign a clone that may already exist.

Deleting a guest can remove permissions granted directly on `/vms/<id>`.
Before reusing a free ID, check the token's effective permissions with
`GET /api2/json/access/permissions?path=/vms/<id>`. If `VM.Allocate` is
missing, have the administrator restore the scoped grants for the user
and its privilege-separated token. A preview can succeed even when the
clone request will return HTTP 403.

Proxmox templates need a working QEMU guest agent.
If apply succeeds but inventory verification fails, check
the agent and assigned addresses on the existing VMs. Preview the same
stack again. Proxmox, Hetzner Cloud and OpenStack refresh VM state during
preview and apply. If a private address changed, reconcile it with the
provider before retrying. Check that no duplicate machines are planned
before approving a new digest.

To interrupt a live plan or apply, press Ctrl-C once. On Linux the installer
allows up to two minutes for the helper to stop. Cancellation can leave
resources running and billable. Reconcile the stack and provider inventory
before retrying.

If Pulumi reports pending operations, stop and check for an active writer.
Back up the encrypted stack, then match each pending operation against the
provider's inventory. Reconcile any existing resource with its Pulumi
identity before clearing a pending create. Clearing a lock alone can leave
an untracked server. Review a fresh preview before continuing.

For a full clone set `request.image` to the template ID,
`request.region` to its source node and each resource's `zone` to the
destination node. Set each resource's `vm_id` to a distinct reserved
integer (100–999999999) and keep it unchanged across retries. For an
existing stack, use each clone's actual ID. Omit `size`. Supply both of
the following objects.

- Set `request.proxmox` to the per-VM allocation, for example
  `{"cores":6,"cpu_type":"host","memory_mib":18432,"disk_gib":90,"interface":"scsi0","datastore":"pool"}`.
  Confirm the CPU type works on every target. The datastore must have space
  for all full clones and their cloud-init disks.
- Inspect the template in Proxmox and record `observed.proxmox_template`,
  for example `{"image":"125","node":"pve1","interface":"scsi0","disk_gib":32}`.
  Use the boot disk's actual interface and round its size up to whole GiB.
  The offline check compares that evidence with the request. Refresh it
  before applying if the template changed.

Check the encrypted stack's `inventory` output against
the actual hosts before populating `observed.inventory`. For EKS the
secret `connection` output stays in the stack. Verify access through the
private endpoint independently.

For Hetzner, keep the private network IP first in each node's `addresses`.
When the operator machine cannot route to it, verify the public IPv4
address from the encrypted inventory against the server console, then set
`ssh_address` in that node's `observed.inventory` entry. Pin the host key
from the console. Allow SSH from the operator's address only. K3s still
uses the private IP for node traffic and joins. If access requires a jump
host, run the helper on a trusted administration host attached to the
private network and omit `ssh_address`. The helper does not read SSH
ProxyJump configuration.

For inventory reconciliation, look for `managed-by=kaedectl` and
`kaede-stack=<stack>` on Hetzner networks and servers and in OpenStack
instance metadata. Proxmox uses tags `managed-by-kaedectl` and
`kaede-stack-<stack>`. Confirm IDs against the saved stack before cleanup.

For a new cluster, use `kaedectl infra network --reserved 10.0.0.0/16`
with the actual occupied LAN, VPN and cloud ranges. Add `--dual-stack`
once during initial allocation if every node has an IPv6 address. Preserve
the generated `addressing`, `pod_cidr` and `service_cidr` in the request.
The generated ULA belongs to this installation. Keep existing clusters on
their working ranges. Test public IPv6 separately before publishing AAAA
records.

For host bootstrap, use stage `platform` and an independently verified
`observed.inventory`. Each node needs a unique name, SSH user, public
`host_key` in OpenSSH format without a comment, IP addresses, /dev disk paths,
physical failure zone and roles. Use `server`, `agent` or `media`. Check all
host keys out of band and use an SSH agent. Stage the K3s binary, disabled
systemd units, Helm and `/opt/kaede/cilium.tgz` on clean hosts. Pin
`k3s_sha256`, `cilium_sha256`, `pod_cidr` and `service_cidr` in the request.
Verify the nodes, firewall, address allocation and recovery facilities before
reporting `clean_hosts`, `k3s_binary`, `cilium` and `recovery` as verified.
Rehearse [K3s control plane recovery](#k3s-control-plane-recovery) before
relying on the cluster.

For new multi-node clusters, bootstrap enables the [K3s embedded
mirror](https://docs.k3s.io/installation/registry-mirror). Allow TCP 5001
and 6443 between all internal node addresses. Restrict any additional
6443 access to the API load balancer and trusted management paths. Keep
these ports off the public internet. Every member can read cached images
from Docker Hub, GHCR, docker.dragonflydb.io, quay.io and registry.k8s.io,
including private images. Verify that all nodes and workloads share this
trust boundary, check the firewall in both directions and confirm that
`/etc/rancher/k3s/registries.yaml` is absent on every clean host. Then set
`observed.checks.registry_peers` to `verified`. Use an independently managed
cluster with stage `inspect` if it needs a different sharing policy.

Before relying on a warm node, pull each release image by its full
`repository@sha256:…` reference. Verify that a second node can retrieve
each digest with upstream access blocked. A tag alone does not prove this.
Stage K3s system images, including its matching pause image, on new nodes
before an offline start. Keep an independent offline bundle. The mirror
cannot supply an image after the last cached copy disappears, and custom
registry names outside the list above are not shared.

For a new HA K3s cluster, set `request.k3s_api_ip` to a stable IPv4 address
on an independent, redundant TCP load balancer. Forward port 6443 without
TLS termination to healthy K3s servers. Keep this address distinct from
node and SSH addresses and outside the pod, Service and Cilium address
pools. Check routing from every host, including the first server, and
confirm the balancer can forward to a single healthy backend during
bootstrap. Record `observed.checks.api_load_balancer` as `verified` after
these checks. The servers include this address in their certificates.
Cilium, joins and the exported endpoint all use it. This setting does
not migrate an existing cluster. Leave it unset for single-node installs.

Only after reviewing the live preview, use `kaedectl infra apply` with the
same input and release flags, `--approve DIGEST --yes`. The helper previews
again and blocks changes to the approved goals. It permits creation and
unchanged resources only. Reconcile interrupted operations in the Pulumi
backend and repeat the preview. Never use application maintenance permission
to delete or replace infrastructure. Provider-specific live qualification is
required before relying on a configuration for production.

### K3s control plane recovery

Keep the [K3s datastore and server token](https://docs.k3s.io/datastore/backup-restore)
together. This restores Kubernetes objects and Secrets. Continue taking
[application backups](#backup-and-restore-boundary) for databases, objects
and volume data. Keep a protected copy of the matching K3s version, server
configuration, node names, addressing and network settings separately.

On one managed server with the default data directory, schedule the following
as root at your recovery interval and after token rotation. Supply an offline
age public recipient from `kaedectl backup keygen`. Use a dedicated off-cluster
mount that supports hard links. Confirm its source before each run. The command
checks for a different filesystem and verifies the encrypted copy by reading
it back. It cannot establish where the filesystem is hosted.

```sh
set -eu
mountpoint -q /mnt/control
kaedectl infra backup-k3s "/mnt/control/k3s-$(date -u +%Y%m%dT%H%M%SZ).age" \
  --recipient "$RECIPIENT" --yes
```

Retain the printed SHA-256 receipt independently. Alert on a failed or missed
run and apply retention on the backup store. Leave room on the server for
one private temporary snapshot. SQLite requires `/usr/bin/sqlite3` and uses
an online backup including committed WAL changes. Embedded etcd uses
`/usr/local/bin/k3s etcd-snapshot save`. Do not rotate tokens during capture.

For a drill, isolate the recovery network from the original cluster, storage,
cloud APIs and public traffic before starting any server. For a real recovery,
fence the old nodes first. Restored controllers can start writing immediately.
Use clean hosts with the same K3s version and original configuration. Keep
services stopped. On a private recovery machine, verify and extract into a
new directory with the offline identity and saved receipt.

```sh
kaedectl infra unpack-k3s "$ARCHIVE" /secure/recovery \
  --identity /offline/control.agekey --sha256 "$TRUSTED_SHA256" --yes
```

Transfer the extracted pair securely to the first replacement server. Keep
the identity offline. As root, with the files in `/secure/recovery`, use
the original first server's configuration without any join endpoint.

```sh
set -eu
server=/var/lib/rancher/k3s/server
test ! -e "$server"
install -d -m 0700 "$server/db"
install -m 0600 /secure/recovery/token "$server/token"
if test -f /secure/recovery/state.db; then
  install -m 0600 /secure/recovery/state.db "$server/db/state.db"
else
  test -s /secure/recovery/snapshot
  /usr/local/bin/k3s server --cluster-reset --etcd-s3=false \
    --token-file="$server/token" \
    --cluster-reset-restore-path=/secure/recovery/snapshot
fi
systemctl start k3s
```

For [embedded etcd recovery](https://docs.k3s.io/cli/etcd-snapshot),
run reset once on the first replacement server only. Confirm the membership
reset and start normally without reset flags. Verify API readiness, cluster
identity and a known encrypted Secret. Join the other clean servers one at
a time, then agents. Check quorum and confirm a test write from a second
server. Reconcile storage and application recovery before enabling traffic.
Remove private staging files after verification.

### Removing a disposable infrastructure stack

Use this procedure only for an authorized, dedicated test stack. Before
provisioning, record the account, region, project, stack, existing resource
IDs and free datastore space. Retain the encrypted Pulumi backend and
decryption key until cleanup is verified. A failed apply can leave billable
resources even if no inventory was exported.

1. Stop test traffic. While the test cluster and its controllers are still
   running, remove test Ingresses, load balancer Services and test claims.
   Wait for cloud load balancers and disposable volumes to disappear. Check
   retained volumes separately. On a shared cluster or existing bare-metal
   host, stop here and reconcile only the test resources with its owner.
2. Use the pinned Pulumi CLI and matching plugins, the same backend,
   provider account and credentials as the test. Start in
   `deploy/pulumi/platform` if used, then repeat in `deploy/pulumi/provision`.
   Set `STACK` to the exact test stack and `CHECKPOINT` to a new private
   file outside the project for each export.

   ```sh
   umask 077
   pulumi stack --stack "$STACK" --show-urns --show-ids
   pulumi stack export --stack "$STACK" --file "$CHECKPOINT"
   ```

3. Compare every ID with the provider console and the original inventory.
   Stop on unknown resources, shared ownership or pending operations.
   Resolve incomplete creates against the provider inventory before
   proceeding. Platform command records do not uninstall K3s.
4. For provisioned resources, remove provider deletion protection only on
   the confirmed test IDs. Use the provider checks below. In each stack,
   set `URN` to one confirmed protected resource at a time. Repeat the first
   command for each such resource, including protected components.

   ```sh
   pulumi state unprotect --stack "$STACK" "$URN"
   pulumi destroy --stack "$STACK" --preview-only
   ```

5. Review the entire deletion list. Run `pulumi destroy --stack "$STACK"`
   interactively and confirm only if the list still matches. Keep the
   checkpoint if a step fails. Repeat the inventory check and preview
   before retrying. Verify the stack is empty and check the provider again
   for resources missing from state. Never use a forced stack removal to
   clear an unfinished cleanup.

| Provider | Before deletion | Verify after deletion |
| --- | --- | --- |
| Proxmox VE | Disable Protection under Options for each test clone. Record the VM ID, boot and cloud-init volumes. Leave the source template protected. | Confirm the VM IDs and their disks are gone from the target datastore, compare free space with the baseline and release only test IP reservations. |
| Hetzner Cloud | Disable deletion protection on the test servers and the newly created network. Preserve the supplied firewall and SSH key. | Check servers, subnets, network, volumes, load balancers and allocated Primary and Floating IPs. Release remaining test-only allocations after matching IDs. |
| OpenStack | Check the project and region. Preserve the supplied network, image, key pair and security groups. | Check Nova servers, Neutron ports and floating IPs, Octavia load balancers and Cinder volumes and snapshots. |
| AWS EKS | Disable deletion protection on the test cluster and wait for the update to finish. Preserve the supplied VPC, subnets, operator security group and creation role. | Check EKS, CloudFormation node stacks, Auto Scaling groups, instances, EBS volumes, load balancers, network interfaces, security group rules, IAM resources and any separately created NAT gateways and public IPs. |

## Kubernetes prerequisites

[README step 3](../README.md#3-install-k3s) installs single-node K3s, which
suits a small instance. Never make the kubeconfig world-readable. Keep TCP
6443 private, and don't expose Flannel UDP 8472 or the NodePort range. A
provider firewall is enough; UFW isn't required.

Keep `.kaede/state/inventory-*.json` private. These files contain Kubernetes
Secrets, including inputs for previous or attempted releases. Retain them
with the installation state on encrypted storage. Never include them in a
support request. The installer verifies the inventory against the recorded
digest before an upgrade. For an older installation, replay the unchanged
deployment with its original installer if it supports saving inventories.
Otherwise the new installer must reproduce the installed digest exactly.

### Kubernetes permissions

Use a dedicated application namespace. Treat access to Secrets, pod exec
and workload creation as access to the installation's credentials. Keep
shared controller installation and cluster administration separate.

- Every target needs API discovery and `get` on the `kube-system` Namespace
  to verify the cluster UID. Allow `get` on the target Namespace. Creating
  or applying a Namespace requires cluster-level create or patch rights.
- Planning reads installed objects. Server-side dry runs require the same
  write permissions as applying the plan. Grant get, create and patch on
  the rendered ConfigMaps, Secrets, Services, persistent volume claims,
  Deployments, StatefulSets, Jobs and NetworkPolicies in the target namespace.
  Allow update on ConfigMaps and get, create and update on coordination
  Leases for progress tracking and locking.
- Diagnostics and maintenance need get, list and watch on pods and Jobs,
  get on pod logs, get and create on pod exec, and get, patch and update
  on Deployment scale. Cleanup can delete temporary Jobs and NetworkPolicies
  and retired worker Deployments. Restore needs access to the new namespace.
- Platform assessment lists nodes, ServiceCIDRs, StorageClasses, GatewayClasses,
  IngressClasses and ClusterIssuers, plus Deployments and DaemonSets across
  namespaces. Allow pod discovery for DNS and CloudNativePG and get on the
  selected Gateway. Managed installations also apply CloudNativePG Clusters,
  ScheduledBackups, HTTPRoutes and disruption budgets where configured,
  and list Backups. HA rollout and capture also require get on the
  `failoverquorums.postgresql.cnpg.io` resource named `kaede-pg`.
  Image policy management needs cluster-level access to
  get, create and update Kyverno ImageValidatingPolicies and permission to
  create pods in the target namespace for admission dry runs.

Check the actual installer identity before maintenance. For example,

```sh
kubectl --kubeconfig "$FILE" --context "$CTX" auth can-i get namespaces/kube-system
kubectl --kubeconfig "$FILE" --context "$CTX" -n "$NS" auth can-i update leases.coordination.k8s.io
kubectl --kubeconfig "$FILE" --context "$CTX" -n "$NS" auth can-i create pods --subresource=exec
```

### Bundled single-node Production

In the JSON file passed to `--cluster`, add an optional `bundled` object
alongside `kubeconfig`, `context`, `namespace` and `cluster_uid`. For example,

```json
{
  "bundled": {
    "edge_port": 18080,
    "storage_class": "local-path",
    "storage_size": "20Gi",
    "volume_sizes": { "postgres-data": "80Gi", "garage-data": "1Ti" }
  }
}
```

Choose unused loopback ports before deployment. With this example, point
the host nginx upstream at `http://127.0.0.1:18080`, preserve the public Host
and replace incoming forwarding and `X-Kaede-Edge-Secret` headers with trusted
values. Only set `api_port` for a separate trusted local API client. Leave it
out of the public proxy. Without `edge_port`, provide your own trusted route
to port 80 of the `caddy` Service. Keep that route closed until cutover.

Specify sizes in whole Gi or Ti. Override individual claims by name. Omitted
storage settings use `local-path` and `20Gi`. Keep the target file for plans,
deploys and upgrades. Choose the destination settings before restore and
reuse them unchanged for cutover. Expand existing volumes separately using
the storage provider's procedure. If you set `image_pull_secret`, the named
Secret must be available in the destination namespace. For a fresh restore,
preload images or use node registry access because restore creates the namespace.
Use a separate target file without `bundled` for `--platform`.

### Shared controllers and managed Production

For a prepared target, `kaedectl infra discover --cluster target.json --stack
chat-lab` reads the Kubernetes version, ready nodes, advertised APIs,
storage classes, gateway classes and installed controllers. It makes no
active network probes. Verify missing fields, storage behavior, policy
enforcement, reachability, failure domains and restore results independently.
Keep the output private. The record includes names and address ranges.

Install shared components separately in their prepared namespaces. Only use
a release that includes a signed, pre-rendered
`platform-COMPONENT-X.Y.Z.yaml` with pinned images. Start with
`gateway-api` and `cert-manager` if missing. Recheck discovery before
`envoy-gateway`, `cloudnative-pg` and then `plugin-barman-cloud`. Do not take
over existing controllers. Check the admission webhooks and controller
versions before continuing. Server releases include the Gateway API 1.4.1
standard CRDs. To package CloudNativePG 1.31.0 for `cnpg-system`, release
maintainers can set `SERVER_CNPG_BUILD_PATCHED=true` to build, scan and sign
the temporary Kaede operator. Leave `SERVER_CNPG_IMAGE_DIGEST` unset in this
mode. The manual image rehearsal builds and scans this variant without
publishing it. For an approved upstream operator, disable the patched build
and set `SERVER_CNPG_IMAGE_DIGEST` to its multi-architecture index digest.
With neither option selected, install the controller separately. The following command reviews one component.

```sh
kaedectl infra platform-plan --cluster component-target.json \
  --release release.json --server-version "$RELEASE" --bundle "$BUNDLE" \
  --component cloudnative-pg --component-version "$CNPG_VERSION"
```

Use `platform-apply` with the same flags and `--approve DIGEST --yes` after
review. A new preview runs under the deployment lease. For objects created
by `kaede-platform`, the installer resolves conflicts with its own previous
writes only when it is the sole manager outside subresources. The update is
bound to the observed UID and resource version. Existing unmanaged objects
and CRD schema changes stop the operation. Interrupted installations
require inspection and a fresh plan. The component commands never prune
resources or migrate the existing CNI.

For HA, add `--ha` to both CloudNativePG commands to select the signed
`platform-cloudnative-pg-ha-1.31.0.yaml`. Its two controllers need at least
two eligible nodes. New HA K3s clusters also spread two CoreDNS replicas.
On existing clusters, verify DNS placement independently if the installer
cannot read pods labeled `k8s-app=kube-dns` in `kube-system`. Test node
loss before accepting traffic. Lookups can time out while Kubernetes
removes the failed DNS endpoint, even with a healthy second replica.

Without `--platform`, Production uses bundled PostgreSQL. It has no
continuous WAL archive. Recovery can lose all writes since the last backup.
Choose the database layout before the first deployment.

For a **new** managed database, pass `--platform platform.json` to both
`kaedectl plan` and `kaedectl deploy` along with the pinned cluster and
release flags. Never point this at a database that already contains writes.
The platform file contains three objects.

- `assessment` contains the versioned request and observations used by
  `infra plan`, with stage `inspect`, matching cluster UID, namespace,
  storage class and actual voice and HA settings.
- `data` selects `size` such as `100Gi`, the name of a preconfigured off-site
  Barman `backup_store` and, for HA, the verified `failure_label` such as
  `topology.kubernetes.io/zone`. Set `data.operator_namespace` if the controller runs
  outside `cnpg-system`. Its pods need the label
  `app.kubernetes.io/name=cloudnative-pg` for instance status on TCP 8000.
  Prepare the [CNPG capacity reporter](#cnpg-capacity-reporter) before deployment.
- `edge` selects mode `existing` or `envoy`, delivery `existing`, `provider`,
  `bgp` or `l2`, the actual `traffic_policy` and, with Cilium, `cluster_id`.
  Supply `address_pools` and `reserved` CIDRs for address conflict checks.
  L2 requires Cluster traffic policy and proven client IP preservation. Envoy
  needs `gateway`, its `namespace`, the data plane `proxy_namespace` and an
  HTTPS `listener`. Configure the listener to strip untrusted forwarding and
  Kaede headers and supply exactly one client address. Verify aggregate limits
  at the chosen replica count. A NetworkPolicy isolates the internal limit
  proxy, which supplies Caddy's credential from a Secret.

On an existing managed installation, review upload limit changes in the
plan. The limits proxy rolls out with a new configuration Secret and keeps
the previous one for recovery. HA replica changes also update the matching
disruption budget. Before enabling the push relay, configure DNS and TLS
for `push.` on your domain. For a hostname change the installer waits for
the Gateway listener to accept the current HTTPRoute and resolve its
references. Verify the public endpoint separately.

Install the Barman Cloud plugin before creating a managed database or
restoring its WAL archive. The CloudNativePG `standard` PostgreSQL image
uses the plugin for archiving and recovery. If an existing database uses
the in-tree Barman integration, keep its current image until you have
migrated to the plugin and verified recovery from a fresh backup.

New CloudNativePG installations request an immediate Barman base backup
and schedule another nightly at 02:00 on the controller clock. Before
starting workers, the installer waits up to 15 minutes for a completed
backup and healthy WAL archiving. Grant the installer permission to get
the Cluster and ScheduledBackup and list Backup objects in the namespace.

Check `kaedectl status --cluster TARGET.json` or `kaedectl doctor --cluster
TARGET.json` for WAL health and the latest completed scheduled backup.
Kaede checks that Barman is enabled as the WAL archiver for the installed
ObjectStore and that the completed backup identifies the current cluster UID.
Keep `kaede-pg-nightly` on the generated `0 0 2 * * *` schedule with
`backupOwnerReference: self`. A changed schedule, missing ownership or
a newer backup using a different plugin blocks archive verification.
CloudNativePG can report successful archiving even without an archive writer.
If archiving was disabled or the destination changed, check for missing WAL
segments. If continuity is uncertain, take a fresh base backup and rehearse
[point-in-time recovery](#database-point-in-time-recovery) from it before
relying on the new recovery window.

A failed backup, an archive error or a base backup older than 26 hours
needs attention. Check Barman access, object store capacity and available
WAL space. A running retry leaves the failure visible until a newer scheduled
backup completes and passes verification. If the first backup failed, wait
for that confirmation before retrying the deployment. These checks do not
verify remote retention or replace a point-in-time recovery drill.

On a single K3s node, `local-path` volumes normally share host storage.
Record enforcement as `unsupported` if the requested size is not a quota.
Test free-space alerts on the filesystems holding PostgreSQL data and WAL
before setting `assessment.observed.checks.free_space_alerts` to `verified`.
Keep the CNPG capacity reporter enabled.

**Planned downtime for one CloudNativePG instance.** The primary's
disruption budget blocks eviction, including automatic node drains.
Schedule a write outage, verify a recoverable backup and recent WAL,
stop writers and pause automated updates. Confirm the original node and
its volume will return. A local volume cannot follow a replacement node.
Never use this procedure for HA or force-delete the pod or its claim.

1. Verify the context, namespace, node and healthy single instance.
   Cordon the node. In the application namespace temporarily run
   `kubectl patch clusters.postgresql.cnpg.io kaede-pg --type=merge -p '{"spec":{"enablePDB":false}}'`.
2. Wait for `kaede-pg-primary` to disappear from `kubectl get pdb`.
   Use normal eviction for maintenance. Respect other workloads' budgets.
3. Uncordon the same node and wait for the database to become Ready on
   its original claim. Restore protection with
   `kubectl patch clusters.postgresql.cnpg.io kaede-pg --type=merge -p '{"spec":{"enablePDB":true}}'`.
   Restore protection even if maintenance is aborted.
4. Confirm the primary budget allows zero disruptions and verify data and
   WAL archiving before resuming writers and automated updates.

HA requires three independent domains, external redundant S3 storage, two
ClamAV replicas, verified broker fencing and spare capacity. For a new
installation pass `--broker-file PATH` to `kaedectl init --profile production`.
Use a private 0600 file containing the authenticated external `rediss://`
URL and a URL-safe password of at least 32 characters.
Before storage initialization and on password rotation, the preflight Job
checks TLS, authentication, `PING` and the primary role via `INFO replication`.
Allow both commands for the application account. A replica can answer
`PING` while refusing writes. If the check fails, confirm the endpoint routes
to the primary and the previous primary is fenced before retrying.

To rotate an external HA broker password, the broker must support two
active passwords for the same account. Keep the old password active and
add a new one. Put the same URL with only the password changed in a new
0600 file without a trailing newline. Run
`kaedectl secrets rotate external-broker --file PATH --dry-run`, then
repeat with `--yes` in place of `--dry-run`. If using Infisical, stage
the updated role mappings. Plan and deploy with the installed release
and HA platform. The preflight check runs before replacing consumers.
It does not establish fencing or test queue
permissions. Check job delivery, gateway traffic and capacity reporting
before revoking the old password. If a check fails, retain both passwords
while recovering. Re-enable the old password before rolling back to a
revision that uses it. This procedure cannot move queues or rotate
bundled Dragonfly credentials.

Before confirming `s3_resilience` for an external Garage cluster, rehearse
node loss and replacement on a disposable cluster with the same topology.
Write test objects larger than one block, record their checksums and delete
one while a node is down. Check any timed-out writes by key after quorum
returns. A timeout leaves the outcome uncertain.

Before taking another node offline, check `garage layout history` for a
stable layout **and** verify block replication on the replacement. A stable
layout confirms metadata migration. An S3 read through the new node can
still fetch blocks from a peer. Check the replacement's resync queue and
errors with `garage stats`, then verify the test blocks locally. After the
next simulated failure, compare object checksums and confirm the deleted
key still returns 404.

Multi-node LiveKit is blocked
until shared state and failover are qualified. Exercise database failover,
archive restoration, media authorization, broker isolation and reconnect
behavior on the actual platform before switching DNS.

### Automatic recovery for dedicated Hetzner data hosts

For a new external HA deployment, [the recovery service](../deploy/ha/)
supports three dedicated Hetzner Cloud hosts with persistent Garage storage
and Dragonfly replicas. Run one controller on a separate Linux management
machine. The controller never changes server power or provisions machines.
Do not run a second controller, Sentinel or a competing promotion operator.

1. Use the pinned [server images](../deploy/server-images.json) in Docker
   containers named `dragonfly` and `garage`. Use private IPv4 addresses,
   host networking and restart policies. Limit the data ports to the required
   peers and proxies. Keep the Garage admin API private. Isolate the backend
   network or use an encrypted tunnel across untrusted links.
2. Set matching `DFLY_requirepass` and `DFLY_masterauth` in a protected
   environment file. **Every Dragonfly process must boot read-only** with
   `--replicaof=127.0.0.1:1` and an unused local port 1. Bind to the private
   address on port 6379. Override the image's localhost health check with
   authenticated PING to that address. For initial setup on empty hosts only,
   use authenticated `REPLICAOF NO ONE` on the first host and
   `REPLICAOF FIRST_PRIVATE_IP 6379` on the other two. Verify replication and
   write a test stream before enabling the controller. Never bootstrap over
   an existing dataset.
3. Use one Garage layout with replication factor three and one zone per
   host. Set each `rpc_public_addr` to its private address on port 3901.
   For a low-latency private network, test these top-level settings before
   the TOML sections. Benchmark large transfers under load before adoption.
   Garage schedules a missing-block check after twice the RPC timeout.
   Previously queued blocks retain their original deadlines.

   ```toml
   rpc_ping_timeout_msec = 2000
   rpc_timeout_msec = 15000
   ```

4. Adapt the [HAProxy listeners](../deploy/ha/haproxy.cfg.example) for
   redundant private proxies behind stable addresses. Configure certificates,
   connection timeouts and the protected `DRAGONFLY_PASSWORD` environment
   variable. Restrict the listeners to authorized clients. Wait for initial
   checks to select exactly one writable server before admitting traffic.
   Use the broker's `rediss://` address with `--broker-file` and the HTTPS
   endpoint for external S3. Preserve the signed Host header.
5. On the controller, create a system account `kaede-recovery` and a private
   directory `/var/lib/kaede-recovery` owned by it (0700). Supply three files
   there (0600). Use a read-only Hetzner project token in `hetzner.token`,
   a `nodes.json` mapping actual server IDs to their private addresses, and
   an OpenSSH `sshconfig` with one `Host data-ID` alias per server. For example,
   `{"101":"10.84.1.1","102":"10.84.1.2","103":"10.84.1.3"}` uses aliases
   `data-101`, `data-102` and `data-103`. Pin host keys and use absolute paths
   for `UserKnownHostsFile` and `IdentityFile` outside home directories.
   SSH needs access to the two containers and the cloud-init instance ID.
   The supplied unit enables `--expire-rpc`. This needs `ss` with permission
   to close sockets on the dedicated hosts. After Hetzner confirms a host
   is off, it drops established Garage connections between its private IP
   and the surviving peers on TCP 3901. Remove that flag if the hosts or
   port are shared. Requests can then stall until TCP detects the failure.
   Docker access is root-equivalent. Restrict this credential to these hosts.

Install from the checkout on the controller after verifying all three hosts.

```bash
sudo install -Dm755 deploy/ha/recover.py /opt/kaede-recovery/recover.py
sudo install -m644 deploy/ha/kaede-recovery.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start kaede-recovery.service &&
  sudo systemctl enable --now kaede-recovery.timer
sudo journalctl -u kaede-recovery.service -n 30
```

The timer checks every five seconds after each pass. Keep the controller
state on persistent storage. Promotion requires a healthy observation within
three minutes, both surviving replica processes with matching offsets and
replication history, and two matching checks that the old writer is gone.
For an unreachable host, both checks must confirm power off through Hetzner.
If the host rebooted between passes, both checks must show the same new
Linux boot ID and the same new read-only Dragonfly process in its initial
quarantine. The controller then promotes a surviving replica and attaches
the returning host to it. After updating the controller, allow one healthy
pass to record the primary's boot ID. A container restart alone does not
qualify for automatic promotion.
A partition, a paused process, ambiguous promotion or conflicting writable
roles requires investigation. Monitor failed passes. If the controller is
down, existing traffic can continue but automatic promotion stops.

Returning replicas follow the recorded primary. After a Garage restart the
controller requests table and block repair once all members are visible.
If a request fails, the controller continues on other hosts and retries
unconfirmed requests on the next pass. A new Garage restart resets this
progress for all three hosts. Acceptance only means the repair was queued.
Verify actual convergence with the checks above. Replacement disks, changed
server IDs, full-cluster loss and lost controller state require manual
recovery. Stop the timer before maintenance and verify the authoritative
dataset before changing state. Asynchronous replication can lose recent
writes even when both surviving offsets agree. Verify pending jobs, lease
quarantine, login, message delivery and object integrity under load before
accepting this topology.

### CNPG capacity reporter

Use a database storage driver that exposes actual PVC available and total
bytes with timestamps through the kubelet summary API. Kaede places WAL on
the data volume. A separate WAL claim or a driver that omits statistics
will fail the deployment check. Monitoring can stay disabled.

Before deploying, create a dedicated service account in the application
namespace. A cluster administrator should restrict its statistics access to
the nodes eligible to host database instances. For example, set `NS` to the
application namespace and `NODE` to a database node name in the verified
test context. Repeat the `--resource-name` flag for every eligible node.

```sh
kubectl -n "$NS" create serviceaccount kaede-cnpg-capacity
kubectl -n "$NS" create role kaede-cnpg-capacity --verb=list --resource=pods
kubectl -n "$NS" create rolebinding kaede-cnpg-capacity \
  --role=kaede-cnpg-capacity --serviceaccount="$NS:kaede-cnpg-capacity"
kubectl create clusterrole "kaede-capacity-$NS" --verb=get \
  --resource=nodes/stats --resource-name="$NODE"
kubectl create clusterrolebinding "kaede-capacity-$NS" \
  --clusterrole="kaede-capacity-$NS" --serviceaccount="$NS:kaede-cnpg-capacity"
```

These permissions expose pod specifications in that namespace and usage
statistics for workloads on the selected nodes. Keep the namespace dedicated
to Kaede. Do not grant `nodes/proxy`. Allow the reporter to reach the API,
broker, DNS and each node's kubelet on TCP 10250. Enable kubelet webhook
authentication and authorization. The serving certificate must cover the
node IP. When the kubelet uses a separate CA, supply its PEM bundle as
`ca.crt` in the namespace ConfigMap `kaede-kubelet-ca` before deploying.

Check `deployment/cnpg-capacity` if deployment waits on storage. The reporter
checks every database instance and publishes the most constrained reading
for both data and WAL. The API rejects readings after 40 seconds without a
report or two minutes without a fresh underlying volume measurement. Check
node permissions after node replacement. Fresh readings and sustained
headroom allow imports to resume automatically.

### Optional Kyverno admission checks

On Production clusters with Kyverno 1.20.0 use the
[ImageValidatingPolicy](https://kyverno.io/docs/policy-types/image-validating-policy/)
integration to verify the signed backend, frontend and ClamAV indexes at
admission. It also checks LiveKit and Prometheus when the release uses
Kaede's signed rebuilds. It requires the original registry references and access to
their signatures. Use CLI digest verification alone for disconnected
mirrors. Protect the workload labels and namespace with Kubernetes RBAC.
This policy selects labeled Kaede application Pods and excludes vendor
workloads. It evaluates admission requests, including ephemeral container
updates. It does not scan existing Pods in the background. Review running
images and custom sidecar injection before enforcing.

Start with a server-side preview in the intended application namespace.

```sh
kaedectl infra image-policy --mode audit --cluster TARGET.json \
  --controller-namespace kyverno --release release.json --server-version "$RELEASE"
```

1. Review the plan and repeat with `--approve DIGEST --yes`. Use
   `--namespace NAME` in place of both cluster flags to inspect the policy
   itself without contacting Kubernetes.
2. Wait for readiness and repeat the preview with `--check`. Signed images
   must pass in their assigned roles. Expect warnings when the probes swap
   the backend image with a frontend, ClamAV or signed service image.
   The probes use server-side dry runs
   and create no Pods.
3. Review the audit reports. Repeat the preview, approval and check with
   `--mode enforce`. All role mismatches must now be denied. An
   unavailable webhook or registry blocks the check.
4. Before an upgrade include `--from-release OLD/release.json --from-version
   "$OLD_VERSION"` throughout both modes to cover the compatible rollback
   image pair. Rehearse policy changes before updating production. Applying
   audit mode temporarily changes denials to warnings.

### Local production image imports

By default Docker builds the images and a root-owned helper loads them into
K3s's containerd. [README step
4](../README.md#4-download-kaede-and-enable-local-image-imports) covers
installing it and why it needs sudo. For several nodes or a remote cluster,
use a registry and, if needed, an image-pull Secret.

## Validate and start

Deploy commands are in [README steps 6 and 7](../README.md#6-configure-your-instance).

`.kaede-kubernetes.json` pins the kubeconfig, context, namespace, cluster UID,
storage, and image delivery, and every production action checks the cluster
identity. `KUBE_CONFIG=/path/to/config.json` selects another saved deployment
and `ENV_FILE=/path/to/operator.env` its environment. Never change the
namespace or storage class to work around a failed rollout; that selects
different data.

A deployment runs preflight, then the migration Job (which creates and
bootstraps the schema on first run) before any new writer starts, then
`storage-init`, then readiness-gated worker, API, gateway, public, scheduler,
edge, and frontend. A preflight or storage-init failure stops before any new application
starts. Application rollouts leave the loopback bridges and stateful services
running. The topology targets a single node with local-path volumes; watch free
disk yourself.

## Backup and restore boundary

### Encrypted recovery with kaedectl

Use `kaedectl backup keygen /offline/kaede.agekey --yes` on an offline
machine, or use an existing age X25519 recipient. Keep the private identity
offline with mode `0600`. Store only the public recipient under
`backup.recipient` in `kaede.yaml`. For an already deployed installation,
`backup create --recipient age1…` selects a recipient without editing the
saved revision. Ordinary backups use the deployed revision, its credentials
and its recipient even with uncommitted or saved edits. To change the
recipient immediately, pass `--recipient` explicitly. A pending rollout
still blocks capture. Finish edits before a stopped handoff or migration.

Confirm the maintenance window first. Capture stops the edge and application
writers, checks the stored identity and waits until 16 minutes after the
latest upload ticket expires so in-flight uploads can finish. A fresh ticket
can add about 31 minutes of downtime by default, or 76 minutes at the maximum
ticket lifetime. Older tickets outside that window add no delay. Capture then
copies PostgreSQL, Dragonfly and the three private S3 buckets. Keep any
external upload path or independent writers fenced throughout. Production
requires a dedicated namespace and a pinned target. For bundled Dragonfly the temporary recovery Job needs read access to
the broker PVC and its snapshot files.

Capture checks each data stream against a byte count and SHA-256 sent by its
producer. Capture and `backup verify` both check PostgreSQL 16 custom dump
entries and compressed blocks, broker tar entries and queue metadata, and
the object sizes, digests and bucket end markers. These checks cannot prove
that a broker can load its snapshots or that the application can read every
referenced object. Run an isolated restore before relying on a recovery set.

CloudNativePG capture supports a single instance with bundled Dragonfly
or three ready instances with external S3 and a dedicated TLS Dragonfly
database. Capture checks the database owner and pins the primary and any
replicas by pod UID. A detected switchover or member replacement invalidates
the attempt. Keep the saved revision unchanged, including its original
database URL.

For HA, fence every other broker client before capture. The helper reads
**every key** in the selected database twice. Allow time for both passes
and memory for per-key digests and the largest value. Use Dragonfly 2.2.3, 1.40.2 or 1.39.0
in standalone mode on the writable endpoint. The account needs INFO,
CLIENT ID, SCAN, TYPE, XLEN, XINFO GROUPS, PEXPIRETIME, DUMP, TIME and
DBSIZE. Keys over 1 MiB or serialized values over 512 MiB abort capture.
Restore uses a fresh bundled broker password, preserves absolute expiry
times and checks pending queue entries. Rehearse an isolated restore and
verify outstanding jobs before cutover. This procedure does not recreate
the external HA topology.

Keep independent WAL backups for [database point-in-time recovery](#database-point-in-time-recovery). For a planned move,
`--stay-stopped` leaves the application and capacity reporter stopped. The
database operator and database remain active. Fence all other clients too.

Set `backup.minimum_free` in the deployed YAML to the space you expect
the next local archive to need, including growth (for example `25GiB`).
Before stopping writers, the installer checks the archive filesystem
against the largest of this value, the previous successful archive size
and the configuration and credential bytes. On the first run without a
configured minimum, only those known inputs are counted. This check
doesn't reserve space or predict growth during capture. Keep additional
room for the running database, broker snapshots and restore staging.

Ordinary backups require a running API and attempt to restart previously
active workloads even if capture fails or you interrupt the command. Allow
cleanup to finish. Community also requires the configured edge services to
be running. After capture it waits up to five minutes for the API and
services whose health checks are still starting, then tries
to reopen the previously active edge even if a service failed to recover.
After restart, Community checks every configured service and replica,
including those already down when capture began. It leaves previously
stopped services alone. If the archive and any requested copy succeeded
but service checks reported problems, `backup create` prints the receipt
with `restart_warnings` and exits with status 1. Investigate with
`kaedectl doctor` before retrying. Use `--stay-stopped` for moves to keep writers fenced,
including after failure. A lost deployment lease, failed helper cleanup or
abrupt process exit can leave services stopped. Check the edge, workloads,
active Jobs and backup status before retrying. Never restart a fenced source
while a destination can accept writes.

For an interrupted ordinary Community backup, first confirm no destination
can write and no backup helper is still running. Run
`kaedectl backup resume-community --destination-fenced --yes` on the source.
The command requires the same installed release, restores the services
recorded before shutdown and checks every configured replica of those
workloads before starting the edge. If a replica is missing or unhealthy,
repair it and repeat the command. A scheduled retry stops before shutdown
if a previously active service is still down, even when the API is back.
It preserves the original restart record. After recovery, run a new backup
and verify it.

For an interrupted ordinary Production backup, run `kaedectl status`
on the operator host. If it reports an interrupted `backup` operation,
confirm the original process has exited, every destination is isolated
and no other operator is changing the cluster.
Allow the previous deployment lease to expire, then run on the original
operator host with the same installation directory and target file.

```sh
kaedectl backup resume-kubernetes --cluster target.json --destination-fenced --yes
```

This removes only the recovery Job identified by the backup record and
restores the saved replica counts in dependency order. Originally stopped
deployments stay stopped. If readiness fails, resolve the cause and rerun
the same command. If the release, namespace or workloads changed, keep the
edge closed and reconcile those changes before resuming. Run a fresh backup
and verify it after recovery. This command excludes `--stay-stopped`
captures, moves and maintenance upgrades.

```sh
kaedectl backup create --maintenance --yes --offsite-dir /mnt/independent
kaedectl backup list
kaedectl backup verify /mnt/independent/SET.age --identity /offline/kaede.agekey \
  --receipt-key PINNED_PUBLIC_KEY
kaedectl restore /mnt/independent/SET.age --config /rehearsals/NEW/kaede.yaml \
  --identity /offline/kaede.agekey --sha256 TRUSTED_RECEIPT_HASH \
  --release /releases/release.json --server-version X.Y.Z --yes
```

Supply `--cluster /path/to/pinned-target.json` separately on capture and
restore for each Kubernetes endpoint. Use a new namespace for restore. Omit
the flag for a Community endpoint.

For offsite backups, save the public `receipt_key` from `backup create` or
`backup schedule` separately from the backup store. Keep each `.age` file
with its matching `.age.sig` and retain both filenames. The private signing
seed stays in `.kaede/state/receipt.seed` on the management host. Scheduled
jobs pin the key. If the seed is missing or the key has changed, the job
keeps the local archive and reports `copy_failed` before writing offsite.
After rebuilding a host, reschedule backups, record the new public key and
keep the old one for older archives.

After host loss, run the verification command above with the saved public
key. Check `sender_verified` is true, confirm the domain and capture time,
then use the reported `sha256` for restore and cutover. A signature cannot
tell you whether a newer backup is missing. Without the public key or for
an older unsigned backup, compare the hash against a trusted creation
receipt saved independently. A hash computed from the offsite file alone
does not authenticate its source.

New backups carry the highest release version and withdrawals known to the
installation at capture time. Restore rejects a signed target withdrawn in
that record, even on a fresh host. Older archives and converted legacy
exports may lack this history. Check the latest signed channel for newer
withdrawals before activating any restore.

Use an absolute offsite directory on a filesystem separate from both the
configuration and the local archive. Supplying an empty `--offsite-dir`,
`--offsite-id` or `--receipt-key` stops the command before maintenance.
A missing mount or failed read-back
leaves the local archive in place and reports `copy_failed`. Scheduled copies
pin the filesystem and directory IDs. Re-run `backup schedule` to pin an
older timer or after verifying a replacement mount. Separate filesystems can
still share a disk or host. Confirm off-host retention independently.

To limit local copies, pass `--keep-local 7` and `--offsite-dir` to
`backup schedule` or `backup create`. This keeps the newest seven
`rotating-*.age` files in the default local backup directory. The default
is no rotation. Only ordinary captures created with a positive count
participate. Manual archives without that prefix, final move archives and
all offsite files remain untouched.

Allow space for the new archive before rotation. After a successful copy,
the installer reads the eligible local and remote archives again, checks
the signatures and deletes older local copies. A missing, altered or
unverifiable pair stops rotation and reports `retention_failed`. Check the
mount and recover a valid signed pair before retrying. A signing key change
requires reviewing the older set separately.

Capture compares clean and encrypted local attachment originals with the
object stream, including byte counts and any saved SHA-256 digests. Use
storage that lists object keys in UTF-8 byte order. Missing originals or
conflicting references must be reconciled before retrying. Restore checks
the references and sizes again. Budget one additional read per distinct
original with a saved SHA-256 digest to verify the restored bytes against
the database. Older records without a digest get key and size checks only.
These checks exclude remote originals,
deleted rows, unfinished uploads and generated previews.

Restore needs a nonexistent installation directory and private, encrypted
scratch storage on its parent filesystem large enough for the decrypted
components. It uses new volumes, verifies the original domain and keys,
checks stored evidence and reads objects back. New bundled Dragonfly backups
record a fingerprint of queued jobs, delivery cursors and pending claims.
Restore checks it against the recovered streams before continuing. Older
bundled archives retain their original queue count checks. Use an installer
that supports the new fingerprint when restoring new archives. The restored
services stay isolated.

Restore clears access grants, unfinished MFA challenges and setup, gateway
sessions, connection ownership and gateway cache readiness on the destination.
Login throttles, replay guards, expiring worker leases and pending jobs retain
their captured state and expirations.

For a final `--stay-stopped` handoff, clients can refresh valid sessions and
reconnect. For any other backup, users must sign in again and request new
account verification, password reset or email change links. Restore revokes
refresh sessions and expires outstanding links and their queued emails.
If a previous installer left stale credentials on an isolated destination,
repeat the restore in a new directory before cutover. Review password, MFA
and account changes since capture separately before reopening access.

To replace bundled service credentials, add `--rotate-bundled-credentials`
to the restore command for a fresh destination. It generates PostgreSQL
and Dragonfly passwords with matching application URLs, plus new Garage
RPC, admin and S3 credentials. Domain, federation identity and evidence
keys stay intact. Management-only recovery cannot change credentials.
Keep the old installation fenced after cutover. The original services
still accept the old passwords until retired. Capture a fresh encrypted
backup of the new installation before resuming routine operations.

To rotate `KAEDE_SECRET_KEY`, add `--rotate-application-key` to restore.
Use a backend image matching the recovered schema. The restore re-encrypts
the instance signing key, authenticator secrets, pending email changes,
outbox messages, webhook tokens, push credentials and voice credentials
in one database transaction. It verifies the same public federation identity
before and after the change. Allow space for database updates and WAL.
Previously signed tracker cursors and temporary history media links may need
to be requested again. The gateway and evidence keys are independent.
You can combine all three restore rotation flags. Retain the original keys
for older backups and back up the new keys before cutover.

To rotate `KAEDE_SAFETY_EVIDENCE_KEY`, add `--rotate-evidence-key` to
the restore command. This re-encrypts case and report snapshots, buffered
evidence in PostgreSQL and private evidence objects in the new installation.
It can be combined with `--rotate-bundled-credentials`. Allow space for
database updates and WAL. If verification fails, keep the destination
isolated and retry in a new directory with the original archive. After a
successful restore, export the new root keys and take a fresh backup.
Retain the original keys with older recovery sets for their full retention
period. Rotation cannot revoke access to previously copied data.

External S3 objects are copied to a fresh bundled Garage. Allow space for a full local copy of the objects.
New Community backups remember the deployed HTTPS or loopback listener,
including command-line overrides. For older archives or a move from
Kubernetes, choose `restore --public-tls` for built-in HTTPS or
`restore --edge-port PORT` for a loopback reverse proxy. Restore saves the
choice for cutover and keeps the listener offline during verification.
For external S3 sources, restore replaces the S3 credentials and public media URL. Before cutover,
configure DNS, TLS and the proxy for `media.<domain>` and verify downloads.
No public traffic or federation delivery
starts. Rehearse login, attachments and messaging on a private edge before
any separately supervised cutover. Keep the original source fenced.

### Database point-in-time recovery

Use `kaedectl backup plan-pitr` to render a separate CloudNativePG cluster
from a Barman base backup and continuous WAL archive. The command prints
JSON and never contacts the cluster. It assumes the original server name
`kaede-pg`. It restores the **database only**. Keep all writers disconnected.

1. Pick a time after a completed base backup and before the unwanted change.
   Verify WAL coverage through that time. Use the matching PostgreSQL major
   version and a trusted release with a pinned `cnpg-postgres` image.
2. Prepare a new isolated namespace on a recovery cluster with CloudNativePG
   and the Barman plugin. Create an `ObjectStore` there with read-only access
   to the original archive prefix. Keep the storage endpoint and encryption
   settings consistent. Allow enough space for the uncompressed database.
3. Set `TARGET_TIME` to an RFC3339 timestamp with an explicit offset and
   at most six fractional digits, for
   example `2026-01-15T09:31:27.123456Z`. Generate and review the manifest.
   Confirm the context, namespace and storage class before creation.

```sh
kaedectl backup plan-pitr --release "$CURRENT/release.json" --server-version "$VERSION" \
  --namespace "$RECOVERY_NS" --object-store archive-reader --storage-class "$CLASS" \
  --size 100Gi --target-time "$TARGET_TIME" > recovery.json
kubectl --context "$RECOVERY_CONTEXT" -n "$RECOVERY_NS" create --dry-run=server -f recovery.json
kubectl --context "$RECOVERY_CONTEXT" -n "$RECOVERY_NS" create -f recovery.json
```

Wait for `Cluster/kaede-recovery` to become ready. Verify a known transaction
on each side of the target time and run the [database checks](#check-a-postgresql-logical-import).
Match recovered attachment and evidence references to preserved object
versions by key, size and digest. An overwritten key may require an older
object version. Reconcile outstanding broker work, signing keys and external
side effects before planning any return to service. Do not point application
traffic at the recovery database or write WAL to the source prefix.

### Check a PostgreSQL logical import

For a database-only rehearsal, start from an isolated restored copy and a
new, empty CloudNativePG database owned by `kaede`. Keep both databases
offline to application writers. Use the same PostgreSQL major version.
Set up separate libpq service entries named `source` and `destination` for
the two isolated databases. Use a private encrypted scratch directory for
the dump and reports. From the repository root, run the following commands
with PostgreSQL client tools and the database owner credentials.

```sh
set -eu
umask 077
: "${SCRATCH:?Set SCRATCH to a new private directory}"
check=deploy/kubernetes/check-import.sql
test "$(psql -XqAt 'service=destination' -c \
  "SELECT count(*) FROM pg_tables WHERE schemaname='public'")" = 0
psql -XqAt 'service=source' -f "$check" > "$SCRATCH/source.txt"
pg_dump -Fc --no-owner --no-acl 'service=source' > "$SCRATCH/kaede.dump"
pg_restore -d 'service=destination' --no-owner --no-acl \
  --single-transaction --exit-on-error "$SCRATCH/kaede.dump"
psql -XqAt 'service=destination' -f "$check" > "$SCRATCH/destination.txt"
diff -u "$SCRATCH/source.txt" "$SCRATCH/destination.txt"
```

Review every difference before proceeding. Compare the schema head,
extension versions, index definitions and validity, row counts per partition
and sequence positions. PostgreSQL can rewrite casts in partial indexes.
Check predicate behavior and test sorting and uniqueness with representative
usernames and channel names, especially when moving from musl to glibc.
Verify message contents and attachment hashes separately. This rehearsal
does not move queues, objects or the installation's deployment record.
Keep the original volumes offline until the migration decision is final.

### Replace a lost Kubernetes management host

If the original namespace is healthy and unchanged, stop the old management
host and its timers. For a native bundled installation with native Secrets,
use the installer and signed release matching the running version. Verify
the backup receipt independently. Choose a new private directory.

```sh
kaedectl --config /srv/rebuilt/kaede.yaml restore "$ARCHIVE" --management-only \
  --cluster TARGET.json --identity "$IDENTITY" --sha256 "$TRUSTED_HASH" \
  --release "$CURRENT/release.json" --server-version "$VERSION" --yes
```

This takes the namespace Lease, checks the live release, workloads,
credential mounts, database identity and schema, and writes local state
only. It never restores database rows, objects or queues. A different
revision or inventory requires the matching management copy. Do not use a
data restore to resolve a management mismatch.

Review the recovered plan and take a new backup before scheduling updates.
Management recovery retains archived channel history when available.
Keep any newer channel state from the old host and check for withdrawals
issued since the backup.
Recreate timers and record the new offsite receipt key. Keep the previous
public key for older archives.

### Activating a verified restore

Only promote the final restore from a signed release. Keep public traffic in
maintenance. Stop source writers, uploads, federation workers and automatic
restarts. On a shared host also stop source listeners such as Grafana.
Community checks loopback port availability before committing to cutover.
If the check fails, free the port and retry. Docker can still detect a
conflict on another interface or a privileged port later in startup.
Confirm the backup contains every accepted write. If the source
accepted writes after capture, take another backup and restore to a new
destination. Keep the destination configuration and data unchanged.
For a planned move, create the final archive with `backup create --stay-stopped`.
Cutover reports its capture time and age. The encrypted marker records the
request to leave writers stopped. Verify that nobody restarted the source.

If the original host is lost, fence it against rejoining and review the
capture time with `backup verify`. Ordinary backups, converted exports and
older archives lack the marker. To activate one, also pass
`--accept-data-loss` after accepting that all later writes may be lost.
This flag never replaces `--source-fenced` or receipt verification.

If private search is enabled, confirm the Meilisearch index belongs only to
this installation before cutover. Restore queues a rebuild in the recovered
database. After cutover the search worker recreates the index from restored
messages, including when an external index survived. Search results may be
incomplete until `kaedectl doctor` reports search as ready.

Check the destination clock before restoring a non-final backup. Restore
advances local guild event numbers to the current Unix time in microseconds
to trigger a fresh snapshot when peers see the gap. It revokes history export
grants for local guilds, so peers must restart any interrupted history imports.
Remote guild cursors stay unchanged. If the clock is behind a previous recovery, peers may
already have higher numbers. Verify a new guild change and message deletion
on a peer before reopening public access. A snapshot cannot recover writes
lost since the backup.

```sh
kaedectl cutover /mnt/independent/SET.age --config /recovery/NEW/kaede.yaml \
  --identity /offline/kaede.agekey --sha256 TRUSTED_RECEIPT_HASH \
  --release /releases/release.json --server-version X.Y.Z \
  --source-fenced --yes
```

Use the same target and release options as restore. Pass the destination
`--cluster` file for Production or repeat any Community `--subnet-pool` and
`--docker-gateway` settings. The source fence is your confirmation. The tool
cannot stop independent writers on another installation. Cutover decrypts
the archive again, checks the destination inventory and compares PostgreSQL
rows, queued jobs, delivery cursors, pending claims and stored objects with
the verified restore. Use the same installer build for restore and cutover.
An older restore that recorded only queue counts needs a fresh isolated
restore before this check can pass. Allow time for a full read.
Cutover starts workers and opens the application edge without
rerunning bootstrap or migrations. Check readiness, messaging and media
before directing traffic to the new installation.

Community waits for ClamAV before switching the recovered data services.
If scanner startup times out and status still says `isolated-verified`,
confirm only the three restored data services are running. Keep the source
stopped and repeat the original cutover command.

If cutover is interrupted, keep both edges closed and the source stopped.
Check `kaedectl status` and both installations for active writers, including
workers that may already have consumed jobs. Reconcile any new writes before
retrying recovery in a fresh destination. Ordinary `deploy` cannot promote an
isolated restore or resume a partial cutover.

On Linux, `kaedectl backup schedule --at 03:00 --maintenance --yes` installs
a daily systemd user timer in local time. Use `--offsite-dir` for a second
copy. Backup and update schedules warn if they cannot confirm the user
manager will run after logout. Check `loginctl show-user "$USER" -p Linger`.
If needed, ask the administrator to run `loginctl enable-linger "$USER"`
for the scheduling account. Inspect the reported
timer with `systemctl --user status` and the service with
`journalctl --user`. Missed windows do not trigger catch-up interruptions.
`kaedectl status` shows the latest backup attempt and its age if capture
completed. `kaedectl doctor` flags failed backups and samples older than
26 hours.
A successful read-back does not replace a periodic isolated restore.

### Backup alerts

Run this check every five minutes from a separate timer on the operator
host, including when the daily backup job fails to start. Use the same
configuration path and operator account as the backup job.

```sh
kaedectl --config /srv/kaede/kaede.yaml backup check --require-copy \
  --instance chat.example.com --alertmanager https://alerts.example.com
```

For managed PostgreSQL, add `--cluster /srv/kaede/target.json` to check
WAL and scheduled base backups. Omit `--require-copy` only if a separate
check verifies independent retention. A missing, failed or stale backup,
a restart warning, an interrupted run, a run over two hours or a retry without a recent
successful predecessor makes the check exit nonzero. The freshness limit
is 26 hours from the start of capture. An unchanged running record with
a free installation lock signals an interruption even before the two-hour limit.

The check runs independently of the API and bundled monitoring. Without
`--alertmanager` it only reports locally. With it, use a trusted HTTPS
origin or a loopback HTTP proxy to the Alertmanager v2 API. Keep credentials
out of the URL. Route `KaedeBackupUnhealthy` to the on-call receiver.
Route `KaedeBackupWatchdog` to an independent heartbeat monitor with a
repeat interval below 15 minutes. Monitor missing heartbeats and nonzero
timer exits, since a host or delivery failure can prevent notifications.
Alerts expire 15 minutes after their last refresh. A resolved notification
alone cannot establish that backups resumed.

### Manual recovery boundary

Back up these together as one recovery set:

- PostgreSQL
- the private object buckets
- Dragonfly snapshots
- `.env`, including `KAEDE_SECRET_KEY`, the domain, and storage keys
- `.kaede-kubernetes.json`

PVCs and single-node Garage are not backups. Keep copies off the host, test
restores, and give external object-store versioning its own policy. A
dedicated backup pod needs ingress for its selector on the data service's
port; `kubectl exec` backups can use the pod's local socket.

For a consistent maintenance backup:

1. Put host nginx in maintenance mode.
2. Scale the API, gateway, public, worker, and scheduler deployments to zero,
   and wait for their pods to terminate.
3. Dump PostgreSQL.
4. Snapshot Dragonfly before stopping it.
5. Stop Garage, then snapshot its metadata and data together. A live copy of
   its metadata isn't consistent.
6. Capture provider-hosted S3 with the provider's tools.

Name the kubeconfig, context, and namespace on every kubectl command, and
never delete PVCs to stop services. Run restore drills in a separate
namespace with isolated buckets, and keep the copy from contacting public
peers.

### Adopt a setup.sh installation

Use the clean checkout at the deployed Git revision. Keep the original
environment, cluster configuration and images. Set `--config` to a file in a
new directory. The first command checks the live namespace, image identities,
volume bindings, migration files and stored signing identity. It prints the
inventory fingerprint and credential references without changing workloads.

For the setup layouts shipped at `fbbde11f` and `74cbda8d` (also used by
`de9e4d78`, `fbe7db1f` and `267b036e`), the installer
saves the verified Caddy, monitoring and environment templates from the
original revision. The latter layout includes the public pages service
and two workers with startup and readiness probes.
Adoption preserves the existing Caddy and LiveKit images and logging
behavior. Keep access restricted until you have reviewed the old edge
configuration. A signed application handoff leaves those components in place.
An interrupted response can put proxy credentials and signed URLs into
older Caddy logs. Check every proxy and bridge for
`exclude http.log.error http.handlers.reverse_proxy` in its default log
block. Restrict historical log access and rotate exposed credentials.
Rehearse moving to the current edge templates on an isolated copy.
If the templates or live objects differ, reconcile them before proceeding.

```sh
kaedectl --config /srv/new-management/kaede.yaml migrate from-setup --source /srv/old
```

To include a read-only review of a hand-managed nginx site, add
`--nginx /path/to/kaede.conf` and, for a proxied chat hostname, `--cloudflare`.
You can also check the site before connecting to the cluster.

```sh
kaedectl migrate check-nginx /path/to/kaede.conf --cloudflare
```

Use the complete site fragment. The check compares inline directives with
the bundled template and exits with code 1 for differences. It does not
expand includes, inspect other files or reload nginx. Review inherited
settings separately. Merge the suggested changes into the indicated blocks,
keeping the existing upstream name and edge secret. On shared servers,
scope Cloudflare trust to the proxied server block. Check the current
[Cloudflare ranges](https://www.cloudflare.com/ips/) before applying changes.
Back up the file and run `nginx -t` before reloading. If validation or
reload fails, restore the original file and validate it again.

Rehearse restoration in isolation first. Record the existing update policy,
schedule, jitter and backup hook. Pause both unattended installs and
notifications, disable any cron entry and wait for active operations to
finish. Re-run the command with `--reviewed FINGERPRINT --rehearsal-verified
--old-updater-stopped --yes`. Check `kaedectl plan --cluster TARGET.json`
against the adopted configuration before transferring automation. A change
to a bound volume, installed image or migration baseline needs reconciliation.

The current Python deployer needs get, create and update access to the
`kaede-deployment` Lease. The first acquisition by `kaedectl` blocks further
Python deployments, even if adoption stops midway. Retry with `kaedectl`.
Older checkouts lack this guard, so disable their automation on every host.
If Python crashes while holding the Lease, first stop every old updater and
check for running migration Jobs or incomplete rollouts. Only for an
unadopted installation with a confirmed stale `manage.py` holder, use
`kubectl edit lease kaede-deployment` in the pinned context and namespace.
Keep the resource version, clear `spec.holderIdentity`, set
`spec.leaseDurationSeconds` to 90 and add the annotation
`kaede.chat/legacy-idle: "true"`. Never reset a managed release this way.

Preview the first signed handoff with `kaedectl migrate first-signed --cluster
TARGET.json --release release.json --server-version X.Y.Z`. This path accepts
the same source or a signed path with the same schema and no migrations.
For the maintenance window add `--maintenance --archive NEW.age --recipient
PUBLIC_KEY --identity OFFLINE_IDENTITY --yes`. It verifies a fresh backup
and checks identity in the signed backend before changing application images.
Storage, networking and Secret references stay in place. Leave traffic closed
after an interruption until you reconcile the release record and workload
state. Use `updates check --notify` with the adopted cluster for notices.
The first signed handoff retains the old workload layout. For a later
application-only update, use `kaedectl migrate update-signed --from-release
OLD/release.json` with the same preview and maintenance flags, pointing
`--release` and `--server-version` at the new version. Keep the previous
signed bundle. This requires a compatible queue protocol, unchanged settings
and infrastructure images, and an explicit path with no migrations.
If capture fails before the handoff starts, the installer attempts to
restart the old workloads under the lease. After the image switch starts,
keep traffic closed. If all signed workloads are already ready but local
recording was interrupted, repeat the same migration command with
`--resume --maintenance --yes` and the original archive, identity, target
and release. This verifies the recorded archive and release digests,
namespace, volume bindings, running images, schema and database identity
before finishing local records. It cannot restart a partial image rollout.
Older interrupted operations without these checkpoints require manual
reconciliation.

For other changes after a signed handoff, restore a final backup into a new
native installation at the same signed version.

If the original setup database needs migrations before its first signed
release, check `setup_restore_paths` in the target release for the full
deployed Git revision. Reaching database revision `b4f6c83e7d21` takes eight
migrations from `fbbde11f` or six from `74cbda8d`, `de9e4d78`, `fbe7db1f` or `267b036e`. These paths
require a fresh backup from the adopted installation with a matching
`setup_migration_sha256` in its receipt. Keep the old workloads, volumes
and checkout available for recovery.

Follow the [encrypted recovery procedure](#encrypted-recovery-with-kaedectl)
and add `--migrate-setup` to the signed `restore` command. Use a new directory
and either a new bundled Kubernetes namespace or an isolated Community
project. The installer checks the source revision, migration hashes, queue
protocol and ordered migration list. It runs Alembic only on the restored
database copy. If verification fails, keep the destination isolated and
repeat in a fresh target after resolving the error.

After a successful rehearsal, repeat with a final `--stay-stopped` capture.
Follow [verified cutover](#activating-a-verified-restore) with the same
signed target. Re-enable only one updater after verification.

### Migrate an existing Compose instance

The cutover needs downtime. Keep the old checkout, containers, and volumes
until the new instance is verified, and never run both against the same
identity or object store.

Before the outage, prepare K3s, turn off automatic installs, run setup with
the same secrets and domain, install the image helper, and build the images:

```sh
make auto-update-disable
make tools
make setup
PATH="$PWD/.kaede-tools/bin:$PATH" python3 deploy/kubernetes/manage.py build
# Find and inspect the exact old project; this does not stop anything:
docker compose ls
python3 deploy/kubernetes/legacy.py inspect --project kaede-chat
```

Export checks the operator file against each source API container before
stopping services. If a federation policy or quota differs, restore the
source setting in the file. Keep those settings through restore and change
them separately after verifying the migration.

For a Community conversion, verify the destination release first and
preload its pinned images on the export host. Append
`--community-release /path/to/release.json` to the export command. This
checks the Dragonfly image and mounts, and does the same for Garage when
it stores the instance's media, before stopping containers. The option checks
compatibility only. The converter verifies the signed release independently.

Stop the update timer, put nginx in maintenance mode, then export.

```sh
deploy/install-auto-update.sh stop
python3 deploy/kubernetes/legacy.py export --project kaede-chat --backup /path/to/new-backup
```

Export stops the old writers, dumps PostgreSQL, snapshots Dragonfly, stops
the rest, archives the bundled Garage, search, and monitoring volumes, copies
the operator environment, and records checksums. If it's interrupted, the
source stays stopped; fix the error and resume rather than starting both
stacks. External S3 objects stay in place and need their own backup.

For Community, convert the stopped source to an encrypted recovery set.
The converter migrates and verifies a private PostgreSQL copy. It leaves
scanner signatures, search indexes and monitoring history in the source
export. Keep the export for separate recovery. Use a private directory
with enough scratch space.
Verify the encrypted copy before following the isolated restore instructions.

```sh
kaedectl migrate from-compose /path/to/new-backup --project kaede-chat \
  --release release.json --server-version X.Y.Z --recipient PUBLIC_KEY \
  --archive /private/legacy.age --yes
```

The conversion recipient applies only to this archive. For the next backup,
pass `--recipient` again or configure `backup.recipient` on the restored
installation.

For external S3, add `--copy-external-s3 https://objects.example.org` to
the conversion command, using the exact HTTPS endpoint from `operator.env`.
Keep all three source buckets read-only from before export until cutover,
including any outstanding upload URLs. Use credentials that can list the
buckets and read every current object. The converter streams the objects
into a fresh private Garage instance, checks them against the migrated
database and includes them in the encrypted archive. Allow space for the
copy and archive, and budget for provider read and transfer charges.
Restore uses bundled Garage with new credentials. Keep your separate S3
backup for version history and rollback.

For a Community project already managed by `kaedectl`, use `kaedectl migrate
compose-to-kubernetes` with the matching release, `--cluster`, `--destination`,
`--identity`, `--archive`, `--maintenance` and `--yes`. The installer prepares
the isolated namespace, starts PostgreSQL and Garage, mounts broker storage
and checks application images before stopping Community writers. Allow
space for both installations. These checks cannot guarantee that all data
will fit or that every replica can run simultaneously.

If preparation fails, Community keeps its current state. Inspect the
partial destination and use a new directory and namespace for another
attempt. Once final capture starts, writers can remain stopped even on
failure. Keep the destination isolated, check the source backup status and
verify the archive before retrying restore. Schedule public cutover
separately. Never run both installations as writers.

To abandon a move, first verify that **every destination is fenced** and
has accepted no writes. On the original Community host, run
`kaedectl --config SOURCE.yaml backup resume-community --destination-fenced --yes`.
This requires the recorded source release and an API that was running when
the final capture started. It restarts previously active application
containers before the edge. If a health check fails, fix the issue and
repeat the command. After resuming, retire all earlier cutover plans and
create a new final archive for any later move. Previously exported archives
cannot detect that the source has resumed.

The original Python tools can also restore the legacy export into a fresh
namespace with the same component versions:

```sh
PATH="$PWD/.kaede-tools/bin:$PATH" python3 deploy/kubernetes/legacy.py restore --backup /path/to/new-backup
make deploy
```

Restore refuses an existing namespace or mismatched keys. Check readiness,
discovery, login, history, media, and voice before leaving maintenance mode.
After new writes, going back to the old volumes loses them; use a reverse
migration or backup restore instead. `make legacy-down PROJECT=kaede-chat`
stops leftover legacy containers without deleting anything, and needs no
Compose manifest.

For development, create the empty node with `make dev-cluster`, run
`legacy.py restore --development --backup ...`, then `make dev`. Keep the
same `.env` and stop the old project first so its ports are free.

## Upgrade and rollback

Before changing the bundled Meilisearch version, take a snapshot of the
search volume while the service is stopped. The new container upgrades
the index in place on startup. To return to the old version, restore its
snapshot before starting it. External search operators should follow the
[Meilisearch upgrade guide](https://www.meilisearch.com/docs/learn/update_and_migration/updating).

### Signed server releases

Use the destination release's `kaedectl` for upgrades and rollbacks.
The signed manifest binds the release to its renderer. A different renderer
can discover an update, but cannot apply it. Keep the installed release
directory including its signed channel and
`migrations.json`. Apply pending edits first. For a compatible application
update, supply a verified backup of the installed revision from the past
24 hours. Include the same target and mirror flags used at install. Community
switches only the application images in the verified saved Compose project.
Keep the entire `.kaede/releases` directory. Network and proxy settings stay
as deployed, including any configuration from an earlier installer.

Before an upgrade or rollback, replace `--backup`, `--identity` and `--yes`
with `--dry-run`. Keep the signed release, version and target flags. Add
`--maintenance` when reviewing a planned outage. Compare each service's
images and credential references, especially new worker pools. This checks
the signed transition against the saved installation without staging files
or advancing the release channel. A preview does not check live drift,
backup integrity or rollout readiness.

```sh
kaedectl upgrade --from-release "$CURRENT/release.json" \
  --release "$NEXT/release.json" --server-version "$VERSION" \
  --backup "$ARCHIVE" --identity "$IDENTITY" --yes
```

Before switching applications, a forward upgrade checks that the target
image can access all three media buckets. It never recreates missing buckets.
If this fails after an online migration, restore bucket access and resume
the same upgrade. For a maintenance failure, keep writers stopped.

For Production, include `--cluster TARGET.json`. For a single CloudNativePG
instance with bundled Dragonfly, also supply the unchanged
`--platform platform.json`. Maintenance checks the same primary before and
after migration and before opening the edge. Changes to the database
cluster or backup schedule require separate planning. If the primary
changes during migration, keep writers stopped and inspect the database
before attempting recovery.

For either profile, schedule downtime and add `--maintenance` for a capacity reporter update or a
signed maintenance path. Use a **new** backup path in a private directory.
Configure the matching age recipient or pass `--recipient`. The installer
stops writers and verifies the new archive before migration. If capture or
verification fails, it attempts to restart the original services. Check their
status before retrying. A maintenance archive is a recovery point and lacks
the final stopped capture marker. Once migration starts, a failure requires
recovery. Do not start the old writers or attempt
application rollback across a signed maintenance path.

Kubernetes runs short-lived `image-check` Jobs before stopping writers for
maintenance and before committing to cutover. Inspect failed Pod events for
registry access and scheduling errors. A successful check covers one
eligible node per image and scheduling configuration. Other nodes may
still need registry access. Wait for outstanding checks to finish before
retrying an interrupted cutover.

Release maintainers should append withdrawn SHA-256 digests to
`deploy/revoked.json`. Keep all previous entries. Before signing, the release
workflow checks this list against every published stable server channel.

Release maintainers can authorize an exact upgrade in `deploy/maintenance.json`
using `{"1.2.4":{"<SHA-256 of previous release.json>":["revision1","revision2"]}}`.
List every new revision in order. Use an empty array for a settings schema or
proxy image change without migrations. Use the same review for a LiveKit or
Prometheus rebuild. The source must use the pinned upstream image or a prior
Kaede rebuild. Check that the new build preserves the Prometheus data format
and LiveKit configuration. Keep topology and mounts unchanged.
Review the migrations and rehearse a
restore before signing. Existing settings must validate. Changes to migration
history, storage engines, queue protocols and topology require separate
conversion. Managed platforms are excluded. Keep secret bindings unchanged.

Pause the timer with `kaedectl updates schedule --disable --yes` and wait
for any running update to exit before rollback. The management host records
each attempted target and each version rolled back from. Automatic checks
skip a held version before running the backup hook and request manual review.
Run `kaedectl updates check` for the reason. To retry it deliberately, use
`kaedectl upgrade --yes` with the normal release and backup arguments.
Newer releases remain eligible when you re-enable the timer. Holds are
local to the management directory and do not survive archive recovery.

Use `kaedectl rollback` with the currently installed release as the source
and the compatible older release as the target. This switches application
images without reverting database changes. A running API can fail readiness
before rollback. The replacement must pass readiness. For an online rollback,
you can reuse a verified pre-upgrade backup less than 24 hours old if it
matches the exact target release, installation and settings. Keep deliberately
stopped installations offline until the handoff or recovery is resolved.

If maintenance fails, keep the
edge closed, inspect `kaedectl status` and verify the recovery set before
resuming writes. Restore into an isolated target if data recovery is needed.

If an online migration stops, inspect the migration logs and confirm the
previous attempt has exited. Repeat the same signed upgrade command with
`--resume --yes`. The database lock and revision checks still apply.

For an interrupted application switch, confirm the original process has
stopped. Repeat the original `upgrade` or `rollback` command with
`--resume --yes`. For a settings change, repeat `deploy` with the same
options and `--resume --yes`. Keep the saved settings and operation record
intact. The API must still be active. The installer checks the target and
repeats the application rollout without rerunning migrations. Kubernetes
accepts only deployments matching the previous or intended configuration.
Keep both signed release directories, the original encrypted backup and
the identity until the switch finishes. If a scheduled check finds a newer
release, you can still resume the recorded switch using those same signed
files. Newly recorded withdrawals still apply. After recovery, the newer
release remains the minimum version for new upgrades.

The installer checks that the backup is at most 24 hours old when the
switch starts. On manual resume it verifies the same archive again, even
if the interruption lasted longer than a day. Take a new backup after
recovery. Older checkpoints without a recorded backup digest still require
a matching backup from the past 24 hours. Maintenance, restore and cutover
require separate recovery.

### Optional automatic updates

`make auto-update-run` works even with scheduling off. It needs a clean
tracked checkout on the configured branch and refuses dirty checkouts,
detached heads, force-pushed history, downgrades, and non-fast-forward
merges. It builds and imports images first (a build failure changes
nothing), runs preflight, runs `AUTO_UPDATE_BACKUP_HOOK` if set, then rolls
out compatible changes.

The backup hook runs after preflight on every deployment, while writers are
still running. During an auto-update it gets `KAEDE_UPDATE_FROM`,
`KAEDE_UPDATE_TO`, and `KAEDE_ROOT`. A nonzero exit stops the deployment.

New API and gateway pods must be ready before old ones stop. Open WebSockets
get a grace period, then reconnect. Single-node hardware, storage upgrades,
and LiveKit replacement still cause downtime.

The deployed commit is recorded only once all workloads are ready; the first
run after enabling redeploys the current commit, then records it. A failed
compatible rollout restores the previous Deployment specs. Check `make status`,
`make logs SERVICE=api`, and Job logs before retrying. Schema changes are never
rolled back automatically.

#### Online migrations

Unattended updates accept new tables with their indexes and initial settings
row, nullable columns, columns with constant defaults, and
[specific staged checks and reviewed triggers](development.md#writing-migrations-for-automatic-updates).
Every pending revision must qualify, even across skipped releases. Changes to
migration history, unrecognized Python or SQL, backfills, indexes on existing
tables, and changes to stateful or host-network infrastructure still need
maintenance. The first deployment of the migration runner also needs
maintenance to record its baseline.

Online migrations run one transaction per revision with a 1-second lock
timeout and a 30-second statement timeout. A failure leaves running
workloads alone, though earlier revisions may have committed; fix the cause
and retry the same release.

Workers roll out first and the frontend last. Startup checks accept extra
columns so the previous release can run on the new schema, but that isn't
full compatibility. Developers must keep queue payloads and stored data
readable by the previous release and keep irreversible activations, such as
consent or privacy changes, out of the rollback window.

#### Scheduling and notices

For signed server installations, run `kaedectl updates check` to inspect the
latest stable release without installing it. The checker reads GitHub release
metadata and verifies the signed channel and release files. For a local
mirror, use `--channel-dir /srv/releases` with one `server-vX.Y.Z` directory
for each installed and candidate release. Include `channel.json` and
`release.json`, both adjacent `.sigstore.json` bundles and `migrations.json`.
The checker remembers the newest verified version and withdrawn digests.
Planning, deploying and activating a restore check the withdrawals saved
in the selected installation, even when using cached release files. On a
disconnected host, refresh the signed channel mirror before checking for
new withdrawals.
If the installed version was withdrawn, keep its signed files for comparison
with the installed inventory. Upgrade or roll back to a compatible trusted
version. A withdrawn release, image or asset cannot be a destination.

Choose one mode per installation. Use absolute paths, pass `--config` for
the installation and include `--cluster` for Production delivery. Examples
for a Community server in the current directory follow.

```sh
kaedectl updates check --notify --yes
kaedectl updates schedule --notify --interval 12h --jitter 30m --yes
kaedectl updates schedule --disable --yes
```

To opt in to compatible upgrades, replace `--notify` with `--auto`, supply
the original deployment flags, `--backup` and `--identity`. The checker
requires a matching recovery set less than 24 hours old. An optional
`--backup-hook /absolute/executable` can refresh it before verification.
The hook receives the two source revisions in `KAEDE_UPDATE_FROM` and
`KAEDE_UPDATE_TO`, and the configuration directory in `KAEDE_ROOT`. A
nonzero exit blocks installation. Keep the decryption identity offline and
use notification mode if it cannot safely be made available for verification.
Pending configuration or an incompatible path requires operator review.
Scheduling uses a Linux systemd user timer. Disabling the timer stops future
checks and leaves a running operation to finish.

For installations still managed from a Git checkout, use the existing
source updater until handover.

```sh
make auto-update-enable
make auto-update-status
journalctl --user -u kaede-auto-update.service
make auto-update-disable
```

Setup schedules update checks even when automatic installation
(`AUTO_UPDATE_ENABLED`) is off. `make auto-update-disable` keeps the
notification-only checks; `deploy/install-auto-update.sh stop` stops
everything. On an existing install, `make auto-update-disable` adds the
notification timer. `make update-notices` checks once without installing.
Intervals are `6h`, `12h`, `1d`, or `1w`; jitter and the backup hook are set
in `.env`.

Local instance owners get one DM per new upstream revision from **Kaede
System**, marked **SYSTEM**. It's a plaintext, local-only account that can't
log in, receive replies, or federate. The checker reports whether an update
can install online, needs maintenance, or needs review (changed deployment
code or an unverifiable baseline). It never runs code from the update, and
notification failures don't block installation. The first deployment with
system notices needs maintenance.

#### Host requirements

Unattended updates need a successful first `make deploy` and never replace a
legacy instance. The deployment user needs Docker, kubeconfig access, and
(for local imports) the helper's sudo rule.

To keep the user timer running after logout, an administrator can run
`sudo loginctl enable-linger <user>`. Without systemd, have cron run
`deploy/auto-update.sh run` from the checkout with its tool PATH set. Locks
prevent overlapping timer and cron runs.

### Manual upgrade and rollback

For a schema or infrastructure change, update the checkout (unless the
updater already did), back up, put nginx in maintenance mode, and run:

```sh
make env-check
make deploy MAINTENANCE=1
make status
```

Maintenance stops writers before infrastructure changes and migrations, so
service is interrupted. If a migration fails, writers stay stopped; fix it or
restore the matching backup, and never start incompatible old code.
Maintenance removes disabled optional workloads but keeps their PVCs. Old
Secrets and ConfigMaps are kept for rollback; delete them once nothing
references them. Stay in maintenance until readiness, smoke checks, the
migration head, and discovery check out. Retrying is safe; the `migrate`
gate is idempotent.

The API, public pages and Taskiq workers wait 60 seconds before using a new
Snowflake worker ID. Allow for this delay at startup and after broker loss.
They verify lease ownership with Dragonfly before reporting readiness.
If a renewal gets no reply within 10 seconds, the process stops using that
worker ID. Check broker latency and proxy connections even if PING succeeds.
After a failover, confirm the old primary is fenced and leave time for
failure detection and the full 60-second wait. If the broker lost its data,
clients may need to refresh their tokens or sign in and load fresh history.
Check pending jobs separately before reopening traffic. A ready API cannot
confirm that the replacement broker has every job.

Production runs two Taskiq pods with one consumer each. Budget 500m CPU and 1 GiB of
requested memory per pod, plus one extra pod during rolling updates.
Readiness requires a heartbeat from the consumer after broker startup.
If a pod repeatedly exits, check its previous logs for missing database
columns or unavailable dependencies before restarting it.

Roll back the application only if the old code understands the current
schema. Otherwise stop writers and restore the pre-upgrade backup, or run a
reviewed Alembic downgrade with matching code. Never guess a downgrade
target, and never restore PostgreSQL without its `KAEDE_SECRET_KEY`.

#### Release-specific migrations

**Password KDF v2.** The migration won't run while any local human account
lacks version-2 salts. Before upgrading, run this on the old database:

```sql
SELECT id, username
FROM users
WHERE is_local
  AND account_type = 'human'
  AND (
    password_kdf_version IS DISTINCT FROM 2
    OR password_auth_salt IS NULL
    OR e2ee_vault_salt IS NULL
  );
```

Every listed account must complete password recovery on the old release.
Don't create salts in SQL or rely on a same-password login; neither converts
the encrypted vault. Decide what to do about accounts with no recovery
address, and proceed only when the query returns nothing.

**Server-only clean media keys.** After stopping the old deployment, wait at
least `KAEDE_MEDIA_UPLOAD_TTL_SECONDS` before running this migration so no
old upload credential is still valid.

**Origin-scoped events.** This migration can't be downgraded if one event ID
exists under several origin or guild domains. Keep the newer revision, and
don't delete rows to force a downgrade.

**Encrypted email outbox.** Pending email-change confirmations are
invalidated, and users must request new ones. Verification and reset links
still work.

### Federation signing keys

Rotate the instance federation signing key inside a running API container:

```sh
make exec SERVICE=api COMMAND='kaede rotate-key'
```

The old key stays in `old_verify_keys` for the longer of the event-retention
window and 8 days. Then retire it with `kaede retire-key <key-id>`, which
refuses the current key, keys still needed for pending deletion proofs, and
early retirement. `--force-compromised` skips the wait for an active
compromise only, and can make queued envelopes unverifiable; record the
incident and notify peers first.

## Federation allowlists and blocklists

Set `KAEDE_FEDERATION_MODE=allowlist` to require explicit peer approval. The
admin API uses `KAEDE_ADMIN_TOKEN`; send it in a header, never a URL.

For a new `kaedectl` installation, create an admin token in a private
directory outside the project. Keep it in a password manager. Anyone with
the token can administer federation. Skip token creation and setup if you
already have one.

```sh
(umask 077 && set -C && openssl rand -hex 32 > "$HOME/kaede-admin.token")
kaedectl config credential KAEDE_ADMIN_TOKEN --file "$HOME/kaede-admin.token" --yes
kaedectl config set settings.KAEDE_FEDERATION_MODE allowlist --yes
```

Review the plan and deploy the saved revision. Replace `chat.example.org`
with your own HTTPS domain and `peer.example.org` with the peer to approve.
The following commands pass the header through stdin. Check that the
returned peer list shows `approved` as true.

```sh
admin_header() {
  printf 'Authorization: Bearer %s\n' "$(cat "$HOME/kaede-admin.token")"
}
admin_header | curl --fail --header @- --request PUT \
  https://chat.example.org/api/v1/admin/federation/peers/peer.example.org
admin_header | curl --fail --header @- \
  https://chat.example.org/api/v1/admin/federation/peers
```

- `GET /api/v1/admin/federation/blocks/export` produces Mastodon-compatible
  CSV.
- `POST /api/v1/admin/federation/blocks/import` accepts a bounded CSV body.

A `silence` block holds guild traffic but allows DMs and identity updates; a
`suspend` block holds everything. Export before bulk changes, review
subdomain inclusion, and keep the export with the deployment revision.
Removing a block triggers a replica reconciliation.

### Rolling upgrades with peers

Once a peer advertises replay-protected requests, dropping that capability is
treated as a downgrade. Legacy peers keep the version 1 signing form during
upgrades.

Let pending encrypted-room proposals finish before rotating API workers;
proposals from before device generations were recorded must be made again.

### Federation storage budgets

The [wizard's storage limits menu](deployment-wizard.md#storage-limits)
edits these and checks that they fit together; run `make env-check` after
manual edits. They're admission ceilings, not reservations, so leave
database headroom for WAL, indexes, vacuum, and backups. Alert on repeated
quota errors: they can mean an undersized deployment, a stuck retention
worker, or an abusive peer.

#### Inbox

| Variable | Default |
| --- | --- |
| `KAEDE_FEDERATION_INBOX_MAX_EVENTS_PER_ORIGIN` | 5,000,000 claims |
| `KAEDE_FEDERATION_INBOX_MAX_BYTES_PER_ORIGIN` | 16 GiB |
| `KAEDE_FEDERATION_INBOX_MAX_EVENTS_TOTAL` | 50,000,000 claims |
| `KAEDE_FEDERATION_INBOX_MAX_BYTES_TOTAL` | 160 GiB |

Keep totals at least as large as per-origin values. A full budget returns
retryable `KAED_FED_INBOX_QUOTA_EXCEEDED`, and delivery resumes once daily
retention frees space or you raise the limit.

#### Peer metadata

| Variable | Default |
| --- | --- |
| `KAEDE_FEDERATION_MAX_REMOTE_INSTANCES` | 10,000 remote instances |
| `KAEDE_FEDERATION_PEER_KEY_HISTORY_LIMIT` | 512 key IDs per peer |

At either cap, new peers (or new key IDs) are rejected. Retired keys are
deleted after the signed-event retention window.

#### Relationships, identities, and deletion markers

| Variable | Bounds |
| --- | --- |
| `KAEDE_FEDERATION_PENDING_RELATIONSHIPS_PER_RECIPIENT` | Pending friend requests per local recipient |
| `KAEDE_FEDERATION_PENDING_RELATIONSHIPS_PER_RECIPIENT_ORIGIN` | Per recipient/origin pair |
| `KAEDE_FEDERATION_PENDING_RELATIONSHIPS_PER_ORIGIN` | Per remote origin |
| `KAEDE_FEDERATION_REMOTE_USERS_PER_INTRODUCER` | Remote profiles charged to the introducing peer |
| `KAEDE_FEDERATION_THIRD_PARTY_INSTANCES_PER_INTRODUCER` | Third-party namespaces charged to the introducing peer |
| `KAEDE_FEDERATION_REMOTE_MEDIA_TOMBSTONES_PER_ORIGIN` | Media deletion markers per origin |

Tune these conservatively; startup rejects per-scope limits above their
aggregate. A full relationship allowance returns
`KAED_FED_RELATIONSHIP_REQUEST_QUOTA_EXCEEDED`, and the sender tells the user
the request wasn't delivered. Identity and namespace limits return
`FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED` or
`FEDERATION_INSTANCE_STORAGE_QUOTA_EXCEEDED` (HTTP 507) locally and
`KAED_FED_*` codes to peers. Affected DM opens and writes fail visibly, and a
remote guild replica pauses as `quota_paused` until capacity returns.
The minute sweep samples up to four paused replicas with local members for
a fresh synchronization attempt. Replicas still over capacity may pause again.

Daily retention removes up to
`KAEDE_FEDERATION_REMOTE_IDENTITY_GC_BATCH_SIZE` (default 5,000) unreferenced
remote profiles and namespaces per run, after
`KAEDE_FEDERATION_REMOTE_IDENTITY_RETENTION_DAYS` (default 30, minimum 7).

#### Cross-instance DMs

| Variable | Default |
| --- | --- |
| `KAEDE_FEDERATION_DM_MAX_CONVERSATIONS_PER_AUTHORITY` | 1,000,000 |
| `KAEDE_FEDERATION_DM_MAX_MESSAGES_PER_AUTHORITY` | 50,000,000 |
| `KAEDE_FEDERATION_DM_MAX_BYTES_PER_AUTHORITY` | 320 GiB |
| `KAEDE_FEDERATION_DM_MAX_CONVERSATIONS_PER_REMOTE_ORIGIN` | 100,000 |
| `KAEDE_FEDERATION_DM_MAX_MESSAGES_PER_REMOTE_ORIGIN` | 10,000,000 |
| `KAEDE_FEDERATION_DM_MAX_BYTES_PER_REMOTE_ORIGIN` | 64 GiB |
| `KAEDE_FEDERATION_DM_MAX_MESSAGES_PER_CONVERSATION` | 5,000,000 |
| `KAEDE_FEDERATION_DM_MAX_BYTES_PER_CONVERSATION` | 32 GiB |
| `KAEDE_FEDERATION_DM_REPLICA_CACHE_MESSAGES_PER_CONVERSATION` | 250,000 |
| `KAEDE_FEDERATION_DM_REPLICA_CACHE_BYTES_PER_CONVERSATION` | 2 GiB |

The `MAX` values are hard backstops; keep per-origin values below the authority
totals so one peer can't use everyone's capacity. Replicas normally keep only a
rolling cache of the newest remote-authored messages, up to the cache targets,
which must not exceed the per-conversation maximums. Local messages, pins, the
newest message, and pending notifications are never evicted. Older pages load
on demand from the conversation authority, with a Retry option if it's offline.
A DM message can have at most 100 reactions in total, counting each person's
reaction separately.

#### Remote-guild replicas

New Community installations start with 2 GiB per guild, 5 GiB per origin
and 10 GiB across remote guilds. The separate remote media cache starts
at 5 GiB with seven-day retention. Bulk history imports start disabled.
Imports and upgrades retain existing limits. The table lists backend
defaults when no explicit settings are present.

Allow extra space for indexes, WAL, local messages and other services.
In a two-CPU, 1 GiB PostgreSQL test, 5,000 received messages and 4,000
staged messages grew the database by about 10 MiB with 512-byte text
and 77 MiB with 2,000 multibyte characters. The latter workload generated
another 64 MiB of WAL. A replica budget limits accounted data and cannot
guarantee that a disk of the same size will suffice.

| Variable | Default |
| --- | --- |
| `KAEDE_FEDERATION_REPLICA_MAX_ROWS_PER_GUILD` | 20,000,000 rows |
| `KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_GUILD` | 64 GiB |
| `KAEDE_FEDERATION_REPLICA_MAX_ROWS_PER_ORIGIN` | 100,000,000 rows |
| `KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_ORIGIN` | 320 GiB |

Set `KAEDE_FEDERATION_REPLICA_MAX_ROWS_TOTAL` and
`KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL` to cap all remote guilds together.
Both are optional. Apply the same limits to every writer. Check current use
before lowering them because the next admission can evict eligible history.
Run `kaede replica-usage` in the backend container to list paused guilds and
media reservations. Add proposed limits such as `--total-bytes 549755813888`
to preview affected guilds without changing data. A shared limit can affect
every guild in its scope. For each affected guild, `blocked_by` shows the first
limit exceeded by current usage. A failed import rolls back its charges, so
this field can be empty while the guild is paused. Check `last_rejection` for
the scope, amount and limit at the failed attempt. A `physical` rejection
means PostgreSQL capacity protection paused replica writes. Check the data
and WAL readings before changing any budgets.

`kaedectl doctor` also identifies the relevant setting when a replica pauses
because a peer introduced too many remote profiles or third-party servers,
or the instance-wide remote server cache is full. Check identity retention
and the matching limit. Raising the replica byte budget cannot resolve these
pauses. The federation worker retries up to four paused guilds with local
members each minute. Counts in `last_rejection` describe the failed attempt
and can differ from current usage after rollback or cleanup.

With proposed limits, `kaede replica-usage` counts eligible cached and staged
messages across all batches. This can take time on large replicas. Counts can
change during the scan. These numbers describe possible removals. The next
batch may remove fewer messages.

In `kaedectl configure capacity`, choose **Check affected guilds** for a
read-only preview of the draft row and byte limits. It also warns if cached
media and pending storage exceed the proposed media budget. Removing a limit
previews the backend default, including an uncapped instance total.
On Kubernetes, supply `--cluster` with the installed target file. Offline
review skips the check. Look for `replica_history_evicted` in application
logs for committed counts per guild and the reason (`quota` or `rolling`).
Each total must cover its origin limit, which must cover its guild limit. The ledger counts every
replicated row; downloaded media counts against
`KAEDE_MEDIA_REMOTE_CACHE_BYTES` instead. Size PostgreSQL with these minimum
charges, not average message length:

| Row | Minimum charge |
| --- | --- |
| Retained message | 4 KiB message row + 2 KiB projection row |
| Retained-history provenance | +1 KiB |
| History staging (temporary) | +4 KiB |
| Reaction | 1 KiB |
| Attachment metadata | 4 KiB |
| Member | 4 KiB |

[Selective and proxy delivery](kaede-fed-v1.md#53-optional-guild-delivery)
can reduce network traffic while using much of the same replica budget.
Each metadata-only checkpoint still costs at least 4 KiB for its message
row and 2 KiB for its projection. Allow at least 586 MiB for 100,000
such checkpoints before counting other rows. Check `kaede replica-usage`
before adding a busy guild. Choose its delivery mode before the first
local member joins.

When reconnecting many channels, stagger history requests and respect
`retry_after_ms` on a 503 or `history_page_retry_after_ms` on a partial
page. Each API process shares four outbound interactive federation slots
across peers, including joins and moderation. A busy process can report
unavailable history even when the home server is healthy. Verify with a
single channel after the retry interval. During a peer outage, retained
messages remain readable. Checkpoints alone cannot supply message bodies.

When a change crosses a limit, the oldest replaceable remote messages in that
guild are evicted locally, aiming for 5% headroom. Local messages, pins,
bookmarks and thread starters are kept. Bulk imports skip evicted ranges
in the affected channel. Older guild-wide eviction boundaries still apply
to every channel because earlier versions did not record which channels
lost messages. Downgrading combines channel boundaries into one guild-wide
boundary again.
Readers can page back only while the authority supports interactive reads
and authorizes the channel and reader. If cleanup frees too little, the guild pauses with
`KAED_FED_REPLICA_QUOTA_EXCEEDED` until you raise the limit; review the
origin before raising it much.

#### Optional rolling guild caches

Use `kaede replica-policy` in the backend container. Each rule sets targets
for **each** matching remote guild. The smallest age, message count and
message byte targets apply. A denial at any scope wins. Instance-wide and
per-origin aggregate quotas above still apply separately.

```sh
kaede replica-policy '*' '{"max_days":90,"max_messages":100000}'
kaede replica-policy chat.example '{"max_bytes":1073741824,"bulk":false}'
kaede replica-policy 42@chat.example '{"rolling":true,"max_days":30}'
kaede replica-policy 42@chat.example remove
```

Each command previews a replacement or removal. Inspect the effective rules,
candidate counts, verified counts and recoverable message charges for the
next batches. The preview contacts eligible authorities. Repeat the command
with `--confirm TOKEN` using the returned `confirm` value to save. A changed
impact requires a fresh preview. Saving does not delete messages.

Run `kaede replica-policy 42@chat.example show` to inspect the active
policy, current message rows and charges, and how many messages can be
recovered in the next batch. When recovery is verified, the output includes
a `cleanup_command` for that batch. Run it to trim those messages now.
It checks access and recovery again and refuses a changed selection. Use
`show` again if the scheduled sweep or new channel activity changed the
batch. Stored policy targets remain in effect after manual cleanup.

By default no proactive eviction runs. Set `rolling` to true to opt in.
Above 95% of an origin or instance row or byte budget, the worker can
trim verified history from any opted-in guild sharing that budget, even
if its own targets are met. It rechecks usage before removing messages.
Every five minutes the federation worker samples up to four opted-in guilds
and verifies one page of up to 50 candidates per guild. It keeps protected
rows, attachments, encrypted messages and interactive state. Only messages
returned with matching IDs, authors and text for an authorized local member
can expire. An offline peer, missing permission or missing capability leaves
those rows intact. A later revocation or deletion prevents future reads.
These targets can stay exceeded when eligible history runs out.

Set `bulk` to false to block history imports or `media` to false to prevent
new remote attachment cache fills. Existing cache entries expire normally.
Uncached files are unavailable while fills are blocked. Enabling either
option leaves the authority's grants and instance safeguards in force.

#### Physical storage pressure

Run `kaedectl doctor` to see the last capacity samples, worker scratch space,
reservations and paused guilds. It exits with status 1 for affected guilds,
over-budget remote media, provider quota failures or unhealthy readings
from enabled capacity checks. Unmeasured provider space alone is expected.
New Compose projects and Kubernetes workloads
rendered with mounted credentials sample their data volumes every 10 seconds.
PostgreSQL data and WAL share one volume by default. Use
`free_bytes_by_device` to avoid counting shared space twice. A reading older
than 40 seconds is stale. Check the `capacity` container and its broker
connection if readings are stale or missing. Legacy installations without
reporters still enforce database and media budgets. New Compose services
retain three local log files of up to 10 MiB each. On Kubernetes, configure
container log rotation and disk eviction thresholds on the nodes.

At 10% or 256 MiB free, whichever is greater, the affected volume pauses
history imports, search indexing or remote media caching. Garage pressure
also triggers eviction of remote cache entries. At 5% or 128 MiB free on
PostgreSQL, new replica writes pause. Expand storage or free unrelated space
and allow two minutes of steady headroom for full recovery. Deleting database
rows may only free space for reuse inside PostgreSQL. External S3 capacity
remains unknown. Check the provider quota after a storage error. Cache writes
retry after a five-minute cooldown on a quota error.

#### Federated media

| Variable | Default |
| --- | --- |
| `KAEDE_FEDERATION_REMOTE_MEDIA_INFLIGHT_BYTES_PER_ORIGIN` | 256 MiB |
| `KAEDE_FEDERATION_REMOTE_MEDIA_INFLIGHT_BYTES_TOTAL` | 512 MiB |
| `KAEDE_MEDIA_REMOTE_CACHE_BYTES` | 100 GiB (5 GiB for new Community installs) |

In-flight limits cover downloads being scanned. Keep the total at least the
per-origin value and both at least one maximum attachment; raising them only
adds network, memory, and spool use. The remote cache has a hard limit.
Cleanup removes the least recently used files toward 90% usage, keeping
a lone large file until it expires or space is needed. A rejected download
asks cleanup to make enough room for a retry. Pending deletions still
count until storage confirms removal. If the cache alert persists, check
the worker and reserved bytes in `kaedectl doctor`. A file larger than
the entire cache requires a higher limit before a retry can succeed.

## Private message search

Setup offers message search on a bundled, private Meilisearch service. Its
master key lives in `.env` and never leaves the server; don't publish its
port or reuse the key. `KAEDE_SEARCH_ENABLED=false` turns search off and
removes the service. To add search to an existing deployment, rerun
`make setup`, choose search, back up, and run `make deploy MAINTENANCE=1`.

The settings are `KAEDE_SEARCH_ENABLED`, `KAEDE_SEARCH_URL`,
`KAEDE_SEARCH_MASTER_KEY`, `KAEDE_SEARCH_INDEX_PREFIX`,
`KAEDE_SEARCH_REQUEST_TIMEOUT_SECONDS`, `KAEDE_SEARCH_BATCH_SIZE`, and
`KAEDE_SEARCH_FEDERATION_TIMEOUT_SECONDS`. A larger batch catches up faster
but adds load.

The search worker checks the index every minute. If the index disappears,
the worker recreates it and backfills from PostgreSQL. An outage pauses
indexing without losing the backfill position. To refresh an existing index
or replace one with incomplete results, queue a rebuild while chat stays online.

```sh
make search-rebuild            # refresh every authoritative SQL message
make search-rebuild RESET=1    # have the worker discard and recreate the index first
```

If Meilisearch refuses a database version after an image change, preserve
the volume and stop the rollout. An in-place database upgrade can make the
index unreadable by the previous image. For recovery, use a fresh search
volume with the selected release and let the worker rebuild from PostgreSQL.
Reattaching a stale index can miss edits and deletions made during the outage.
Before reopening search, check that indexing is complete and verify a recent
edit and a deletion.

A Meilisearch outage only affects search. Run `kaedectl doctor` (add
`--cluster TARGET.json` on Kubernetes) or `kaede search-status` inside the
API container. When search is enabled, doctor checks the live schema, runs
a query that returns no documents and checks SQL indexing progress.
`indexing` means search works but results may be incomplete. For
`capacity_paused`, check free space and the search volume's capacity report.
For `missing`, `schema_mismatch` or `reset_pending`, check that the search
worker is running and check again after its next sweep.

Monitor `search.index_sweep`,
`kaede_search_index_pending_messages`, and
`kaede_search_index_retrying_messages`. Repeated `SEARCH_BACKEND_UNAVAILABLE`
points to the URL, key, service health, disk, or a failed index task; fix the
service and rebuild rather than editing message rows.

Only plaintext channels are indexed. Switching a channel to `e2ee` removes
its documents. Remote guild search returns only messages in the local replica
and reports partial coverage.

## Public forums

Guild owners can publish whole forums that anyone can read without an account.
The feature is off after an upgrade, and nothing becomes public until you turn
it on and an owner then publishes a forum.

Signed-out traffic goes to its own `public` service, which handles `/discover`,
`/communities`, `/media/public`, `/api/v1/public`, `robots.txt`, and
`sitemap.xml`. Chat stays on the API, so a rush of visitors can't use up its
workers.

### Turning it on

1. Complete the [operator policies](#public-landing-and-operator-policies),
   including `KAEDE_LEGAL_CONTACT_EMAIL`. Publishing needs a working contact.
2. Consider [Turnstile](#gif-search-and-turnstile). When it's on, signed-out
   reports require it. Without it, only rate limits protect the report form.
3. If you installed nginx from an older template, merge in the new
   `/media/public/` and public page locations and their `limit_*_zone` lines.
   Then run `nginx -t` and reload. Public pages work without this, but
   downloads may be buffered to disk and have no limits of their own.
4. Run `make deploy` and check that `public` is ready in `make status`.
5. Open **Administration → Public pages** and turn them on. Discover has its
   own switch there.

Someone also needs to watch the report queue, since posts go live without
review.

### Limits

| Limit | Value | Where |
| --- | --- | --- |
| Media downloads at once, whole instance | 64 | `KAEDE_PUBLIC_MEDIA_MAX_STREAMS` |
| Media requests per address | 20 per second, 24 at once | nginx |
| Page and report requests per address | 10 per second, 20 at once | nginx |

When every download slot is taken, visitors get a 503 and can retry. The
`public` service runs one process so that the cap covers the whole instance;
don't add replicas or workers. During a rolling update the old and new pods
overlap, and each has its own cap.

nginx streams public media straight through and drops a client that stops
reading for 30 seconds. It can't also limit bandwidth per download, because
`limit_rate` has no effect while buffering is off. Lower the stream cap if
public downloads crowd your uplink.

Set `KAEDE_PUBLIC_VIDEO_ENABLED=false` to leave video out of public pages. Do
this if a CDN proxies your host and its terms don't cover video. Skipping the
CDN's cache isn't enough, because the bytes still pass through it.

### Behind Cloudflare

nginx limits each address, so it must see visitors' real addresses. Otherwise
everyone behind one Cloudflare server shares a budget, for chat as well as
public pages. Uncomment the Cloudflare lines in the
[nginx template](../deploy/nginx/kaede.conf.example), or in the file `setup.sh`
generated from it. For an older config, add one line per range to nginx's `http`
context. Keep the ranges in step with
[Cloudflare's published list](https://www.cloudflare.com/ips/):

```nginx
set_real_ip_from <Cloudflare range>;
real_ip_header CF-Connecting-IP;
```

Never trust a wider range. Anyone inside it could forge their address.

Caching public media at Cloudflare is optional and off by default. A cached
file can outlive its withdrawal by a few minutes, so leave caching off if you
need Kaede to check every read. To set it up:

1. Create an API token limited to your zone, with only the Cache Purge
   permission.
2. Add a cache rule for your chat hostname and paths starting with
   `/media/public/`. Make them eligible for cache, use the origin's
   cache-control header, and bypass the cache when there isn't one. Turn off
   serving stale content. Never cache the whole zone.
3. Set these in `.env` and run `make deploy`:

   ```env
   KAEDE_PUBLIC_MEDIA_CDN_ENABLED=true
   KAEDE_CLOUDFLARE_ZONE_ID=<zone ID>
   KAEDE_CLOUDFLARE_PURGE_TOKEN=<purge token>
   ```

4. Run the purge test in **Administration → Public pages**.

Only the API and worker receive the token. The same page shows how many purges are
waiting, how old the oldest is, and the last error.

#### Purging by hand

If purges stall, first set `KAEDE_PUBLIC_MEDIA_CDN_ENABLED=false` and deploy,
or disable the cache rule, so nothing new is cached. Then clear all public
media. The prefix has no `https://`:

```sh
curl --fail-with-body -X POST \
  "https://api.cloudflare.com/client/v4/zones/$KAEDE_CLOUDFLARE_ZONE_ID/purge_cache" \
  -H "Authorization: Bearer $KAEDE_CLOUDFLARE_PURGE_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"prefixes":["chat.example.com/media/public/"]}'
```

Wait five minutes and purge once more to catch downloads that were still
running. Purging can't recall files people saved or remove search engine
copies.

### Restoring a backup with public forums

A backup remembers what was public when it was taken. Restore it as is, and
posts withdrawn since then go live again. Block public paths before you start
the restored instance by putting this above the other locations in the main
nginx server:

```nginx
location ~ ^/(discover|communities|media/public|api/v1/public)(/|$)|^/sitemap\.xml$ {
    return 503;
}
```

Start Kaede, sign in, and turn off **Administration → Public pages**.
Repeat any withdrawals, suspensions, and account deletions made after the
backup, let the worker catch up, and purge Cloudflare if you use it. Then turn
public pages back on and remove the block.

The same block works as an emergency stop when the administration panel is
unavailable. Purge Cloudflare too, since it can answer without reaching nginx.

### Rolling back past public forums

1. Turn off public pages, then wait until that page shows no pending purges.
   Purge by hand if they're stuck.
2. Block the public paths in nginx as above.
3. Deploy the older release with `make deploy MAINTENANCE=1`, which also
   removes the `public` service. An ordinary deploy leaves it running.

Follow [manual upgrade and rollback](#manual-upgrade-and-rollback) for the
schema. Leave the public forum tables in place, because a downgrade would lose
the record of who agreed to publish and what they withdrew.

## Federated retained history

`guild-history-sync/1` and `/2` are advertised automatically, but export
stays off until a guild administrator enables it for the guild or a channel.
`KAEDE_FEDERATION_HISTORY_IMPORT_ENABLED` turns off all inbound imports.
These settings bound a single import; raise them only after checking
database and worker capacity:

| Variable | Default |
| --- | --- |
| `KAEDE_FEDERATION_HISTORY_MAX_MESSAGES` | 2,000,000 |
| `KAEDE_FEDERATION_HISTORY_MAX_REACTIONS` | 10,000,000 |
| `KAEDE_FEDERATION_HISTORY_MAX_PAGES` | 250,000 |
| `KAEDE_FEDERATION_HISTORY_MAX_BYTES` | 32 GiB |
| `KAEDE_FEDERATION_HISTORY_MAX_DURATION_SECONDS` | Two hours |

`KAEDE_FEDERATION_HISTORY_EXPORT_TTL_MINUTES`,
`KAEDE_FEDERATION_HISTORY_PAGE_MESSAGES`,
`KAEDE_FEDERATION_HISTORY_PAGE_BYTES`, and
`KAEDE_FEDERATION_HISTORY_MERGE_CHUNK_SIZE` tune grant lifetime, page size,
and merge batches.

Active grants on the authority side are bounded too. A full budget returns
retryable `KAED_FED_HISTORY_CAPACITY`.

| Variable | Default |
| --- | --- |
| `KAEDE_FEDERATION_HISTORY_MAX_ACTIVE_EXPORTS_PER_ORIGIN` | 1,000 |
| `KAEDE_FEDERATION_HISTORY_MAX_ACTIVE_EXPORTS_TOTAL` | 10,000 |
| `KAEDE_FEDERATION_HISTORY_MAX_ACTIVE_CHANNEL_GRANTS_PER_ORIGIN` | 100,000 |
| `KAEDE_FEDERATION_HISTORY_MAX_ACTIVE_CHANNEL_GRANTS_TOTAL` | 1,000,000 |

Imported history is a local replica, purged when the guild revokes access,
with a five-minute sweep for missed updates. Monitor failed
`federation.history_sync` tasks, since an offline peer delays imports and
purges. A modified peer can't be forced to delete data it received, so enable
export only for peers you trust with it.

## Observability boundary

`KAEDE_OBSERVABILITY_ENABLED=true` enables Prometheus, a Grafana dashboard,
alert rules, and Loki. Grafana is reachable on a loopback bridge at
`KAEDE_GRAFANA_HOST_PORT` (default `18084`) and needs a unique
`GRAFANA_ADMIN_PASSWORD` of at least 20 characters.

Use this bundle or equivalent external monitoring for Production.
Prometheus checks PostgreSQL and Dragonfly separately through the private
API endpoint `/metrics/dependencies`. On Kubernetes it also scrapes unready
API pods through the headless `api-metrics` Service. Keep this Service internal.
If a dependency alert fires, check connectivity and pool capacity from the
affected API pods. If probe data is missing, check API availability and the
Prometheus targets before assuming a database or broker outage.

`KaedeQueueUnattended` identifies a configured queue with no ready consumers
for two minutes. Check the assigned worker pool, broker connectivity and
available scratch space. `KaedeSchedulerInactive` fires when the scheduler's
100-second publication marker is missing or points to a different route
for two minutes. Check scheduler logs and compare its routing settings
with the API before restarting it.

Kubernetes checks the API, public service and gateway at `/health/live`.
Worker and scheduler liveness checks use local event-loop heartbeats so a
broker outage alone does not trigger a restart. Compose reports unhealthy
containers but only restarts processes that exit. After correcting the
cause, restart an unresponsive service in the affected project and verify
the alerts clear.

For delivery of the bundled rules, set `settings.PROMETHEUS_ALERTMANAGER`
to a DNS name and port such as `alerts.example.com:443` when configuring
monitoring. Leave it unset for local evaluation only. Prometheus sends
alerts over HTTPS to the Alertmanager v2 API with a `kaede_domain` label.
Allow outbound access from Prometheus to this endpoint. Use a private,
trusted receiver with a valid certificate and restrict access to the
installation. The setting accepts no URL path or credentials. Configure
the receiver and test notification delivery separately from rule evaluation.
Use the [backup check](#backup-alerts) on the operator host as well so
a stopped instance can still report a failed recovery set.
On Kubernetes, use a private port forward to the Grafana Service.
Run `kaedectl doctor` with the deployed revision and, for Kubernetes,
`--cluster TARGET.json`. The monitoring check verifies Prometheus scrapes,
alert evaluation, Grafana database connectivity and Loki readiness.
A completed report exits with 0 if clear or 1 if it lists issues, including
backup warnings. Higher codes indicate a command failure. Use `status` for
a revision lookup. If API readiness fails, doctor still tries each check
inside the API container. An unavailable check means it could not obtain
a result. Check container status and logs before restarting dependencies.
Add `--public` only when public probes are authorized. It checks DNS, HTTPS,
clock offset, discovery and configured voice endpoints on one public address
per IP family. Verify UDP media separately with a real call.
The public check warns when the HTTPS or TURN leaf certificate has 14 days
or less remaining. To send public check failures and renewal warnings, run
`kaedectl doctor --public --alertmanager https://alerts.example.com --instance chat`
every five minutes from the operator host. Replace the example origin and
label and include the usual configuration and cluster arguments. Route
`KaedePublicUnhealthy` to the operator and monitor the absence of
`KaedePublicWatchdog` separately. Both expire after 15 minutes without
refresh. Only public probe results go to this receiver.

Use `kaedectl logs video --tail 50` to find the deployed worker pool and
show sanitized events. Use `kaedectl support-bundle > support.json` for an
offline summary without raw logs. Add `--live` for readiness and aggregate
capacity checks. For Kubernetes, include `--cluster TARGET.json` with logs
and live checks. Review the file before sharing it.

Set `settings.KAEDE_REQUEST_LOGS_ENABLED` to `true` for API request
summaries in bundled Loki. Query `{service_name="kaede-api"}`. This
requires no Docker socket or host log access. Treat bundled Loki storage
as temporary. To send server spans to an independent OTLP/HTTP collector
set `settings.KAEDE_OTLP_TRACES_ENDPOINT` to its HTTPS URL ending in
`/v1/traces`. Omit credentials and query parameters. Only enable exports
to a trusted receiver. Both features default to off.

Exports contain the method, route template, HTTP status, timing and fresh
random IDs. Look up a server-generated `X-Kaede-Trace-Id` in both Loki
and the API span. If the client supplied a valid ID, the API echoes it
but exports a separate ID recorded as `server_trace_id` in the API process
log. Requests continue when a receiver is down. Each API
process buffers up to 512 summaries and sends each batch once. API workers
share the dropped and failed batch counters through Dragonfly. Every API
replica reports the same totals, so use the maximum across replicas when
graphing them. A broker outage can leave gaps in those counts. Check
receiver health and connectivity for `KaedeTelemetryLoss`. The failed
batch counter also includes [partial OTLP rejections](https://opentelemetry.io/docs/specs/otlp/#partial-success)
and invalid collector replies. Use uncompressed OTLP/HTTP JSON responses
of at most 64 KiB.

Metrics cover API health, gateway sessions, federation delivery, task runs,
and the federation quotas above. Bundled alerts fire at 80% of configured
inbox and aggregate replica limits, on inbox rejection, when remote-media
eviction can't make room, and when a remote guild stays quota-paused.
Compare cached bytes plus reservations (including pending deletes) to the
remote media limit. An unset aggregate limit has no capacity series.

Check storage alerts for stale probes, volume pressure and provider quota
errors. Worker scratch gauges show the least free space among reporting
consumers. Inspect the worker heartbeats if any readings are unknown.
A persistent video backlog can mean the encoder pool is too small or its
scratch space is full. Occupied slots include leased jobs and retry backoff.
Parked failures need investigation before retrying.

## Explicit v1 operational boundaries

- Federation key rotation leaves `KAEDE_SECRET_KEY` unchanged. Rotating
  the application key requires an isolated restore and a separate cutover.
- The general Taskiq worker handles email, federation, media, and voice, so it
  holds all their credentials. Protect it accordingly, or split the queues
  and settings if you need isolation.
- Images use fixed version tags, not digests, and the built-in audits don't
  scan base-image OS packages. Mirror or digest-pin images and run an image
  scanner in production.
- LiveKit health isn't part of API readiness. With voice enabled, monitor its
  HTTP and media ports externally.

## Acceptance checks

The `make *-check` acceptance targets run in disposable k3d clusters and
don't test a production deployment. They're listed in the
[development guide](development.md#acceptance-checks).
