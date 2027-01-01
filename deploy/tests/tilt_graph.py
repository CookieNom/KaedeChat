"""Evaluate the real Tilt graph against inert local targets, without deploying."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / ".kaede-tools/bin"


def check(work, pair, cnpg):
    flags = [f"--federation={str(pair).lower()}", f"--cnpg={str(cnpg).lower()}"]
    env = ROOT / "deploy/.env.schema" if not pair and not cnpg else work / "missing.env"
    flags.append("--env-file=" + str(env))
    meta = json.loads(
        subprocess.check_output([TOOLS / "kaedectl", "dev", "metadata", *flags])
    )
    context = meta["context"]
    kube = work / "fake.json"
    kube.write_text(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "current-context": context,
                "clusters": [
                    {"name": context, "cluster": {"server": "https://127.0.0.1:1"}}
                ],
                "contexts": [
                    {
                        "name": context,
                        "context": {"cluster": context, "user": "fixture"},
                    }
                ],
                "users": [{"name": "fixture", "user": {}}],
            }
        )
    )
    kube.chmod(0o600)
    result = subprocess.check_output(
        [TOOLS / "tilt", "alpha", "tiltfile-result", "--", *flags],
        cwd=ROOT,
        env=dict(
            os.environ,
            KUBECONFIG=str(kube),
            DOCKER_HOST=f"unix://{work}/missing.sock",
            TILT_DISABLE_ANALYTICS="1",
            TILT_CONFIG_DIR=str(work / "tilt"),
        ),
    )
    manifests = {m["Name"]: m for m in json.loads(result)["Manifests"]}
    for namespace in meta["namespaces"]:
        if not pair and not cnpg:
            scanner = manifests["clamav-" + namespace]["ImageTargets"][0]
            assert "--service=clamav" in scanner["BuildDetails"]["args"]
        else:
            assert "clamav-" + namespace not in manifests
        database = ("kaede-pg-" if cnpg else "postgres-") + namespace
        assert manifests[database]["DeployTarget"]["PodReadinessMode"] == "wait"
        assert database in manifests["migrate-" + namespace]["ResourceDependencies"]
        for role, path in [("api", "backend/app"), ("frontend", "frontend/src")]:
            image = manifests[role + "-" + namespace]["ImageTargets"][0]
            assert "build-image" in image["BuildDetails"]["args"]
            assert path in {
                sync["localPath"] for sync in image["LiveUpdateSpec"]["syncs"]
            }
            assert image["LiveUpdateSpec"]["stopPaths"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        for federation in (False, True):
            for managed in (False, True):
                check(Path(tmp), federation, managed)
