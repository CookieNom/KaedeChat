"""Check runner APT isolation without changing the host's package sources."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipIf(os.name == "nt", "Ubuntu setup requires bash")
class RunnerAptTests(unittest.TestCase):
    def test_removes_only_unused_feed_and_preserves_update_failure(self):
        script = Path(__file__).with_name("update-runner-apt.sh")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "commands"
            for command in ("rm", "apt-get"):
                stub = root / command
                stub.write_text(
                    '#!/bin/sh\n'
                    'printf "%s\\n" "$(basename "$0") $*" >> "$COMMAND_LOG"\n'
                    'if [ "$(basename "$0")" = apt-get ]; then exit "$APT_STATUS"; fi\n'
                )
                stub.chmod(0o755)
            for status in (0, 100):
                with self.subTest(status=status):
                    log.write_text("")
                    result = subprocess.run(
                        ["bash", str(script)], capture_output=True, text=True,
                        env=os.environ | {"PATH": f"{root}:{os.environ['PATH']}",
                                          "COMMAND_LOG": str(log), "APT_STATUS": str(status)},
                    )
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual(log.read_text().splitlines(), [
                        "rm -f /etc/apt/sources.list.d/microsoft-prod.list "
                        "/etc/apt/sources.list.d/microsoft-prod.sources",
                        "apt-get update",
                    ])

    def test_only_download_timeout_switches_mirror(self):
        source = Path(__file__).with_name("update-runner-apt.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "runner.sh"
            script.write_text(source.replace("/etc/apt/", f"{root}/"))
            sources = root / "sources.list.d"
            sources.mkdir()
            ubuntu = sources / "ubuntu.sources"
            original = ("URIs: http://azure.archive.ubuntu.com/ubuntu/\n"
                        "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n")
            log = root / "commands"
            for tool in ("timeout", "apt-get"):
                stub = root / tool
                stub.write_text(
                    '#!/bin/sh\n'
                    'echo "$*" >> "$COMMAND_LOG"\n'
                    'if [ "$1" = 120s ]; then exit "$DOWNLOAD_STATUS"; fi\n'
                )
                stub.chmod(0o755)
            for status in (0, 100, 124):
                with self.subTest(status=status):
                    log.write_text("")
                    ubuntu.write_text(original)
                    result = subprocess.run(
                        ["bash", str(script), "libvips42", "ffmpeg"],
                        env=os.environ | {"PATH": f"{root}:{os.environ['PATH']}",
                                          "COMMAND_LOG": str(log), "DOWNLOAD_STATUS": str(status)},
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 100 if status == 100 else 0, result.stderr)
                    commands = log.read_text().splitlines()
                    self.assertIn("--download-only libvips42 ffmpeg", commands[1])
                    self.assertEqual(commands.count("update"), 2 if status == 124 else 1)
                    self.assertEqual(ubuntu.read_text(), original.replace("http://azure.", "https://")
                                     if status == 124 else original)
                    installs = [cmd for cmd in commands if cmd.startswith("install ")]
                    self.assertEqual(len(installs), 0 if status == 100 else 1)
                    if installs:
                        self.assertEqual("--no-download" in installs[0], status == 0)
