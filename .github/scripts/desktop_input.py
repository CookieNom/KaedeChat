"""Resolve immutable GHCR inputs using digest records from successful main builds."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


def fingerprint(kind, target):
    paths = [".github/actions/desktop-input", ".github/scripts/desktop_input.py",
             "desktop/tool/hevc", "frontend/static/video-decoder-LICENSE.txt"]
    if kind == "rpm":
        paths.append("desktop/rpm")
    elif target == "x86_64-unknown-linux-gnu":
        paths.append("desktop/install-clang.sh")
    # Hash committed blobs so checkout line endings cannot change the key.
    tree = subprocess.check_output(["git", "ls-tree", "-r", "HEAD", "--", *paths])
    environment = [kind, target, os.environ["RUST_VERSION"]]
    if kind == "rpm":
        environment.append(os.environ["TAURI_CLI_VERSION"])
    else:
        environment.extend([os.getenv("ImageOS"), os.getenv("ImageVersion")])
        if target.endswith("-darwin"):
            environment.append(subprocess.check_output(["xcodebuild", "-version"], text=True))
    return hashlib.sha256(json.dumps(environment).encode() + tree).hexdigest()


def api(path):
    repo = os.environ["GITHUB_REPOSITORY"]
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/actions/{path}"], timeout=15))


def lookup(key, repo):
    # A mutable registry tag alone cannot authorize code for a signed release.
    runs = api("workflows/desktop-inputs.yml/runs?branch=main&status=success&per_page=10")
    for run in runs["workflow_runs"]:
        if (run["path"] != ".github/workflows/desktop-inputs.yml" or run["head_branch"] != "main"
                or run["event"] not in ("push", "schedule", "workflow_dispatch")
                or run["head_repository"]["full_name"] != repo or run["conclusion"] != "success"):
            continue
        for item in api(f"runs/{run['id']}/artifacts")["artifacts"]:
            match = re.fullmatch(rf"input-{key}-([0-9a-f]{{64}})", item["name"])
            if match and not item["expired"]:
                return "sha256:" + match[1]
    return None


def main():
    env = os.environ
    kind = env["INPUT_KIND"]
    repo = env["GITHUB_REPOSITORY"]
    target = "x86_64-unknown-linux-gnu"
    if kind == "decoder":
        target = subprocess.check_output(["rustc", "+" + env["RUST_VERSION"], "-vV"], text=True)
        target = re.search(r"^host: (.+)$", target, re.M)[1]
        if env.get("KAEDE_CROSS_MAC_INTEL") == "1":
            target = "x86_64-apple-darwin"
    key = fingerprint(kind, target)
    registry = f"ghcr.io/{repo.lower()}-{kind}"
    digest = None
    if kind == "decoder" and not target.endswith("-darwin") and not env.get("ImageVersion"):
        print("Runner image version unavailable. Building from source.")
        if env["PUBLISH"] == "true":
            raise SystemExit("Cannot publish without a runner image version")
    elif env["PUBLISH"] != "true":
        try:
            digest = lookup(key, repo)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            print(f"Input lookup unavailable ({type(error).__name__}). Building locally.")
    binary = "kaede-hevc-" + target + (".exe" if target.endswith("-msvc") else "")
    with Path(env["GITHUB_OUTPUT"]).open("a") as output:
        print(f"key={key}", f"registry={registry}", f"binary={binary}",
              f"digest={digest or ''}", sep="\n", file=output)


if __name__ == "__main__":
    main()
