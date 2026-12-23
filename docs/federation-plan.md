# Federation storage and delivery plan

**Proposed design, 2026-12-23.** A small instance should be able to join a busy
remote guild without storing all the history it can access. Recent
conversations stay readable during a peer outage, and older pages are fetched
when someone opens them. The guild home still orders writes and decides who can
read each channel.

For how things work today, see the [federation
contract](kaede-fed-v1.md#51-permission-bound-retained-history-transfer) and
[operator limits](operator.md#remote-guild-replicas). Deployment and release
testing belong to the [infrastructure
plan](infrastructure-modernization-plan.md#12-single-region-release). This plan
is about application behavior and compatibility between peers.

## Delivery order

| When | Work | What must be ready |
|---|---|---|
| [Before modernization](#before-modernization) | Agree on accounting, ownership and configuration | Define what counts toward each limit before fixing the installer schema. |
| [During modernization](#during-modernization) | Aggregate quotas, capacity protection, Community defaults and diagnostics | Ship all four with the single-region release, even if history paging ships later. |
| [In parallel](#in-parallel) | Add authorized guild history paging | Release independently once mixed-version tests pass. |
| [After modernization](#after-modernization) | Rolling caches and storage policies | Enable recoverable eviction only for eligible content on capable peers. |
| [Later](#later) | Selective live subscriptions, then optional proxy-only reads | Measure each change independently before making it a default. |

## Before modernization

Today, turning off bulk history transfer doesn't stop live replication. When
[quota eviction](../backend/app/federation/replica_storage.py) removes
messages, it records a boundary so that [background
imports](../backend/app/federation/history.py) won't refill the same space
straight away. Those evicted guild messages can't currently be recovered by
scrolling.

Before building the [shared
configuration](infrastructure-modernization-plan.md#shared-configuration), we
need to agree on three separate measurements. Compose and Kubernetes use the
same `kaede.yaml` schema for federation budgets, and [mounted
credentials](infrastructure-modernization-plan.md#secret-delivery) for storage
access and application secrets. The existing federation signing identity has to
survive import, storage credential rotation and recovery. Changing a budget
must never regenerate keys.

- **Replicated database content** is measured with the existing row charges,
  including temporary history staging. It needs a new instance-wide total
  across guilds and origins. DM, inbox and outbox limits stay separate, but
  count their growth when you size PostgreSQL.
- **Remote media** is cached object bytes plus pending reservations. Locally
  owned uploads and derivatives are counted separately.
- **Physical capacity** is the free space on each relevant filesystem or volume.
  Database charges can't predict it, because indexes, WAL, maintenance and
  other services use space too.

We also need to record which data this instance owns, which references must
survive eviction and which content a peer can send again. [Recovery
sets](infrastructure-modernization-plan.md#portable-encrypted-recovery-set) stay
complete until independent restore tests show that leaving something out is
safe.

## During modernization

### 1. Aggregate storage quotas

The backend enforces the guild, origin and instance limits together. It reserves
capacity in a transaction before admitting a batch, so two workers can't spend
the same remaining allowance. A failed batch releases what it didn't use, and
the ledger is reconciled after cleanup or a restart.

The existing eviction safeguards still apply. When nothing more can be evicted,
pause the affected import or replica and say which limit blocked it. Revocations
and deletions keep being processed. Before a limit is lowered, show which guilds
it affects, and never purge existing history silently.

### 2. Capacity protection

The response has to fit the resource that's running out. Removing cached files
from external S3, for instance, does nothing for a full PostgreSQL disk.

| Resource | Signal and response |
|---|---|
| PostgreSQL data and WAL | Track actual free bytes and percentage. Slow or suspend imports first, then restrict new replica writes. Allow space for database recovery. Row deletion may only free space for reuse inside PostgreSQL. |
| Bundled Garage | Monitor backing storage, reclaim eligible remote objects and suspend new cache writes before local uploads are at risk. |
| External S3 | Enforce byte budgets and handle provider quota errors. Report provider capacity as unknown unless measured. Never infer it from host disk space. |
| Worker scratch, search and logs | Limit temporary work and concurrency on affected volumes. Account for shared disks once across services. |

The [deployment-specific capacity
checks](infrastructure-modernization-plan.md#storage-capacity-and-pressure)
feed into this, and quotas are still enforced without optional monitoring. A
stale measurement must not look like a healthy one. Work resumes gradually, once
free space has stayed above the pause threshold for a while. Test both shared
and separate volumes, missing readings, provider failures, and recovery that
doesn't flap between pausing and resuming.

### 3. Community defaults and diagnostics

Defaults come from benchmarks on small hosts, with active and idle guilds,
simultaneous imports, media downloads and reconnects. Use the results to set
replica bytes, remote media size and lifetime, free-space reserves and import
concurrency. New Community installations start with bulk imports off, and
migration keeps existing policies. Until paging ships, tell users that earlier
history may be unavailable and keep the current eviction rules.

The [installer](infrastructure-modernization-plan.md#first-time-setup) shows
database and object budgets separately. `kaedectl doctor` reports usage,
outstanding reservations, paused guilds, the last capacity reading and what to
do to resume, and the same signals are exported for alerts. A minimal install
must be able to diagnose a full budget and recover from it.

## In parallel

### 4. On-demand guild history

This extends the [DM paging approach](../backend/app/api/channels.py#L3953) with
a proposed `guild-history-page/1` capability. Someone who opens a bookmark that
isn't cached locally should be able to read the conversation around it, without
starting a bulk import.

1. Ranges you already hold are served locally. When a page crosses a known gap,
   request the missing part from the guild home with a signed, requester-bound
   cursor or message reference. Before, after and around queries are all
   supported.
2. On every request, the authority checks current membership, channel and thread
   visibility, history access, encryption boundaries and the remote history
   policy. Interactive reads get their own explicit policy, and existing denials
   stay until someone grants permission. A page request never grants bulk
   export.
3. Bytes, page size, time and per-peer request rates are all bounded. Check the
   response against the actor, channel and requested range, then recheck local
   access before showing it. Respect deletions and merge by composite identity,
   without duplicates. The page is returned without saving a durable copy or
   moving the import eviction boundary.
4. If the peer is offline or lacks the capability, local pages stay readable.
   Missing history must look different from the start of a conversation. Queued
   writes behave as they do now.

Tests cover mixed versions, concurrent edits and deletes, access revoked between
pages, private threads, encrypted history, search jumps, replies and repeated
scrolling across a gap. Paging must leave no durable message copy and must not
restart a bulk import. The existing protocol keeps working through rollout and
rollback.

## After modernization

### 5. Rolling guild caches

Once paging works for a range, inactive and older messages can age out within
the budget. A peer advertising paging isn't enough on its own: confirm the
channel policy and the recoverable range before applying the new eviction rules.
If the peer drops support, stop proactive eviction. A later deletion or loss of
access must still block retrieval.

Local originals, pending sends, read positions, bookmarks, pins, thread
dependencies and encryption state are all kept. References have to stay usable
after eviction before any existing protection is relaxed. Test eviction followed
by a restart, remote retrieval and a peer outage, and measure cache hits, bytes
saved and how long reopening a conversation takes.

### 6. Storage policies

Start with instance defaults, then allow narrower per-origin and per-guild
limits on age, count, bytes, media caching and bulk imports. The strictest limit
that applies wins, and a local preference can't go beyond what a guild permits.
Before saving a change, show its effect, including how much could be evicted and
whether it could be fetched again. A cleanup action appears only when there's
something to clean up.

## Later

### 7. Selective live subscriptions

Local readers share one live subscription where permissions allow, and recently
active channels stay warm for a while. An idle channel exchanges only what
unread state, notifications and recovery need. Permission changes, revocations,
invalidations and required encryption events are always sent. Encrypted
notifications keep working without the authority reading message bodies.

Sequence checkpoints tell events that were skipped on purpose apart from lost
ones. A channel catches up through paging before it goes back to live delivery.
Compare traffic, worker load, missed notifications and reconnect latency against
full replication, on both busy and mostly idle guilds.

### 8. Optional proxy-only operation

This would be an opt-in mode for remote guilds. Routing, membership and user
preferences are kept, while message bodies and attachments are forwarded without
a persistent local copy. It requires compatible peers. If the authority can't be
reached, the conversation shows as unavailable, and it never silently switches
to persistent replication.

Before it's offered, check what gets stored through inboxes, retries, pending
sends, logs, search, push previews, media scanning, temporary files and backups,
and disable incompatible features where necessary. Measure the load and latency
on the authority when many people on one instance are reading. Bounded caching
stays the general-purpose option.
