#!/usr/bin/env python3
"""Run existing acceptance commands in a disposable Kubernetes cluster."""

from __future__ import annotations

import argparse
import base64
import copy
import json
import os
import secrets
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from dev import K3S_IMAGE, api_address, import_images, instances
from manage import apply, job, kubectl, run, wait_workload
from stack import (
    ROOT,
    config_volume,
    data_access_policy,
    read_env_file,
    resource,
    workload,
)

COMMANDS = json.loads((Path(__file__).parent / "checks.json").read_text())


def acceptance_items(
    values: dict, namespace: str, backend: str, clamav: str
) -> list[dict]:
    # Keep fixture values out of argv and logs. Render with the same Go
    # engine as Tilt, omitting development NodePorts and reload processes.
    request = json.dumps(
        dict(values=values, namespace=namespace, backend=backend, clamav=clamav)
    )
    output = run(
        [str(ROOT / ".kaede-tools/bin/kaedectl"), "dev", "render", "--acceptance"],
        data=request,
        capture=True,
    )
    return json.loads(output)["items"]


def test_job(
    template: dict, name: str, command: list[str], image: str, env: dict | None = None
) -> dict:
    obj = copy.deepcopy(template)
    obj["metadata"]["name"] = name
    pod = obj["spec"]["template"]["spec"]
    obj["spec"]["template"]["metadata"]["labels"]["app"] = name
    obj["spec"]["activeDeadlineSeconds"] = 1800
    container = pod["containers"][0]
    container.update(name=name, image=image, command=command)
    container["env"] = [{"name": k, "value": v} for k, v in (env or {}).items()]
    # Match the old acceptance checks' source contracts without mounting the
    # Docker socket or giving the test access to production credentials.
    pod.setdefault("volumes", []).append(
        {
            "name": "repository",
            "hostPath": {"path": "/kaede-source", "type": "Directory"},
        }
    )
    mounts = container.setdefault("volumeMounts", [])
    for source, target in (
        ("backend", "/workspace"),
        ("frontend", "/frontend"),
        ("desktop", "/desktop"),
        ("mobile", "/mobile"),
        ("sdk", "/sdk"),
    ):
        mounts.append(
            {
                "name": "repository",
                "mountPath": target,
                "subPath": source,
                "readOnly": source != "backend",
            }
        )
    for source in (
        ".env.example",
        ".env.s3.example",
        "deploy/reference.env.example",
        "deploy/.env.alpha",
        "deploy/.env.beta",
        "deploy/.env.schema",
        "deploy/nginx",
        "deploy/Caddyfile",
    ):
        mounts.append(
            {
                "name": "repository",
                "mountPath": "/repository/" + source,
                "subPath": source,
                "readOnly": True,
            }
        )
    if name.startswith("frontend"):
        mounts.append(
            {
                "name": "repository",
                "mountPath": "/deploy/Caddyfile",
                "subPath": "deploy/Caddyfile",
                "readOnly": True,
            }
        )
    if not name.startswith("frontend"):
        pod["securityContext"] = {"runAsUser": os.getuid(), "runAsGroup": os.getgid()}
    if name.startswith("frontend"):
        # Frontend image contains its own dependencies; /workspace must not hide them.
        mounts[:] = [m for m in mounts if m.get("mountPath") != "/workspace"]
    return obj


