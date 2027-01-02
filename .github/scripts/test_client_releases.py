"""Exercise release selection with real Git history and publication conditions."""

import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile


SPEC = importlib.util.spec_from_file_location(
    "client_releases", Path(__file__).with_name("select-client-releases.py")
)
selector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(selector)
WORKFLOW = Path(__file__).parents[1] / "workflows/desktop-release.yml"


def release(tag, clients=selector.CLIENTS, **kwargs):
    names = set().union(*(selector.required_assets(tag)[client] for client in clients))
    return {"tag_name": tag, "draft": False, "prerelease": False,
            "assets": [{"name": name, "size": 1} for name in names], **kwargs}


class ClientReleaseTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "requires a POSIX executable")
    def test_tauri_install_on_clean_mac_runner(self):
        installer = WORKFLOW.parents[1] / "scripts/install-tauri.sh"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            archive = root / "cli.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("cargo-tauri", '#!/bin/sh\necho "tauri-cli $TAURI_CLI_VERSION"\n')
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            script = re.sub(r"digest=[0-9a-f]{64}", f"digest={digest}", installer.read_text())
            version = re.search(r'TAURI_CLI_VERSION: "([^"]+)"', WORKFLOW.read_text())[1]
            env = os.environ | {"HOME": str(root), "GITHUB_PATH": str(root / "paths"),
                                "TAURI_CLI_VERSION": version, "RUST_VERSION": "fixture", "TEST_PYTHON": sys.executable}
            env.pop("CARGO_HOME", None)
            stubs = """
                python() { "$TEST_PYTHON" "$@"; }
                rustc() { echo 'host: aarch64-apple-darwin'; }
                curl() { cp "$HOME/cli.zip" "${!#}"; }
                cargo() { cargo-tauri --version; }
            """
            subprocess.run(["bash", "-c", stubs + script], env=env, check=True)
            path = (root / "paths").read_text().strip()
            self.assertTrue(os.access(Path(path) / "cargo-tauri", os.X_OK))

    def test_desktop_manifest_requires_all_platforms(self):
        block = WORKFLOW.read_text().split("      - name: Create signed desktop update manifest\n")[1]
        script = textwrap.dedent(block.split("        run: |\n")[1].split("      - name:")[0])
        script = script.split("python3 - <<'PY'\n")[1].rsplit("\nPY", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / "release-assets"
            assets.mkdir()
            for name in selector.required_assets("v1.2.3")["desktop"] - {"latest.json"}:
                (assets / name).write_text("fixture")
            env = os.environ | {"GITHUB_REF_NAME": "v1.2.3", "version": "1.2.3", "REPOSITORY": "owner/repo"}
            result = subprocess.run([sys.executable, "-c", script], cwd=directory, env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads((assets / "latest.json").read_text())
            self.assertEqual(manifest["version"], "1.2.3")
            self.assertEqual(set(manifest["platforms"]), {
                "windows-x86_64", "linux-x86_64", "darwin-aarch64", "darwin-x86_64"})
            (assets / "Kaede-Chat-v1.2.3-macos-arm64.app.tar.gz.sig").unlink()
            result = subprocess.run([sys.executable, "-c", script], cwd=directory, env=env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)

    @unittest.skipIf(os.name == "nt", "macOS packaging uses POSIX shell")
    def test_macos_packaging_retry_preserves_failures(self):
        block = WORKFLOW.read_text().split("      - name: Build, sign, and notarize macOS packages\n")[1]
        script = textwrap.dedent(block.split("        run: |\n")[1].split("      - name:")[0])
        script = "set -euo pipefail\n" + script[script.index('dmg_log="$(mktemp)"'):]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cargo").write_text("""#!/bin/bash
count=$(cat "$TEST_ROOT/count")
count=$((count + 1))
echo "$count" > "$TEST_ROOT/count"
if (( count <= TEST_FAILURES )); then
  echo "$TEST_MESSAGE" >&2
  exit 7
fi
""")
            (root / "sleep").write_text("#!/bin/bash\nexit 0\n")
            for name in ("cargo", "sleep"):
                (root / name).chmod(0o755)
            for failures, message, expected_attempts, expected_status in (
                (0, "", 1, 0),
                (1, "error running bundle_dmg.sh", 2, 0),
                (9, "error running bundle_dmg.sh", 3, 7),
                (1, "A timestamp was expected but was not found.", 2, 0),
                (9, "A timestamp was expected but was not found.", 3, 7),
                (1, "A required agreement is missing or has expired", 1, 7),
                (1, "code signing failed", 1, 7),
                (1, "compilation failed", 1, 7),
            ):
                with self.subTest(message=message, failures=failures):
                    (root / "count").write_text("0")
                    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                        env=os.environ | {"PATH": f"{root}:{os.environ['PATH']}",
                            "TEST_ROOT": str(root), "TEST_FAILURES": str(failures),
                            "TEST_MESSAGE": message, "RUST_VERSION": "test",
                            "MAC_TARGET": "test-apple-darwin",
                            "APPLE_API_KEY_PATH": str(root / "key.p8"),
                            "GITHUB_WORKSPACE": str(WORKFLOW.parents[2])})
                    self.assertEqual(result.returncode, expected_status, result.stderr)
                    self.assertEqual(int((root / "count").read_text()), expected_attempts)

    def test_paths(self):
        cases = {
            "frontend/src/routes/+page.svelte": {"desktop"},
            "desktop/tauri/src-tauri/src/main.rs": {"desktop"},
            "desktop/crates/kaede-voice/src/lib.rs": {"desktop"},
            "mobile/lib/main.dart": {"android", "ios"},
            "mobile/pubspec.lock": {"android", "ios"},
            "mobile/tool/build_e2ee_native.sh": {"android", "ios"},
            "docs/av1-e2ee/webrtc-build.patch": {"android", "ios"},
            "desktop/patches/livekit-hardware-codecs.patch": {"desktop"},
            "mobile/android/app/build.gradle.kts": {"android"},
            "mobile/ios/Podfile.lock": {"ios"},
            "desktop/crates/kaede-e2ee/src/lib.rs": set(selector.CLIENTS),
            "desktop/crates/kaede-e2ee-ffi/src/lib.rs": set(selector.CLIENTS),
            "desktop/Cargo.lock": set(selector.CLIENTS),
            "desktop/Cargo.toml": set(selector.CLIENTS),
            "desktop/rust-toolchain.toml": set(selector.CLIENTS),
            ".github/actions/desktop-input/action.yml": {"desktop"},
            ".github/workflows/desktop-release.yml": set(selector.CLIENTS),
            ".github/scripts/select-client-releases.py": set(selector.CLIENTS),
            "desktop/docs/releasing.md": set(),
            "mobile/README.md": set(),
            "desktop/legacy-slint/crates/kaede-desktop/src/main.rs": set(),
            "backend/app/main.py": set(),
            "deploy/kubernetes/stack.py": set(),
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(selector.affected_clients(path), expected)

    def test_published_baselines_and_git_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE)

            def commit(path, text, tag):
                file = root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text)
                git("add", ".")
                git("commit", "-qm", tag)
                git("tag", tag)

            git("init", "-q")
            git("config", "user.email", "release-test@example.invalid")
            git("config", "user.name", "Release Test")
            commit("mobile/lib/main.dart", "initial", "v1.0.0")
            changed, _ = selector.select_releases(root, [], "v1.0.0")
            self.assertTrue(all(changed.values()))

            self.assertEqual(selector.branch_clients(root, ""), set(selector.CLIENTS))
            commit("frontend/app.js", "desktop change", "desktop-v1.1.0")
            self.assertEqual(selector.branch_clients(root, "v1.0.0"), {"desktop"})
            history = [release("v1.0.0"), release("desktop-v1.1.0", ["desktop"])]
            commit("mobile/lib/main.dart", "mobile change", "v1.2.0")
            # Drafts, prereleases, and the current release never advance baselines.
            history += [release("v1.2.0"), release("v1.2.0", draft=True)]
            changed, bases = selector.select_releases(root, history, "v1.2.0")
            self.assertEqual(changed, {"desktop": False, "android": True, "ios": True})
            self.assertEqual(bases, {"desktop": "desktop-v1.1.0", "android": "v1.0.0", "ios": "v1.0.0"})

            # A skipped iOS build keeps its older baseline even after Android ships.
            history = history[:2] + [release("v1.2.0", ["android"])]
            commit("docs/readme.md", "docs", "v1.3.0")
            changed, _ = selector.select_releases(root, history, "v1.3.0")
            self.assertEqual(changed, {"desktop": False, "android": False, "ios": True})
            history[-1] = release("v1.2.0", ["android", "ios"])
            changed, _ = selector.select_releases(root, history, "v1.3.0")
            self.assertFalse(any(changed.values()))

            # Renaming shipping code into an ignored directory still rebuilds it.
            git("mv", "mobile/lib/main.dart", "docs/old.dart")
            git("commit", "-qm", "remove mobile source")
            changed, _ = selector.select_releases(root, history, "v1.3.0")
            self.assertEqual(changed, {"desktop": False, "android": True, "ios": True})

            self.assertEqual(selector.branch_clients(root, "v1.3.0"), {"android", "ios"})
            commit("backend/app/main.py", "backend", "backend-only")
            commit(".github/scripts/check.py", "ci", "ci-only")
            commit(".github/workflows/ci.yml", "workflow", "workflow-only")
            self.assertEqual(selector.branch_clients(root, "HEAD~3"), set())
            commit("mobile/android/build.gradle", "android", "android-only")
            self.assertEqual(selector.branch_clients(root, "backend-only"), {"android"})
            commit("desktop/Cargo.lock", "shared", "shared")
            self.assertEqual(selector.branch_clients(root, "HEAD~1"), set(selector.CLIENTS))

            # A published release on a different branch is not a valid baseline.
            git("checkout", "-qb", "other", "v1.0.0")
            commit("other.txt", "branch", "v1.2.5")
            git("checkout", "-q", "-")
            history += [release("v1.2.5")]
            _, bases = selector.select_releases(root, history, "v1.3.0")
            self.assertNotIn("v1.2.5", bases.values())

    def test_unpublished_and_incomplete_builds_do_not_advance_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "--allow-empty", "-qm", "initial"], cwd=root, check=True)
            subprocess.run(["git", "tag", "v1.0.0"], cwd=root, check=True)
            for item in (release("v1.0.0", draft=True), release("v1.0.0", prerelease=True),
                         release("sdk-v1.0.0"), release("v1.0.0", clients=[])):
                with self.subTest(release=item):
                    changed, _ = selector.select_releases(root, [item], "v1.1.0")
                    self.assertTrue(all(changed.values()))
            for suffix in ("arm64.dmg", "linux-x86_64.rpm"):
                item = release("v1.0.0")
                next(asset for asset in item["assets"] if asset["name"].endswith(suffix))["size"] = 0
                changed, _ = selector.select_releases(root, [item], "v1.1.0")
                self.assertEqual(changed, {"desktop": True, "android": False, "ios": False})

    def test_publish_requires_exactly_the_selected_builds(self):
        expression = WORKFLOW.read_text().split("  publish:\n")[1].split("    if: >-\n")[1].split("    runs-on:")[0]
        jobs = {"desktop-linux": "desktop", "desktop-rpm": "desktop", "desktop-windows": "desktop", "desktop-macos": "desktop",
                "android": "android", "ios": "ios"}
        for flags in itertools.product((False, True), repeat=4):
            desktop, android, ios, ios_enabled = flags
            selected = {"desktop": desktop, "android": android, "ios": ios and ios_enabled}
            values = {"needs.preflight.result": "success", "needs.ci.result": "success",
                      "needs.preflight.outputs.desktop": str(desktop).lower(),
                      "needs.preflight.outputs.android": str(android).lower(),
                      "needs.preflight.outputs.ios": str(ios).lower(),
                      "vars.IOS_RELEASE_ENABLED": str(ios_enabled).lower()}
            values.update({f"needs.{job}.result": "success" if selected[client] else "skipped"
                           for job, client in jobs.items()})

            def evaluate(overrides=None, cancelled=False):
                context = values | (overrides or {})
                source = re.sub(r"(?:needs|vars)\.[\w.-]+", lambda m: repr(context[m[0]]), expression)
                source = source.replace("!cancelled()", repr(not cancelled)).replace("&&", "and").replace("||", "or")
                return eval(" ".join(source.split()), {"__builtins__": {}}, {})

            with self.subTest(flags=flags):
                self.assertEqual(evaluate(), any(selected.values()))
                self.assertFalse(evaluate(cancelled=True))
                for job in ("preflight", "ci", *jobs):
                    for status in ("failure", "cancelled"):
                        self.assertFalse(evaluate({f"needs.{job}.result": status}))
                for job, client in jobs.items():
                    wrong = "skipped" if selected[client] else "success"
                    self.assertFalse(evaluate({f"needs.{job}.result": wrong}))


if __name__ == "__main__":
    unittest.main()
