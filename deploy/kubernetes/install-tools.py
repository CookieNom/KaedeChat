#!/usr/bin/env python3
"""Install checksum-verified kubectl, k3d and Tilt into this checkout; no sudo."""

import argparse
import hashlib
import http.client
import io
import os
import platform
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = {"kubectl": "v1.36.4", "k3d": "v5.8.3", "tilt": "0.37.7"}


# Published release checksums allow offline verification on GitHub's Linux runners.
LINUX_AMD64_SHA256 = {
    ("kubectl", "v1.36.4"): "8b8f088da2dab964f853b38464033b1be15ede2839eca751482357c45abdd05a",
    ("k3d", "v5.8.3"): "dbaa79a76ace7f4ca230a1ff41dc7d8a5036a8ad0309e9c54f9bf3836dbe853e",
}


def fetch(url: str) -> bytes:
    retries = 0
    while True:
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return response.read()
        except (OSError, http.client.IncompleteRead) as error:
            if retries == 3:
                raise
            if isinstance(error, urllib.error.HTTPError) and error.code not in (
                408, 429, 500, 502, 503, 504
            ):
                raise
            delay = 2**retries
            retries += 1
            print(f"Download failed for {url}: {error}. Retrying in {delay}s", flush=True)
            time.sleep(delay)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cnpg", action="store_true", help="Prepare the optional dev CNPG controller")
    parser.add_argument("--skip-tilt", action="store_true", help="Install only kubectl and k3d")
    args = parser.parse_args()
    system = platform.system().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[platform.machine()]
    if system not in {"linux", "darwin"}:
        raise SystemExit("Use Linux or macOS for the Kubernetes development tooling")
    directory = ROOT / ".kaede-tools/bin"
    directory.mkdir(parents=True, exist_ok=True)
    k3d_file = f"k3d-{system}-{arch}"
    tilt_arch = "x86_64" if arch == "amd64" else "arm64"
    tilt_system = "mac" if system == "darwin" else system
    tilt_file = f"tilt.{VERSIONS['tilt']}.{tilt_system}.{tilt_arch}.tar.gz"
    sources = {
        "kubectl": (
            f"https://dl.k8s.io/release/{VERSIONS['kubectl']}/bin/{system}/{arch}",
            "kubectl",
            "kubectl.sha256",
        ),
        "k3d": (
            f"https://github.com/k3d-io/k3d/releases/download/{VERSIONS['k3d']}",
            k3d_file,
            "checksums.txt",
        ),
        "tilt": (
            f"https://github.com/tilt-dev/tilt/releases/download/v{VERSIONS['tilt']}",
            tilt_file,
            "checksums.txt",
        ),
    }
    if args.skip_tilt:
        del sources["tilt"]
    for name, (base, filename, checksum_file) in sources.items():
        marker = directory / f".{name}-version"
        binary = directory / name
        expected = None
        if (system, arch) == ("linux", "amd64"):
            expected = LINUX_AMD64_SHA256.get((name, VERSIONS[name]))
        if binary.is_file():
            if expected:
                if hashlib.sha256(binary.read_bytes()).hexdigest() == expected:
                    binary.chmod(0o755)
                    continue
            elif marker.exists() and marker.read_text() == VERSIONS[name]:
                continue
        print(f"Downloading {name} {VERSIONS[name]}", flush=True)
        if not expected:
            checksums = fetch(f"{base}/{checksum_file}").decode().splitlines()
            expected = next(
                line.split()[0]
                for line in checksums
                if len(line.split()) == 1
                or Path(line.split()[-1].lstrip("*")).name == filename
            )
        data = fetch(f"{base}/{filename}")
        if hashlib.sha256(data).hexdigest() != expected:
            raise SystemExit(f"Checksum mismatch for {name}")
        if name == "tilt":
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                data = archive.extractfile("tilt").read()
        temporary = directory / f".{name}.download"
        temporary.write_bytes(data)
        temporary.chmod(0o755)
        os.replace(temporary, binary)
        marker.write_text(VERSIONS[name])
    if args.cnpg:
        manifest = directory.parent / "cnpg-1.31.0.yaml"
        expected = "8c21ba315125dc9b32f7c7e91dd25afd417b13865d5d4b1fd924b3387a404520"
        if not manifest.is_file() or hashlib.sha256(manifest.read_bytes()).hexdigest() != expected:
            data = fetch(
                "https://github.com/cloudnative-pg/cloudnative-pg/releases/"
                "download/v1.31.0/cnpg-1.31.0.yaml"
            )
            if hashlib.sha256(data).hexdigest() != expected:
                raise SystemExit("Checksum mismatch for CNPG controller")
            manifest.write_bytes(data)
    print(f"Tools installed in {directory}")


if __name__ == "__main__":
    main()
