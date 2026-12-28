import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kubernetes"))
import dev
import dev_lifecycle as life


class DevLifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = dict(
            repo="/repo",
            branch="feature/test",
            worktree="/wt",
            federation=False,
            last=0,
            idle=7200,
            expire=604800,
            grace=900,
            pinned=False,
            node="server",
            owner="owner",
            port=28081,
            tilt=10350,
        )
        self.env["name"] = life.name_for("/repo", "feature/test", "/wt", False)

    def test_worktrees_share_registry_but_not_feature_nodes_or_secrets(self):
        root = self.home / "repo"
        worktree = self.home / "other"
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        life.git(
            root,
            "-c",
            "user.name=QA",
            "-c",
            "user.email=qa@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "initial",
        )
        life.git(root, "worktree", "add", "-q", "-b", "feature", str(worktree))
        repo, branch = life.identity(root)
        other, feature = life.identity(worktree)
        self.assertEqual(repo, other)
        self.assertEqual(
            life.name_for(repo, branch, str(root), False),
            life.name_for(repo, branch, str(worktree), False),
        )
        self.assertNotEqual(
            life.name_for(repo, feature, str(root), False),
            life.name_for(other, feature, str(worktree), False),
        )
        self.assertNotEqual(
            life.name_for(repo, branch, str(root), False),
            life.name_for(repo, feature, str(root), False),
        )
        config = [
            dev.isolated_instances(self.env | dict(seed=k), None)["kaede-dev"]
            for k in ("a", "b")
        ]
        for key in (
            "KAEDE_DATABASE_URL",
            "KAEDE_DRAGONFLY_URL",
            "KAEDE_MEDIA_S3_SECRET_KEY",
            "KAEDE_SECRET_KEY",
        ):
            self.assertNotEqual(config[0][key], config[1][key])
        record = dict(
            repo=repo, branch=feature, initial_main=life.git(root, "rev-parse", "HEAD")
        )
        self.assertFalse(life.retired(record))
        life.git(
            worktree,
            "-c",
            "user.name=QA",
            "-c",
            "user.email=qa@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "test change",
        )
        self.assertFalse(life.retired(record))
        life.git(root, "merge", "--ff-only", feature)
        self.assertTrue(life.retired(record))
        life.git(root, "worktree", "remove", str(worktree))
        life.git(root, "branch", "-d", feature)
        self.assertTrue(life.retired(dict(repo=repo, branch=feature)))

    def test_rejects_deployment_before_building_or_applying_anything(self):
        from argparse import Namespace

        env = self.env | dict(seed="a")
        with (
            patch("dev.run", return_value="test"),
            patch(
                "dev.sources",
                return_value={
                    "backend/migrations/versions/a.py": "revision='a'\ndown_revision=None"
                },
            ),
            patch("dev.wait_workload"),
            patch(
                "dev.kubectl",
                side_effect=["statefulset/postgres", "versioned", "96b3421fce7d"],
            ),
            patch("dev.build") as build,
            patch("dev.apply") as apply,
            self.assertRaisesRegex(ValueError, "96b3421fce7d.*feature/test"),
        ):
            dev.deploy(
                env, self.home / "config", Namespace(action="deploy", env_file=None)
            )
        apply.assert_not_called()
        build.assert_not_called()

    def test_creation_is_lazy_and_resumes_same_node(self):
        with (
            patch("dev.life.git", return_value=""),
            patch("dev.ports", return_value=(3000, 4000)),
            patch(
                "dev.create_cluster", side_effect=lambda env: env.update(node="server")
            ) as create,
            patch("dev.run", return_value="config") as run,
            patch(
                "dev.subprocess.run", return_value=subprocess.CompletedProcess([], 0)
            ),
            patch("dev.life.inspect_node", side_effect=[False, True]),
            patch("dev.life.sweep"),
        ):
            args = ("/repo", "feature", False)
            env = dev.ensure(self.home, None, *args)
            seed = env["seed"]
            for _ in range(2):
                env = dev.ensure(self.home, env, *args)
                self.assertEqual(seed, env["seed"])
            create.assert_called_once()
            self.assertEqual(
                [
                    c.args[0]
                    for c in run.call_args_list
                    if c.args[0][:2] == ["docker", "start"]
                ],
                [["docker", "start", "server"]],
            )

    def test_idle_and_retired_branches(self):
        with patch("dev_lifecycle.retired", return_value=False):
            self.assertEqual(life.decision(self.env, True, 7199), "keep")
            self.assertEqual(life.decision(self.env, True, 7200), "stop")
            self.assertEqual(life.decision(self.env, False, 604800), "delete")
        with patch("dev_lifecycle.retired", return_value=True):
            self.assertEqual(life.decision(self.env, True, 7200), "delete")
        for env in [self.env | dict(branch="main"), self.env | dict(pinned=True)]:
            self.assertEqual(life.decision(env, True, 700000), "protected")

    def test_leases_block_cleanup_until_release_and_preview_never_deletes(self):
        with (
            patch.object(life, "records", return_value=[self.env]),
            patch.object(life, "inspect_node", return_value=False),
            patch.object(life, "stop") as stop,
        ):
            for shared in (False, True):
                with life.lock(self.home, self.env["name"], shared=shared):
                    life.sweep(self.home, "cleanup")
            life.sweep(self.home, "preview")
            stop.assert_not_called()
            life.sweep(self.home, "cleanup")
            stop.assert_called_once_with(self.home, self.env, True)

    @patch("dev_lifecycle.subprocess.check_output", return_value="")
    def test_only_nodeport_activity_prevents_lru_stop(self, connections):
        with patch.object(
            life, "output", return_value="5 tcp dpt:5432\n10 tcp dpt:8000\n"
        ):
            life.traffic(self.env, 100)
        self.assertEqual(self.env["last"], 0)
        with patch.object(life, "output", return_value="2 tcp dpt:30080\n"):
            life.traffic(self.env, 200)
            life.traffic(self.env, 300)
        self.assertEqual(self.env["last"], 200)
        connections.return_value = "tcp ESTABLISHED src=host dst=node sport=45670 dport=30082 src=pod dport=45670"
        with patch.object(life, "output", return_value="2 tcp dpt:30080"):
            life.traffic(self.env, 400)
        self.assertEqual(self.env["last"], 400)
        candidates = [self.env | dict(name=str(n), last=n) for n in (30, 10, 20)]
        with (
            patch.object(life, "records", return_value=candidates),
            patch.object(life, "inspect_node", return_value=True),
            patch.object(life, "traffic"),
            patch.object(life, "stop") as stop,
        ):
            with life.lock(self.home, "10"):
                life.sweep(self.home, "capacity", limit=3)
            stop.assert_called_once_with(self.home, candidates[2])

    def test_wrong_owner_or_unregistered_resources_never_touched(self):
        with patch.object(life, "output") as output:
            life.sweep(self.home, "cleanup")
            output.assert_not_called()
            output.return_value = json.dumps(
                [{"Config": {"Labels": {"k3d.cluster": "production"}}}]
            )
            with self.assertRaisesRegex(ValueError, "ownership"):
                life.stop(self.home, self.env, True)
            self.assertEqual(
                output.call_args.args[:3], ("docker", "container", "inspect")
            )
            output.assert_called_once()

    def test_remote_context_cannot_provision_a_node(self):
        with (
            patch.object(life, "output", return_value="ssh://remote"),
            patch("dev.run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "local Docker"):
                dev.create_cluster(self.env)
            run.assert_not_called()

    def test_replaced_storage_prevents_node_deletion(self):
        name = self.env["name"]
        env = self.env | dict(
            network="original", volumes=["1" * 64], image_created="now"
        )
        node = {
            "Id": "server",
            "Config": {"Labels": {life.LABEL: "owner", "k3d.cluster": name}},
            "NetworkSettings": {"Networks": {"k3d-" + name: {"NetworkID": "original"}}},
            "Mounts": [
                {"Name": n, "Type": "volume"}
                for n in ["k3d-" + name + "-images", "2" * 64]
            ],
        }
        volume = {"Labels": {"k3d.cluster": name}, "CreatedAt": "now"}
        with patch.object(
            life, "output", side_effect=[json.dumps([node]), json.dumps([volume])]
        ):
            with self.assertRaisesRegex(ValueError, "storage ownership"):
                life.stop(self.home, env, True)

    def test_preflight_checks_database_heads_and_applied_ancestry(self):
        cfg = dict(namespace="dev", context="local", lineage=self.home / "history")

        def files(**parents):
            return {
                "backend/migrations/versions/"
                + rev
                + ".py": f"revision={rev!r}\ndown_revision={parent!r}"
                for rev, parent in parents.items()
            }

        main = files(a=None, b="a")
        with patch("dev.kubectl", side_effect=["versioned", "b"]):
            self.assertEqual(dev.preflight(cfg, "main", main), "b")
        for revision, history in [
            ("96b3421fce7d", main),
            ("a\nb", main),
            ("b", files(c=None, b="c")),
            ("b", files(a=None, b="a", c="a")),
            ("b", files(b="missing")),
        ]:
            with (
                self.subTest(revision=revision),
                patch("dev.kubectl", side_effect=["versioned", revision]),
                self.assertRaisesRegex(ValueError, "target branch main"),
            ):
                dev.preflight(cfg, "main", history)

    def test_failed_migration_keeps_previous_deployments_in_both_namespaces(self):
        groups = [
            (
                {"namespace": ns, "at_head": True},
                [
                    {
                        "kind": "Deployment" if role == "api" else "Job",
                        "metadata": {"name": role},
                    }
                    for role in ("migrate", "preflight", "storage-init", "api")
                ],
            )
            for ns in ("alpha", "beta")
        ]

        def run_job(cfg, obj):
            if cfg["namespace"] == "beta" and obj["metadata"]["name"] == "migrate":
                raise ValueError("migration failed")

        with (
            patch("dev.apply") as apply,
            patch("dev.rollout_apps") as rollout,
            patch("dev.job", side_effect=run_job),
            patch("dev.preflight"),
            self.assertRaisesRegex(ValueError, "migration failed"),
        ):
            for _, items in groups:
                items[-1]["spec"] = {"template": {"spec": {"containers": [{}]}}}
            dev.rollout(self.env, groups, {})
        rollout.assert_not_called()
        self.assertFalse(
            any(
                o["kind"] == "Deployment"
                for c in apply.call_args_list
                for o in c.args[1]
            )
        )
