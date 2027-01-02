"""One reconciliation pass for three dedicated Hetzner Dragonfly/Garage hosts."""

import argparse
import concurrent.futures
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time


def ssh(node, command):
    # Match the pinned SSH host to the provider ID before any mutation.
    result = subprocess.run(
        [
            "ssh",
            "-F",
            "sshconfig",
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            "-oConnectTimeout=4",
            f"data-{node}",
            f'test "$(cat /var/lib/cloud/data/instance-id)" = {node} && {command}',
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=12,
        check=True,
    )
    return result.stdout.strip()


def broker(node, address, *args, expected=None):
    # The password stays in the container, outside the SSH arguments and logs.
    cli = shlex.join(["redis-cli", "-h", address])
    command = 'export REDISCLI_AUTH="$DFLY_requirepass"; '
    if expected:
        # Run both commands inside the same container lifetime. A reboot
        # between observation and exec must not promote a new empty process.
        run = shlex.quote("run_id:" + expected)
        command += f"{cli} INFO server | tr -d '\\r' | grep -Fxq {run} && "
    command += cli + " " + shlex.join(args)
    remote = "docker exec dragonfly sh -c " + shlex.quote(command)
    if args == ("INFO",):
        remote = (
            "printf 'host_boot_id:' && cat /proc/sys/kernel/random/boot_id && " + remote
        )
    return ssh(node, remote)


def powered_off(node, address, token):
    conn = http.client.HTTPSConnection("api.hetzner.cloud", timeout=6)
    try:
        conn.request(
            "GET",
            f"/v1/servers/{node}",
            headers={"Authorization": "Bearer " + token.read_text().strip()},
        )
        response = conn.getresponse()
        if response.status != 200:
            return False
        server = json.load(response)["server"]
        return (
            str(server["id"]) == node
            and server["status"] == "off"
            and any(net["ip"] == address for net in server["private_net"])
        )
    finally:
        conn.close()


def inspect_node(node, address):
    try:
        result = broker(node, address, "INFO")
    except subprocess.SubprocessError:
        return None
    data = dict(line.split(":", 1) for line in result.splitlines() if ":" in line)
    if data.get("role") not in ("master", "slave") or not re.fullmatch(
        "[0-9a-f]{40}", data.get("run_id", "")
    ):
        raise RuntimeError(f"invalid Dragonfly state on {node}")
    return data


def snapshot(nodes):
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        results = pool.map(inspect_node, nodes, nodes.values())
        return {n: info for n, info in zip(nodes, results) if info is not None}


def synced(info, address, primary_id):
    return (
        info.get("role") == "slave"
        and info.get("master_host") == address
        and info.get("master_port") == "6379"
        and info.get("master_link_status") == "up"
        and info.get("master_sync_in_progress") == "0"
        and info.get("master_replid") == primary_id
        and info.get("slave_read_only") == "1"
    )


def candidate(nodes, live, state):
    old = state["primary"]
    # An unreachable machine is not evidence of fencing. Require BOTH surviving
    # processes from the last healthy cohort and matching replication history.
    if (
        set(live) != set(nodes) - {old}
        or not 0 <= time.time() - state["observed"] <= 180
    ):
        return None
    offsets = set()
    for node, info in live.items():
        if not (
            info.get("role") == "slave"
            and info["run_id"] == state["runs"][node]
            and info.get("master_host") == nodes[old]
            and info.get("master_port") == "6379"
            # TCP can still appear up after a hard power cut. Only provider state fences.
            and info.get("master_link_status") in ("up", "down")
            and info.get("master_sync_in_progress") == "0"
            and info.get("slave_read_only") == "1"
            and info.get("master_replid") == state["runs"][old]
        ):
            return None
        offsets.add(int(info.get("slave_repl_offset", "-1")))
    if len(offsets) == 1 and min(offsets) > 0:
        return min(live)
    return None


def fenced_candidate(nodes, live, state, token):
    old = state["primary"]
    survivors = live.copy()
    returning = survivors.pop(old, None)
    target = candidate(nodes, survivors, state)
    if not target:
        return None
    # Both replicas may agree within each snapshot while their common offset
    # changes between probes. Wait for a stable pair before promoting either.
    offset = survivors[target]["slave_repl_offset"]
    if returning is None:
        if powered_off(old, nodes[old], token):
            return target, offset, "provider confirmed power off"
        return None

    # A fast host reboot can occur entirely between passes. Require a new
    # kernel AND a fresh quarantined broker on the pinned host. A process
    # restart alone or a different replication source is ambiguous.
    before = state.get("boot_id", "")
    after = returning.get("host_boot_id", "")
    if (
        valid_boot_id(before)
        and valid_boot_id(after)
        and before != after
        and returning["run_id"] != state["runs"][old]
        and returning.get("role") == "slave"
        and returning.get("slave_read_only") == "1"
        and returning.get("master_host") == "127.0.0.1"
        and returning.get("master_port") == "1"
        and returning.get("master_link_status") == "down"
        and returning.get("master_sync_in_progress") == "0"
        and returning.get("master_replid") == ""
    ):
        return (
            target,
            offset,
            f"quarantined after reboot {after} ({returning['run_id']})",
        )
    return None


def valid_boot_id(value):
    return isinstance(value, str) and re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value
    )


