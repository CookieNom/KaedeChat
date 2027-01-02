# Development

## Local cluster

Development needs Docker with Buildx, Git, Make, Python 3.11+, Go 1.26.12
(or Go 1.22+ with automatic toolchain downloads) and a Linux systemd user
session. Run `make tools` once per worktree. You can use the
same checkout for different branches.

```sh
make dev                  # create or resume, then start background Tilt
make dev-logs             # follow builds, migration output and rollout status
make dev-status
make dev-down             # stop Tilt and the node, preserving data
make dev-federation       # separate alpha/beta cluster
make dev-federation-logs
make dev-federation-down
```

`main` has a persistent default node per clone. Feature environments use
the common Git directory, branch and worktree path. Detached checkouts use
the commit. Checking out a branch alone creates nothing. Run `make dev`
after switching branches. Tilt binds to the original environment and checks
the checkout before deploying. For an interactive session use
`python3 deploy/kubernetes/dev.py up --foreground`.

The startup output shows the loopback URLs, Tilt port and private kubeconfig.
Main prefers `http://dev.localhost:28081`. Feature URLs include an environment
suffix so browser cookies stay separate. The API uses the next port and beta
adds 100 to both ports. Set `DEV_HTTP_PORT`, `TILT_PORT` or `DEV_SUBNET`
(an unused private /28 for Docker) before first creation to override allocation.
The Kubernetes API also binds to loopback. Never publish development credentials.

PostgreSQL, Dragonfly, Garage, credentials and persistent volumes are private
to each instance. The host Docker cache and content-tagged builds can be reused.
A development `.env` can supply legal text, landing page, log level and E2EE
activation settings, plus search and scanning switches on main. Operator
credentials, production settings, external storage, voice and monitoring are
excluded. Set `ENV_FILE` on `make dev` to choose a development file.

## Environment lifecycle

```sh
make dev-list
make dev-pin              # exempt this environment until make dev-unpin
make dev-preview          # show cleanup decisions without stopping anything
make dev-cleanup          # apply the same rules as the timer
make dev-restart NAME=kaede-local-...  # restart a listed node
python3 deploy/kubernetes/dev.py lease -- kubectl -n kaede-dev get pods
```

`dev-start`, `dev-stop` and `dev-restart` control nodes. Use `make dev` to
start watching files again. Status, pin and node commands accept `NAME`
from the list. The underlying `python3 deploy/kubernetes/dev.py` commands
also accept `--federation` or `--name`. To permanently discard one environment,
back up anything you need first, then run
`python3 deploy/kubernetes/dev.py delete --name kaede-local-...`.
Explicit deletion also works on pinned environments and main.

The first start installs a systemd user timer named `kaede-clean-*.timer`.
It runs while the user manager is active. Its script, registration records,
credentials and kubeconfigs live under `~/.local/state/kaede/`. Keep these
private and intact. Cleanup skips main, pinned environments and leased
operations. It stops idle feature nodes after two hours and removes them
with their private data after seven days. Deleted local branches and branches
merged into local main qualify for deletion after the two-hour idle period.
Keep main current and pin any data you want to keep longer.

| Variable | Default | Effect |
| --- | --- | --- |
| `DEV_CHECK_MINUTES` | 15 | Timer interval for this clone |
| `DEV_IDLE_SECONDS` | 7200 | Idle stop and retired branch cleanup |
| `DEV_EXPIRE_SECONDS` | 604800 | Idle deletion |
| `DEV_MAX_RUNNING` | 3 | Concurrent feature nodes per clone, 0 for unlimited |
| `DEV_LRU_SECONDS` | 900 | Minimum inactivity before capacity eviction |
| `DEV_CPUS`, `DEV_MEMORY` | 4, 6g | Docker limits per feature node |

Export overrides before starting a node. The timer reads saved idle and
expiry thresholds. At capacity, the least recently used eligible node stops
and retains its data. If all candidates are busy or protected, startup fails.

Activity includes deployment, tests run via `lease -- COMMAND ...`, new
connections and established sessions on published HTTP and API ports.
Internal probes, scheduled jobs and worker traffic do not keep nodes alive.
Wrap long operations such as port forwarding and test suites in a lease.
Shared test leases and exclusive deployment locks are released by the OS
when their processes exit. The existing `make test` and acceptance commands
use independent disposable clusters outside this registry.

## Failed deployments and recovery

