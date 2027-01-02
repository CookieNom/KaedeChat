from contextlib import chdir
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha"))
import recover


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "broker.json"
        self.nodes = {str(n): f"10.0.0.{n}" for n in (1, 2, 3)}
        self.state = dict(
            nodes=self.nodes,
            primary="1",
            observed=time.time(),
            runs={n: n * 40 for n in self.nodes},
        )
        self.live = {
            n: dict(
                role="slave",
                run_id=n * 40,
                master_host="10.0.0.1",
                master_port="6379",
                master_link_status="up",
                master_sync_in_progress="0",
                slave_read_only="1",
                master_replid="1" * 40,
                slave_repl_offset="102",
            )
            for n in ("2", "3")
        }

    def run_pass(self):
        return recover.reconcile(self.nodes, self.state, None, self.path)

    def test_corrupt_broker_state_does_not_block_storage_or_reinitialize(self):
        with (
            chdir(self.path.parent),
            patch.object(sys, "argv", ["recover.py", "--token-file", "unused"]),
            patch.object(recover, "repair_storage") as storage,
            patch.object(recover, "snapshot") as snapshot,
        ):
            Path("nodes.json").write_text(json.dumps(self.nodes))
            for raw in (
                "{",
                "null",
                json.dumps(dict(self.state, runs={"1": "1" * 40})),
            ):
                self.path.write_text(raw)
                with self.assertRaisesRegex(SystemExit, "^broker:"):
                    recover.main()
                storage.assert_called_once_with(self.nodes, Path("garage.json"), None)
                storage.reset_mock()
                snapshot.assert_not_called()
                self.assertEqual(self.path.read_text(), raw)

    def test_missing_stale_or_divergent_replicas_cannot_promote(self):
        for field, value in [
            ("role", "master"),
            ("master_host", "10.0.0.3"),
            ("slave_repl_offset", "103"),
            ("master_sync_in_progress", "1"),
            ("master_replid", "a" * 40),
            ("run_id", "b" * 40),
            ("slave_read_only", "0"),
        ]:
            with self.subTest(field=field), patch.dict(self.live["2"], {field: value}):
                self.assertIsNone(recover.candidate(self.nodes, self.live, self.state))
        self.assertIsNone(
            recover.candidate(self.nodes, {"2": self.live["2"]}, self.state)
        )
        # Dragonfly can omit the offset while reconnecting to a rebooted host.
        with patch.dict(self.live["2"]):
            del self.live["2"]["slave_repl_offset"]
            self.assertIsNone(recover.candidate(self.nodes, self.live, self.state))
        self.state["observed"] -= 181
        self.assertIsNone(recover.candidate(self.nodes, self.live, self.state))

    def test_network_loss_and_reappearing_primary_do_not_authorize_promotion(self):
        for observations in [[False], [True, False]]:
            with (
                patch.object(recover, "snapshot", return_value=self.live),
                patch.object(recover, "powered_off", side_effect=observations),
                patch.object(recover, "broker") as broker,
            ):
                with self.assertRaises(RuntimeError):
                    self.run_pass()
                broker.assert_not_called()
                self.assertFalse(self.path.exists())

    def test_matching_replica_offsets_must_be_stable_across_fencing_checks(self):
        changed = {
            node: dict(info, slave_repl_offset="101")
            for node, info in self.live.items()
        }
        with (
            patch.object(recover, "snapshot", side_effect=[self.live, changed]),
            patch.object(recover, "powered_off", return_value=True),
            patch.object(recover, "broker") as broker,
        ):
            with self.assertRaisesRegex(RuntimeError, "changed before promotion"):
                self.run_pass()
            broker.assert_not_called()
            self.assertFalse(self.path.exists())

    def test_promote_only_once_and_reattach_survivor(self):
        with (
            patch.object(
                recover,
                "inspect_node",
                return_value=dict(role="master", run_id="2" * 40),
            ),
            patch.object(recover, "snapshot", return_value=self.live),
            patch.object(recover, "powered_off", return_value=True),
            patch.object(recover, "broker", return_value="OK") as broker,
        ):
            self.assertFalse(self.run_pass())
            self.assertEqual(
                broker.call_args_list,
                [
                    call("2", "10.0.0.2", "REPLICAOF", "NO", "ONE", expected="2" * 40),
                    call(
                        "3",
                        "10.0.0.3",
                        "REPLICAOF",
                        "10.0.0.2",
                        "6379",
                        expected="3" * 40,
                    ),
                ],
            )
            self.state = recover.load_broker(self.path, self.nodes)
            self.assertEqual(self.state["primary"], "2")
            broker.reset_mock()
            with self.assertRaises(RuntimeError):
                self.run_pass()
            broker.assert_not_called()

    def test_fast_reboot_requires_stable_new_boot_and_quarantined_process(self):
        before = "11111111-1111-4111-8111-111111111111"
        after = "22222222-2222-4222-8222-222222222222"
        self.live["1"] = dict(role="master", run_id="1" * 40, host_boot_id=before)
        with patch.object(recover, "snapshot", return_value=self.live):
            self.assertTrue(self.run_pass())
        self.state = recover.load_broker(self.path, self.nodes)
        self.assertEqual(self.state["boot_id"], before)
        self.live["1"] = dict(
            self.live["2"],
            run_id="a" * 40,
            host_boot_id=after,
            master_host="127.0.0.1",
            master_port="1",
            master_link_status="down",
            master_replid="",
        )
        with patch.object(recover, "broker", return_value="OK") as broker:
            for field, value in (
                ("host_boot_id", before),
                ("host_boot_id", ""),
                ("run_id", "1" * 40),
                ("slave_read_only", "0"),
                ("master_host", self.nodes["2"]),
                ("master_port", "6379"),
                ("master_link_status", "up"),
                ("master_replid", "2" * 40),
            ):
                with (
                    self.subTest(field=field, value=value),
                    patch.dict(self.live["1"], {field: value}),
                    patch.object(recover, "snapshot", return_value=self.live),
                    self.assertRaisesRegex(RuntimeError, "no fenced"),
                ):
                    self.run_pass()
            changed = {**self.live, "1": dict(self.live["1"], run_id="b" * 40)}
            with (
                patch.object(recover, "snapshot", side_effect=[self.live, changed]),
                self.assertRaisesRegex(RuntimeError, "changed before promotion"),
            ):
                self.run_pass()
            broker.assert_not_called()
            with (
                patch.object(recover, "snapshot", return_value=self.live),
                patch.object(
                    recover,
                    "inspect_node",
                    return_value=dict(role="master", run_id="2" * 40),
                ),
            ):
                self.assertFalse(self.run_pass())
            self.assertEqual(recover.load_broker(self.path, self.nodes)["primary"], "2")
            broker.assert_any_call(
                "1",
                self.nodes["1"],
                "REPLICAOF",
                self.nodes["2"],
                "6379",
                expected="a" * 40,
            )

    def test_rebooted_primary_is_quarantined_until_synchronized(self):
        self.live["1"] = dict(
            self.live["2"], run_id="a" * 40, master_host="127.0.0.1", master_port="1"
        )
        self.live["2"]["role"] = "master"
        self.live["3"].update(master_host="10.0.0.2", master_replid="2" * 40)
        self.state["primary"] = "2"
        with (
            patch.object(recover, "snapshot", return_value=self.live),
            patch.object(recover, "broker", return_value="OK") as broker,
        ):
            self.assertFalse(self.run_pass())
            broker.assert_called_once_with(
                "1", "10.0.0.1", "REPLICAOF", "10.0.0.2", "6379", expected="a" * 40
            )
            self.assertFalse(self.path.exists())
            self.live["1"].update(
                master_host="10.0.0.2", master_port="6379", master_replid="2" * 40
            )
            self.assertTrue(self.run_pass())
            self.assertEqual(json.loads(self.path.read_text())["runs"]["1"], "a" * 40)

    def test_garage_waits_for_membership_and_repairs_once_per_restart(self):
        path = self.path.with_name("garage.json")
        members = " ".join(f"{addr}:3901" for addr in self.nodes.values())
        with (
            patch.object(recover, "garage_start", return_value="boot"),
            patch.object(recover, "ssh", return_value=members + " FAILED NODES") as ssh,
        ):
            for status in (
                members + " FAILED NODES",
                members.replace("10.0.0.1:3901", "110.0.0.1:3901"),
                members.replace("10.0.0.1:3901", "10.0.0.1:39010"),
            ):
                with self.subTest(status=status):
                    ssh.return_value = status
                    with self.assertRaises(RuntimeError):
                        recover.repair_storage(self.nodes, path)
                    self.assertFalse(path.exists())
            ssh.reset_mock()
            ssh.return_value = members
            recover.repair_storage(self.nodes, path)
            recover.repair_storage(self.nodes, path)
            self.assertEqual(
                ssh.call_args_list,
                [
                    call(node, "docker exec garage /garage " + command)
                    for command in (
                        "status",
                        "repair --yes tables",
                        "repair --yes blocks",
                    )
                    for node in self.nodes
                ],
            )

    def test_garage_resumes_only_unconfirmed_repairs_until_next_restart(self):
        path = self.path.with_name("garage.json")
        members = " ".join(f"{addr}:3901" for addr in self.nodes.values())
        requests = []
        starts = dict.fromkeys(self.nodes, "boot")
        fail_first_host = True

        def remote(node, command):
            if command.endswith(" status"):
                return members
            requests.append((node, command.split()[-1]))
            if node == "1" and fail_first_host:
                raise TimeoutError

        with (
            patch.object(recover, "garage_start", side_effect=starts.get),
            patch.object(recover, "ssh", side_effect=remote),
        ):
            with self.assertRaisesRegex(RuntimeError, "1"):
                recover.repair_storage(self.nodes, path)
            self.assertEqual(
                requests,
                [
                    ("1", "tables"),
                    ("2", "tables"),
                    ("3", "tables"),
                    ("2", "blocks"),
                    ("3", "blocks"),
                ],
            )
            # Resume from disk after a controller restart, even if inventory
            # order changed. The failed host must retry tables before blocks.
            fail_first_host = False
            requests.clear()
            recover.repair_storage(dict(reversed(self.nodes.items())), path)
            self.assertEqual(requests, [("1", "tables"), ("1", "blocks")])
            starts["3"] = "new"
            requests.clear()
            recover.repair_storage(self.nodes, path)
            self.assertEqual(
                requests, [(n, job) for job in ("tables", "blocks") for n in self.nodes]
            )

    def test_uncertain_promotion_never_reparents_or_elects_another_replica(self):
        with (
            patch.object(recover, "snapshot", return_value=self.live),
            patch.object(recover, "powered_off", return_value=True),
            patch.object(recover, "broker", side_effect=TimeoutError) as broker,
        ):
            with self.assertRaises(TimeoutError):
                self.run_pass()
            self.state = json.loads(self.path.read_text())
            with self.assertRaises(RuntimeError):
                self.run_pass()
            broker.assert_called_once_with(
                "2", "10.0.0.2", "REPLICAOF", "NO", "ONE", expected="2" * 40
            )

    def test_provider_requires_matching_server_and_private_address(self):
        token = self.path.with_name("token")
        token.write_text("example")
        with patch.object(recover.http.client, "HTTPSConnection") as client:
            response = client.return_value.getresponse.return_value
            response.status = 200
            for server_id, address, status, expected in [
                (1, self.nodes["1"], "off", True),
                (2, self.nodes["1"], "off", False),
                (1, self.nodes["2"], "off", False),
                (1, self.nodes["1"], "running", False),
            ]:
                response.read.return_value = json.dumps(
                    {
                        "server": {
                            "id": server_id,
                            "status": status,
                            "private_net": [{"ip": address}],
                        }
                    }
                )
                self.assertEqual(
                    recover.powered_off("1", self.nodes["1"], token), expected
                )
            response.status = 401
            self.assertFalse(recover.powered_off("1", self.nodes["1"], token))

    def test_rpc_expiry_needs_prior_membership_and_provider_confirmation(self):
        path = self.path.with_name("garage.json")
        token = self.path.with_name("token")
        with (
            patch.object(
                recover,
                "garage_start",
                side_effect=lambda n: None if n == "1" else "boot",
            ),
            patch.object(recover, "powered_off", side_effect=[False, True]) as fence,
            patch.object(recover, "ssh") as ssh,
        ):
            with self.assertRaises(RuntimeError):
                recover.repair_storage(self.nodes, path, token)
            fence.assert_not_called()
            path.write_text(
                json.dumps(
                    {"nodes": self.nodes, "starts": {key: "boot" for key in self.nodes}}
                )
            )
            with self.assertRaises(RuntimeError):
                recover.repair_storage(self.nodes, path, token)
            ssh.assert_not_called()
            with self.assertRaises(RuntimeError):
                recover.repair_storage(self.nodes, path, token)
            self.assertEqual(ssh.call_count, 2)
            for node, command in (c.args for c in ssh.call_args_list):
                self.assertIn(node, ("2", "3"))
                self.assertIn(f"src {self.nodes[node]} dst 10.0.0.1 ", command)
                self.assertIn("sport = :3901 or dport = :3901", command)
