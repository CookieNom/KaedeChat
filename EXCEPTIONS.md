# Dependency audit exceptions

Last reviewed on 2026-12-22. Scores below use GitHub Advisory Database CVSS 4.0 ratings. Check the linked advisories and package registries for changes.

## OpenTelemetry Go otlptrace 1.48.0 · added 2026-12-30

- **[CVE-2026-162186](https://github.com/advisories/GHSA-fjhj-hvgg-j937)** · CVSS 4.0 score 6.9. Saturated throttling can block telemetry exports.
- **Kaede impact.** Pulumi imports the base `go.opentelemetry.io/otel/exporters/otlp/otlptrace` module. Its affected versions run from 1.0.0-RC1 to below 1.3.0. [OSV](https://osv.dev/vulnerability/GHSA-fjhj-hvgg-j937) records that upper bound in advisory metadata but leaves the machine-readable range open. The separate gRPC and HTTP exporters have their own ranges. Kaede uses the corrected 1.48.0 and 0.24.0 exporter releases.
- **Scope.** [OSV audit](.github/osv-ignored-packages.json) allows only GHSA-fjhj-hvgg-j937 for the base module at 1.48.0 in `deploy/pulumi/go.mod`. All concrete exporters remain checked.
- **Removal.** Remove the rule when OSV stops flagging 1.48.0 or when the module version changes. Reassess immediately if the upstream range changes.

## Pillow 13.0.0 · added 2026-12-22

- **[CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)** · CVSS 5.7.
- **Kaede impact.** The backend processes untrusted images, including TIFF. A crash requires specific integer division or modulo operations in Pillow’s ImageMath API. No such use was found in Kaede’s backend. Decoding a TIFF alone does not trigger the affected operation.
- **Scope.** [Backend pip-audit](backend/scripts/audit_dependencies.py) excludes only this CVE on 13.0.0 in CI, pre-commit and Kubernetes checks. A reference to ImageMath in backend application, script or migration code disables the exception. OSV still reports the finding.
- **Removal.** No patched [PyPI release](https://pypi.org/project/pillow/#history) was available at review. Upgrade and remove the exception when a fix ships. Reassess if a dependency introduces ImageMath operations.
