#!/usr/bin/env python3
"""Single-instance development, or explicit alpha/beta federation, on k3d."""

from __future__ import annotations

import argparse
import base64
import hashlib
import secrets
import re
from contextlib import ExitStack
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import dev_lifecycle as life
from manage import run, apply, job, kubectl, wait_workload, rollout_apps
from migration_safety import revision_history, sources
from stack import ROOT, read_env_file, render

K3S_IMAGE = "rancher/k3s:v1.36.4-k3s1"


def import_images(name: str, images: list[str]) -> None:
    for attempt in range(3):
        try:
            # The tools-node importer can lose its shared tarball and still exit zero.
            run(
                [
                    "k3d",
                    "image",
                    "import",
                    "--mode",
                    "direct",
                    "--cluster",
                    name,
                    *images,
                ]
            )
            # Both development and acceptance clusters have a single server, no agents.
            # Verify containerd actually has each image before starting workloads.
            for image in images:
                run(
                    [
                        "docker",
                        "exec",
                        f"k3d-{name}-server-0",
                        "crictl",
                        "inspecti",
                        image,
                    ],
                    capture=True,
                )
            return
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            delay = 5 * (attempt + 1)
            print(
                f"Image import or verification failed; retrying in {delay}s.",
                flush=True,
            )
            time.sleep(delay)


def api_address() -> str:
    # k3d records a literal :0 in kubeconfig; reserve a real ephemeral port.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{listener.getsockname()[1]}"


def cluster_name(federation: bool = False) -> str:
    return life.name_for(*life.identity(), str(ROOT), federation)


def development_values(path: Path | None = None) -> dict:
    values = read_env_file(ROOT / "deploy/.env.schema")
    default_port = int(os.environ.get("DEV_HTTP_PORT", "28081"))
    values.update(
        KAEDE_DOMAIN="dev.localhost",
        KAEDE_CADDY_HOST_PORT="28081",
        KAEDE_API_HOST_PORT="28082",
        KAEDE_ENVIRONMENT="development",
        KAEDE_APP_URL=f"http://dev.localhost:{default_port}",
        KAEDE_MEDIA_PUBLIC_BASE_URL=f"http://media.dev.localhost:{default_port}",
        KAEDE_SEARCH_ENABLED="false",
        KAEDE_MEDIA_SCAN_ENABLED="false",
        KAEDE_VOICE_ENABLED="false",
        KAEDE_PUSH_RELAY_ENABLED="false",
    )
    selected = path or Path(os.environ.get("ENV_FILE", str(ROOT / ".env")))
    if selected.is_file():
        # Existing instances must never inherit disposable fixture credentials.
        values = read_env_file(selected)
    values.update(KAEDE_API_WORKERS="1", KAEDE_GATEWAY_WORKERS="1")
    return values


def instances(federation: bool, env_file: Path | None = None) -> dict[str, dict]:
    if not federation:
        return {"kaede-dev": development_values(env_file)}
    result = {}
    for name, other in (("alpha", "beta"), ("beta", "alpha")):
        values = (
            read_env_file(ROOT / "deploy/.env.schema")
            | {
                "KAEDE_MEDIA_SCAN_ENABLED": "false",
                "KAEDE_PUSH_RELAY_ENABLED": "false",
            }
            | development_values(ROOT / "deploy" / f".env.{name}")
        )
        for key in (
            "KAEDE_DATABASE_URL",
            "KAEDE_DRAGONFLY_URL",
            "KAEDE_MEDIA_S3_ENDPOINT",
            "KAEDE_SEARCH_URL",
        ):
            values[key] = values[key].replace(f"{name}-", "")
        # Each namespace has its own services and persistent data.
        values["KAEDE_DRAGONFLY_URL"] = (
            "redis://:schema-validation-dragonfly-secret@dragonfly:6379/0"
        )
        values["KAEDE_FEDERATION_PEER_OVERRIDES"] = json.dumps(
            {f"{other}.localhost": f"http://api.kaede-{other}.svc.cluster.local:8000"}
        )
        port = int(os.environ.get("DEV_HTTP_PORT", "28081")) + (
            0 if name == "alpha" else 100
        )
        values["KAEDE_APP_URL"] = f"http://{name}.localhost:{port}"
        values["KAEDE_MEDIA_PUBLIC_BASE_URL"] = f"http://media.{name}.localhost:{port}"
        values["KAEDE_EDGE_SECRET"] = "kaede-validation-edge-secret-0001"
        result[f"kaede-{name}"] = values
    return result


