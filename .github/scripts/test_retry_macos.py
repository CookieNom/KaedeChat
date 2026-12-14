import unittest
from unittest.mock import patch

import retry_macos


class RetryMacTests(unittest.TestCase):
    def setUp(self):
        self.run_info = {"id": 42, "name": "Client release", "run_attempt": 2, "conclusion": "failure"}
        self.job = {"id": 7, "name": "desktop", "conclusion": "cancelled",
                    "runner_id": 0, "steps": [], "labels": ["macos-26"]}
        self.annotations = [{"message": "The job was not acquired by Runner of type hosted "
                                        "even after multiple attempts"}]

    def execute(self, jobs, current=None):
        page = {"jobs": jobs, "total_count": len(jobs)}
        with (patch.dict("os.environ", GITHUB_REPOSITORY="owner/repo"),
              patch.object(retry_macos, "api", side_effect=[
                  page, self.annotations, current or self.run_info, {"workflow_runs": [{"id": 43}]}]),
              patch("time.sleep") as sleep,
              patch("subprocess.run") as post):
            retry_macos.retry(self.run_info)
        return sleep, post

    def test_retries_after_cooldown_with_skipped_dependents(self):
        sleep, post = self.execute([{"conclusion": "success"}, self.job, {"conclusion": "skipped"}])
        sleep.assert_called_once_with(120)
        post.assert_called_once_with([
            "gh", "api", "--method", "POST", "repos/owner/repo/actions/runs/42/rerun-failed-jobs"
        ], check=True)

    def test_skips_build_failures_and_manual_cancellations(self):
        failed = self.job | {"conclusion": "failure", "runner_id": 123}
        self.execute([self.job, failed])[1].assert_not_called()
        self.annotations = [{"message": "The operation was canceled."}]
        self.execute([self.job])[1].assert_not_called()

    def test_respects_manual_rerun_and_attempt_limit(self):
        self.execute([self.job], self.run_info | {"run_attempt": 3})[1].assert_not_called()
        self.run_info["run_attempt"] = 5
        self.execute([self.job])[1].assert_not_called()

    def test_does_not_displace_newer_ci(self):
        self.run_info.update(name="CI", head_branch="main", event="push", workflow_id=12)
        self.execute([self.job])[1].assert_not_called()
