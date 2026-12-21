import unittest
from unittest.mock import patch

import desktop_input


class DesktopInputTests(unittest.TestCase):
    def test_only_trusted_matching_digest_can_be_restored(self):
        repo = "owner/project"
        run = dict(id=2, path=".github/workflows/desktop-inputs.yml", head_branch="main",
                   head_repository={"full_name": repo}, event="push", conclusion="success")
        key = "a" * 64
        digest = "b" * 64
        record = dict(name=f"input-{key}-{digest}", expired=False)
        runs = [run | {"id": 1, "event": "pull_request"}, run | {"head_branch": "other"},
                run | {"head_repository": {"full_name": "another/project"}}, run]
        records = [record | {"expired": True}, record | {"name": f"input-{key}-invalid"},
                   record | {"name": f"input-other-{digest}"}]
        for valid in (False, True):
            with patch.object(desktop_input, "api", side_effect=[
                {"workflow_runs": runs}, {"artifacts": records + ([record] if valid else [])}
            ]) as api:
                self.assertEqual(desktop_input.lookup(key, repo), "sha256:" + digest if valid else None)
                api.assert_called_with("runs/2/artifacts")

    def test_runner_and_compiler_changes_invalidate_decoders(self):
        with patch.dict("os.environ", RUST_VERSION="1", ImageOS="macos", ImageVersion="1"), \
                patch("subprocess.check_output", side_effect=lambda args, **kw: "Xcode 26" if kw.get("text") else b"tree"):
            def key():
                return desktop_input.fingerprint("decoder", "x86_64-apple-darwin")

            original = key()
            for change in ({"ImageVersion": "2"}, {"RUST_VERSION": "2"}):
                with patch.dict("os.environ", change):
                    self.assertNotEqual(original, key())
            self.assertNotEqual(original, desktop_input.fingerprint("decoder", "aarch64-apple-darwin"))
