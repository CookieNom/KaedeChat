# Dependency audit exceptions

Scores use the linked advisory's CVSS version and can differ from scanner severity.
Check advisory status and package registries before renewing an exception.

## Server runtime images · added 2027-01-01

The [release scanner](.github/scripts/scan-server-images.sh) reports these
[38 matches](.github/server-image-exceptions.json) as reviewed on Linux amd64
and arm64. Each rule requires the exact image reference, service, scan type,
target, package, version and advisory. Other findings, secret checks and
inventory requirements remain blocking. Remove the corresponding entries when
updating a pin or when the scanner stops reporting them. Review changes to
advisory scope, features or runtime inputs before relying on these decisions.

### PostgreSQL 16.16 Alpine · gosu 1.20 · Go stdlib v1.24.6

- **Scope.** Only `usr/local/bin/gosu` in `postgres:16.16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93`. The PostgreSQL server, other binaries and BusyBox packages remain covered.
- **Kaede impact.** The entrypoint invokes gosu to drop privileges. Following the [upstream binary check](https://github.com/tianon/gosu/security), `govulncheck -mode=binary` found no affected symbols in either platform binary. The affected packages are absent for 29 advisories, including `crypto/tls` for CVE-2025-68121. For CVE-2026-39822 the helper imports `os` but omits the affected `os.Root` operations.
- **Removal.** Retire these rules when the official image replaces the helper or ships fixed Go versions. Repeat binary checks on both architectures for any replacement.

| CVSS version | Score | Advisories |
| --- | --- | --- |
| 3.1 | 10.0 | [CVE-2026-39821](https://github.com/advisories/GHSA-w2q5-6q6x-x959) |
| 3.1 | 7.8 | [CVE-2026-39822](https://github.com/advisories/GHSA-xcgv-8mv7-v8c7) |
| 3.1 | 7.5 | [CVE-2025-61726](https://github.com/advisories/GHSA-gm9r-q53w-2gh4), [CVE-2025-61729](https://github.com/advisories/GHSA-7c64-f9jr-v9h2), [CVE-2026-25679](https://github.com/advisories/GHSA-j3gx-2473-5fp8), [CVE-2026-32280](https://github.com/advisories/GHSA-m4pr-4j3g-9v7v) |
| 3.1 | 7.5 | [CVE-2026-32281](https://github.com/advisories/GHSA-gjvh-7jh8-7xhm), [CVE-2026-32283](https://github.com/advisories/GHSA-jrg3-gfjw-hm96), [CVE-2026-33811](https://github.com/advisories/GHSA-497x-jcxf-m478), [CVE-2026-33814](https://www.cve.org/CVERecord?id=CVE-2026-33814) |
| 3.1 | 7.5 | [CVE-2026-33818](https://github.com/advisories/GHSA-xc2p-8ggw-6cr5), [CVE-2026-39820](https://github.com/advisories/GHSA-p9h5-jm8x-mjm5), [CVE-2026-39836](https://github.com/advisories/GHSA-8g2r-hhvj-mv99), [CVE-2026-42499](https://github.com/advisories/GHSA-xq5j-9r39-c3vf) |
| 3.1 | 7.5 | [CVE-2026-42504](https://github.com/advisories/GHSA-h524-452v-82p9), [CVE-2026-56853](https://github.com/advisories/GHSA-xphw-4f88-5f39), [CVE-2026-56859](https://github.com/advisories/GHSA-76p8-fhrm-vpc7), [CVE-2026-56862](https://github.com/advisories/GHSA-7qch-w8m5-g3h3) |
| 3.1 | 7.5 | [CVE-2026-78667](https://github.com/advisories/GHSA-f4xw-m386-m277), [CVE-2026-78669](https://www.cve.org/CVERecord?id=CVE-2026-78669), [CVE-2026-97031](https://github.com/advisories/GHSA-hq7w-2xrq-wp2j), [CVE-2026-97044](https://github.com/advisories/GHSA-h87h-c7mg-j78c) |
| 3.1 | 7.5 | [CVE-2026-97048](https://github.com/advisories/GHSA-hg65-mx7r-fc77) |
| 3.1 | 6.8 | [CVE-2026-111943](https://www.cve.org/CVERecord?id=CVE-2026-111943) |
| 3.1 | 6.5 | [CVE-2026-27145](https://github.com/advisories/GHSA-4279-q6mj-392r) |
| 3.1 | 6.1 | [CVE-2026-56858](https://github.com/advisories/GHSA-c974-w86c-vpfw) |
| 3.1 | 5.9 | [CVE-2026-56860](https://github.com/advisories/GHSA-25mv-j2qr-v5jq), [CVE-2026-97049](https://github.com/advisories/GHSA-xrc2-rmr6-rf67) |
| 3.1 | 4.8 | [CVE-2025-68121](https://github.com/advisories/GHSA-h355-32pf-p2xm) |
| 3.1 | 3.7 | [CVE-2026-97053](https://github.com/advisories/GHSA-cqvg-7mcp-4gwj) |

### Meilisearch 1.51.0 · Rust dependencies

- **Scope.** Only the supplemental [Cargo.lock](https://github.com/meilisearch/meilisearch/blob/a765263e32424145adc18fa44462fd82c5666c56/Cargo.lock) scan for `getmeili/meilisearch:v1.51.0@sha256:a9eb29ee09ab4943db3b4c68620bd6f3382e6b2b0ac4431c0e607b48dbcd4c14`. The lock must match SHA-256 `01f3a80fa64dd44e74e6d24bd1ee081979f1b85ede058e1e837922019420cd45`. Findings in the runtime image itself remain blocking.
- **Kaede impact.** [Kaede sends JSON documents and queries](backend/app/search/meili.py). The [dashboard build script](https://github.com/meilisearch/meilisearch/blob/a765263e32424145adc18fa44462fd82c5666c56/crates/meilisearch/build.rs#L49-L66) uses zip 6.0.0 only during the upstream build. [Candle 0.9.2](https://docs.rs/crate/candle-core/0.9.2/source/src/) uses zip 7.2.0 to read model data. Neither streaming extraction nor filesystem extraction is used on this path. Both versions omit legacy decoders. The lock lacks the required `bitstream-io` dependency. The optional [reqwest HTTP/3 path](https://docs.rs/crate/reqwest/0.12.28/source/Cargo.toml) to quinn-proto requires `h3` and `h3-quinn`, both absent.
- **Removal.** Remove each entry when Meilisearch updates to the fixed crate. Reassess before enabling archive or model imports, legacy ZIP decoders or HTTP/3. These exceptions do not cover upstream builds.

| Package | Reviewed versions | Advisory | CVSS version | Score | Fixed in |
| --- | --- | --- | --- | --- | --- |
| zip | 6.0.0, 7.2.0 | [CVE-2026-115905](https://github.com/advisories/GHSA-m665-v7pm-7grj) | 4.0 | 9.4 | 9.0.5 |
| zip | 6.0.0, 7.2.0 | [CVE-2026-115907](https://github.com/advisories/GHSA-9hj8-73fh-9963) | 3.1 | 7.5 | 9.0.0 |
| zip | 7.2.0 | [CVE-2026-115908](https://github.com/advisories/GHSA-hjqx-j4rw-g7xv) | 3.1 | 7.4 | 9.0.0 |
| zip | 6.0.0, 7.2.0 | [CVE-2026-115909](https://github.com/advisories/GHSA-q7v9-x93c-xqv3) | 3.1 | 7.5 | 9.0.0 |
| quinn-proto | 0.11.14 | [GHSA-4w2j-m93h-cj5j](https://github.com/advisories/GHSA-4w2j-m93h-cj5j) | 3.1 | 7.5 | 0.11.15 |

## OpenTelemetry Go otlptrace 1.48.0 · added 2026-12-30

- **[CVE-2026-162186](https://github.com/advisories/GHSA-fjhj-hvgg-j937)** · CVSS 4.0 score 6.9. Saturated throttling can block telemetry exports.
- **Kaede impact.** Pulumi imports the base `go.opentelemetry.io/otel/exporters/otlp/otlptrace` module. Its affected versions run from 1.0.0-RC1 to below 1.3.0. [OSV](https://osv.dev/vulnerability/GHSA-fjhj-hvgg-j937) records that upper bound in advisory metadata but leaves the machine-readable range open. The separate gRPC and HTTP exporters have their own ranges. Kaede uses the corrected 1.48.0 and 0.24.0 exporter releases.
- **Scope.** [OSV audit](.github/osv-ignored-packages.json) allows only GHSA-fjhj-hvgg-j937 for the base module at 1.48.0 in `deploy/pulumi/go.mod`. All concrete exporters remain checked.
- **Removal.** Remove the rule when OSV stops flagging 1.48.0 or when the module version changes. Reassess immediately if the upstream range changes.

## Pillow 13.0.0 · added 2026-12-22

- **[CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)** · CVSS 4.0 score 5.7.
- **Kaede impact.** The backend processes untrusted images, including TIFF. A crash requires specific integer division or modulo operations in Pillow’s ImageMath API. No such use was found in Kaede’s backend. Decoding a TIFF alone does not trigger the affected operation.
- **Scope.** [Backend pip-audit](backend/scripts/audit_dependencies.py) excludes only this CVE on 13.0.0 in CI, pre-commit and Kubernetes checks. A reference to ImageMath in backend application, script or migration code disables the exception. OSV still reports the finding.
- **Removal.** No patched [PyPI release](https://pypi.org/project/pillow/#history) was available at review. Upgrade and remove the exception when a fix ships. Reassess if a dependency introduces ImageMath operations.
