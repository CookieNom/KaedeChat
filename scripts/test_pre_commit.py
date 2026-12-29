"""Exercise the hook in disposable repositories without installing CI toolchains."""

from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch


HOOK = Path(__file__).resolve().parents[1] / ".githooks/pre-commit"


class PreCommitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ, {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        # CIFIX may run this suite inside a commit with its own index.
        for name in self.git("rev-parse", "--local-env-vars").decode().splitlines():
            os.environ.pop(name, None)
        os.environ.pop("SKIP_CIFIX", None)
        # Never launch a developer's real Codex during fixture commits.
        self.write("bin/codex", "#!/bin/sh\nexit 1\n", executable=True)
        self.write("bin/uv", "#!/bin/sh\nexit 0\n", executable=True)
        self.git("init", "-q")
        # Disposable repos need no background writers racing TemporaryDirectory cleanup.
        self.git("config", "maintenance.auto", "false")
        self.git("config", "gc.auto", "0")
        self.git("config", "core.hooksPath", ".githooks")
        self.write(".githooks/pre-commit", HOOK.read_text(), executable=True)
        self.git("add", ".githooks")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root)

    def write(self, name, text, executable=False):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if executable:
            path.chmod(0o755)

    def commit(self):
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "test",
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
        )

    def install_codex(self, action, enabled=True):
        self.write(
            "bin/codex",
            """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import subprocess
import sys

if sys.argv[1] == "app-server":
    Path("probed").touch()
    init = json.loads(input())
    assert init["method"] == "initialize"
    print(json.dumps({"id": init["id"], "result": {}}), flush=True)
    assert json.loads(input())["method"] == "initialized"
    query = json.loads(input())
    assert query["method"] == "skills/list"
    assert query["params"]["cwds"] == [os.getcwd()]
    print(json.dumps({"method": "notification"}))
    skills = [{"name": "other", "enabled": True}, {"name": "cifix", "enabled": %r}]
    data = [{"cwd": os.getcwd(), "skills": skills}]
    print(json.dumps({"id": query["id"], "result": {"data": data}}), flush=True)
    sys.exit()
assert sys.argv[1:3] == ["exec", "--ephemeral"]
assert "$cifix" in sys.argv[-1] and "pre-commit" in sys.argv[-1]
assert os.environ["SKIP_CIFIX"] == "1"
report = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
%s
tree = subprocess.check_output(["git", "write-tree"], text=True)
report.write_text("CIFIX_PASS " + tree)
"""
            % (enabled, action),
            executable=True,
        )

    def test_cifix_repairs_are_checked_and_included_in_original_commit(self):
        self.install_codex("""
subprocess.run(["git", "hook", "run", "pre-commit"], check=True)
Path("backend/fixed.py").write_text("fixed")
subprocess.run(["git", "add", "backend/fixed.py"], check=True)
""")
        self.write("README.md", "staged")
        self.git("add", "README.md")
        self.write("README.md", "local")
        self.write(
            "backend/.venv/bin/ruff",
            '#!/bin/sh\necho "checking $(cat fixed.py)"\n',
            executable=True,
        )
        result = self.commit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("checking fixed", result.stderr)
        self.assertEqual(self.git("show", "HEAD:backend/fixed.py"), b"fixed")
        self.assertEqual(self.git("show", "HEAD:README.md"), b"staged")
        self.assertEqual((self.root / "README.md").read_text(), "local")

    def test_cifix_requires_success_for_current_index(self):
        for action in (
            "sys.exit(1)",
            'report.write_text("CIFIX_FAIL"); sys.exit()',
            'report.write_text("CIFIX_PASS stale"); sys.exit()',
        ):
            with self.subTest(action=action):
                self.install_codex(action)
                result = self.commit()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CIFIX did not", result.stderr)

    def test_disabled_cifix_skips_exec(self):
        self.install_codex("sys.exit(1)", enabled=False)
        result = self.commit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "probed").exists())

    def test_docs_need_no_component_tools(self):
        self.write("README.md", "Documentation only.\n")
        self.git("add", "README.md")
        result = self.commit()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_skip_cifix_still_blocks_on_missing_tool(self):
        self.install_codex("sys.exit(1)")
        os.environ["SKIP_CIFIX"] = "1"
        self.write("backend/example.py", "x = 1\n")
        self.git("add", "backend")
        result = self.commit()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "probed").exists())
        self.assertIn("uv sync --locked", result.stderr)

    def test_dart_format_checks_staged_files_and_retries_missing_packages(self):
        self.write(".github/scripts/check-release-inputs.py", "pass\n")
        self.write("mobile/.fvmrc", '{"flutter": "3.41.4"}')
        self.write("mobile/pubspec.yaml", "staged manifest")
        self.write("mobile/lib/main.dart", "BAD")
        self.git("add", ".github", "mobile")
        self.write("mobile/pubspec.yaml", "unstaged manifest")
        self.write(
            "mobile/.fvm/flutter_sdk/bin/flutter",
            """#!/usr/bin/env python3
from pathlib import Path
import sys
manifest = Path("pubspec.yaml").read_text()
assert manifest in ("staged manifest", "missing package", "unavailable")
if sys.argv[1:] == ["pub", "get", "--offline", "--enforce-lockfile"]:
    if manifest != "staged manifest":
        sys.exit(69)
else:
    assert sys.argv[1:] == ["pub", "get", "--enforce-lockfile"]
    assert manifest != "staged manifest"
    if manifest == "unavailable":
        sys.exit(69)
Path(".dart_tool").mkdir()
Path(".dart_tool/package_config.json").write_text("resolved staged dependencies")
""",
            executable=True,
        )
        self.write(
            "mobile/.fvm/flutter_sdk/bin/dart",
            """#!/usr/bin/env python3
from pathlib import Path
import sys
assert sys.argv[1:] == ["format", "--output=none", "--set-exit-if-changed", "lib", "test"]
assert Path(".dart_tool/package_config.json").read_text() == "resolved staged dependencies"
sys.exit(1 if Path("lib/main.dart").read_text() == "BAD" else 0)
""",
            executable=True,
        )
        # The working copy is fixed, but the bad staged Dart must still fail.
        self.write("mobile/lib/main.dart", "GOOD")
        result = self.commit()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--set-exit-if-changed", result.stderr)
        self.git("add", "mobile/lib/main.dart")
        result = self.commit()
        self.assertEqual(result.returncode, 0, result.stderr)

        for manifest, succeeds in (("missing package", True), ("unavailable", False)):
            with self.subTest(manifest=manifest):
                self.write("mobile/pubspec.yaml", manifest)
                self.git("add", "mobile/pubspec.yaml")
                result = self.commit()
                self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                self.assertIn("pub get --enforce-lockfile", result.stderr)

    def test_checks_index_and_preserves_partial_staging(self):
        # A fake Ruff makes failures deterministic and verifies both invocations.
        self.write(
            "backend/.venv/bin/ruff",
            """#!/usr/bin/env python3
from pathlib import Path
import sys
assert sys.argv[1:] in (["check", "."], ["format", "--check", "."])
sys.exit(1 if "BAD" in Path("file with spaces.py").read_text() else 0)
""",
            executable=True,
        )
        name = "backend/file with spaces.py"
        for staged, local, succeeds in (("BAD", "GOOD", False), ("GOOD", "BAD", True)):
            with self.subTest(staged=staged):
                self.write(name, staged)
                self.git("add", name)
                self.write(name, local)
                index_before = self.git("show", f":{name}")
                result = self.commit()
                self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                self.assertEqual((self.root / name).read_text(), local)
                self.assertEqual(self.git("show", f":{name}"), index_before)

    def test_audits_staged_dependencies_and_blocks_failures(self):
        self.write(".github/scripts/check-release-inputs.py", "pass\n")
        self.git("add", ".github")
        self.write("backend/.venv/bin/ruff", "#!/bin/sh\nexit 0\n", executable=True)
        (self.root / "frontend/node_modules").mkdir(parents=True)
        for component, tool, lockfile, arguments in (
            ("backend", "uv", "uv.lock", ["run", "--locked", "python", "-m", "scripts.audit_dependencies"]),
            ("frontend", "pnpm", "pnpm-lock.yaml", ["audit", "--audit-level=moderate"]),
        ):
            with self.subTest(component=component):
                self.write(
                    f"bin/{tool}",
                    f"""#!/usr/bin/env python3
from pathlib import Path
import sys
if sys.argv[1:] == ["lint"]:
    sys.exit(0)
assert sys.argv[1:] == {arguments!r}
status = Path({lockfile!r}).read_text()
print("audit checked staged dependencies: " + status)
sys.exit(int(status))
""",
                    executable=True,
                )
                name = f"{component}/{lockfile}"
                # Both vulnerabilities (1) and service errors (2) must block.
                for status in ("1", "2", "0"):
                    self.write(name, status)
                    self.git("add", name)
                    self.write(name, "unstaged dependencies")
                    result = self.commit()
                    self.assertEqual(result.returncode == 0, status == "0", result.stderr)
                    self.assertIn("audit checked staged dependencies: " + status, result.stderr)
                    self.assertEqual((self.root / name).read_text(), "unstaged dependencies")
                    self.assertEqual(self.git("show", f":{name}"), status.encode())


if __name__ == "__main__":
    unittest.main()
