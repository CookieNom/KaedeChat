"""Registry and cleanup for dev.py. Also installed standalone for removed worktrees."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

LABEL = "chat.kaede.dev.owner"
ROOT = Path(__file__).resolve().parents[2]


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def git(root, *args):
    return output("git", "-C", str(root), *args)


def identity(root=ROOT):
    repo = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    branch = git(root, "branch", "--show-current") or "@" + git(
        root, "rev-parse", "HEAD"
    )
    return repo, branch


def name_for(repo, branch, worktree, federation):
    key = [repo, branch, "" if branch == "main" else worktree, federation]
    suffix = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
    return "kaede-local-" + suffix


def directory(repo):
    key = hashlib.sha256(repo.encode()).hexdigest()[:16]
    return Path.home() / ".local/state/kaede" / key


def atomic(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    Path(tmp.name).replace(path)


def save(home, env):
    atomic(home / (env["name"] + ".json"), json.dumps(env))


@contextmanager
def lock(home, key, *, wait=True, shared=False):
    home.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (home / (key + ".lock")).open("a") as handle:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(handle, mode | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            yield handle


def install(home):
    # A checkout can switch branches or disappear while its environments still exist.
    script = home / "cleanup.py"
    atomic(script, Path(__file__).read_text())
    unit = "kaede-clean-" + home.name
    units = Path.home() / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    interval = int(os.getenv("DEV_CHECK_MINUTES", "15"))
    if interval < 1:
        raise ValueError("DEV_CHECK_MINUTES must be positive")
    command = str(script).replace("%", "%%").replace('"', '\\"')
    files = {
        ".service": f'[Service]\nType=oneshot\nExecStart=/usr/bin/python3 "{command}"\n',
        ".timer": f"[Timer]\nOnStartupSec=1min\nOnUnitActiveSec={interval}min\nAccuracySec=10s\n[Install]\nWantedBy=timers.target\n",
    }
    changed = False
    for extension, content in files.items():
        path = units / (unit + extension)
        if not path.exists() or path.read_text() != content:
            atomic(path, content)
            changed = True
    if changed:
        output("systemctl", "--user", "daemon-reload")
    output("systemctl", "--user", "enable", "--now", unit + ".timer")
    if changed:
        output("systemctl", "--user", "restart", unit + ".timer")


def inspect_node(env):
    name = env["name"]
    if name != name_for(env["repo"], env["branch"], env["worktree"], env["federation"]):
        raise ValueError("Registry identity mismatch")
    node = json.loads(
        output("docker", "container", "inspect", "k3d-" + name + "-server-0")
    )[0]
    labels = node["Config"]["Labels"]
    if labels.get(LABEL) != env["owner"] or labels.get("k3d.cluster") != name:
        raise ValueError(f"{name}: missing ownership label")
    network = node["NetworkSettings"]["Networks"]["k3d-" + name]["NetworkID"]
    volumes = sorted(m["Name"] for m in node["Mounts"] if m["Type"] == "volume")
    image_volume = "k3d-" + name + "-images"
    volumes.remove(image_volume)
    image = json.loads(output("docker", "volume", "inspect", image_volume))[0]
    if (image["Labels"] or {}).get("k3d.cluster") != name:
        raise ValueError("Unowned image storage")
    if any(not re.fullmatch("[0-9a-f]{64}", v) for v in volumes):
        raise ValueError("Unexpected named storage")
    actual = dict(
        node=node["Id"],
        network=network,
        volumes=volumes,
        image_created=image["CreatedAt"],
    )
    if "node" not in env:
        env.update(actual)
    elif any(env[k] != v for k, v in actual.items()):
        raise ValueError(f"{name}: node, network or storage ownership changed")
    return node["State"]["Running"]


def traffic(env, now):
    # The only public entry points are the Caddy and direct API NodePorts.
    # Pod probes and in-cluster Service traffic never traverse these rules.
    rules = output(
        "docker",
        "exec",
        env["node"],
        "iptables",
        "-t",
        "nat",
        "-nvxL",
        "KUBE-NODEPORTS",
    )
    packets = sum(
        int(line.split()[0])
        for line in rules.splitlines()
        if re.search(r"\bdpt:30[01]8[02]\b", line)
    )
    # Count persistent interactive sessions too, even when no new connection
    # was opened this interval. Only match the original destination.
    connections = subprocess.check_output(
        [
            "docker",
            "exec",
            env["node"],
            "conntrack",
            "-L",
            "-p",
            "tcp",
            "--state",
            "ESTABLISHED",
        ],
        text=True,
        stderr=subprocess.DEVNULL,
    )
    connected = any(
        re.search(r"\bdport=30[01]8[02]\b", line.split("src=", 2)[1])
        for line in connections.splitlines()
        if "src=" in line
    )
    if connected or packets != env.get("packets", 0):
        env.update(packets=packets, last=now)


def retired(env):
    branch = env["branch"]
    if branch.startswith("@"):
        return False
    repo = env["repo"]
    refs = git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()
    ref = "refs/heads/" + branch
    if "refs/heads/main" not in refs:
        return False
    if ref not in refs:
        return True
    # A new branch based on main is not evidence of a completed merge.
    main = git(repo, "rev-parse", "refs/heads/main")
    return (
        git(repo, "rev-parse", ref) != main or env.get("initial_main", main) != main
    ) and ref in git(
        repo, "for-each-ref", "--merged=refs/heads/main", "--format=%(refname)", ref
    ).splitlines()


def decision(env, running, now, *, capacity=False):
    if env["branch"] == "main" or env["pinned"]:
        return "protected"
    idle = now - env["last"]
    if capacity:
        return "stop" if running and idle >= env["grace"] else "keep"
    if idle >= env["expire"] or (idle >= env["idle"] and retired(env)):
        return "delete"
    return "stop" if running and idle >= env["idle"] else "keep"


def stop_tilt(env):
    unit = env["name"] + "-tilt.service"
    if (
        output("systemctl", "--user", "show", "-p", "LoadState", "--value", unit)
        == "loaded"
    ):
        output("systemctl", "--user", "stop", unit)


def stop(home, env, delete=False):
    running = inspect_node(env)
    stop_tilt(env)
    if running:
        output("docker", "stop", "-t", "60", env["node"])
    if delete:
        inspect_node(env)
        # Docker removes only this exact node's anonymous,
        # unshared volumes. Never delete bind mounts or select volumes by prefix.
        network = json.loads(output("docker", "network", "inspect", env["network"]))[0]
        if (
            network["Name"] != "k3d-" + env["name"]
            or network["Containers"]
            or network["Labels"].get(LABEL) != env["owner"]
        ):
            raise ValueError("Unexpected network ownership or attached containers")
        output("docker", "rm", "-v", env["node"])
        output("docker", "network", "rm", env["network"])
        image = "k3d-" + env["name"] + "-images"
        if not output("docker", "ps", "-aq", "--filter", "volume=" + image):
            output("docker", "volume", "rm", image)
        for suffix in (
            ".kubeconfig",
            ".kaede-dev.lineage",
            ".kaede-alpha.lineage",
            ".kaede-beta.lineage",
            ".json",
        ):
            (home / (env["name"] + suffix)).unlink(missing_ok=True)


def records(home):
    for path in home.glob("kaede-local-*.json"):
        env = json.loads(path.read_text())
        if (
            path.stem != env["name"]
            or not re.fullmatch("kaede-local-[0-9a-f]{16}", path.stem)
            or directory(env["repo"]) != home
            or not env.get("node")
            or not env.get("owner")
        ):
            raise ValueError(f"Unverified environment record {path}")
        yield env


def sweep(home, action, name=None, limit=0):
    """Caller holds the registry lock. Never wait for an operation under that lock."""
    now = time.time()
    candidates = []
    running_count = 0
    for env in records(home):
        key = env["name"]
        if name and key != name:
            continue
        try:
            with lock(home, key, wait=False) as lease:
                running = inspect_node(env)
                running_count += int(running and env["branch"] != "main")
                if running and lease and env["branch"] != "main":
                    traffic(env, now)
                    if action != "preview":
                        save(home, env)
                plan = (
                    decision(env, running, now, capacity=bool(limit))
                    if lease
                    else "leased"
                )
                if limit:
                    if plan == "stop":
                        candidates.append(env)
                    continue
                usage = ""
                if running and action in ("status", "list"):
                    usage = output(
                        "docker",
                        "stats",
                        "--no-stream",
                        "--format",
                        "CPU={{.CPUPerc}} RAM={{.MemUsage}}",
                        env["node"],
                    )
                last = datetime.fromtimestamp(env["last"], timezone.utc).isoformat(
                    timespec="seconds"
                )
                print(
                    key,
                    env["branch"],
                    env["worktree"],
                    "running" if running else "stopped",
                    "federation" if env["federation"] else "single",
                    "port=",
                    env["port"],
                    "last=",
                    last,
                    "pinned=",
                    env["pinned"],
                    plan,
                    usage,
                )
                if action == "cleanup" and plan in ("stop", "delete"):
                    stop(home, env, plan == "delete")
        except (ValueError, KeyError, subprocess.CalledProcessError) as exc:
            if limit:
                raise
            print(f"{key}: preserving unverified environment: {exc}", file=sys.stderr)
    if limit:
        needed = running_count - limit + 1
        if needed > len(candidates):
            raise ValueError(
                "Feature limit reached. All remaining environments are active or protected."
            )
        for env in sorted(candidates, key=lambda e: e["last"])[: max(0, needed)]:
            with lock(home, env["name"], wait=False) as lease:
                if not lease:
                    raise ValueError("Environment became busy")
                traffic(env, time.time())
                save(home, env)
                if decision(env, True, time.time(), capacity=True) != "stop":
                    raise ValueError(
                        "Environment received new traffic. Retry when capacity is available."
                    )
                stop(home, env)


if __name__ == "__main__":
    state = Path(__file__).resolve().parent
    with lock(state, "registry"):
        sweep(state, "cleanup")