def save(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def load_broker(path, nodes):
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    state = json.loads(raw)
    if (
        not isinstance(state, dict)
        or state.get("nodes") != nodes
        or not isinstance(state.get("primary"), str)
        or state["primary"] not in nodes
        or not isinstance(state.get("observed"), (float, int))
        or not isinstance(state.get("runs"), dict)
        or state["primary"] not in state["runs"]
        or not state["runs"].keys() <= nodes.keys()
        or (state["observed"] != 0 and state["runs"].keys() != nodes.keys())
        or not all(
            isinstance(run, str) and re.fullmatch("[0-9a-f]{40}", run)
            for run in state["runs"].values()
        )
    ):
        raise ValueError("invalid broker state or changed inventory, verify topology")
    return state


def reconcile(nodes, state, token, path):
    live = snapshot(nodes)
    runs = {node: info["run_id"] for node, info in live.items()}
    leaders = [n for n in live if live[n]["role"] == "master"]
    if state is None:
        if len(leaders) != 1 or len(live) != 3:
            raise RuntimeError(
                "need one primary and two healthy replicas to initialize"
            )
        primary = leaders[0]
    else:
        if state["nodes"] != nodes:
            raise RuntimeError(
                "inventory changed, verify topology before reinitializing"
            )
        primary = state["primary"]
        if not leaders:
            decision = fenced_candidate(nodes, live, state, token)
            if not decision:
                raise RuntimeError("no fenced primary with two eligible replicas")
            target, offset, evidence = decision
            if fenced_candidate(nodes, snapshot(nodes), state, token) != decision:
                raise RuntimeError("replication state changed before promotion")
            # Record an uncertain outcome before sending the command. A later
            # pass may follow this process but must never promote its peer.
            save(path, dict(nodes=nodes, primary=target, runs=runs, observed=0))
            if (
                broker(
                    target,
                    nodes[target],
                    "REPLICAOF",
                    "NO",
                    "ONE",
                    expected=runs[target],
                )
                != "OK"
            ):
                raise RuntimeError("promotion not confirmed")
            promoted = inspect_node(target, nodes[target])
            if (
                not promoted
                or promoted["role"] != "master"
                or promoted["run_id"] != runs[target]
            ):
                raise RuntimeError(
                    "promoted process changed, refusing to reparent replicas"
                )
            print(
                f"promoted {target} at offset {offset}, former primary {primary} {evidence}"
            )
            primary = target
        elif leaders != [primary] or runs[primary] != state["runs"][primary]:
            raise RuntimeError("unexpected writable process, refusing to reconfigure")

    healthy = len(live) == 3
    for node, info in live.items():
        if node == primary or synced(info, nodes[primary], runs[primary]):
            continue
        if state is None:
            raise RuntimeError("initialize only from a fully replicated topology")
        healthy = False
        if info.get("master_host") == nodes[primary]:
            continue
        if info.get("master_host") not in {*nodes.values(), "127.0.0.1"}:
            raise RuntimeError("unexpected replication source")
        if (
            broker(
                node,
                nodes[node],
                "REPLICAOF",
                nodes[primary],
                "6379",
                expected=runs[node],
            )
            != "OK"
        ):
            raise RuntimeError(f"could not attach {node}")
        print(f"attached {node} to {primary}")
    if healthy:
        save(
            path,
            dict(
                nodes=nodes,
                primary=primary,
                runs=runs,
                observed=time.time(),
                boot_id=live[primary].get("host_boot_id", ""),
            ),
        )
    return healthy


def garage_start(node):
    try:
        return ssh(
            node,
            "docker inspect -f '{{if .State.Running}}{{.State.StartedAt}}{{end}}' garage",
        )
    except subprocess.SubprocessError:
        return None


def repair_storage(nodes, path, token=None):
    # Never change layout, clear a repair queue or discard missing blocks.
    previous = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(previous, dict):
        raise ValueError("invalid Garage recovery state")
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        starts = dict(zip(nodes, pool.map(garage_start, nodes)))
    missing = [n for n in nodes if not starts[n]]
    if missing:
        # Garage may keep RPC sockets open for over a minute after a power cut.
        # Limit expiry to dedicated hosts from the previously observed layout.
        if token and len(missing) == 1 and previous.get("nodes") == nodes:
            lost = missing[0]
            if powered_off(lost, nodes[lost], token):
                for node in nodes:
                    if node != lost:
                        ssh(
                            node,
                            f"ss -Ktn state established src {nodes[node]} dst {nodes[lost]} "
                            "'( sport = :3901 or dport = :3901 )'",
                        )
                print(f"expired Garage RPC connections to powered-off server {lost}")
        raise RuntimeError("waiting for Garage hosts")
    current = dict(nodes=nodes, starts=starts)
    if current == previous:
        return
    endpoints = {f"{addr}:3901" for addr in nodes.values()}
    for node in nodes:
        status = ssh(node, "docker exec garage /garage status")
        if (
            "FAILED NODES" in status
            or "NO ROLE ASSIGNED" in status
            or "N/A" in status
            or not endpoints.issubset(status.split())
        ):
            raise RuntimeError("waiting for Garage membership")
    # An accepted repair can run for hours. Resume at the first unconfirmed
    # request on each host, only while the entire cohort is unchanged.
    accepted = {}
    if previous.get("nodes") == nodes and previous.get("starts") == starts:
        accepted = previous.get("accepted", {})
        if not isinstance(accepted, dict) or not all(
            n in nodes and job in ("tables", "blocks") for n, job in accepted.items()
        ):
            raise ValueError("invalid Garage repair progress")
    failures = []
    for job, prerequisite in (("tables", None), ("blocks", "tables")):
        for node in nodes:
            if accepted.get(node) != prerequisite:
                continue
            try:
                ssh(node, f"docker exec garage /garage repair --yes {job}")
            except (OSError, subprocess.SubprocessError):
                failures.append(f"{node} ({job})")
                continue
            accepted[node] = job
            save(path, dict(current, accepted=accepted))
    if failures:
        raise RuntimeError("unconfirmed Garage repair requests: " + ", ".join(failures))
    save(path, current)
    print("requested Garage table and block reconciliation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument(
        "--expire-rpc",
        action="store_true",
        help="expire Garage sockets to confirmed powered-off private hosts",
    )
    args = parser.parse_args()
    os.umask(0o077)
    nodes = json.loads(Path("nodes.json").read_text())
    if (
        not isinstance(nodes, dict)
        or len(nodes) != 3
        or len(set(nodes.values())) != 3
        or not all(
            re.fullmatch("[1-9][0-9]*", n)
            and str(ipaddress.IPv4Address(ip)) == ip
            and ipaddress.IPv4Address(ip).is_private
            and not ipaddress.IPv4Address(ip).is_loopback
            for n, ip in nodes.items()
        )
    ):
        raise SystemExit(
            "expected three provider IDs with distinct private IPv4 addresses"
        )
    with Path("recovery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = Path("broker.json")
        failures = []
        errors = (
            RuntimeError,
            OSError,
            ValueError,
            subprocess.SubprocessError,
            http.client.HTTPException,
        )
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            storage = pool.submit(
                repair_storage,
                nodes,
                Path("garage.json"),
                args.token_file if args.expire_rpc else None,
            )
            try:
                state = load_broker(path, nodes)
                if not reconcile(nodes, state, args.token_file, path):
                    failures.append("broker replication degraded")
            except errors as exc:
                failures.append(f"broker: {exc}")
            try:
                storage.result()
            except errors as exc:
                failures.append(f"storage: {exc}")
        if failures:
            raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
