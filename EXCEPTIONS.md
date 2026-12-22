# Dependency audit exceptions

Last reviewed on 2026-12-22. Scores below use GitHub Advisory Database CVSS 4.0 ratings. Check the linked advisories and package registries for changes.

## Pillow 13.0.0 · added 2026-12-22

- **[CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)** · CVSS 5.7.
- **Kaede impact.** The backend processes untrusted images, including TIFF. A crash requires specific integer division or modulo operations in Pillow’s ImageMath API. No such use was found in Kaede’s backend. Decoding a TIFF alone does not trigger the affected operation.
- **Scope.** [Backend pip-audit](backend/scripts/audit_dependencies.py) excludes only this CVE on 13.0.0 in CI, pre-commit and Kubernetes checks. A reference to ImageMath in backend application, script or migration code disables the exception. OSV still reports the finding.
- **Removal.** No patched [PyPI release](https://pypi.org/project/pillow/#history) was available at review. Upgrade and remove the exception when a fix ships. Reassess if a dependency introduces ImageMath operations.
