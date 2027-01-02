"""Verify application and third-party image indexes and stage approved mirrors."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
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


def build_manifest(repo, digest):
    if not DIGEST.fullmatch(digest):
        raise ValueError("invalid build digest")
    raw = subprocess.check_output(
        ["docker", "buildx", "imagetools", "inspect", "--raw", f"{repo}@{digest}"]
    )
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("unexpected build manifest digest")
    return json.loads(raw)


def native_descriptors(entries, arch):
    """Check the platform and attestation pair before smoke testing or signing."""
    images = [
        entry for entry in entries
        if entry["platform"]["os"] == "linux"
        and entry["platform"]["architecture"] == arch
    ]
    if len(images) != 1:
        raise ValueError(f"expected one linux/{arch} build")
    image = images[0]
    proofs = [
        entry for entry in entries
        if entry.get("annotations", {}).get("vnd.docker.reference.type") == "attestation-manifest"
        and entry["annotations"].get("vnd.docker.reference.digest") == image["digest"]
    ]
    if len(proofs) != 1:
        raise ValueError(f"expected one BuildKit attestation for linux/{arch}")
    proof = proofs[0]
    if not DIGEST.fullmatch(image["digest"]) or proof["platform"]["os"] != "unknown":
        raise ValueError("invalid build or attestation descriptor")
    if not DIGEST.fullmatch(proof["digest"]):
        raise ValueError("invalid attestation digest")
    return image, proof


def read_blob(layout, digest):
    if not DIGEST.fullmatch(digest):
        raise ValueError("invalid OCI digest")
    raw = (layout / "blobs" / "sha256" / digest[7:]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest[7:]:
        raise ValueError("OCI blob digest mismatch")
    return json.loads(raw)


def verify_statements(layout, image, proof):
    layers = read_blob(layout, proof["digest"])["layers"]
    predicates = {
        layer.get("annotations", {}).get("in-toto.io/predicate-type")
        for layer in layers
        if layer["mediaType"] == "application/vnd.in-toto+json"
    }
    if "https://spdx.dev/Document" not in predicates or not predicates.intersection(
        {"https://slsa.dev/provenance/v0.2", "https://slsa.dev/provenance/v1"}
    ):
        raise ValueError("missing BuildKit SBOM or provenance")
    for layer in layers:
        if layer["mediaType"] != "application/vnd.in-toto+json":
            continue
        statement = read_blob(layout, layer["digest"])
        if (statement["predicateType"] != layer["annotations"]["in-toto.io/predicate-type"]
                or not statement["predicate"]
                or not any(s["digest"].get("sha256") == image["digest"][7:] for s in statement["subject"])):
            raise ValueError("attestation does not describe the native image")


def verify_layout(layout, arch):
    """Bind local BuildKit statements to the image that Docker will run."""
    index, = json.loads((layout / "index.json").read_bytes())["manifests"]
    entries = read_blob(layout, index["digest"])["manifests"]
    if len(entries) != 2:
        raise ValueError("expected one native build and its attestation")
    image, proof = native_descriptors(entries, arch)
    verify_statements(layout, image, proof)
    config = read_blob(layout, image["digest"])["config"]["digest"]
    metadata = read_blob(layout, config)
    if metadata["os"] != "linux" or metadata["architecture"] != arch:
        raise ValueError("incorrect image configuration platform")
    return config


def verify_application(repo, digest, amd64, arm64):
    """Sign only the scanned platform manifests and their BuildKit attestations."""
    merged = build_manifest(repo, digest)["manifests"]
    role = repo.rsplit("/", 1)[-1]
    reuse = role in {"capacity", "livekit", "prometheus"} and os.getenv(f"{role.upper()}_IMAGE") == f"{repo}@{digest}"
    expected = []
    for arch, ref in (("amd64", amd64), ("arm64", arm64)):
        if not ref.startswith(repo + "@"):
            raise ValueError("unexpected scan repository")
        if reuse:
            if ref != f"{repo}@{digest}":
                raise ValueError(f"{role} scan differs from approved index")
            entries = merged
        else:
            entries = build_manifest(repo, ref.split("@", 1)[1])["manifests"]
            if len(entries) != 2:
                raise ValueError("expected one native build and its attestation")
        image, proof = native_descriptors(entries, arch)
        # Fetch only the attestation manifest and its statements, not the runtime layers.
        with tempfile.TemporaryDirectory() as layout:
            subprocess.run(
                ["skopeo", "copy", "--preserve-digests",
                 f"docker://{repo}@{proof['digest']}", f"oci:{layout}"],
                check=True, stdout=subprocess.DEVNULL,
            )
            verify_statements(Path(layout), image, proof)
        expected.extend([image, proof])
    if sorted(merged, key=lambda m: m["digest"]) != sorted(expected, key=lambda m: m["digest"]):
        raise ValueError("assembled index differs from scanned builds")


def verify_controller(assets, digest, *, patched=False):
    repo = "ghcr.io/cookienom/kaedechat/cnpg" if patched else "ghcr.io/cloudnative-pg/cloudnative-pg"
    expected = f"{repo}:1.31.0@{digest}"
    for variant in ("", "-ha"):
        path = assets / f"platform-cloudnative-pg{variant}-1.31.0.yaml"
        if not digest and not path.exists():
            continue
        if not DIGEST.fullmatch(digest) or not path.is_file():
            raise ValueError("missing CloudNativePG approval or manifest")
        images = re.findall(r"^[ \t]*(?:- +)?image:[ \t]+(\S+)", path.read_text(), re.MULTILINE)
        managers = re.findall(r"^[ \t]*- name: OPERATOR_IMAGE_NAME\n[ \t]+value: (\S+)", path.read_text(), re.MULTILINE)
        if images != [expected] or managers != [expected]:
            raise ValueError("CloudNativePG controller differs from scanned image")
    if digest:
        inspect_index(f"{repo}@{digest}", digest)


def stage():
    pins = json.loads((ROOT / "deploy/server-images.json").read_text())
    approvals = policy(
        pins, json.loads((ROOT / "deploy/server-mirrors.json").read_text())
    )
    # Release builds replace these development pins with signed patched binaries.
    for role in ("livekit", "prometheus"):
        if role in approvals:
            raise ValueError(f"cannot mirror a locally built service: {role}")
        del pins[role]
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