def run_check(action: str) -> None:
    name = f"kaede-check-{time.time_ns():x}"
    backend, frontend = f"kaede-check-backend:{name}", f"kaede-check-frontend:{name}"
    pair = instances(True) if action.startswith("federation") else {}
    contexts = {backend: ROOT / "backend"}
    if action in {"check", "test", "audit"}:
        contexts[frontend] = ROOT / "frontend"
    clamav = ""
    if action == "media-check" or any(
        v.get("KAEDE_MEDIA_SCAN_ENABLED", "true") == "true" for v in pair.values()
    ):
        clamav = f"kaede-check-clamav:{name}"
        contexts[clamav] = ROOT / "deploy/clamav"
    for image, context in contexts.items():
        run(
            [
                "bash",
                str(ROOT / ".github/scripts/retry-network.sh"),
                "docker",
                "build",
                *([] if image == clamav else ["--target", "development"]),
                "-t",
                image,
                str(context),
            ]
        )
    with tempfile.TemporaryDirectory(prefix="kaede-check-") as temporary:
        kubeconfig = Path(temporary) / "kubeconfig"
        cfg = {
            "kubeconfig": str(kubeconfig),
            "context": f"k3d-{name}",
            "namespace": "kaede-validation",
            "wait_seconds": 1200,
        }
        created = False
        subnet = os.environ.get("KAEDE_TEST_SUBNET")
        try:
            run(
                [
                    "k3d",
                    "cluster",
                    "create",
                    name,
                    *(["--subnet", subnet] if subnet else []),
                    "--image",
                    K3S_IMAGE,
                    "--no-lb",
                    *(
                        [
                            "--volume",
                            f"{ROOT}/deploy/kubernetes/federation-iptables.sh:"
                            "/bin/k3d-entrypoint-z-federation.sh:ro@server:0",
                        ]
                        if action.startswith("federation")
                        else []
                    ),
                    "--kubeconfig-update-default=false",
                    "--kubeconfig-switch-context=false",
                    "--volume",
                    f"{ROOT}:/kaede-source@server:0",
                    "--api-port",
                    api_address(),
                    "--k3s-arg",
                    "--disable=traefik,servicelb@server:0",
                    "--k3s-arg",
                    "--kubelet-arg=feature-gates=KubeletInUserNamespace=true@server:0",
                ]
            )
            created = True
            kubeconfig.write_text(run(["k3d", "kubeconfig", "get", name], capture=True))
            kubeconfig.chmod(0o600)
            import_images(name, list(contexts))
            if pair:
                federation(
                    cfg, backend, action.endswith("tls-check"), Path(temporary), pair, clamav
                )
                return
            values = read_env_file(ROOT / "deploy/.env.schema")
            objects = acceptance_items(values, cfg["namespace"], backend, clamav)
            apply(
                cfg,
                [
                    o
                    for o in objects
                    if o["kind"]
                    in {
                        "Namespace",
                        "Secret",
                        "ConfigMap",
                        "Service",
                        "PersistentVolumeClaim",
                        "NetworkPolicy",
                    }
                ],
            )
            needed = {"postgres", "dragonfly"}
            if action in {"chat-check", "media-check"}:
                needed.add("garage")
            if action == "media-check":
                needed.add("clamav")
            stateful = [
                o
                for o in objects
                if o["kind"] == "StatefulSet" and o["metadata"]["name"] in needed
            ]
            apply(cfg, stateful)
            for obj in stateful:
                wait_workload(cfg, obj)
            jobs = {o["metadata"]["name"]: o for o in objects if o["kind"] == "Job"}
            extra = {
                "HOME": "/tmp",
                "KAEDE_GENERATED_OUTPUT": "/frontend/src/lib/generated",
                "TEST_REDIS_URL": values["KAEDE_DRAGONFLY_URL"],
                "KAEDE_SERVICE_ROLE": "api",
            }
            if action in {"chat-check", "media-check", "voice-check"}:
                job(cfg, jobs["migrate"])
            if action in {"chat-check", "media-check"}:
                job(cfg, jobs["storage-init"])
            if action == "chat-check":
                worker = next(
                    o
                    for o in objects
                    if o["kind"] == "Deployment" and o["metadata"]["name"] == "worker"
                )
                apply(cfg, [worker])
                wait_workload(cfg, worker)
            if action == "voice-check":
                extra.update(
                    KAEDE_VOICE_ENABLED="true",
                    KAEDE_VOICE_PUBLIC_URL="ws://livekit-validation:7880",
                    KAEDE_VOICE_LIVEKIT_URL="http://livekit-validation:7880",
                    KAEDE_VOICE_API_KEY="LKvoicevalidation",
                    KAEDE_VOICE_API_SECRET="voice-validation-secret-000000000000000000000000",
                )
                livekit = workload(
                    "livekit-validation",
                    cfg["namespace"],
                    "livekit/livekit-server:v1.14.1",
                    ports=[7880],
                    env={
                        "LIVEKIT_CONFIG": json.dumps(
                            {
                                "port": 7880,
                                "bind_addresses": ["0.0.0.0"],
                                "rtc": {
                                    "tcp_port": 7881,
                                    "udp_port": 7882,
                                    "use_external_ip": False,
                                },
                                "keys": {
                                    extra["KAEDE_VOICE_API_KEY"]: extra[
                                        "KAEDE_VOICE_API_SECRET"
                                    ]
                                },
                            }
                        )
                    },
                )
                apply(cfg, livekit)
                wait_workload(cfg, livekit[-1])
            actions = {
                "check": ["backend-check", "frontend-check"],
                "test": ["backend-test", "frontend-test"],
                "audit": ["backend-audit", "frontend-audit"],
            }.get(action, [action])
            for item in actions:
                command = COMMANDS.get(item)
                if item == "migration":
                    extra["REVISION_MESSAGE"] = os.environ["REVISION_MESSAGE"]
                    command = [
                        "sh",
                        "-ec",
                        'alembic upgrade head && alembic revision --autogenerate -m "$REVISION_MESSAGE"',
                    ]
                if item == "backend-audit":
                    command = ["python", "-m", "scripts.audit_dependencies"]
                if item == "frontend-audit":
                    command = ["pnpm", "audit", "--audit-level=moderate"]
                template = jobs["migrate"]
                test_env = extra
                if item.startswith("backend-") or item in {
                    "migration",
                    "migration-check",
                }:
                    template = copy.deepcopy(template)
                    template["spec"]["template"]["spec"]["containers"][0].pop(
                        "envFrom", None
                    )
                    test_env = {
                        key: values[key]
                        for key in (
                            "KAEDE_DOMAIN",
                            "KAEDE_ENVIRONMENT",
                            "KAEDE_SECRET_KEY",
                            "KAEDE_PROXY_SECRET",
                            "KAEDE_DATABASE_URL",
                            "KAEDE_DRAGONFLY_URL",
                        )
                    } | extra
                    test_env["KAEDE_SERVICE_ROLE"] = "full"
                validation_services = {
                    "postgres": (
                        5432,
                        {
                            "backend-test",
                            "migration",
                            "migration-check",
                            "identity-check",
                            "chat-check",
                            "media-check",
                            "voice-check",
                            "release-check",
                        },
                    ),
                    "dragonfly": (
                        6379,
                        {
                            "backend-test",
                            "migration-check",
                            "identity-check",
                            "chat-check",
                            "media-check",
                            "voice-check",
                            "release-check",
                        },
                    ),
                    "garage": (3900, {"chat-check", "media-check"}),
                    "clamav": (3310, {"media-check"}),
                }
                apply(
                    cfg,
                    [
                        data_access_policy(
                            cfg["namespace"],
                            target,
                            port,
                            [item],
                            name=f"{target}-{item}",
                        )
                        for target, (port, checks) in validation_services.items()
                        if item in checks
                    ],
                )
                job(
                    cfg,
                    test_job(
                        template,
                        item,
                        command,
                        frontend if item.startswith("frontend") else backend,
                        test_env,
                    ),
                )
        except Exception:
            if created and kubeconfig.is_file():
                for namespace in ("kaede-validation", "kaede-alpha", "kaede-beta"):
                    try:
                        subprocess.run(
                            [
                                "kubectl",
                                "--kubeconfig",
                                str(kubeconfig),
                                "--request-timeout=20s",
                                "-n",
                                namespace,
                                "logs",
                                "-l",
                                "app in (api,gateway,public,worker,scheduler)",
                                "--all-containers=true",
                                "--prefix=true",
                                "--tail=300",
                            ],
                            check=False,
                            timeout=60,
                        )
                    except (OSError, subprocess.TimeoutExpired) as error:
                        print(
                            f"Could not collect {namespace} logs: {error}", flush=True
                        )
            raise
        finally:
            if created:
                subprocess.run(
                    ["kubectl", "--kubeconfig", str(kubeconfig), "get", "pods", "-A"],
                    check=False,
                )
                run(["k3d", "cluster", "delete", name])


