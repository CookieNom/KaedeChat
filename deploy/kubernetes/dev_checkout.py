"""Checkout-scoped Tilt launcher for existing development nodes and optional CNPG."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from dev import K3S_IMAGE, api_address, instances
from manage import run
from stack import ROOT, digest

def cluster_name(federation: bool = False) -> str:
    return f"kaede-{'federation' if federation else 'dev'}-{digest(str(ROOT))[:8]}"


def create_cluster(federation: bool, env_file: Path | None = None) -> None:
    name = cluster_name(federation)
    existing = json.loads(
        run(["k3d", "cluster", "list", "-o", "json"], capture=True) or "[]"
    )
    if any(c["name"] == name for c in existing):
        run(["k3d", "cluster", "start", name])
        return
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
    for index, (namespace, values) in enumerate(
        instances(federation, env_file).items()
    ):
        host_port = (
            int(
                os.environ.get(
                    "DEV_HTTP_PORT", values.get("KAEDE_CADDY_HOST_PORT", "28081")
                )
            )
            + index * 100
        )
        api_host_port = (
            host_port + 1
            if federation or "DEV_HTTP_PORT" in os.environ
            else int(values.get("KAEDE_API_HOST_PORT", str(host_port + 1)))
        )
        node_port = 30080 + index * 100
        args += [
            "--port",
            f"127.0.0.1:{host_port}:{node_port}@server:0:direct",
            "--port",
            f"127.0.0.1:{api_host_port}:{node_port + 2}@server:0:direct",
        ]
        if values.get("KAEDE_VOICE_ENABLED") == "true":
            for key, default, protocol in (
                ("LIVEKIT_RTC_TCP_PORT", "7881", "tcp"),
                ("LIVEKIT_RTC_UDP_PORT", "7882", "udp"),
                ("LIVEKIT_TURN_TLS_PORT", "5349", "tcp"),
                ("KAEDE_TURN_UDP_PORT", "13478", "udp"),
            ):
                port = values.get(key, default)
                args += ["--port", f"{port}:{port}/{protocol}@server:0:direct"]
            for key in ("LIVEKIT_TURN_CERT_PATH", "LIVEKIT_TURN_KEY_PATH"):
                if values.get(key):
                    args += [
                        "--volume",
                        f"{Path(values[key]).resolve()}:{values[key]}:ro@server:0",
                    ]
        if values.get("KAEDE_VENDOR_DIR"):
            path = values["KAEDE_VENDOR_DIR"]
            mount = f"{path}:{path}:ro@server:0"
            if mount not in args:
                args += ["--volume", mount]
        if values.get("KAEDE_PHOTODNA_ENABLED") == "true" and values.get(
            "PHOTODNA_EDGEHASHGENERATOR"
        ):
            path = values["PHOTODNA_EDGEHASHGENERATOR"]
            args += ["--volume", f"{path}:{path}:ro@server:0"]
    run(args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "up",
            "down",
            "logs",
            "cluster",
            "prune",
        ],
    )
    parser.add_argument("--federation", action="store_true")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--cnpg", action="store_true")
    parser.add_argument("--foreground", action="store_true")
    args = parser.parse_args()
    name = cluster_name(args.federation)
    unit = f"{name}-tilt.service"
    if args.action == "prune":
        # Only this checkout's single dev node; never use the active kubecontext.
        run(["docker", "exec", f"k3d-{name}-server-0", "crictl", "rmi", "--prune"])
    elif args.action == "logs":
        run(["journalctl", "--user", "--unit", unit, "--follow", "--lines=100"])
    elif args.action == "down":
        # Stop node containers instead of deleting namespaces/PVCs. Tilt down
        # deletes resources, so it is deliberately not used for this command.
        if (
            subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", unit]
            ).returncode
            == 0
        ):
            run(["systemctl", "--user", "stop", unit])
        run(["k3d", "cluster", "stop", name])
    else:
        create_cluster(args.federation, args.env_file)
        target = ROOT / (
            ".kaede-federation-kubeconfig"
            if args.federation
            else ".kaede-dev-kubeconfig"
        )
        target.touch(mode=0o600, exist_ok=True)
        target.chmod(0o600)
        target.write_text(run(["k3d", "kubeconfig", "get", name], capture=True))
        if args.action == "up":
            if (
                subprocess.run(
                    ["systemctl", "--user", "is-active", "--quiet", unit]
                ).returncode
                == 0
            ):
                print("Tilt is already running in the background.")
                return
            env = dict(os.environ, KUBECONFIG=str(target))
            prepare = [str(ROOT / ".kaede-tools/bin/kaedectl"), "dev", "prepare-db"]
            if args.federation:
                prepare.append("--federation")
            if args.cnpg:
                prepare += ["--cnpg", "--yes"]
            retained = subprocess.check_output(prepare, env=env, cwd=ROOT, text=True).strip()
            command = [
                shutil.which("tilt") or "tilt",
                "up",
                "--file",
                str(ROOT / "Tiltfile"),
                "--port",
                os.environ.get("TILT_PORT", "10351" if args.federation else "10350"),
                "--stream=true",
                "--",
                "--federation=" + str(args.federation).lower(),
            ]
            if args.cnpg:
                command += ["--cnpg=true"]
            if retained:
                command += ["--retain-postgres=" + retained]
            if args.env_file:
                command += ["--env-file=" + str(args.env_file.resolve())]
            if args.foreground:
                subprocess.run(command, env=env, check=True)
            else:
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
                        "PATH=" + env["PATH"],
                        "--setenv",
                        "KUBECONFIG=" + str(target),
                        *(["--setenv", "DEV_HTTP_PORT=" + env["DEV_HTTP_PORT"]]
                          if "DEV_HTTP_PORT" in env else []),
                        *command,
                    ]
                )
                print("Tilt started in the background. Builds continue asynchronously.")
                print(
                    "Logs: make dev"
                    + ("-federation" if args.federation else "")
                    + "-logs"
                )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"Development setup failed: {error}", file=sys.stderr)
        sys.exit(1)