Tilt rebuilds from the Docker cache on changes. Each deployment checks
PostgreSQL against the target Alembic chain and recorded ancestry. All
migration and storage jobs must succeed before application rollout.
Workers can take over a minute to become ready while acquiring their ID.
Inspect logs with `make dev-logs` and use the printed kubeconfig for kubectl.

If preflight reports an unknown revision, missing parent or divergent heads,
pin the environment and check the reported branch and revision. Restore
the matching files or switch back to the owning branch. For a fresh feature
database use another worktree. If PostgreSQL is unavailable, check its pod
and volume before retrying. Fix the cause and rerun with
`python3 deploy/kubernetes/dev.py deploy` or trigger the Tilt resource.
The tooling never stamps, downgrades or resets a database to recover.

Legacy checkout clusters and unverified resources are left alone. Keep their
old kubeconfigs for backup and recovery. If ownership validation fails, verify
the Docker context, node identity and registry before making changes.
`make dev-prune` and `make dev-federation-prune` remove unused Kaede build
images from the selected verified node. Older ReplicaSets may need a rebuild.

## Optional development CloudNativePG

The checkout-scoped launcher retains the older node identity. Use
`CHECKOUT_DEV=1` to manage existing checkout nodes, or `CNPG=1` for
CloudNativePG, including on log, prune and stop commands. These nodes are
separate from branch environments and their automatic cleanup.

Development continues to use the PostgreSQL StatefulSet by default while
live Tilt qualification is pending. For a fresh isolated checkout run
`make tools CNPG=1` and `make dev CNPG=1` to use the pinned CloudNativePG
1.31.0 controller with a single PostgreSQL 16 instance per namespace.
Keep passing `CNPG=1` on startup. The controller stays in the dev cluster
when stopped. Use `make dev-federation CNPG=1` for the separate pair.

For existing **development** data, keep an independent backup first.
Stop Tilt, restart just the node and verify the generated context before
scaling down writers. Run these commands from the checkout root.

```sh
make tools CNPG=1
make dev-down CHECKOUT_DEV=1
make dev-cluster CHECKOUT_DEV=1
export PATH="$PWD/.kaede-tools/bin:$PATH" KUBECONFIG="$PWD/.kaede-dev-kubeconfig"
kaedectl dev metadata
kubectl config current-context
# Continue only if the contexts match.
kubectl -n kaede-dev scale deployment api gateway public worker scheduler --replicas=0
kaedectl dev migrate-db --namespace kaede-dev --env-file .env --yes
make dev CNPG=1
```

For the pair use `make dev-federation-down CHECKOUT_DEV=1` and
`python3 deploy/kubernetes/dev_checkout.py cluster --federation` with the tools on
PATH. Select `.kaede-federation-kubeconfig`, add `--federation` to both
`kaedectl dev` calls, and repeat the scale and migration steps for
`kaede-alpha` and `kaede-beta` before restarting the pair.

The migration requires idle clients and a new target. It verifies the
temporary dump, restores in a single transaction, compares public table
counts and the Alembic version and records both resource UIDs. Keep the old
StatefulSet and volume. Tilt scales the old database to zero after migration.
On interruption inspect both targets before resuming. Avoid deleting either
database. To check Tilt resource dependencies without starting a cluster,
run `python3 deploy/tests/tilt_graph.py` after `make tools kaedectl-dev`.

## Pre-commit hooks

Enable the checks once per clone (requires Python 3.11+):

```sh
make hooks
```

This sets the clone's `core.hooksPath`, so merge any custom hooks you already
have first. If Codex is on PATH and reports an enabled `cifix` skill, the
hook first runs `codex exec --ephemeral`. This can run local builds and tests,
edit files, and stage verified repairs for the same commit. Codex gets write
access to the checkout and Git directory for staging. Failed or incomplete
verification blocks the commit. Use `SKIP_CIFIX=1 git commit` to skip only
this step. Missing Codex, unavailable skill discovery, or a disabled or absent
skill also skips this step.

The hook then checks a temporary copy of the staged files, including any
repairs. Depending on what changed, it runs:

- Dart formatting, Rust formatting, workflow syntax, and release metadata checks.
- Backend Ruff lint and formatting, plus `uv run --locked python -m
  scripts.audit_dependencies`, which runs pip-audit against the staged
  dependencies with the [reviewed exception](../EXCEPTIONS.md).
- Frontend Oxlint, ESLint, and Oxfmt, plus `pnpm audit --audit-level=moderate`.

The audits need network access and block the commit on vulnerabilities or
audit service errors. Install tools only for the parts you edit:

