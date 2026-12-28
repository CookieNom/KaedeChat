"""Exercise a standalone kaedectl with no checkout, toolchain or home state."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def exercise(binary, root):
    tool = Path(shutil.copy(binary, root))
    home = root / "empty home"
    home.mkdir()
    env = dict.fromkeys(("PATH", "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP"), str(home))
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]

    def run(*args):
        start = time.perf_counter()
        result = subprocess.run(
            [tool, *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=30,
        )
        elapsed = (time.perf_counter() - start) * 1000
        if result.returncode or result.stderr or not result.stdout or b"\x1b" in result.stdout:
            raise RuntimeError(f"unexpected installer response for {args[0]} ({result.returncode})")
        return result.stdout, elapsed

    first = run("--help")[1]
    repeat = run("--help")[1]
    print(f"{tool.name}: {tool.stat().st_size} bytes, help {first:.1f} ms, repeat {repeat:.1f} ms")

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


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        exercise(Path(sys.argv[1]).resolve(strict=True), Path(directory))
