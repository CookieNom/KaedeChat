"""Select clients for branch CI or compare each client with its last published release."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess


CLIENTS = ("desktop", "android", "ios")


def version(tag):
    match = re.fullmatch(r"(?:desktop-)?v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
    return tuple(map(int, match.groups())) if match else None


def required_assets(tag):
    prefix = f"Kaede-Chat-{tag}"
    return {
        "desktop": {
            "latest.json",
            f"{prefix}-linux-x86_64.deb",
            f"{prefix}-linux-x86_64.rpm",
            f"{prefix}-linux-x86_64.AppImage",
            f"{prefix}-linux-x86_64.AppImage.sig",
            f"{prefix}-windows-x86_64-setup.exe",
            f"{prefix}-windows-x86_64-setup.exe.sig",
            *{f"{prefix}-macos-{arch}.{suffix}"
              for arch in ("arm64", "x86_64")
              for suffix in ("dmg", "app.tar.gz", "app.tar.gz.sig")},
        },
        "android": {f"{prefix}-android.apk", f"{prefix}-android-play.aab"},
        "ios": {f"{prefix}-ios.ipa"},
    }


def affected_clients(path):
    if path == "docs/av1-e2ee/webrtc-build.patch":
        return {"android", "ios"}
    # Documentation and retired clients don't change shipping binaries.
    if path.endswith(".md") or path.startswith(("desktop/docs/", "desktop/legacy-slint/")):
        return set()
    if path in (".github/workflows/desktop-release.yml", "desktop/Cargo.toml",
                "desktop/Cargo.lock", "desktop/rust-toolchain.toml") or path.startswith((
                    ".github/scripts/", "desktop/.cargo/", ".cargo/",
                    "desktop/crates/kaede-e2ee/", "desktop/crates/kaede-e2ee-ffi/")):
        return set(CLIENTS)
    if path == "docs/av1-e2ee/native-interop.patch" or path.startswith((
            "desktop/", "frontend/", ".github/actions/desktop-input/", ".github/actions/prepare-desktop-codecs/")):
        return {"desktop"}
    if path.startswith("mobile/android/"):
        return {"android"}
    if path.startswith("mobile/ios/"):
        return {"ios"}
    if path.startswith("mobile/"):
        return {"android", "ios"}
    return set()


def changed_paths(root, base):
    # Treat renames as deletion plus addition to check both paths.
    return subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"],
        cwd=root,
    ).decode(errors="surrogateescape").split("\0")


def branch_clients(root, base):
    # PR checkout is GitHub's test merge, so diffing against its base includes
    # the whole PR. A multi-commit push may need the old tip fetched separately.
    if not base or base == "0" * 40:
        return set(CLIENTS)
    try:
        if subprocess.run(["git", "cat-file", "-e", base], cwd=root).returncode:
            subprocess.run(["git", "fetch", "--no-tags", "--depth=1", "origin", base],
                           cwd=root, check=True)
        paths = changed_paths(root, base)
    except subprocess.CalledProcessError:
        print("::warning::Could not compare branch changes. Running all client builds.")
        return set(CLIENTS)

    clients = set()
    for path in paths:
        # Changes to CI itself still run workflow validation and script tests.
        if path.startswith(".github/"):
            continue
        if path in ("Makefile", "desktop/tool/prepare_codecs.py"):
            return set(CLIENTS)
        clients.update(affected_clients(path))
    return clients


def select_releases(root, releases, tag):
    current = version(tag)
    if current is None:
        raise ValueError("invalid client release tag")
    baselines = dict.fromkeys(CLIENTS, "")
    candidates = [release for release in releases
                  if not release["draft"] and not release["prerelease"]
                  and version(release["tag_name"]) is not None
                  and version(release["tag_name"]) < current]
    for release in sorted(candidates, key=lambda item: version(item["tag_name"]), reverse=True):
        previous = release["tag_name"]
        ref = f"refs/tags/{previous}"
        ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", ref, "HEAD"], cwd=root)
        if ancestor.returncode == 1:
            continue
        ancestor.check_returncode()
        names = {asset["name"] for asset in release["assets"] if asset["size"] > 0}
        for client, required in required_assets(previous).items():
            if not baselines[client] and required <= names:
                baselines[client] = previous
        if all(baselines.values()):
            break

    changed = {}
    diffs = {}
    for client, previous in baselines.items():
        if not previous:
            changed[client] = True
            continue
        if previous not in diffs:
            paths = changed_paths(root, f"refs/tags/{previous}")
            diffs[previous] = set().union(*(affected_clients(path) for path in paths))
        changed[client] = client in diffs[previous]
    return changed, baselines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch-base", help="Select CI builds against the PR base or previous push SHA")
    parser.add_argument("--releases", type=Path, help="gh api --paginate --slurp output")
    parser.add_argument("--tag")
    args = parser.parse_args()
    if args.branch_base is not None:
        clients = branch_clients(Path.cwd(), args.branch_base)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            for client in CLIENTS:
                print(f"{client}={str(client in clients).lower()}", file=output)
        return
    if not args.releases or not args.tag:
        parser.error("--releases and --tag are required for release selection")
    releases = [release for page in json.loads(args.releases.read_text()) for release in page]
    changed, baselines = select_releases(Path.cwd(), releases, args.tag)
    outputs = {client: str(value).lower() for client, value in changed.items()}
    outputs["desktop_base"] = baselines["desktop"]
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for name, value in outputs.items():
            output.write(f"{name}={value}\n")
    summary = ["### Client release selection", "", "| Client | Compare against | Changed |",
               "| --- | --- | --- |"]
    for client in CLIENTS:
        summary.append(f"| {client} | {baselines[client] or 'No published build; bootstrap'} | {outputs[client]} |")
    summary.extend(["", "iOS still requires IOS_RELEASE_ENABLED=true. CI runs for every tag.", ""])
    print("\n".join(summary))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
        output.write("\n".join(summary))


if __name__ == "__main__":
    main()