- Flutter from `mobile/.fvmrc`, on PATH or under `mobile/.fvm/flutter_sdk`
- `cd backend && uv sync --locked`
- `pnpm --dir frontend install --frozen-lockfile`
- the Rust toolchain in `desktop/rust-toolchain.toml`
- actionlint 1.7.12 for workflow edits

A missing tool or failed check blocks the commit with instructions. Format
locally and stage the fixes before retrying. Full builds, type checks,
dependency audits, and integration tests still run in CI. Bypass the hook with
`git -c core.hooksPath=/dev/null commit` only when you mean to.

## Checks and dependency audits

Run the standard code checks with:

```sh
make check
```

Scan the backend and Python SDK, frontend, desktop Rust, and mobile Dart
lockfiles for known vulnerabilities with:

```sh
make osv-audit
```

This runs a pinned OSV-Scanner container. It needs Python 3, Docker, and
network access, and it doesn't compile or install dependencies. CI runs the
same target and fails when the scan fails or a non-ignored vulnerability
scores strictly above CVSS 6.0. Findings at or below 6.0, or without a score,
are reported without failing. `make audit` runs this scan before the Python and
JavaScript audits in disposable k3d clusters. The scan doesn't cover iOS
CocoaPods, Android native dependencies, SDKs, or container OS packages.

Server image scans use Trivy and apply the same strict threshold to the
highest CVSS base score reported across providers and versions. The severity
label is informational. The scan lists [reviewed matches](../EXCEPTIONS.md)
separately. Missing inventories, malformed scores, scanner failures and
unreviewed secret matches still fail the check independently. Temporary
OS package exceptions in backend and scanner builds bind to the Dockerfile
checksum, distribution, package version, advisory, score and reported fixes.
Reassess them after any recipe change. Get explicit user approval before
committing or pushing any new or expanded exceptions.

To ignore a finding, add the package's exact name under its OSV ecosystem in
[.github/osv-ignored-packages.json](../.github/osv-ignored-packages.json).
There are two forms:

- A plain reason string, like `crates.io` / `glib`, ignores every version and
  advisory for that package.
- An object, like `npm` / `picomatch`, ignores only the listed `versions`,
  `advisories`, and lockfile `paths`. It needs a `reason` too.

Record every exception in [EXCEPTIONS.md](../EXCEPTIONS.md). Ignored findings
still show as `IGNORED` with their score, advisory IDs, and reason, but don't
fail the job. Remove the entry to enforce it again, or use `{}` for no
ignores. Invalid configuration and scanner errors always fail.

Lockfile tooling runs as the invoking UID/GID. Native client build
requirements are in the [desktop](../desktop/README.md) and
[mobile](../mobile/README.md) READMEs.

## Writing migrations for automatic updates

Run `make migration-safety` to check local migration changes against `HEAD`,
including untracked files. Use `make migration-safety BASE=origin/main` to
include commits on your branch. This runs the deployment checker without a
database or cluster. It exits nonzero if maintenance is needed. CI reports a
warning on pull requests and pushes to main so intentional maintenance can
still ship. Production checks every revision since the last successful deploy.

Use ordinary Alembic calls with literal arguments in `upgrade()`. The checker
reads the source without running it. Helpers, loops, computed SQL and edits
to deployed revisions require maintenance. Create indexes and seed a singleton
in the same revision as the new table. The recognized seed form is
`op.execute("INSERT INTO site (id) VALUES (1)")`. On existing tables, add
nullable columns or use constant defaults.

For a check on a new nullable column with no default, quote the column name
and use a simple comparison with a number or boolean. Old writers leave it
null, which passes the check.

```python
op.add_column("items", sa.Column("weight", sa.Integer(), nullable=True))
op.create_check_constraint(
    op.f("ck_items_weight"), "items", '"weight" >= 0', postgresql_not_valid=True
)
```

Validate in a separate revision so the table scan runs after the first
transaction releases its locks. Make this the only operation in `upgrade()`.

```python
op.execute("ALTER TABLE items VALIDATE CONSTRAINT ck_items_weight")
```

### Reviewing changes that affect existing writes

For a replacement check, add it under a new name with `postgresql_not_valid=True`
while the old one remains. Validate it separately. In a third revision, call
`op.drop_constraint(op.f("old_name"), "items", type_="check")` followed by
`op.execute("ALTER TABLE items RENAME CONSTRAINT new_name TO old_name")`.
The first and last revisions need review. PostgreSQL enforces new checks
immediately on inserts and updates, even before validation.

