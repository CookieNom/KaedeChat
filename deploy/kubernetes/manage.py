#!/usr/bin/env python3
"""Kaede Kubernetes deployment commands. Every call selects a cluster explicitly."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import time
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from stack import ROOT, digest, read_env_file, render, resource
from migration_safety import manifest, online_revisions, sources
from validate_deploy_env import validate_file_permissions, validate_values


def run(command: list[str], *, data: str | None = None, capture: bool = False) -> str:
    result = subprocess.run(
        command,
        input=data,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        check=True,
    )
    return result.stdout or ""


def settings(path: Path) -> dict:
    if not path.is_file():
        raise ValueError(
            f"Missing {path}; run make setup to select the production cluster, namespace, and image repository"
        )
    cfg = json.loads(path.read_text())
    for key in (
        "kubeconfig",
        "context",
        "namespace",
        "cluster_uid",
        "image_repository",
    ):
        if not cfg.get(key):
            raise ValueError(f"{path}: {key} is required")
    if cfg["namespace"] in {"default", "kube-system", "kube-public", "kube-node-lease"}:
        raise ValueError("Use a dedicated namespace for Kaede")
    if cfg.get("image_transport", "local") not in {"local", "registry"}:
        raise ValueError("image_transport must be local or registry")
    if (
        not isinstance(cfg.get("image_repository"), str)
        or not cfg["image_repository"].strip()
    ):
        raise ValueError("image_repository must be a nonempty image prefix")
    return cfg


def kubectl(
    cfg: dict, *args: str, data: str | None = None, capture: bool = False
) -> str:
    return run(
        [
            "kubectl",
            "--kubeconfig",
            str(Path(cfg["kubeconfig"]).expanduser()),
            "--context",
            cfg["context"],
            "--namespace",
            cfg["namespace"],
            *args,
        ],
        data=data,
        capture=capture,
    )


def verify_cluster(cfg: dict) -> None:
    uid = kubectl(
        cfg,
        "get",
        "namespace",
        "kube-system",
        "-o",
        "jsonpath={.metadata.uid}",
        capture=True,
    )
    if uid != cfg["cluster_uid"]:
        raise ValueError(
            "Cluster identity differs from setup; refusing to deploy. Review the kubeconfig and rerun make setup"
        )


def apply(cfg: dict, items: list[dict], *, force_conflicts: bool = False) -> None:
    if items:
        kubectl(
            cfg,
            "apply",
            "--server-side",
            "--field-manager=kaede",
            *(["--force-conflicts"] if force_conflicts else []),
            "-f",
            "-",
            data=json.dumps({"apiVersion": "v1", "kind": "List", "items": items}),
        )


def wait_workload(cfg: dict, obj: dict) -> None:
    kubectl(
        cfg,
        "rollout",
        "status",
        f"{obj['kind'].lower()}/{obj['metadata']['name']}",
        f"--timeout={cfg.get('wait_seconds', 600)}s",
    )


def job(cfg: dict, obj: dict) -> None:
    name = obj["metadata"]["name"]
    kubectl(cfg, "delete", "job", name, "--ignore-not-found", "--wait=true")
    apply(cfg, [obj])
    try:
        deadline = time.monotonic() + int(cfg.get("wait_seconds", 600))
        while time.monotonic() < deadline:
            status = json.loads(
                kubectl(cfg, "get", "job", name, "-o", "json", capture=True)
            ).get("status", {})
            conditions = {
                c["type"] for c in status.get("conditions", []) if c["status"] == "True"
            }
            if "Complete" in conditions:
                return
            if "Failed" in conditions or "FailureTarget" in conditions:
                raise ValueError(f"Job {name} failed; inspect its logs before retrying")
            time.sleep(2)
        raise ValueError(f"Job {name} did not finish before the deployment timeout")
    finally:
        try:
            kubectl(cfg, "logs", f"job/{name}", "--all-containers=true", "--tail=100")
        except subprocess.CalledProcessError:
            print(f"Logs for {name} are not available yet", file=sys.stderr)


def schema_digest() -> str:
    h = hashlib.sha256()
    for path in sorted((ROOT / "backend/migrations").rglob("*.py")):
        h.update(str(path.relative_to(ROOT)).encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def build(cfg: dict, values: dict, revision: str) -> tuple[str, ...]:
    images = image_names(cfg, values, revision)
    for name, image in zip(("backend", "frontend", "clamav"), images):
        command = ["docker", "build", "--pull", "-t", image]
        context = ROOT / name
        if name == "clamav":
            context = ROOT / "deploy/clamav"
        else:
            command += ["--target", "runtime"]
        if name == "backend":
            version = revision
            if (ROOT / ".git").exists():
                version = run(
                    [
                        "git",
                        "-C",
                        str(ROOT),
                        "describe",
                        "--tags",
                        "--match",
                        "v[0-9]*",
                        "--always",
                        "--dirty",
                    ],
                    capture=True,
                ).strip()
            command += ["--build-arg", f"KAEDE_SOFTWARE_VERSION={version}"]
        run([*command, str(context)])
        if cfg.get("image_transport", "local") == "local":
            # Local imports are deliberately explicit; unattended updates require
            # the operator to provision permission for this import command.
            with tempfile.TemporaryDirectory(prefix="kaede-image-") as folder:
                archive = str(Path(folder) / "image.tar")
                run(["docker", "save", "-o", archive, image])
                with open(archive, "rb") as stream:
                    subprocess.run(
                        ["sudo", "-n", "/usr/local/sbin/kaede-import-image"],
                        stdin=stream,
                        check=True,
                    )
        else:
            run(["docker", "push", image])
    return images


def image_names(cfg: dict, values: dict, revision: str) -> tuple[str, ...]:
    repository = cfg["image_repository"].rstrip("/")
    apps = (f"{repository}/backend:{revision}", f"{repository}/frontend:{revision}")
    if values.get("KAEDE_MEDIA_SCAN_ENABLED", "true") != "true":
        return apps
    # ClamAV is a StatefulSet. Retagging it for every application revision
    # would require a maintenance deployment on every update.
    context = ROOT / "deploy/clamav"
    files = {
        str(path.relative_to(context)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(context.rglob("*")) if path.is_file()
    }
    return (*apps, f"{repository}/clamav:{digest(files)}")


def infrastructure_digest(objects: list[dict]) -> str:
    # Include credentials/config references, storage, ports, and all optional
    # infrastructure. Any change requires an explicit maintenance deployment.
    return digest(
        [
            o
            for o in objects
            if o["kind"] in {"StatefulSet", "PersistentVolumeClaim"}
            or o["kind"] == "Deployment"
            and o["metadata"]["name"]
            in {"livekit", "api-bridge", "caddy-bridge", "grafana-bridge", "loki"}
        ]
    )


def deployment(cfg: dict, values: dict, images: tuple[str, ...]) -> dict:
    result = render(
        values,
        cfg["namespace"],
        backend=images[0],
        frontend=images[1],
        clamav=images[2] if len(images) > 2 else "kaede-clamav:development",
        storage_class=cfg.get("storage_class", "local-path"),
        storage_size=cfg.get("storage_size", "20Gi"),
        edge_port=int(values.get("KAEDE_CADDY_HOST_PORT", "18081")),
        api_port=int(values.get("KAEDE_API_HOST_PORT", "18082")),
    )
    pull_secret = cfg.get("image_pull_secret")
    if pull_secret:
        for obj in result["items"]:
            if obj["kind"] in {"Deployment", "StatefulSet", "Job"}:
                obj["spec"]["template"]["spec"]["imagePullSecrets"] = [
                    {"name": pull_secret}
                ]
    return result


@contextmanager
def deployment_lease(cfg: dict, namespace: dict):
    # Only bootstrap a missing namespace. Never apply to an adopted namespace.
    if not kubectl(
        cfg,
        "get",
        "namespace",
        cfg["namespace"],
        "--ignore-not-found",
        "-o",
        "name",
        capture=True,
    ).strip():
        kubectl(cfg, "create", "-f", "-", data=json.dumps(namespace))
    kind = "lease.coordination.k8s.io"
    name = "kaede-deployment"
    current = kubectl(
        cfg, "get", kind, name, "--ignore-not-found", "-o", "json", capture=True
    )
    metadata = {"name": name, "namespace": cfg["namespace"]}
    verb = "create"
    if current.strip():
        lease = json.loads(current)
        previous = lease["metadata"]
        if (
            previous.get("annotations", {}).get("kaede.chat/legacy-idle") != "true"
            or lease["spec"].get("holderIdentity")
            or not previous.get("resourceVersion")
        ):
            raise ValueError("Deployment locked or managed by kaedectl")
        metadata["resourceVersion"] = previous["resourceVersion"]
        verb = "replace"

    # Go accepts only 90-second leases. Keep adoption fenced even during a
    # long migration or process crash. Both transitions use optimistic writes.
    spec = {
        "holderIdentity": "manage.py",
        "leaseDurationSeconds": 86400,
        "renewTime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    obj = {
        "apiVersion": "coordination.k8s.io/v1",
        "kind": "Lease",
        "metadata": metadata,
        "spec": spec,
    }
    held = json.loads(
        kubectl(cfg, verb, "-f", "-", "-o", "json", data=json.dumps(obj), capture=True)
    )
    metadata["resourceVersion"] = held["metadata"]["resourceVersion"]
    try:
        yield
    finally:
        verify_cluster(cfg)
        # kaedectl replaces the whole Lease on acquisition, dropping this
        # marker permanently, including after its own release.
        metadata["annotations"] = {"kaede.chat/legacy-idle": "true"}
        spec.update(holderIdentity="", leaseDurationSeconds=90)
        kubectl(cfg, "replace", "-f", "-", data=json.dumps(obj))


def rollout_apps(
    cfg: dict, apps: list[dict], *, restore: bool, maintenance: bool = False,
    development: bool = False,
) -> None:
    # The scheduler's Recreate strategy prevents overlapping schedulers.
    saved = json.loads(
        kubectl(
            cfg,
            "get",
            "deployments",
            "-l",
            "app.kubernetes.io/part-of=kaede",
            "-o",
            "json",
            capture=True,
        )
    )["items"]
    try:
        # Maintenance patches own replicas as Update operations, separately from
        # Apply even with the same manager name. Reclaim the desired app specs.
        # Upgrade consumers before producers enqueue work with a new payload.
        # Public pages must be ready before the edge routes to them.
        # Frontend goes last so new controls reach users after the API is ready.
        order = {
            "worker": 0,
            "api": 1,
            "gateway": 2,
            "public": 2,
            "scheduler": 3,
            "frontend": 5,
        }
        # Local pods can acquire their Snowflake IDs concurrently after the
        # migration gate. Each overlapping rollout otherwise adds a minute.
        if development:
            apply(cfg, apps)
        for obj in sorted(apps, key=lambda o: order.get(o["metadata"]["name"], 4)):
            if not development:
                apply(cfg, [obj], force_conflicts=maintenance)
            wait_workload(cfg, obj)
    except subprocess.CalledProcessError:
        if restore and not maintenance:
            print(
                "Rollout failed; restoring the previous application specifications",
                file=sys.stderr,
            )
            for obj in saved:
                obj.pop("status", None)
                obj["metadata"] = {
                    k: obj["metadata"][k] for k in ("name", "namespace", "labels")
                }
            apply(cfg, saved)
            for obj in saved:
                wait_workload(cfg, obj)
        raise


def deploy(
    cfg: dict, values: dict, revision: str, images: tuple[str, ...], maintenance: bool
) -> None:
    verify_cluster(cfg)
    objects = deployment(cfg, values, images)["items"]
    with deployment_lease(cfg, objects[0]):
        deploy_locked(cfg, values, revision, images, maintenance, objects)


def deploy_locked(cfg, values, revision, images, maintenance, objects):
    current = json.loads(
        kubectl(
            cfg,
            "get",
            "configmap",
            "kaede-release",
            "--ignore-not-found",
            "-o",
            "json",
            capture=True,
        )
        or "{}"
    )
    previous = current.get("data", {})
    if "inventory" in previous or "version" in previous:
        raise ValueError("Release managed by kaedectl")
    live = json.loads(
        kubectl(
            cfg,
            "get",
            "deployments",
            "-l",
            "app.kubernetes.io/part-of=kaede",
            "-o",
            "json",
            capture=True,
        )
    ).get("items", [])
    writers = {obj["metadata"]["name"] for obj in live} & {
        "api",
        "gateway",
        "public",
        "worker",
        "scheduler",
    }
    if writers and not previous and not maintenance:
        raise ValueError(
            "Application workloads exist without a completed release.\n"
            "Review them, then run:\n\n"
            "    make deploy MAINTENANCE=1\n"
        )
    schema = schema_digest()
    requires_migration = previous.get("schema") != schema
    migration_files = sources(ROOT)
    approved = []
    online = bool(previous and requires_migration and not maintenance)
    if online:
        try:
            approved = online_revisions(
                previous.get("migration_manifest"), migration_files
            )
        except ValueError as exc:
            raise ValueError(
                f"Database migrations changed: {exc}.\n"
                "Back up the instance, then run make deploy MAINTENANCE=1"
            ) from exc
    infra = infrastructure_digest(objects)
    if previous and previous.get("infrastructure") != infra and not maintenance:
        raise ValueError(
            "Infrastructure configuration changed.\n"
            "Back up the instance, then run:\n\n"
            "    make deploy MAINTENANCE=1\n"
        )
    cfg["wait_seconds"] = int(values.get("AUTO_UPDATE_WAIT_TIMEOUT_SECONDS", "600"))
    # Creating immutable credential/config revisions does not change running pods.
    apply(
        cfg,
        [
            o
            for o in objects
            if o["kind"]
            in {
                "Secret",
                "ConfigMap",
                "PersistentVolumeClaim",
                "Service",
                "NetworkPolicy",
            }
        ],
    )
    jobs = {o["metadata"]["name"]: o for o in objects if o["kind"] == "Job"}
    job(cfg, jobs["preflight"])
    hook = values.get("AUTO_UPDATE_BACKUP_HOOK")
    if hook:
        run([hook])
    stateful = [o for o in objects if o["kind"] == "StatefulSet"]
    if maintenance and writers:
        for name in sorted(writers):
            kubectl(
                cfg,
                "patch",
                f"deployment/{name}",
                "--type=merge",
                '-p={"spec":{"replicas":0}}',
                "--field-manager=kaede",
            )
        for name in sorted(writers):
            # Finished pods can remain as records after scale-down (e.g. Evicted).
            kubectl(
                cfg,
                "wait",
                "--for=delete",
                "pod",
                "-l",
                f"app={name}",
                "--field-selector=status.phase!=Succeeded,status.phase!=Failed",
                f"--timeout={cfg['wait_seconds']}s",
            )
    if maintenance:
        for kind in ("Deployment", "StatefulSet"):
            desired = {o["metadata"]["name"] for o in objects if o["kind"] == kind}
            existing = json.loads(
                kubectl(
                    cfg,
                    "get",
                    kind.lower(),
                    "-l",
                    "app.kubernetes.io/part-of=kaede",
                    "-o",
                    "json",
                    capture=True,
                )
            ).get("items", [])
            for old in existing:
                if old["metadata"]["name"] not in desired:
                    kubectl(
                        cfg,
                        "delete",
                        kind.lower(),
                        old["metadata"]["name"],
                        "--wait=true",
                    )
    apply(cfg, stateful)
    for obj in stateful:
        wait_workload(cfg, obj)
    if requires_migration:
        if online:
            # Do not run bootstrap's application writes alongside old code.
            jobs["migrate"]["spec"]["template"]["spec"]["containers"][0]["command"] = [
                "alembic",
                "-x",
                "online=true",
                "-x",
                "approved=" + ",".join(approved),
                "upgrade",
                "head",
            ]
        job(cfg, jobs["migrate"])
    job(cfg, jobs["storage-init"])
    apps = [o for o in objects if o["kind"] == "Deployment"]
    rollout_apps(cfg, apps, restore=bool(previous), maintenance=maintenance)
    apply(
        cfg,
        [
            resource(
                "ConfigMap",
                "kaede-release",
                cfg["namespace"],
                data={
                    "revision": revision,
                    "schema": schema,
                    "migration_manifest": manifest(migration_files),
                    "infrastructure": infra,
                    "backend": images[0],
                    "frontend": images[1],
                    **({"clamav": images[2]} if len(images) > 2 else {}),
                },
            )
        ],
    )
    print(f"Deployed {revision} to {cfg['context']}/{cfg['namespace']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=["render", "build", "deploy", "status", "logs", "exec", "validate"],
    )
    parser.add_argument("--config", type=Path, default=ROOT / ".kaede-kubernetes.json")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--maintenance", action="store_true")
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--update-only", action="store_true")
    parser.add_argument("--revision")
    args, extra = parser.parse_known_args()
    if (ROOT / ".kaede-setup.in-progress").exists():
        raise ValueError("Setup transaction is incomplete; rerun make setup")
    cfg = settings(args.config)
    if args.action in {"status", "logs", "exec"}:
        verify_cluster(cfg)
        if args.action == "status":
            kubectl(cfg, "get", "deployments,statefulsets,jobs,pods,pvc")
        elif args.action == "logs":
            kubectl(
                cfg,
                "logs",
                "-l",
                f"app={extra[0] if extra else 'api'}",
                "--all-containers=true",
                "--tail=200",
            )
        else:
            if not extra:
                raise ValueError("exec requires SERVICE COMMAND [ARG...]")
            kind = (
                "statefulset"
                if extra[0]
                in {
                    "postgres",
                    "dragonfly",
                    "garage",
                    "clamav",
                    "meilisearch",
                    "prometheus",
                    "grafana",
                }
                else "deployment"
            )
            kubectl(cfg, "exec", f"{kind}/{extra[0]}", "--", *extra[1:])
        return
    values = read_env_file(args.env_file)
    validate_file_permissions(args.env_file, values)
    validate_values(
        values, observability=values.get("KAEDE_OBSERVABILITY_ENABLED") == "true"
    )
    revision = (
        args.revision
        or run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture=True).strip()
    )
    if not re_full_revision(revision):
        raise ValueError("revision must be a Git commit ID or a safe image tag")
    if (
        not args.revision
        and args.action in {"build", "deploy"}
        and run(["git", "-C", str(ROOT), "status", "--porcelain"], capture=True).strip()
    ):
        revision += f"-dirty-{time.time_ns():x}"
    images = image_names(cfg, values, revision)
    if args.action == "render":
        print(json.dumps(deployment(cfg, values, images)))
        return
    verify_cluster(cfg)
    if args.update_only:
        released = kubectl(
            cfg,
            "get",
            "configmap",
            "kaede-release",
            "--ignore-not-found",
            "-o",
            "name",
            capture=True,
        )
        if not released.strip():
            raise ValueError(
                "No Kubernetes release exists; complete data migration and make deploy before enabling updates"
            )
    if args.action == "validate":
        kubectl(cfg, "auth", "can-i", "create", "deployments")
        print("Configuration and cluster identity validated")
        return
    os.umask(0o077)
    lock_path = ROOT / ".kaede-kubernetes.lock"
    if lock_path.is_symlink() or (
        lock_path.exists() and lock_path.stat().st_nlink != 1
    ):
        raise ValueError("Deployment lock must be a private regular file")
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not args.no_build:
            images = build(cfg, values, revision)
        if args.action == "deploy":
            deploy(cfg, values, revision, images, args.maintenance)


def re_full_revision(value: str) -> bool:
    import re

    return bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,109}", value))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"Deployment failed: {error}", file=sys.stderr)
        sys.exit(1)