def measure_proxy_reads(authority: dict, name: str) -> None:
    # Both peers and the probe share the disposable cluster's host clock.
    probe = kubectl(authority, "logs", f"job/{name}", "--tail=-1", capture=True)
    windows = [json.loads(line)["proxy_read_window"] for line in probe.splitlines()
               if line.startswith('{"proxy_read_window":')]
    if len(windows) != 1:
        raise RuntimeError("Missing or ambiguous proxy read interval")
    start, end, readers = windows[0]
    logs = kubectl(authority, "logs", "-l", "app=api", "--tail=-1", capture=True)
    route = "/_kaede/v1/guilds/{guild_id}/channels/{channel_id}/messages"
    durations = []
    for line in logs.splitlines():
        if route not in line or "request_completed" not in line:
            continue
        record = json.loads(line)
        finished = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
        if start <= finished <= end and record["route"] == route:
            if record["status_code"] != 200:
                raise RuntimeError("Authority failed a concurrent proxy read")
            durations.append(record["duration_ms"])
    if len(durations) != readers:
        raise RuntimeError(f"Expected one authority page per reader, got {len(durations)} for {readers}")
    print(f"Proxy authority served {readers} pages in {end - start:.3f}s, "
          f"mean {sum(durations) / readers:.1f}ms, max {max(durations):.1f}ms", flush=True)


