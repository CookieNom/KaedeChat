"""Build release metadata from the checked out tag and staged native assets."""
import argparse
import ast
import hashlib
import json
import re
import sys
from pathlib import Path

import server_infra
import server_renderer

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.core import migration_safety as safety  # noqa: E402

APPROVALS = ROOT / "deploy/maintenance.json"
REVOCATIONS = ROOT / "deploy/revoked.json"
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
PIN = re.compile(r"[a-z0-9][a-z0-9.:/_-]*@sha256:[0-9a-f]{64}")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path, data):
    path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")


def setup_paths(target):
    # The migration runner itself changed after setup.sh. Only isolated
    # restores from reviewed commits to these exact target files qualify.
    if target != "782ce47482e2bd688cceaf4d03ff9cfad1100505c4a3925d3c06e5334cab1670":
        return {}
    federation = ["70e9c521ab36", "7a6e4fca302e", "96b3421fce7d", "31cec66bb1b4", "9d7648ef2a06", "b4f6c83e7d21"]
    paths = {
        "fbbde11f015e510c65fa3a3658d36e51d78f9d18": {
            "baseline_sha256": "841e30a82d9767c3210979b3c53f2b2d0a45afea9d7ecfbabda4d869c380f2ee",
            "target_sha256": target,
            "revisions": ["a4d81c6f20be", "b97ea46d35c1", *federation],
        },
        "74cbda8d11056d9b759502cc92162be5a1848e9d": {
            "baseline_sha256": "6ad6da98ef3aec70075dd047989242165103a3a1781dfe3fa8dcaefa22efbf90",
            "target_sha256": target,
            "revisions": federation,
        },
    }
    # Same deployment templates, queue implementation and migration tree.
    for revision in (
        "de9e4d78d9672e7e391264a6ae3f8a7effc81fc1",
        "fbe7db1f49fc1f00fd0271bcd72a6e65f63b9636",
        "267b036e5ea49af85469cb14c36c105a50f47601",
    ):
        paths[revision] = paths["74cbda8d11056d9b759502cc92162be5a1848e9d"]
    return paths


