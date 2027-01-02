"""Exercise a standalone kaedectl with no checkout, toolchain or home state."""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path


def exercise(binary, root, offline):
    tool = Path(shutil.copy(binary, root))
    home = root / "empty home"
    home.mkdir()
    env = dict.fromkeys(("PATH", "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP"), str(home))
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    executable = [tool]
    if offline:
        # Use the pinned Alpine runtime without starting Caddy. Only the
        # temporary installation is mounted, never the checkout or Docker socket.
        pins = Path(__file__).resolve().parents[2] / "deploy/server-images.json"
        image = json.loads(pins.read_text())["caddy"]
        if subprocess.run(["docker", "image", "inspect", image], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode:
            subprocess.run(["docker", "pull", image], check=True)
        tool.chmod(0o500)  # Downloaded release artifacts lose executable mode.
        executable = [
            "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--user", f"{os.getuid()}:{os.getgid()}", "--workdir", str(root),
            "--mount", f"type=bind,src={root},dst={root}",
            *(f"--env={key}={value}" for key, value in env.items()),
            "--entrypoint", str(tool), image,
        ]

    def run(*args):
        start = time.perf_counter()
        result = subprocess.run(
            [*executable, *args], cwd=root, env=None if offline else env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=30,
        )
        elapsed = (time.perf_counter() - start) * 1000
        if result.returncode or result.stderr or not result.stdout or b"\x1b" in result.stdout:
            raise RuntimeError(f"unexpected installer response for {args[0]} ({result.returncode})")
        return result.stdout, elapsed

    first = run("--help")[1]
    repeat = run("--help")[1]
    mode = "offline including Docker startup" if offline else "native"
    print(f"{tool.name} ({mode}): download {binary.stat().st_size} bytes, "
          f"installed {tool.stat().st_size} bytes, help {first:.1f} ms, repeat {repeat:.1f} ms")

    site = root / "first location"
    site.mkdir()

    def command(*args):
        raw, _ = run(*args, "--output", "json", "--config", site / "kaede.yaml")
        return json.loads(raw)

    command("init", "--domain", "chat.example.org", "--yes")
    initial = command("config", "show")
    setting = "federation.replicas.total"
    command("config", "set", setting, "1TiB", "--yes")
    edited = command("config", "show")
    if edited["revision"] == initial["revision"] or edited[setting] == initial[setting]:
        raise RuntimeError("installer did not persist the budget edit")
    site = site.rename(root / "moved installation")
    command("config", "validate")
    if command("config", "show") != edited:
        raise RuntimeError("moving the installation changed its saved configuration")

    # Exercise the installed CLI on synthetic keys only. No external age
    # program, repository checkout or prior identity is available here.
    identity = root / "offline.agekey"
    archive = root / "root.age"
    recipient = command("backup", "keygen", identity, "--yes")["recipient"]
    command("config", "set", "backup.recipient", recipient, "--yes")
    receipt = command("secrets", "export-root", "--destination", archive, "--yes")
    credentials = site / ".kaede" / "revisions" / receipt["revision"] / "secrets"
    keys = ("application_key", "gateway_key", "kaede_safety_evidence_key")
    originals = {credentials / name: (credentials / name).read_bytes() for name in keys}
    for path in originals:
        path.unlink()
    recover = ("secrets", "recover-root", archive, "--identity", identity, "--sha256", receipt["sha256"])
    preview = command(*recover, "--dry-run")
    if len(preview["missing_before"]) != len(keys) or any(path.exists() for path in originals):
        raise RuntimeError("root recovery preview missed or modified credentials")
    if not command(*recover, "--yes")["restored"] or any(
        path.read_bytes() != expected for path, expected in originals.items()
    ):
        raise RuntimeError("root recovery did not recreate the original credentials")
    command("config", "validate")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--offline", action="store_true", help="Run in Linux Docker without network access")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        exercise(args.binary.resolve(strict=True), Path(directory), args.offline)
