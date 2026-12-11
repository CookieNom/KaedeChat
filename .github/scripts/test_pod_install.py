import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest


@unittest.skipIf(os.name == 'nt', 'CocoaPods runs on macOS; shell fixtures need POSIX')
class PodInstallTest(unittest.TestCase):
    def run_install(self, failures, message, *, command=None):
        script = Path(__file__).resolve().parents[2] / 'mobile/tool/install_pods.sh'
        if command:
            script = script.parents[2] / '.github/scripts/retry-network.sh'
        direct = command is not None
        command, *arguments = command or ['pod']
        expected = ' '.join(arguments) if direct else 'install --deployment --project-directory=ios'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'count').write_text('0')
            (root / command).write_text('''#!/bin/bash
set -eu
[[ "$*" == "$TEST_ARGUMENTS" ]]
count=$(cat "$TEST_ROOT/count")
count=$((count + 1))
echo "$count" > "$TEST_ROOT/count"
if (( count <= TEST_FAILURES )); then
  echo "$TEST_MESSAGE" >&2
  exit 7
fi
''')
            (root / 'sleep').write_text('#!/bin/bash\necho "$1" >> "$TEST_ROOT/sleeps"\nexit 0\n')
            for name in (command, 'sleep'):
                (root / name).chmod(0o755)
            result = subprocess.run(
                ['bash', str(script), *([command, *arguments] if direct else [])],
                capture_output=True, text=True,
                env={**os.environ, 'PATH': f'{root}:{os.environ["PATH"]}',
                     'TEST_ROOT': str(root), 'TEST_FAILURES': str(failures),
                     'TEST_MESSAGE': message, 'TEST_ARGUMENTS': expected},
            )
            return result, int((root / 'count').read_text())

    def test_network_failure_recovers(self):
        result, attempts = self.run_install(1, 'fatal: Could not resolve host: github.com')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(attempts, 2)

    def test_network_retries_are_bounded(self):
        result, attempts = self.run_install(10, 'Connection reset by peer')
        self.assertEqual(result.returncode, 7)
        self.assertEqual(attempts, 5)

    def test_lockfile_errors_fail_immediately(self):
        result, attempts = self.run_install(10, 'There were changes to the lockfile in deployment mode')
        self.assertEqual(result.returncode, 7)
        self.assertEqual(attempts, 1)

    def test_success_needs_no_retry(self):
        result, attempts = self.run_install(0, '')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(attempts, 1)

    def test_rust_download_dns_failure_recovers(self):
        result, attempts = self.run_install(
            1, 'dns error: failed to lookup address information: nodename nor servname provided',
            command=['rustup', 'toolchain', 'install', '1.97.1', '--profile', 'minimal'],
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(attempts, 2)

    def test_rust_download_failure_exhausts_retries(self):
        result, attempts = self.run_install(10, 'dns error: failed to lookup address information', command=['rustup', 'toolchain', 'install', '1.97.1', '--profile', 'minimal'])
        self.assertEqual(result.returncode, 7)
        self.assertEqual(attempts, 5)

    def test_rust_integrity_errors_are_not_retried(self):
        result, attempts = self.run_install(10, 'checksum failed for downloaded file', command=['rustup', 'toolchain', 'install', '1.97.1', '--profile', 'minimal'])
        self.assertEqual(result.returncode, 7)
        self.assertEqual(attempts, 1)

    def test_native_build_download_retries_without_retrying_compiler_errors(self):
        for failures, message, attempts, status in (
            (1, "Failed to send HTTP request to download WebRTC\n"
             "failed to lookup address information: nodename nor servname provided, or not known", 2, 0),
            (10, "failed to lookup address information", 5, 7),
            (10, "error[E0308]: mismatched types", 1, 7),
        ):
            with self.subTest(message=message):
                result, actual = self.run_install(
                    failures, message,
                    command=['cargo', '+1.97.1', 'build', '--release', '--locked'],
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(actual, attempts)

    def test_docker_registry_failure_recovers_without_retrying_build_errors(self):
        for failures, message, attempts, status in (
            (1, "failed to copy: httpReadSeeker: failed open: unexpected status code "
             "https://registry-1.docker.io/v2/docker/dockerfile/manifests/sha256:abc: "
             "502 Bad Gateway", 2, 0),
            (1, "failed to copy: httpReadSeeker: failed open: unexpected status code "
             "https://ghcr.io/v2/astral-sh/uv/manifests/sha256:abc: "
             "429 Too Many Requests - Server message: toomanyrequests: "
             "retry-after: 173.926µs, allowed: 44000/minute", 2, 0),
            (10, "unexpected status code https://ghcr.io/v2/astral-sh/uv/manifests/sha256:abc: "
             "429 Too Many Requests", 5, 7),
            (1, "curl: (22) The requested URL returned error: 429", 2, 0),
            (10, "unexpected status code https://ghcr.io/v2/astral-sh/uv: 401 Unauthorized", 1, 7),
            (10, "unexpected status code https://ghcr.io/v2/astral-sh/uv: 403 Forbidden", 1, 7),
            (10, "Dockerfile: unknown instruction: RUNN", 1, 7),
        ):
            with self.subTest(message=message):
                result, actual = self.run_install(
                    failures, message,
                    command=['docker', 'build', '--target', 'development', '.'],
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(actual, attempts)

    def test_gradle_rate_limit_retries_with_exponential_backoff(self):
        rate_limit = (
            "Could not GET 'https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/"
            "kotlin-stdlib/2.0.21/kotlin-stdlib-2.0.21.pom'. "
            "Received status code 429 from server: Too Many Requests"
        )
        result, attempts = self.run_install(
            2, rate_limit, command=['flutter', 'build', 'apk', '--debug'],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(attempts, 3)

        result, attempts = self.run_install(
            10, rate_limit, command=['flutter', 'build', 'apk', '--debug'],
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(attempts, 5)
        self.assertIn('retrying in 15 seconds (1/5)', result.stderr)
        self.assertIn('retrying in 30 seconds (2/5)', result.stderr)
        self.assertIn('retrying in 60 seconds (3/5)', result.stderr)
        self.assertIn('retrying in 120 seconds (4/5)', result.stderr)

        result, attempts = self.run_install(
            10, 'Error: Compilation failed.', command=['flutter', 'build', 'apk', '--debug'],
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(attempts, 1)
