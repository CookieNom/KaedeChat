"""Identify the renderer sources and embedded inputs used by a server installer."""
import hashlib
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def fingerprint(root=DEPLOY):
    files = {
        root / name for name in (
            "assets.go", "Caddyfile", "garage.toml", "server-images.json",
            "internal/catalog/metadata.json", "internal/kubernetes/infisical.go",
            "internal/cli/plan.go", "go.mod", "go.sum",
        )
    }
    for package in ("capacity", "catalog", "compose", "config", "legacy", "platform", "render"):
        files.update((root / "internal" / package).glob("*.go"))
    for folder in ("compose", "observability"):
        files.update(p for p in (root / folder).rglob("*") if p.is_file())
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
        if path.name.endswith("_test.go"):
            continue
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


if __name__ == "__main__":
    print(fingerprint())
