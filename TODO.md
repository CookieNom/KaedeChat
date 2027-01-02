# To-do

- [ ] **Suppress stale iOS relay alerts.** Request Apple’s filtering entitlement for the
  Notification Service Extension and add it to the signed extension once approved.
  Return empty notification content when the home server confirms suppression with HTTP 204.
  For an alert already displayed, remove that specific notification the next time the app runs.
  Verify on a device that suppressed alerts leave no entry and allowed alerts still appear.
  [Apple’s entitlement documentation](https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.developer.usernotifications.filtering)

## Temporary security fixes

- [ ] **CloudNativePG 1.31.0**. Recheck [operator releases](https://github.com/cloudnative-pg/cloudnative-pg/releases)
  for [CVE-2026-97044](https://www.cve.org/CVERecord?id=CVE-2026-97044),
  [CVE-2026-97047](https://www.cve.org/CVERecord?id=CVE-2026-97047),
  [CVE-2026-162186](https://www.cve.org/CVERecord?id=CVE-2026-162186) and
  [CVE-2026-162188](https://www.cve.org/CVERecord?id=CVE-2026-162188).
  Retire [the temporary build](deploy/vendor-fixes/cnpg.Dockerfile) once both
  vendor manager binaries have x/net 0.64.0 or later and OTLP log exporters
  0.24.0 or later. Recheck both architectures, bootstrap, failover and PITR
  before replacing the patched operator with an approved upstream digest.

- [ ] **LiveKit 1.14.1**. Retire [the patched build](deploy/vendor-fixes/livekit.Dockerfile)
  when the [official image](https://github.com/livekit/livekit/releases) fixes
  [CVE-2026-97050](https://pkg.go.dev/vuln/GO-2026-7038) in voice signaling.
  The rebuild uses Go 1.27.5, x/net 0.65.0 and OpenTelemetry 1.48.0.
  Verify room creation, signaling, webhooks and TURN before switching back.
- [ ] **Prometheus 3.17.0**. Retire [the patched build](deploy/vendor-fixes/prometheus.Dockerfile)
  when the [official image](https://github.com/prometheus/prometheus/releases)
  fixes [CVE-2026-97048](https://pkg.go.dev/vuln/GO-2026-7037) and
  [CVE-2026-97050](https://pkg.go.dev/vuln/GO-2026-7038) in both binaries.
  The rebuild uses Go 1.27.5, x/net 0.65.0 and OpenTelemetry 1.48.0.
  Verify scraping, alert rules and the bundled web UI before switching back.

For each removal, scan the upstream digest on Linux AMD64 and ARM64, restore
the role to the release mirror inventory, and remove its local build, reuse,
scan and signing steps together. Check the maintenance path for existing
installations before changing signed image references.