For triggers, put each literal `CREATE FUNCTION` and `CREATE TRIGGER ... AFTER`
in its own reviewed revision using `op.execute`. Check that the previous app
can still write, read and roll back at each stage. Keep new data formats and
publication features disabled through the rollback window.

After review, record each eligible revision ID and its file's SHA-256
(`sha256sum backend/migrations/versions/<file>.py` on Linux with LF endings)
in [`REVIEWED_STAGES`](../deploy/kubernetes/migration_safety.py) with a comment
explaining compatibility. Changing the file invalidates the review. Only the
recognized stages qualify. For examples, see the
[migration safety tests](../deploy/tests/test_migration_safety.py).

## Acceptance checks

Run `make tools` first, then run these from the repository root. Each target
creates a disposable k3d cluster and removes it on exit. They don't publish
application ports or validate an existing production deployment.

| Target | Coverage |
| --- | --- |
| `make identity-check` | Registration, email outbox, cookies/bearers, CSRF, MFA, session rotation, recovery |
| `make chat-check` | Messages and DMs, Gateway replay, roles, moderation, invites, reactions, pins, unread state |
| `make federation-check` | Discovery, signed delivery, remote joins/writes, replication, recovery, and revocation |
| `make federation-tls-check` | Federation TLS and transport validation |
| `make media-check` | ClamAV connectivity and signature freshness, real Garage uploads, scan gating, derivatives, webhooks, and deletion |
| `make voice-check` | LiveKit grants, occupancy, call transitions, replay, and orphan-room cleanup |
| `make release-check` | Readiness warmup, rate limits, shared-stream fanout, and federation storage amplification |
| `make migration-check` | Migration up/down/up, guarded downgrades, database invariants, and schema drift |

`make check` covers backend and frontend lint, types, and the web build.
`make test` runs backend and frontend tests, and `make audit` checks locked
dependencies. Live-device media quality and platform signing still need the
checks in the client release guides.

### CloudNativePG point-in-time recovery

On a Linux Docker host with Go, Bash, Python, jq, curl and OpenSSL, run
these commands from the repository root. If Docker has exhausted its address
pools, first set `KAEDE_TEST_SUBNET` to an unused private subnet.

```sh
python3 deploy/kubernetes/install-tools.py --cnpg --skip-tilt
make kaedectl-dev
cd deploy
KAEDE_TEST_BARMAN_RECOVERY=1 go test -count=1 -timeout=25m -run '^TestDisposableBarmanRecovery$' -v ./internal/platform
```

The test creates a disposable single-node k3d cluster with a private Garage
bucket. It overwrites a row after the target time, waits for WAL archiving
and removes the source database namespace and volume. It then restores a
scheduled Barman backup into a separate namespace with read-only bucket
access, checks the original row and runs `pg_amcheck`. All data stays on one
host, so this drill does not test losing the host or accessing an external
backup service.

### CloudNativePG worker failure

On a Linux Docker host with Go, Bash, Python, jq and OpenSSL, run the
following from the repository root. The test creates a separate k3d cluster
with one server and three agents. It stops, pauses and restarts its own agents.
If Docker's automatic pools are exhausted, export `KAEDE_TEST_SUBNET`
with an unused private /24 first.

```sh
python3 deploy/kubernetes/install-tools.py --cnpg --skip-tilt
docker pull rancher/k3s:v1.36.4-k3s1
docker pull ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0
for image in $(jq -r '.postgres, .["cnpg-postgres"], .dragonfly' deploy/server-images.json); do
    docker pull "$image"
done
cd deploy
go mod download sigs.k8s.io/gateway-api@v1.4.1
KAEDE_TEST_NODE_FAILOVER=1 go test -v -count=1 -timeout=25m -run '^TestDisposableNodeFailover$' ./internal/platform
```

The drill builds the backend runtime and runs five concurrent writers through
one Kaede database pool. It times promotion and pooled write recovery, checks
every acknowledged commit with a separate SQL client, and verifies standby
rejoin and refusal to promote without quorum. Two test users also send and
receive messages through the API and gateway before and after each failure.
The chat recovery time runs from fault injection through verified delivery
and history. It includes the wait for quorum in the two-node outage. Use it
as an upper bound for this workload on the test host.
The drill uses local test volumes and omits the WAL archive plugin. Physical
host isolation, production storage, offsite backups and public ingress require
separate tests.