def domain_for(env, namespace):
    label = namespace.removeprefix("kaede-")
    suffix = "" if env["branch"] == "main" else "-" + env["name"][-12:]
    return f"{label}{suffix}.localhost"


def isolated_instances(env, path):
    """Only import non-sensitive development preferences, never operator credentials."""
    values_by_ns = instances(env["federation"], ROOT / "deploy/.env.schema")
    if not env["federation"]:
        path = path or ROOT / ".env"
        values = values_by_ns["kaede-dev"]
        values.update(
            KAEDE_DOMAIN="dev.localhost",
            KAEDE_ENVIRONMENT="development",
            KAEDE_SEARCH_ENABLED="false",
            KAEDE_MEDIA_SCAN_ENABLED="false",
            KAEDE_PUSH_RELAY_ENABLED="false",
        )
        if path.is_file():
            prefs = read_env_file(path)
            if prefs.get("KAEDE_ENVIRONMENT") == "development":
                values.update(
                    {
                        k: v
                        for k, v in prefs.items()
                        if k.startswith("KAEDE_LEGAL_")
                        or k
                        in {
                            "KAEDE_LANDING_PAGE",
                            "KAEDE_LOG_LEVEL",
                            "KAEDE_SEARCH_ENABLED",
                            "KAEDE_MEDIA_SCAN_ENABLED",
                            "KAEDE_E2EE_ACTIVATION_ENABLED",
                        }
                    }
                )
    for index, (namespace, values) in enumerate(values_by_ns.items()):

        def key(field):
            return hashlib.sha256(
                f"{env['seed']}:{namespace}:{field}".encode()
            ).hexdigest()

        for field in (
            "POSTGRES_PASSWORD",
            "DRAGONFLY_PASSWORD",
            "GARAGE_RPC_SECRET",
            "GARAGE_ADMIN_TOKEN",
            "KAEDE_MEDIA_S3_SECRET_KEY",
            "KAEDE_ADMIN_TOKEN",
            "KAEDE_SAFETY_EVIDENCE_KEY",
            "KAEDE_PROXY_SECRET",
            "KAEDE_EDGE_SECRET",
            "KAEDE_SEARCH_MASTER_KEY",
            "LIVEKIT_API_SECRET",
            "LIVEKIT_API_KEY",
        ):
            values[field] = key(field)
        for field in ("KAEDE_SECRET_KEY", "KAEDE_GATEWAY_SECRET_KEY"):
            values[field] = base64.urlsafe_b64encode(bytes.fromhex(key(field))).decode()
        domain = domain_for(env, namespace)
        values["KAEDE_DOMAIN"] = domain
        if env["federation"]:
            other = "kaede-beta" if namespace == "kaede-alpha" else "kaede-alpha"
            values["KAEDE_FEDERATION_PEER_OVERRIDES"] = json.dumps(
                {domain_for(env, other): f"http://api.{other}.svc.cluster.local:8000"}
            )
        port = env["port"] + 100 * index
        values.update(
            KAEDE_DATABASE_URL=f"postgresql+asyncpg://kaede:{values['POSTGRES_PASSWORD']}@postgres:5432/kaede",
            KAEDE_DRAGONFLY_URL=f"redis://:{values['DRAGONFLY_PASSWORD']}@dragonfly:6379/0",
            KAEDE_MEDIA_S3_ACCESS_KEY="GK" + key("garage")[:32],
            KAEDE_MEDIA_S3_ENDPOINT="http://garage:3900",
            KAEDE_SEARCH_URL="http://meilisearch:7700",
            KAEDE_APP_URL=f"http://{domain}:{port}",
            KAEDE_MEDIA_PUBLIC_BASE_URL=f"http://media.{domain}:{port}",
            KAEDE_CADDY_HOST_PORT=str(port),
            KAEDE_API_HOST_PORT=str(port + 1),
            KAEDE_API_WORKERS="1",
            KAEDE_GATEWAY_WORKERS="1",
        )
        if env["branch"] != "main":
            values.update(
                KAEDE_SEARCH_ENABLED="false", KAEDE_MEDIA_SCAN_ENABLED="false"
            )
    return values_by_ns


