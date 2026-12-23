"""Stage opt-in infrastructure executables from checksummed upstream archives."""

import argparse
import hashlib
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

PINS = Path(__file__).resolve().parents[2] / "deploy/pulumi/archives.json"
TARGETS = {"linux-amd64": 62, "linux-arm64": 183}
LICENSE_SHA256 = "0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594"


def binaries(name):
    if name == "pulumi":
        return ["pulumi", "pulumi-language-go"]
    return ["pulumi-resource-" + name.removeprefix("pulumi-")]


def expected(target, pins):
    return {"kaedectl-infra-" + target} | {
        f"{binary}-v{pin['version']}-{target}"
        for name, pin in pins.items()
        for binary in binaries(name)
    }


def get(path, url, digest, offline):
    if not offline:
        subprocess.run(
            [
                "curl",
                "--proto",
                "=https",
                "--fail",
                "--location",
                "--retry",
                "3",
                "--max-time",
                "600",
                "--output",
                str(path),
                url,
            ],
            check=True,
        )
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError(f"archive checksum mismatch for {path.name}")


def stage(assets, target, cache, offline=False):
    pins = json.loads(PINS.read_text())
    helper = (assets / ("kaedectl-infra-" + target)).resolve()
    required = json.loads(subprocess.check_output([helper, "--assets"]))
    if set(required) != expected(target, pins):
        raise ValueError("pinned infrastructure packages differ from the helper")
    cache.mkdir(parents=True, exist_ok=True)
    sources = {}
    for name, pin in pins.items():
        version = pin["version"]
        platform = target.replace("amd64", "x64") if name == "pulumi" else target
        stem = "pulumi" if name == "pulumi" else binaries(name)[0]
        archive = f"{stem}-v{version}-{platform}.tar.gz"
        url = f"https://github.com/{pin['repository']}/releases/download/v{version}/{archive}"
        get(cache / name, url, pin[target], offline)
        sources[name] = {"url": url, "sha256": pin[target]}
        suffix = f"-v{version}-{target}"
        files = {binary: binary + suffix for binary in binaries(name)}
        license_name = name + suffix + ".LICENSE"
        if name == "pulumi":
            license_url = (
                f"https://raw.githubusercontent.com/pulumi/pulumi/v{version}/LICENSE"
            )
            get(cache / "LICENSE", license_url, LICENSE_SHA256, offline)
            shutil.copyfile(cache / "LICENSE", assets / license_name)
        else:
            files["LICENSE"] = license_name
        # Never extract archive paths, links or permissions.
        with tarfile.open(cache / name, "r|gz") as bundle:
            for item in bundle:
                key = Path(item.name).name
                if key not in files:
                    continue
                if not item.isreg() or not 0 < item.size < 2 << 30:
                    raise ValueError(f"invalid {key} member")
                dest = assets / files.pop(key)
                with bundle.extractfile(item) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out)
                if key != "LICENSE":
                    with dest.open("rb") as stream:
                        header = stream.read(20)
                    if (
                        header[:6] != b"\x7fELF\x02\x01"
                        or int.from_bytes(header[18:], "little") != TARGETS[target]
                    ):
                        raise ValueError(f"wrong architecture for {key}")
                    dest.chmod(0o755)
        if files:
            raise ValueError(f"missing {name} components: {list(files)}")
    (assets / f"pulumi-sources-{target}.json").write_text(
        json.dumps(sources, indent=2) + "\n"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("assets", type=Path)
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    stage(args.assets, args.target, args.cache, args.offline)
