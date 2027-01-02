"""Compare identical clean desktop builds without touching the repository cache."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time


VERSION = "v0.22.0"
ARCHIVES = {
    "Linux": ("unknown-linux-musl", "4b3f16ecc0fb2062961848ec79443fe1a925be80b9d1f9a6985a4fbd839e357c"),
    "macOS": ("apple-darwin", "7120b3b0e8e61736a561d72049f2590baa6c19fddabea7b6f99325a008e48a98"),
    "Windows": ("pc-windows-msvc", "f3e893fc0fda950e02e2537fb4b9d2437d1cd5885bdf663daa0632c4d2e3bc76"),
}


def install(directory):
    target, sha = ARCHIVES[os.environ["RUNNER_OS"]]
    stem = f"sccache-{VERSION}-x86_64-{target}"
    archive = directory / "sccache.tar.gz"
    subprocess.run(["curl", "-fsSL", "--retry", "4", "-o", archive,
                    f"https://github.com/mozilla/sccache/releases/download/{VERSION}/{stem}.tar.gz"], check=True, timeout=60)
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != sha:
            raise SystemExit("sccache checksum mismatch")
    tool = directory / ("sccache.exe" if os.name == "nt" else "sccache")
    with tarfile.open(archive) as bundle:
        tool.write_bytes(bundle.extractfile(f"{stem}/{tool.name}").read())
    tool.chmod(0o755)
    return tool


def benchmark(directory, summary):
    tool = install(directory)
    env = os.environ.copy()
    env.pop("RUSTC_WRAPPER", None)
    env.update(SCCACHE_DIR=str(directory / "cache"), SCCACHE_CACHE_SIZE="3G",
               CARGO_TARGET_DIR=str(directory / "target"), CARGO_INCREMENTAL="0")
    if os.name == "nt":
        env["RUSTFLAGS"] = "-C target-feature=+crt-static"
    cargo = ["cargo", "+" + env["RUST_VERSION"]]
    manifest = ["--manifest-path", "desktop/Cargo.toml"]
    subprocess.run(cargo + ["fetch", "--locked", *manifest], env=env, check=True)
    print("| Build | Elapsed | Cache size |\n|---|---:|---:|", file=summary)
    results = {}
    for mode in ("Uncached", "Cold", "Warm"):
        # Same paths and dependencies every time. Only the compiler cache persists.
        subprocess.run(cargo + ["clean", *manifest], env=env, check=True)
        if mode != "Uncached":
            env["RUSTC_WRAPPER"] = str(tool)
            subprocess.run([tool, "--zero-stats"], env=env, check=True)
        start = time.monotonic()
        subprocess.run(cargo + ["build", "--release", "--locked", *manifest, "-p", "kaede-tauri"],
                       env=env, check=True)
        seconds = time.monotonic() - start
        size = sum(p.stat().st_size for p in (directory / "cache").rglob("*") if p.is_file())
        print(f"| {mode} | {seconds:.1f} s | {size / 2**20:.1f} MiB |", file=summary, flush=True)
        if mode != "Uncached":
            results[mode] = subprocess.check_output([tool, "--show-stats"], env=env, text=True)
    subprocess.run([tool, "--stop-server"], env=env, check=True)
    for mode, stats in results.items():
        print(f"\n### {mode} compiler statistics\n\n```\n{stats}\n```", file=summary)


if __name__ == "__main__":
    if sys.argv[1:] == ["--setup"]:
        tool = install(Path(os.environ["RUNNER_TEMP"]))
        subprocess.run([tool, "--start-server"], check=True, timeout=30)
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as output:
            print(f"RUSTC_WRAPPER={tool}", file=output)
            for key in ("SCCACHE_DIR", "SCCACHE_CACHE_SIZE"):
                print(f"{key}={os.environ[key]}", file=output)
        sys.exit(0)

    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as work:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
            benchmark(Path(work), output)
