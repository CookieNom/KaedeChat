"""Verify third-party image indexes and stage explicitly approved mirrors."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEST = "ghcr.io/cookienom/kaedechat-upstream"
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


def policy(pins, rules):
    if set(rules) != {"approved_licenses", "images"}:
        raise ValueError("missing release mirror approvals")
    licenses = rules["approved_licenses"]
    if not isinstance(licenses, list) or not all(
        isinstance(value, str) and re.fullmatch("[A-Za-z0-9.+-]+", value)
        for value in licenses
    ):
        raise ValueError("invalid license allowlist")
    for name, approval in rules["images"].items():
        if (
            name not in pins
            or set(approval) != {"source", "license"}
            or approval["source"] != pins[name]
            or approval["license"] not in licenses
        ):
            raise ValueError(
                f"review upstream digest and redistribution approval for {name}"
            )
    return rules["images"]


def platforms(raw, digest):
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("unexpected index digest")
    found = {}
    for entry in json.loads(raw)["manifests"]:
        platform = entry.get("platform", {})
        arch = platform.get("architecture")
        if platform.get("os") != "linux" or arch not in {"amd64", "arm64"}:
            continue
        if not DIGEST.fullmatch(entry["digest"]) or arch in found:
            raise ValueError("invalid or ambiguous platform digest")
        found[arch] = entry["digest"]
    if set(found) != {"amd64", "arm64"}:
        raise ValueError("both AMD64 and ARM64 images are required")
    return found


def inspect_index(ref, digest):
    args = ["skopeo", "inspect", "--raw", "docker://" + ref]
    return platforms(subprocess.check_output(args), digest)


def verify_controller(assets, digest):
    repo = "ghcr.io/cloudnative-pg/cloudnative-pg"
    expected = f"{repo}:1.31.0@{digest}"
    for variant in ("", "-ha"):
        path = assets / f"platform-cloudnative-pg{variant}-1.31.0.yaml"
        if not digest and not path.exists():
            continue
        if not DIGEST.fullmatch(digest) or not path.is_file():
            raise ValueError("missing CloudNativePG approval or manifest")
        images = re.findall(r"^[ \t]*(?:- +)?image:[ \t]+(\S+)", path.read_text(), re.MULTILINE)
        if images != [expected]:
            raise ValueError("CloudNativePG controller differs from scanned image")
    if digest:
        inspect_index(f"{repo}@{digest}", digest)


def stage():
    pins = json.loads((ROOT / "deploy/server-images.json").read_text())
    approvals = policy(
        pins, json.loads((ROOT / "deploy/server-mirrors.json").read_text())
    )
    source_map = {}
    for role, ref in pins.items():
        repo, digest = ref.split("@")
        if not re.fullmatch("[a-z0-9][a-z0-9-]*", role) or not DIGEST.fullmatch(digest):
            raise ValueError("invalid upstream image")
        # Skopeo uses a digest or a tag, never both in one reference.
        version_tag = ""
        if ":" in repo.split("/")[-1]:
            repo, version = repo.rsplit(":", 1)
            version_tag = ":" + version
        if "/" not in repo:
            repo = "docker.io/library/" + repo
        elif "." not in repo.split("/")[0]:
            repo = "docker.io/" + repo
        pin = f"{repo}@{digest}"
        found = inspect_index(pin, digest)
        source_map[role] = {"upstream": ref, "platforms": found}
        if role in approvals:
            dest = f"{DEST}/{role}"
            tag = os.environ["GITHUB_REF_NAME"]
            subprocess.run(
                [
                    "skopeo",
                    "copy",
                    "--all",
                    "--preserve-digests",
                    "docker://" + pin,
                    f"docker://{dest}:{tag}",
                ],
                check=True,
            )
            pin = dest + "@" + digest
            if inspect_index(pin, digest) != found:
                raise ValueError("mirrored index differs from upstream")
            # Preserve version semantics for consumers such as CNPG.
            pin = dest + version_tag + "@" + digest
            source_map[role].update(mirror=pin, license=approvals[role]["license"])
        # Retain the immutable upstream spelling unless the copy was approved.
        print(role, pin if role in approvals else ref)
    Path("assets/image-sources.json").write_text(
        json.dumps(source_map, indent=2) + "\n"
    )


if __name__ == "__main__":
    stage()
