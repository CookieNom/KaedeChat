# Dependency audit exceptions

Last reviewed on 2026-12-22. Scores below use GitHub Advisory Database CVSS 4.0 ratings. Check the linked advisories and package registries for changes.

## Pillow 13.0.0 · added 2026-12-22

- **[CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)** · CVSS 5.7.
- **Kaede impact.** The backend processes untrusted images, including TIFF. A crash requires specific integer division or modulo operations in Pillow’s ImageMath API. No such use was found in Kaede’s backend. Decoding a TIFF alone does not trigger the affected operation.
- **Scope.** [Backend pip-audit](backend/scripts/audit_dependencies.py) excludes only this CVE on 13.0.0 in CI, pre-commit and Kubernetes checks. A reference to ImageMath in backend application, script or migration code disables the exception. OSV still reports the finding.
- **Removal.** No patched [PyPI release](https://pypi.org/project/pillow/#history) was available at review. Upgrade and remove the exception when a fix ships. Reassess if a dependency introduces ImageMath operations.

## glib 0.18.5 · added 2026-10-25

- **[RUSTSEC-2024-0429](https://rustsec.org/advisories/RUSTSEC-2024-0429.html)** · [GHSA-wrw7-89jp-8q8g](https://github.com/advisories/GHSA-wrw7-89jp-8q8g) · No CVE assigned · CVSS 6.9.
- **Kaede impact.** The desktop GTK3 stack pulls in an affected version. The unsafe iterator behavior requires use of `VariantStrIter`. No callers were found in Kaede or the dependencies reviewed when the exception was added.
- **Scope.** The existing [OSV rule](.github/osv-ignored-packages.json) ignores all findings for the crates.io package `glib`. Only this advisory was reviewed.
- **Removal.** [glib 0.20.0](https://crates.io/crates/glib/0.20.0) fixes the issue. The current GTK3 dependency requires the 0.18 series. Remove the exception when the desktop stack supports a fixed release or a compatible backport.

## picomatch 4.0.5 and 4.0.7 · added 2026-11-17

- **[CVE-2026-112366](https://github.com/advisories/GHSA-fc5q-39xc-vjpf)** · historical CVSS 8.7. GitHub withdrew the advisory on 2026-11-18 after determining it was not a security issue.
- **Kaede impact.** The report concerned excessive processing of attacker-controlled glob patterns. Kaede uses repository-controlled patterns in frontend tooling. The package is absent from production dependencies.
- **Scope.** [OSV](.github/osv-ignored-packages.json) limits the exception to those two versions in the frontend lockfile. [pnpm](frontend/package.json) ignores the advisory ID.
- **Removal.** No [npm upgrade](https://www.npmjs.com/package/picomatch) is required for this withdrawn finding. The two rules can be retired after confirming both scanners omit it.
