import json
import subprocess
import unittest
from unittest.mock import patch

import release_ci


class ReleaseCITests(unittest.TestCase):
    def test_only_matching_main_push_can_replace_checks(self):
        repo = "owner/project"
        run = dict(event="push", path=".github/workflows/ci.yml", head_branch="main",
                   head_sha="abc", repository={"full_name": repo}, head_repository={"full_name": repo},
                   status="completed", conclusion="success")
        self.assertTrue(release_ci.eligible(run, repo, "abc"))
        response = json.dumps({"workflow_runs": [run | {"id": 42}]})
        for conclusions, count, expected in [
            (["success", "success"], 2, 42),
            (["success", "skipped"], 2, None),
            (["success"], 2, None),
        ]:
            jobs = [{"conclusion": value} for value in conclusions]
            result = json.dumps({"jobs": jobs, "total_count": count})
            with patch("subprocess.check_output", side_effect=[response, result]):
                self.assertEqual(release_ci.find_main(repo, "abc"), expected)
        for change in [dict(event="pull_request"), dict(event="workflow_dispatch"),
                       dict(head_branch="other"), dict(head_sha="def"), dict(path="other.yml"),
                       dict(head_repository={"full_name": "fork/project"}),
                       dict(status="in_progress"), dict(conclusion="cancelled"), dict(conclusion="failure")]:
            with self.subTest(change=change):
                self.assertFalse(release_ci.eligible(run | change, repo, "abc"))

    def test_timeout_runs_full_ci(self):
        with patch("subprocess.check_output", side_effect=subprocess.TimeoutExpired("gh", 30)):
            self.assertIsNone(release_ci.find_main("owner/project", "abc"))