def assemble(args):
    out = args.assets
    version = args.tag.removeprefix("server-v")
    if not VERSION.fullmatch(version) or args.tag != "server-v" + version:
        raise ValueError("invalid server tag")
    if not re.fullmatch("[0-9a-f]{40}", args.source):
        raise ValueError("invalid source revision")
    images = json.loads(args.images.read_text())
    required = {"backend", "frontend", "capacity", "postgres", "clamav", "garage", "caddy", "dragonfly",
                "nginx", "meilisearch", "livekit", "grafana", "loki", "prometheus", "cnpg-postgres"}
    if set(images) != required or not all(PIN.fullmatch(ref) for ref in images.values()):
        raise ValueError("incomplete platform image pins")
    for platform in ("linux-amd64", "linux-arm64", "darwin-arm64", "darwin-amd64", "windows-amd64.exe"):
        if not (out / ("kaedectl-" + platform)).is_file():
            raise ValueError("missing native installer for " + platform)
    pins = json.loads(server_infra.PINS.read_text())
    for target in server_infra.TARGETS:
        required = server_infra.expected(target, pins) | {f"pulumi-sources-{target}.json"}
        if not all((out / name).is_file() for name in required):
            raise ValueError("missing infrastructure tools for " + target)
    if not (out / "image-sources.json").is_file():
        raise ValueError("missing upstream image records")
    platform = {"gateway-api-source.json", "platform-gateway-api-1.4.1.yaml"}
    if not all((out / name).is_file() for name in platform):
        raise ValueError("missing signed platform inputs")
    operators = {
        "platform-cloudnative-pg-1.31.0.yaml",
        "platform-cloudnative-pg-ha-1.31.0.yaml",
    }
    available = {p.name for p in out.glob("platform-*")}
    if available & operators and not operators <= available:
        raise ValueError("incomplete CloudNativePG platform variants")
    if available - platform - operators:
        raise ValueError("unexpected platform asset")
    files = safety.sources(ROOT)
    current = safety.manifest(files)
    (out / "migrations.json").write_text(current)
    parents = {}
    for name, text in files.items():
        if "/versions/" not in name or name.endswith("__init__.py"):
            continue
        meta = safety.metadata(ast.parse(text))
        revision = meta["revision"]
        if revision in parents:
            raise ValueError("ambiguous migration")
        parents[revision] = {"file": name, "parent": meta["down_revision"]}
    write(out / "migration-parents.json", parents)
    paths = {}
    if not args.baseline:
        # The first release has no signed predecessor. Permit adoption of
        # this exact migration manifest without lowering minimum_upgrade.
        schema = digest(out / "migrations.json")
        paths[schema] = {
            "baseline_sha256": schema, "target_sha256": schema, "revisions": []
        }
    maintenance = {}
    revoked = json.loads(REVOCATIONS.read_text())
    if not isinstance(revoked, list) or not all(re.fullmatch("[0-9a-f]{64}", v) for v in revoked):
        raise ValueError("invalid revocations")
    denied = set(revoked)
    approvals = APPROVALS
    reviewed = json.loads(approvals.read_text()).get(version, {}) if approvals.exists() else {}
    if not isinstance(reviewed, dict):
        raise ValueError("expected reviewed maintenance sources")
    minimum = version
    renderer = server_renderer.fingerprint()
    installer = version
    for baseline in args.baseline:
        prior = baseline.parent.name.removeprefix("server-v")
        if not VERSION.fullmatch(prior) or tuple(map(int,prior.split("."))) >= tuple(map(int,version.split("."))):
            raise ValueError("invalid release baseline")
        previous = json.loads(baseline.with_name("release.json").read_text())
        if previous["version"] != prior or previous["migration_sha256"] != digest(baseline):
            raise ValueError("baseline does not match verified previous release")
        if previous.get("renderer_sha256") == renderer:
            installer = min(installer, prior, key=lambda v: tuple(map(int, v.split("."))))
        report = safety.migration_plan(baseline.read_text(), ROOT / "backend/migrations")
        source_digest = digest(baseline.with_name("release.json"))
        channel = json.loads(baseline.with_name("channel.json").read_text())
        if (channel["format"] != 1 or channel["version"] != prior
                or channel["source"] != previous["source"]
                or channel["manifest_sha256"] != source_digest):
            raise ValueError(f"channel does not match verified release {prior}")
        if not isinstance(channel["revoked"], list) or not denied.issuperset(channel["revoked"]):
            raise ValueError(f"deploy/revoked.json must retain all withdrawals from {prior}")
        if source_digest in reviewed:
            revisions = safety.appended_revisions(baseline.read_text(), files, online=False)
            if revisions != reviewed[source_digest] or previous["queue_protocol"] != 1:
                raise ValueError("reviewed maintenance chain or queue protocol changed")
            maintenance[source_digest] = {
                key: report[key] for key in ("baseline_sha256", "target_sha256", "revisions")
            }
        if report["mode"] == "online":
            paths[report["baseline_sha256"]] = {
                key: report[key] for key in ("baseline_sha256", "target_sha256", "revisions")
            }
            minimum = min(minimum, prior, key=lambda v: tuple(map(int,v.split("."))))
    if maintenance.keys() != reviewed.keys():
        raise ValueError("unverified maintenance source")
    assets = {}
    for path in sorted(out.iterdir()):
        if path.is_symlink() or not path.is_file() or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", path.name):
            raise ValueError("invalid staged asset")
        if path.name in {"release.json", "channel.json", "SHA256SUMS"} or path.name.endswith(".sigstore.json"):
            raise ValueError("use a fresh staging directory")
        assets[path.name] = digest(path)
    write(out / "release.json", {
        "format": 1, "version": version, "source": args.source,
        "renderer_sha256": renderer, "minimum_installer": installer, "minimum_upgrade": minimum, "queue_protocol": 1,
        "images": images, "artifacts": assets, "settings_sha256": assets["kaede.schema.json"],
        "migration_sha256": assets["migrations.json"], "paths": list(paths.values()),
        "maintenance_paths": maintenance,
        "setup_restore_paths": setup_paths(assets["migrations.json"]),
    })
    manifest_hash = digest(out / "release.json")
    if denied.intersection([manifest_hash, *assets.values(), *(v[-64:] for v in images.values())]):
        raise ValueError("a withdrawn digest cannot be released")
    write(out / "channel.json", {"format": 1, "version": version, "source": args.source,
                                 "manifest_sha256": manifest_hash, "revoked": revoked})
    (out / "SHA256SUMS").write_text("".join(f"{digest(p)}  {p.name}\n" for p in sorted(out.iterdir())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--baseline", type=Path, action="append", default=[])
    assemble(parser.parse_args())
