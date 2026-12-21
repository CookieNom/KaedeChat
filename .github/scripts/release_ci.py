"""Only reuse a completed main push of this workflow at the tagged commit."""

import json
import os
import subprocess


def eligible(run, repo, sha):
    return (
        run.get("event") == "push"
        and run.get("path") == ".github/workflows/ci.yml"
        and run.get("head_branch") == "main"
        and run.get("head_sha") == sha
        and run.get("head_repository", {}).get("full_name") == repo
        and run.get("repository", {}).get("full_name") == repo
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    )


def find_main(repo, sha):
    url = (f"repos/{repo}/actions/workflows/ci.yml/runs"
           f"?event=push&branch=main&head_sha={sha}&per_page=1")
    try:
        response = subprocess.check_output(["gh", "api", url], timeout=30)
        runs = json.loads(response)["workflow_runs"]
        if runs and eligible(runs[0], repo, sha):
            return int(runs[0]["id"])
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        print("Could not confirm a matching main run.")
    return None


if __name__ == "__main__":
    run = find_main(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"])
    if run:
        print(f"Reusing main checks from run {run}. Tag checks and native artifacts still run.")
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("reuse=true", file=output)
    else:
        print("Running full release CI.")