def federation(
    cfg: dict, backend: str, tls: bool, temporary: Path, sets: dict, clamav: str
) -> None:
    tls_data = {}
    address = ""
    if tls:
        folder = temporary / "tls"
        folder.mkdir()
        run(
            [
                "docker",
                "run",
                "--rm",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{folder}:/tls",
                backend,
                "python",
                "-m",
                "scripts.generate_federation_tls",
            ]
        )
        tls_data = {
            p.name: base64.b64encode(p.read_bytes()).decode() for p in folder.iterdir()
        }
        cfg["namespace"] = "kaede-alpha"
        apply(cfg, [resource("Namespace", "kaede-alpha", "kaede-alpha")])
        nginx = (ROOT / "deploy/nginx/federation-validation.conf").read_text()
        nginx = nginx.replace(
            "alpha-caddy:80", "caddy.kaede-alpha.svc.cluster.local:80"
        ).replace("beta-caddy:80", "caddy.kaede-beta.svc.cluster.local:80")
        apply(
            cfg,
            [
                resource("Secret", "federation-tls", "kaede-alpha", data=tls_data),
                resource(
                    "ConfigMap", "tls-edge", "kaede-alpha", data={"default.conf": nginx}
                ),
            ],
        )
        edge = workload(
            "tls-edge",
            "kaede-alpha",
            "nginx:1.31.11-alpine",
            ports=[443],
            volumes={
                "config": config_volume("tls-edge", "/etc/nginx/conf.d"),
                "tls": {"path": "/tls", "secret": {"secretName": "federation-tls"}},
            },
        )
        apply(cfg, [o for o in edge if o["kind"] != "Deployment"])
        address = kubectl(
            cfg,
            "get",
            "service",
            "tls-edge",
            "-o",
            "jsonpath={.spec.clusterIP}",
            capture=True,
        )
    last_job = None
    alpha_storage = None
    deployed = []
    for namespace, values in sets.items():
        cfg["namespace"] = namespace
        values["KAEDE_SEARCH_ENABLED"] = "false"
        if tls:
            peer = "beta" if namespace.endswith("alpha") else "alpha"
            values["KAEDE_FEDERATION_PEER_OVERRIDES"] = json.dumps(
                {f"{peer}.localhost": f"https://{peer}.localhost"}
            )
            values["KAEDE_FEDERATION_CA_FILE"] = "/tls/ca.crt"
        objects = acceptance_items(values, namespace, backend, clamav)
        apply(
            cfg,
            [
                o
                for o in objects
                if o["kind"]
                in {
                    "Namespace",
                    "Secret",
                    "ConfigMap",
                    "Service",
                    "PersistentVolumeClaim",
                    "NetworkPolicy",
                }
            ],
        )
        if tls:
            apply(cfg, [resource("Secret", "federation-tls", namespace, data=tls_data)])
            for obj in objects:
                if obj["kind"] in {"Deployment", "Job"}:
                    pod = obj["spec"]["template"]["spec"]
                    pod["hostAliases"] = [
                        {
                            "ip": address,
                            "hostnames": ["alpha.localhost", "beta.localhost"],
                        }
                    ]
                    pod.setdefault("volumes", []).append(
                        {"name": "tls", "secret": {"secretName": "federation-tls"}}
                    )
                    pod["containers"][0].setdefault("volumeMounts", []).append(
                        {"name": "tls", "mountPath": "/tls", "readOnly": True}
                    )
        stateful = [o for o in objects if o["kind"] == "StatefulSet"]
        apply(cfg, stateful)
        for obj in stateful:
            wait_workload(cfg, obj)
        for obj in objects:
            if obj["kind"] == "Job" and obj["metadata"]["name"] in {
                "migrate",
                "storage-init",
            }:
                job(cfg, obj)
                if obj["metadata"]["name"] == "migrate":
                    last_job = obj
                elif namespace == "kaede-alpha":
                    alpha_storage = obj
        apps = [
            o
            for o in objects
            if o["kind"] == "Deployment"
            and o["metadata"]["name"]
            in {
                "api",
                "gateway",
                "public",
                "worker",
                "scheduler",
                *(["caddy"] if tls else []),
            }
        ]
        apply(cfg, apps)
        deployed.append((dict(cfg), apps))
    if tls:
        edge_cfg = dict(cfg, namespace="kaede-alpha")
        apply(edge_cfg, [edge[-1]])
        wait_workload(edge_cfg, edge[-1])
    for instance_cfg, apps in deployed:
        for obj in apps:
            wait_workload(instance_cfg, obj)
    extra = {
        "KAEDE_DOMAIN": "validation.localhost",
        "KAEDE_ENVIRONMENT": "test",
        "KAEDE_SERVICE_ROLE": "full",
        "KAEDE_SECRET_KEY": sets["kaede-alpha"]["KAEDE_SECRET_KEY"],
        "KAEDE_DATABASE_URL": "postgresql+asyncpg://kaede:kaede@postgres.kaede-alpha.svc.cluster.local:5432/kaede",
        "KAEDE_DRAGONFLY_URL": "redis://:schema-validation-dragonfly-secret@dragonfly.kaede-alpha.svc.cluster.local:6379/0",
        "ALPHA_URL": "https://alpha.localhost"
        if tls
        else "http://api.kaede-alpha.svc.cluster.local:8000",
        "BETA_URL": "https://beta.localhost"
        if tls
        else "http://api.kaede-beta.svc.cluster.local:8000",
        "ALPHA_DATABASE_URL": "postgresql+asyncpg://kaede:kaede@postgres.kaede-alpha.svc.cluster.local:5432/kaede",
        "BETA_DATABASE_URL": "postgresql+asyncpg://kaede:kaede@postgres.kaede-beta.svc.cluster.local:5432/kaede",
        "BETA_DRAGONFLY_URL": "redis://:schema-validation-dragonfly-secret@dragonfly.kaede-beta.svc.cluster.local:6379/0",
        "BETA_BOT_GATEWAY_URL": "ws://api.kaede-beta.svc.cluster.local:8000/api/v1/bots/gateway",
    }
    # Only the disposable verification jobs may query both databases.
    runner_namespace = cfg["namespace"]
    for namespace in sets:
        apply(
            dict(cfg, namespace=namespace),
            [
                data_access_policy(
                    namespace,
                    target,
                    port,
                    ["federation-check"],
                    source_namespace=runner_namespace,
                    name=f"{target}-federation-check",
                )
                for target, port in (("postgres", 5432), ("dragonfly", 6379))
            ],
        )
    if tls:
        extra["TLS_CA_FILE"] = "/tls/ca.crt"
    job(
        cfg,
        test_job(
            last_job,
            "federation-check",
            ["python", "-m", "scripts.verify_federation"],
            backend,
            extra,
        ),
    )

    if not tls:
        # Run after the baseline checks so the synthetic guilds cannot
        # change their counts. Keep Garage credentials in the alpha namespace
        # by inheriting the storage-init job's Secret reference.
        if alpha_storage is None:
            raise RuntimeError("missing alpha storage fixture")
        runner = "kaede-alpha"
        name = "guild-delivery-check"
        marker = secrets.token_hex(16)
        for namespace in sets:
            targets = [("postgres", 5432), ("dragonfly", 6379)]
            if namespace == runner:
                targets.append(("garage", 3900))
            apply(
                dict(cfg, namespace=namespace),
                [
                    data_access_policy(
                        namespace, target, port, [name],
                        source_namespace=runner, name=f"{target}-{name}",
                    )
                    for target, port in targets
                ],
            )
        job(
            dict(cfg, namespace=runner),
            test_job(
                alpha_storage,
                name,
                ["python", "-m", "scripts.verify_guild_delivery"],
                backend,
                extra | {
                    "KAEDE_DOMAIN": "alpha.localhost",
                    "PROXY_TEST_MARKER": marker,
                    "KAEDE_FEDERATION_PEER_OVERRIDES": sets[runner]["KAEDE_FEDERATION_PEER_OVERRIDES"],
                    "KAEDE_MEDIA_SCAN_ENABLED": "false",
                },
            ),
        )

        measure_proxy_reads(dict(cfg, namespace=runner), name)
        # The subscriber must prove recoverability with its own signing key.
        # Restart its API after eviction, then stop the disposable authority.
        subscriber = dict(cfg, namespace="kaede-beta")
        # The fixture uploads one pixel on alpha. An orphaned copy on beta
        # would survive even if its database record had been removed.
        # S3-created aliases are local to the access key. The Garage CLI
        # resolves these buckets by ID, including any without global aliases.
        garage = ("exec", "statefulset/garage", "--", "/garage", "bucket")
        listing = kubectl(subscriber, *garage, "list", capture=True)
        buckets = {row.split()[0] for row in listing.splitlines()[1:] if row.strip()}
        if len(buckets) != 3:
            raise RuntimeError("Expected all three subscriber media buckets")
        for namespace, bucket, expected in [
            (runner, "kaede-attachments", 1),
            *(("kaede-beta", bucket_id, 0) for bucket_id in buckets),
        ]:
            info = kubectl(
                dict(cfg, namespace=namespace), *garage, "info", bucket, capture=True,
            )
            counts = [line.split() for line in info.splitlines() if line.startswith("Objects:")]
            if counts != [["Objects:", str(expected)]]:
                raise RuntimeError(f"Expected {expected} objects in {namespace}/{bucket}")
        print("Proxy attachment stored only on the authority", flush=True)

        def check_proxy_storage() -> None:
            # Inspect logical backups in memory, including tables outside the ORM.
            # Prove that each marker is visible in the authority's export first.
            for namespace in (runner, "kaede-beta"):
                dump = kubectl(
                    dict(cfg, namespace=namespace), "exec", "statefulset/postgres", "--",
                    "pg_dump", "-U", "kaede", "-d", "kaede", "--data-only", capture=True,
                )
                if namespace == runner:
                    for suffix in (" 0 ", " outbound", "-pixel.png"):
                        if marker + suffix not in dump:
                            raise RuntimeError("Proxy fixture missing from authority backup")
                    if marker + " offline" in dump:
                        raise RuntimeError("Rejected proxy write reached the authority")
                elif marker in dump:
                    raise RuntimeError("Proxy content retained in subscriber backup")
            logs = kubectl(
                subscriber, "logs", "-l", "app in (api,gateway,public,worker,scheduler)",
                "--all-containers=true", "--tail=-1", capture=True,
            )
            if not logs.strip() or marker in logs:
                raise RuntimeError("Subscriber service logs unavailable or contain proxy content")
            print("Proxy backup and service log checks passed", flush=True)

        # The API restart removes the original pods and their logs.
        check_proxy_storage()
        name = "rolling-cache-check"
        apply(subscriber, [
            data_access_policy("kaede-beta", target, port, [name], name=f"{target}-{name}")
            for target, port in (("postgres", 5432), ("dragonfly", 6379))
        ])
        values = sets["kaede-beta"]
        home = dict(cfg, namespace="kaede-alpha")
        for phase in ("evict", "reopen", "offline", "recover"):
            if phase == "reopen":
                kubectl(subscriber, "rollout", "restart", "deployment/api")
                kubectl(subscriber, "rollout", "status", "deployment/api", "--timeout=240s")
            if phase == "offline":
                kubectl(home, "scale", "deployment/api", "--replicas=0")
                kubectl(home, "wait", "--for=delete", "pod", "-l", "app=api", "--timeout=180s")
            if phase == "recover":
                kubectl(home, "scale", "deployment/api", "--replicas=1")
                kubectl(home, "rollout", "status", "deployment/api", "--timeout=240s")
            job(
                subscriber,
                test_job(
                    last_job,
                    name,
                    ["python", "-m", "scripts.verify_guild_delivery", phase],
                    backend,
                    extra | {
                        "KAEDE_DOMAIN": "beta.localhost",
                        "PROXY_TEST_MARKER": marker,
                        "KAEDE_SECRET_KEY": values["KAEDE_SECRET_KEY"],
                        "KAEDE_DATABASE_URL": extra["BETA_DATABASE_URL"],
                        "KAEDE_DRAGONFLY_URL": extra["BETA_DRAGONFLY_URL"],
                        "KAEDE_FEDERATION_PEER_OVERRIDES": values["KAEDE_FEDERATION_PEER_OVERRIDES"],
                        "KAEDE_MEDIA_SCAN_ENABLED": "false",
                    },
                ),
            )
        check_proxy_storage()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "check",
            "test",
            "audit",
            "migration",
            *COMMANDS,
            "federation-check",
            "federation-tls-check",
        ],
    )
    run_check(parser.parse_args().action)
