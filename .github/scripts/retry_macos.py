"""Retry a workflow only when every unsuccessful job missed a hosted Mac."""

import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlencode


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", path]))


def retry(run):
    attempt = run["run_attempt"]
    if run["conclusion"] != "failure" or attempt >= 5:
        return

    repo = f"repos/{os.environ['GITHUB_REPOSITORY']}"
    url = f"{repo}/actions/runs/{run['id']}"
    page = api(f"{url}/attempts/{attempt}/jobs?per_page=100")
    jobs = page["jobs"]
    if len(jobs) != page["total_count"]:
        return  # Never retry if we haven't checked the entire run.

    missed = []
    for job in jobs:
        if job["conclusion"] in ("success", "skipped", "neutral"):
            continue
        if (job["conclusion"] not in ("cancelled", "failure") or job["runner_id"]
                or job["steps"] or not any(label.startswith(("macos-", "xcode-"))
                                            for label in job["labels"])):
            return
        annotations = api(f"{repo}/check-runs/{job['id']}/annotations")
        if not any("The job was not acquired by Runner of type hosted" in item["message"]
                   for item in annotations):
            return
        missed.append(job["name"])

    if not missed:
        return
    print(f"Waiting two minutes after runner allocation failed for {missed}", flush=True)
    time.sleep(120)
    current = api(url)
    if current["run_attempt"] != attempt or current["conclusion"] != "failure":
        return
    # CI cancels in-progress runs on the same ref. Don't displace newer work.
    if run["name"] == "CI":
        query = urlencode({"branch": run["head_branch"], "event": run["event"], "per_page": 1})
        latest = api(f"{repo}/actions/workflows/{run['workflow_id']}/runs?{query}")
        if [item["id"] for item in latest["workflow_runs"]] != [run["id"]]:
            return
    subprocess.run(["gh", "api", "--method", "POST", f"{url}/rerun-failed-jobs"], check=True)


if __name__ == "__main__":
    retry(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["workflow_run"])