def build(env, instances):
    images = {}
    for service in ("backend", "frontend"):
        command = ["docker", "build", "--target", "development", "--quiet"]
        if service == "frontend":
            values = next(iter(instances.values())).copy()
            if env["federation"]:
                values["KAEDE_MEDIA_UPLOAD_ORIGINS"] = " ".join(
                    v["KAEDE_MEDIA_PUBLIC_BASE_URL"] for v in instances.values()
                )
            for key, value in values.items():
                if key.startswith("KAEDE_LEGAL_") or key in {
                    "KAEDE_MEDIA_PUBLIC_BASE_URL",
                    "KAEDE_MEDIA_UPLOAD_ORIGINS",
                    "KAEDE_MEDIA_S3_ADDRESSING_STYLE",
                    "KAEDE_MEDIA_ATTACHMENTS_BUCKET",
                    "KAEDE_LANDING_PAGE",
                }:
                    command += ["--build-arg", f"{key}={value}"]
        iid = (
            run([*command, str(ROOT / service)], capture=True).strip().splitlines()[-1]
        )
        image = f"kaede-{service}:dev-{iid.removeprefix('sha256:')}"
        run(["docker", "tag", iid, image])
        images[service] = image
        if subprocess.run(
            ["docker", "exec", env["node"], "crictl", "inspecti", image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode:
            import_images(env["name"], [image])
    return images


def preflight(cfg, branch, files, *, migrated=False):
    revisions = ["unavailable"]
    try:

        def sql(query):
            return kubectl(
                cfg,
                "exec",
                "statefulset/postgres",
                "--",
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "kaede",
                "-d",
                "kaede",
                "-c",
                query,
                capture=True,
            ).strip()

        state = sql("""SELECT CASE WHEN to_regclass('public.alembic_version') IS NOT NULL THEN 'versioned'
                     WHEN EXISTS (SELECT FROM pg_tables WHERE schemaname='public') THEN 'unversioned'
                     ELSE 'empty' END""")
        if state == "empty":
            revisions = []
        elif state == "versioned":
            revisions = sql(
                "SELECT version_num FROM public.alembic_version ORDER BY 1"
            ).splitlines()
            if not revisions:
                raise ValueError("empty Alembic version table")
        else:
            raise ValueError("database has no verifiable Alembic baseline")
        history = dict(revision_history(files))
        if len(revisions) > 1 or any(r not in history for r in revisions):
            raise ValueError("unknown or divergent database heads")
        head = next(reversed(history))
        cfg["at_head"] = revisions == [head]
        if migrated and revisions != [head]:
            raise ValueError(f"migration job did not reach {head}")
        # A reused revision ID must not hide a different chain of parents.
        lineage = cfg.get("lineage")
        if lineage and lineage.exists():
            previous = json.loads(lineage.read_text())
            if (
                list(history)[: len(previous)] != previous
                or not revisions
                or (list(history).index(revisions[0]) + 1) < len(previous)
            ):
                raise ValueError("deployed migration ancestry changed")
        if lineage and (migrated or revisions):
            life.atomic(
                lineage,
                json.dumps(list(history)[: list(history).index(revisions[0]) + 1]),
            )
        return head
    except (
        ValueError,
        KeyError,
        TypeError,
        SyntaxError,
        subprocess.CalledProcessError,
    ) as exc:
        raise ValueError(
            f"{cfg['context']}/{cfg['namespace']} database revision {revisions or 'empty'}, "
            f"target branch {branch}: {exc}. Check PostgreSQL, restore the matching "
            "migration files or switch to the owning branch. Use a separate worktree "
            "for a fresh environment. Back up data before manual recovery."
        ) from exc


def rollout(env, groups, files):
    for cfg, items in groups:
        jobs = {o["metadata"]["name"]: o for o in items if o["kind"] == "Job"}
        stateful = [o for o in items if o["kind"] == "StatefulSet"]
        apply(
            cfg,
            [o for o in items if o["kind"] not in {"Job", "Deployment", "StatefulSet"}],
        )
        job(cfg, jobs["preflight"])
        apply(cfg, stateful)
        for obj in stateful:
            wait_workload(cfg, obj)
        preflight(cfg, env["branch"], files)
        cfg["restore"] = cfg["at_head"]
        job(cfg, jobs["migrate"])
        head = preflight(cfg, env["branch"], files, migrated=True)
        for obj in items:
            if obj["kind"] == "Deployment" and obj["metadata"]["name"] in {
                "api",
                "public",
                "gateway",
                "worker",
            }:
                container = obj["spec"]["template"]["spec"]["containers"][0]
                container.setdefault("env", []).append(
                    {"name": "KAEDE_DEV_SCHEMA_HEAD", "value": head}
                )
        job(cfg, jobs["storage-init"])
    for cfg, items in groups:
        apps = [o for o in items if o["kind"] == "Deployment"]
        rollout_apps(cfg, apps, restore=cfg["restore"], development=True)


def deploy(env, target, args):
    values = isolated_instances(env, args.env_file)
    if args.action == "render":
        print(
            json.dumps({"apiVersion": "v1", "kind": "List", "items": manifests(values)})
        )
        return
    # Re-read credentials from the verified local node. Never trust a caller's
    # active context or a kubeconfig edited after the cluster was started.
    life.atomic(target, run(["k3d", "kubeconfig", "get", env["name"]], capture=True))
    files = sources(ROOT)

    def verify_source():
        if cluster_name(env["federation"]) != env["name"] or sources(ROOT) != files:
            raise ValueError(
                "Checkout or migrations changed during deployment. Retry make dev."
            )

    def groups(images):
        items = manifests(values, **images)
        for ns in values:
            cfg = dict(
                namespace=ns,
                context="k3d-" + env["name"],
                kubeconfig=str(target),
                lineage=target.with_suffix("." + ns + ".lineage"),
            )
            yield (
                cfg,
                [
                    o
                    for o in items
                    if o["metadata"].get("namespace", o["metadata"]["name"]) == ns
                ],
            )

    for cfg, items in groups({}):
        existing = kubectl(
            cfg,
            "get",
            "statefulset/postgres",
            "--ignore-not-found",
            "-o",
            "name",
            capture=True,
        )
        if not existing.strip():
            if kubectl(
                cfg,
                "get",
                "pvc/postgres-data",
                "--ignore-not-found",
                "-o",
                "name",
                capture=True,
            ).strip():
                raise ValueError(
                    f"{env['name']} {env['branch']}: existing PostgreSQL volume without server. Restore its StatefulSet to verify revisions."
                )
            postgres = [
                o
                for o in items
                if o["kind"] == "Namespace"
                or o["metadata"]["name"].startswith("postgres")
            ]
            apply(cfg, postgres)
        wait_workload(
            cfg,
            next(
                o
                for o in items
                if o["kind"] == "StatefulSet" and o["metadata"]["name"] == "postgres"
            ),
        )
        preflight(cfg, env["branch"], files)
    images = build(env, values)
    verify_source()
    rollout(env, list(groups(images)), files)


def manifests(configs, **images):
    items = []
    for namespace, values in configs.items():
        objects = render(values, namespace, development=True, reload=False, **images)[
            "items"
        ]
        for obj in objects:
            # Pin the exposed service ports inside the disposable k3d node.
            # Docker binds their corresponding host ports to 127.0.0.1 only.
            if obj["kind"] == "Service" and obj["metadata"]["name"] in {"caddy", "api"}:
                base = 30080 if namespace != "kaede-beta" else 30180
                obj["spec"]["type"] = "NodePort"
                obj["spec"]["ports"] = [obj["spec"]["ports"][0]]
                obj["spec"]["ports"][0]["nodePort"] = (
                    base if obj["metadata"]["name"] == "caddy" else base + 2
                )
        items.extend(objects)
    return items


def create_cluster(env):
    name = env["name"]
    endpoint = life.output(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not endpoint.startswith("unix://") or not os.getenv(
        "DOCKER_HOST", endpoint
    ).startswith("unix://"):
        raise ValueError("Development requires a local Docker socket")
    if life.output("docker", "ps", "-aq", "--filter", f"name=^/k3d-{name}-"):
        raise ValueError(f"{name} has unregistered containers")
    existing = json.loads(
        run(["k3d", "cluster", "list", "-o", "json"], capture=True) or "[]"
    )
    if any(c["name"] == name for c in existing):
        raise ValueError(f"{name} already exists without a verified registration")
    args = [
        "k3d",
        "cluster",
        "create",
        name,
        "--image",
        K3S_IMAGE,
        "--servers",
        "1",
        "--agents",
        "0",
        "--no-lb",
        "--kubeconfig-update-default=false",
        "--kubeconfig-switch-context=false",
        "--api-port",
        api_address(),
        "--k3s-arg",
        "--disable=traefik,servicelb@server:0",
        "--k3s-arg",
        "--cluster-cidr=10.52.0.0/16@server:0",
        "--k3s-arg",
        "--service-cidr=10.53.0.0/16@server:0",
        "--k3s-arg",
        "--cluster-dns=10.53.0.10@server:0",
        "--k3s-arg",
        "--kubelet-arg=feature-gates=KubeletInUserNamespace=true@server:0",
    ]
    subnet = int(name[-4:], 16)
    network = "k3d-" + name
    if network + "-images" in life.output("docker", "volume", "ls", "-q").splitlines():
        raise ValueError("Unregistered image volume exists")
    cidr = os.getenv(
        "DEV_SUBNET",
        f"10.{224 + subnet // 4096}.{subnet // 16 % 256}.{subnet % 16 * 16}/28",
    )
    network_id = life.output(
        "docker",
        "network",
        "create",
        "--label",
        life.LABEL + "=" + env["owner"],
        "--subnet",
        cidr,
        network,
    )
    args += ["--network", network]
    args += ["--runtime-label", f"{life.LABEL}={env['owner']}@server:0"]
    for index in range(2 if env["federation"] else 1):
        host_port = env["port"] + index * 100
        node_port = 30080 + index * 100
        for offset, target in [(0, 0), (1, 2)]:
            args += [
                "--port",
                f"127.0.0.1:{host_port + offset}:{node_port + target}@server:0:direct",
            ]
    try:
        run(args)
    except subprocess.CalledProcessError:
        subprocess.run(["docker", "network", "rm", network_id])
        raise
    life.inspect_node(env)


def ports(home, federation, main):
    taken = set()
    for env in life.records(home):
        taken.update([env["port"], env["port"] + 1, env["tilt"]])
        if env["federation"]:
            taken.update([env["port"] + 100, env["port"] + 101])

    def choose(key, default, offsets):
        for _ in range(100):
            port = int(os.getenv(key, default if main else 0)) or int(
                api_address().split(":")[1]
            )
            try:
                for offset in offsets:
                    if port + offset in taken or port + offset > 65535:
                        raise OSError("reserved port")
                    with socket.socket() as sock:
                        sock.bind(("127.0.0.1", port + offset))
                taken.update(port + n for n in offsets)
                return port
            except OSError:
                if key in os.environ:
                    raise ValueError(f"Choose a free {key}")
                default = 0
        raise ValueError("No available development ports")

    return (
        choose("DEV_HTTP_PORT", 28081, [0, 1, 100, 101] if federation else [0, 1]),
        choose("TILT_PORT", 10351 if federation else 10350, [0]),
    )


def ensure(home, env, repo, branch, federation):
    if env is None:
        port, tilt = ports(home, federation, branch == "main")
        env = dict(
            name=life.name_for(repo, branch, str(ROOT), federation),
            branch=branch,
            repo=repo,
            worktree=str(ROOT),
            federation=federation,
            owner=secrets.token_hex(16),
            seed=secrets.token_hex(32),
            pinned=False,
            port=port,
            tilt=tilt,
        )
        env["initial_main"] = (
            life.git(repo, "for-each-ref", "--format=%(objectname)", "refs/heads/main")
            or None
        )
    for key, variable, default in [
        ("idle", "DEV_IDLE_SECONDS", 7200),
        ("expire", "DEV_EXPIRE_SECONDS", 604800),
        ("grace", "DEV_LRU_SECONDS", 900),
    ]:
        env[key] = int(os.getenv(variable, env.get(key, default)))
    if min(env["idle"], env["grace"]) <= 0 or env["expire"] < env["idle"]:
        raise ValueError("Invalid lifecycle thresholds")
    running = "node" in env and life.inspect_node(env)
    if not running:
        limit = int(os.getenv("DEV_MAX_RUNNING", "3"))
        if limit < 0:
            raise ValueError("DEV_MAX_RUNNING must be non-negative")
        if env["branch"] != "main" and limit:
            life.sweep(home, "capacity", limit=limit)
        if "node" in env:
            run(["docker", "start", env["node"]])
        else:
            create_cluster(env)
        env["last"] = time.time()
        life.save(home, env)
    if env["branch"] != "main":
        run(
            [
                "docker",
                "update",
                "--memory",
                os.getenv("DEV_MEMORY", "6g"),
                "--memory-swap",
                os.getenv("DEV_MEMORY", "6g"),
                "--cpus",
                os.getenv("DEV_CPUS", "4"),
                "--restart=no",
                env["node"],
            ]
        )
    target = home / (env["name"] + ".kubeconfig")
    life.atomic(target, run(["k3d", "kubeconfig", "get", env["name"]], capture=True))
    for _ in range(60):
        if (
            subprocess.run(
                [
                    "kubectl",
                    "--kubeconfig",
                    str(target),
                    "--context",
                    "k3d-" + env["name"],
                    "--request-timeout=3s",
                    "get",
                    "--raw=/readyz",
                ],
                capture_output=True,
            ).returncode
            == 0
        ):
            break
        time.sleep(1)
    else:
        raise ValueError("Kubernetes API did not become ready")
    namespaces = ["kaede-alpha", "kaede-beta"] if env["federation"] else ["kaede-dev"]
    urls = " ".join(
        f"http://{domain_for(env, ns)}:{env['port'] + 100 * i}"
        for i, ns in enumerate(namespaces)
    )
    print(
        f"{env['name']} {urls} Tilt {env['tilt']} KUBECONFIG={target}",
        flush=True,
    )
    return env


def tilt(args, env, target):
    unit = env["name"] + "-tilt.service"
    if (
        subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit]).returncode
        == 0
    ):
        print("Tilt is already running.")
        return
    command = [
        shutil.which("tilt") or "tilt",
        "up",
        "--file",
        str(ROOT / "Tiltfile"),
        "--port",
        str(env["tilt"]),
        "--stream=true",
        "--",
        "--environment=" + env["name"],
        "--federation=" + str(env["federation"]).lower(),
    ]
    if args.env_file:
        command += ["--env-file=" + str(args.env_file.resolve())]
    if args.foreground:
        os.execvpe(command[0], command, dict(os.environ, KUBECONFIG=str(target)))
    run(
        [
            "systemd-run",
            "--user",
            "--collect",
            "--unit",
            unit,
            "--working-directory",
            str(ROOT),
            "--setenv",
            "PATH=" + os.environ["PATH"],
            "--setenv",
            "KUBECONFIG=" + str(target),
            *command,
        ]
    )


def prune_images(env):
    # Only remove unused, content-tagged Kaede builds inside this one node.
    cli = ["docker", "exec", env["node"], "crictl"]
    containers = json.loads(run([*cli, "ps", "-a", "-o", "json"], capture=True))[
        "containers"
    ]
    used = {c["imageRef"] for c in containers}
    used.update(c.get("imageId") for c in containers)
    used.update(c["image"]["image"] for c in containers)
    images = json.loads(run([*cli, "images", "-o", "json"], capture=True))["images"]
    for image in images:
        tags = image.get("repoTags") or []
        if len(tags) != 1 or not re.fullmatch(
            r"docker.io/library/kaede-(backend|frontend):dev-[0-9a-f]{64}", tags[0]
        ):
            continue
        if used.isdisjoint([image["id"], *tags, *(image.get("repoDigests") or [])]):
            run([*cli, "rmi", image["id"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices="up down logs cluster prune deploy start stop restart list status pin unpin delete preview cleanup lease metadata render".split(),
    )
    parser.add_argument("--federation", action="store_true")
    parser.add_argument("--foreground", action="store_true")
    parser.add_argument("--name")
    parser.add_argument("--env-file", type=Path)
    argv = sys.argv[1:]
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    command = argv[split + 1 :]
    action = args.action
    repo, branch = life.identity()
    home = life.directory(repo)
    current = life.name_for(repo, branch, str(ROOT), args.federation)
    name = args.name or current
    os.environ["PATH"] = (
        str(ROOT / ".kaede-tools/bin") + os.pathsep + os.environ["PATH"]
    )
    if action == "logs":
        run(
            [
                "journalctl",
                "--user",
                "--unit",
                name + "-tilt.service",
                "--follow",
                "--lines=100",
            ]
        )
        return
    if action == "metadata":
        print(
            json.dumps(
                dict(
                    cluster=current,
                    context="k3d-" + current,
                    namespaces=list(instances(args.federation)),
                )
            )
        )
        return
    if action == "lease" and not command:
        parser.error("lease requires -- COMMAND ...")
    if action in ("up", "deploy", "lease", "cluster", "render") and current != name:
        raise ValueError(
            f"Checkout changed to {branch} ({current}). Restart make dev for this branch."
        )
    with ExitStack() as stack:
        with life.lock(home, "registry"):
            if action in ("list", "status", "preview", "cleanup"):
                life.sweep(home, action, name if action == "status" else args.name)
                return
            env = next((e for e in life.records(home) if e["name"] == name), None)
            if not env and (action in ("stop", "down", "delete") or name != current):
                if action in ("stop", "down", "delete"):
                    print(f"No registered environment {name}. No changes made.")
                    return
                raise ValueError("Unknown environment")
            if not env and action not in ("start", "cluster", "up", "lease", "restart"):
                raise ValueError("No registered environment. Run make dev first.")
            handle = stack.enter_context(
                life.lock(home, name, wait=False, shared=action == "lease")
            )
            if handle is None:
                raise ValueError(f"{name} has an active operation")
            target = home / (name + ".kubeconfig")
            if action in ("stop", "down", "restart", "delete") and env:
                life.stop(home, env, action == "delete")
                if action != "restart":
                    return
            if action in ("pin", "unpin"):
                life.inspect_node(env)
                env["pinned"] = action == "pin"
                life.save(home, env)
                return
            if action == "up" and env and env["worktree"] != str(ROOT):
                life.inspect_node(env)
                life.stop_tilt(env)
                env["worktree"] = str(ROOT)
            if action in ("start", "cluster", "up", "lease", "restart"):
                if name == current and cluster_name(args.federation) != current:
                    raise ValueError(
                        "Checkout changed during setup. Run make dev again."
                    )
                life.install(home)
                env = ensure(home, env, repo, branch, args.federation)
            elif not life.inspect_node(env):
                raise ValueError("Environment stopped. Run make dev.")
            env["last"] = time.time()
            life.save(home, env)
            if action == "up":
                tilt(args, env, target)
                return
        try:
            if action == "lease":
                result = subprocess.run(
                    command,
                    env=dict(os.environ, KUBECONFIG=str(target)),
                    pass_fds=(handle.fileno(),),
                )
                sys.exit(result.returncode)
            elif action == "prune":
                prune_images(env)
            elif action in ("deploy", "render"):
                deploy(env, target, args)
        finally:
            if action in ("lease", "prune", "deploy"):
                with life.lock(home, "registry"):
                    # A second shared lease may have refreshed the limits.
                    latest = next(e for e in life.records(home) if e["name"] == name)
                    latest["last"] = time.time()
                    life.save(home, latest)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Development setup failed: {error}", file=sys.stderr)
        sys.exit(1)
