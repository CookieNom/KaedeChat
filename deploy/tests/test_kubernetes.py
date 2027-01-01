from __future__ import annotations

import base64
import copy
import hashlib
import importlib
import io
import json
import sys
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kubernetes"))
import check
import dev
import manage
import legacy
import update_notices
from dev import development_values, import_images, instances
from stack import ROOT, read_env_file, render


tools = importlib.import_module("install-tools")


class ToolInstallerTests(unittest.TestCase):
    def test_retry_temporary_download_errors_only(self):
        url = "https://example.org/tool"
        timeout = urllib.error.URLError(TimeoutError())
        missing = urllib.error.HTTPError(url, 404, "missing", {}, None)
        with (
            patch(
                "urllib.request.urlopen",
                side_effect=[timeout, timeout, io.BytesIO(b"ok"), missing],
            ),
            patch("time.sleep") as sleep,
        ):
            self.assertEqual(tools.fetch(url), b"ok")
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
            with self.assertRaises(urllib.error.HTTPError):
                tools.fetch(url)

    def test_ci_verifies_cached_tools_and_replaces_only_corrupt_files(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(tools, "ROOT", Path(root)),
            patch("platform.system", return_value="Linux"),
            patch("platform.machine", return_value="x86_64"),
            patch.object(sys, "argv", ["install-tools.py", "--skip-tilt"]),
            patch.object(tools, "fetch", return_value=b"bad") as fetch,
        ):
            directory = Path(root) / ".kaede-tools/bin"
            directory.mkdir(parents=True)
            for name in ("kubectl", "k3d"):
                (directory / name).write_bytes(name.encode())
                key = (name, tools.VERSIONS[name])
                self.assertIn(key, tools.LINUX_AMD64_SHA256)
                digest = hashlib.sha256(name.encode()).hexdigest()
                self.enterContext(patch.dict(tools.LINUX_AMD64_SHA256, {key: digest}))
            tools.main()
            fetch.assert_not_called()
            (directory / "k3d").write_bytes(b"corrupt")
            with self.assertRaisesRegex(SystemExit, "Checksum mismatch for k3d"):
                tools.main()
            fetch.return_value = b"k3d"
            tools.main()
            self.assertEqual((directory / "k3d").read_bytes(), b"k3d")
            self.assertEqual(fetch.call_count, 2)


class KubernetesTests(unittest.TestCase):
    def test_legacy_export_rejects_federation_drift_before_shutdown(self):
        source = {"KAEDE_DOMAIN": "chat.example.org", "KAEDE_SECRET_KEY": "fixture"}
        for key, value in (
            ("KAEDE_FEDERATION_MODE", "allowlist"),
            ("KAEDE_FEDERATION_HISTORY_IMPORT_ENABLED", "false"),
            ("KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL", "549755813888"),
        ):
            env = [f"{k}={v}" for k, v in source.items()]
            objects = {
                "postgres": {"State": {"Running": True}},
                "api": {"Config": {"Env": env}},
                "api-deadbeef": {
                    "Config": {
                        "Labels": {"com.docker.compose.service": "api"},
                        "Env": [*env, f"{key}={value}"],
                    },
                },
            }
            with (
                self.subTest(key=key),
                tempfile.TemporaryDirectory() as root,
                patch.object(legacy, "containers", return_value=objects),
                patch.object(legacy, "read_env_file", return_value=source),
                patch.object(legacy, "stop") as stop,
                self.assertRaisesRegex(ValueError, key),
            ):
                legacy.export("example", Path(root) / "backup", Path(root) / "operator.env")
            stop.assert_not_called()

    def test_legacy_restore_preserves_source_policy_before_creating_namespace(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / "backup.json").write_text('{"files":{},"images":{}}')
            (folder / "operator.env").write_text("KAEDE_FEDERATION_MODE=allowlist\n")
            target = folder / "target.env"
            target.write_text("KAEDE_FEDERATION_MODE=open\n")
            with (
                patch.object(legacy, "verify_cluster"),
                patch.object(legacy, "kubectl") as kubectl,
                self.assertRaisesRegex(ValueError, "KAEDE_FEDERATION_MODE"),
            ):
                legacy.restore({}, folder, target)
            kubectl.assert_not_called()

    def test_community_export_checks_running_images_before_stop(self):
        source = {"KAEDE_DOMAIN": "chat.example.org", "KAEDE_SECRET_KEY": "fixture"}
        objects = {
            "postgres": {"State": {"Running": True}},
            "api": {"Config": {"Env": [f"{k}={v}" for k, v in source.items()]}},
            "clamav": {"Image": "different"},
        }
        pins = {}
        for role in ("dragonfly", "garage"):
            objects[role] = {
                "Mounts": [{"Destination": p} for p in legacy.VOLUMES[role]],
                "Image": role,
            }
            pins[role] = role + "@sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as root:
            release = Path(root) / "release.json"
            release.write_text(json.dumps({"images": pins}))
            with patch.object(legacy, "run", side_effect=["dragonfly", "garage"]):
                self.assertEqual(legacy.check_community_images(objects, release), pins)
            with patch.object(legacy, "run", side_effect=["dragonfly"]):
                self.assertEqual(
                    legacy.check_community_images(
                        {"dragonfly": objects["dragonfly"]}, release, external_s3=True
                    ),
                    {"dragonfly": pins["dragonfly"]},
                )
            backup = Path(root) / "backup"
            with (
                patch.object(legacy, "containers", return_value=objects),
                patch.object(
                    legacy, "read_env_file", return_value={**source, "KAEDE_FEDERATION_MODE": "open"}
                ),
                patch.object(legacy, "run", side_effect=["dragonfly", "other"]),
                patch.object(legacy, "stop") as stop,
                self.assertRaisesRegex(ValueError, "garage"),
            ):
                legacy.export("example", backup, Path(root) / "operator.env", release)
            stop.assert_not_called()
            self.assertFalse(backup.exists())

    def setUp(self):
        self.values = read_env_file(ROOT / "deploy/.env.schema")

    def test_schema_evidence_key_is_32_bytes(self):
        key = self.values["KAEDE_SAFETY_EVIDENCE_KEY"]
        self.assertEqual(len(key), 64)
        self.assertEqual(len(bytes.fromhex(key)), 32)

    def test_federation_checks_mount_the_firewall_hook_after_k3d_dns(self):
        for action in ("federation-check", "federation-tls-check", "chat-check"):
            with (
                self.subTest(action=action),
                patch("check.api_address", return_value="127.0.0.1:1234"),
                patch(
                    "check.run", side_effect=["", RuntimeError("cluster create")]
                ) as run,
                self.assertRaisesRegex(RuntimeError, "cluster create"),
            ):
                check.run_check(action)
            args = run.call_args.args[0]
            self.assertEqual(args[:3], ["k3d", "cluster", "create"])
            mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--volume"]
            hook = ROOT / "deploy/kubernetes/federation-iptables.sh"
            self.assertTrue(hook.stat().st_mode & 0o111)
            self.assertEqual(
                f"{hook}:/bin/k3d-entrypoint-z-federation.sh:ro@server:0" in mounts,
                action.startswith("federation"),
            )
            self.assertFalse(any("IPTABLES_MODE=" in arg for arg in args))

    def test_missing_local_tag_stops_before_partial_import(self):
        error = subprocess.CalledProcessError(1, ["docker", "image", "inspect"])
        with patch("dev.run", side_effect=error) as run, self.assertRaises(
            subprocess.CalledProcessError
        ):
            import_images("test", ["backend:test", "missing:test"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:3], ["docker", "image", "inspect"])
        self.assertEqual(run.call_args.args[0][-2:], ["backend:test", "missing:test"])

    def test_image_import_verifies_every_image_in_the_node(self):
        with patch("dev.run") as run:
            import_images("test", ["backend:test", "frontend:test"])
        self.assertEqual(
            run.call_args_list[1].args[0],
            [
                "k3d",
                "image",
                "import",
                "--mode",
                "direct",
                "--cluster",
                "test",
                "backend:test",
                "frontend:test",
            ],
        )
        self.assertEqual(
            [call.args[0][-1] for call in run.call_args_list[2:]],
            ["backend:test", "frontend:test"],
        )
        self.assertTrue(
            all(call.kwargs.get("capture") for call in run.call_args_list[2:])
        )

    def test_image_import_rejects_false_success_when_image_is_missing(self):
        error = subprocess.CalledProcessError(1, ["crictl", "inspecti"])
        with (
            patch("dev.run", side_effect=[""] + ["", error] * 3) as run,
            patch("dev.time.sleep") as sleep,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            import_images("test", ["backend:test"])
        self.assertEqual(run.call_count, 7)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10])

    def test_image_import_recovers_from_missing_image_or_import_failure(self):
        error = subprocess.CalledProcessError(1, ["crictl", "inspecti"])
        for outcomes in (["", error, "", "", ""], [error, "", "", ""]):
            with (
                self.subTest(outcomes=outcomes),
                patch("dev.run", side_effect=["", *outcomes]) as run,
                patch("dev.time.sleep") as sleep,
            ):
                import_images("test", ["backend:test", "frontend:test"])
                self.assertEqual(run.call_count, len(outcomes) + 1)
                self.assertEqual(
                    [call.args[0][-1] for call in run.call_args_list[-2:]],
                    ["backend:test", "frontend:test"],
                )
                sleep.assert_called_once_with(5)

    def test_prune_requires_registered_verified_node(self):
        with (
            tempfile.TemporaryDirectory() as state,
            patch("dev.life.directory", return_value=Path(state)),
            patch.object(sys, "argv", ["dev.py", "prune"]),
            patch("dev.run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "No registered environment"):
                dev.main()
            run.assert_not_called()
            env = {"name": dev.cluster_name(), "node": "verified-id"}
            with (
                patch("dev.life.records", return_value=[env]),
                patch("dev.life.inspect_node", return_value=True),
            ):
                tag = "docker.io/library/kaede-backend:dev-" + "a"*64
                run.side_effect = [
                    json.dumps({"containers": [{"imageRef": "used", "image": {"image": "other"}}]}),
                    json.dumps({"images": [
                        {"id": "used", "repoTags": [tag]},
                        {"id": "foreign", "repoTags": ["other-project"]},
                        {"id": "stale", "repoTags": [tag[:-1]+"b"]},
                    ]}),
                    "",
                ]
                dev.main()
                self.assertEqual(run.call_count, 3)
                self.assertEqual(run.call_args.args[0],
                    ["docker", "exec", "verified-id", "crictl", "rmi", "stale"])

    def test_update_notice_maintenance_classification(self):
        previous = {"schema": "same-schema", "infrastructure": "same-infra"}
        classify = update_notices.classify_update
        self.assertEqual(
            classify(previous, "same-schema", "same-infra", ["frontend/src/app.css"]),
            ("not_required", []),
        )
        self.assertEqual(
            classify(previous, "new-schema", "same-infra", []),
            ("required", ["database"]),
        )
        self.assertEqual(
            classify(previous, "same-schema", "new-infra", []),
            ("required", ["infrastructure"]),
        )
        self.assertEqual(
            classify(
                previous, "same-schema", "same-infra", ["deploy/kubernetes/stack.py"]
            ),
            ("unknown", ["deployment"]),
        )
        self.assertEqual(
            classify(previous, "same-schema", "same-infra", None),
            ("unknown", ["unverified"]),
        )
        self.assertEqual(
            classify({}, "same-schema", "same-infra", []), ("unknown", ["unverified"])
        )

    def test_update_notice_recognizes_safe_pending_chain(self):
        from migration_safety import manifest
        from test_migration_safety import sources_through

        files = sources_through("9e4a1c3d6f82")
        latest = next(p for p in files if "9e4a1c3d6f82_" in p)
        previous = {
            "schema": "old",
            "infrastructure": "same",
            "migration_manifest": manifest(
                {p: s for p, s in files.items() if p != latest}
            ),
        }
        self.assertEqual(
            update_notices.classify_update(previous, "new", "same", [latest], files),
            ("not_required", []),
        )
        self.assertEqual(
            update_notices.classify_update(previous, "new", "changed", [latest], files),
            ("required", ["infrastructure"]),
        )

    def test_update_check_reads_upstream_without_checking_out_or_executing_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], text=True
                ).strip()

            git("init", "-q", "-b", "main")
            git("config", "user.name", "Update test")
            git("config", "user.email", "test@example.invalid")
            migrations = root / "backend/migrations"
            migrations.mkdir(parents=True)
            source = migrations / "initial.py"
            source.write_text("# baseline\n")
            git("add", ".")
            git("commit", "-qm", "baseline")
            current = git("rev-parse", "HEAD")
            git("checkout", "-qb", "upstream")
            marker = root / "executed-upstream"
            source.write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
            )
            git("commit", "-qam", "candidate")
            target = git("rev-parse", "HEAD")
            git("checkout", "-q", "main")
            git("remote", "add", "origin", str(root))
            report = None

            def kubectl(_cfg, *args, **kwargs):
                nonlocal report
                if args[0] == "get":
                    return json.dumps(
                        {
                            "data": {
                                "revision": current,
                                "schema": "old",
                                "infrastructure": "same",
                            }
                        }
                    )
                self.assertEqual(
                    args,
                    ("exec", "-i", "deployment/api", "--", "kaede", "notify-update"),
                )
                report = json.loads(kwargs["data"])
                return ""

            with (
                patch.object(update_notices, "ROOT", root),
                patch.object(
                    update_notices,
                    "read_env_file",
                    return_value={"AUTO_UPDATE_BRANCH": "upstream"},
                ),
                patch.object(update_notices, "validate_file_permissions"),
                patch.object(manage, "settings", return_value={}),
                patch.object(manage, "verify_cluster"),
                patch.object(manage, "kubectl", side_effect=kubectl),
                patch.object(
                    manage, "image_names", return_value=("backend", "frontend")
                ),
                patch.object(manage, "deployment", return_value={"items": []}),
                patch.object(manage, "infrastructure_digest", return_value="same"),
            ):
                update_notices.check_updates(root / ".env", root / "cluster.json")
            self.assertEqual(report["revision"], target)
            self.assertEqual(report["maintenance"], "required")
            self.assertEqual(git("rev-parse", "HEAD"), current)
            self.assertFalse(marker.exists())
            self.assertEqual(source.read_text(), "# baseline\n")

    def test_role_credentials_and_rollout_contract(self):
        profiles = json.dumps(
            {
                "uk": {
                    "provider": "awin",
                    "publisher_id": "123",
                    "access_token": "private-token",
                }
            }
        )
        items = render(
            self.values
            | {
                "KAEDE_PHOTODNA_ENABLED": "true",
                "PHOTODNA_EDGEHASHGENERATOR": "/opt/vendor-sdk",
                "KAEDE_VENDOR_DIR": "/srv/extensions",
                "KAEDE_AFFILIATE_CREDENTIALS": profiles,
                "KAEDE_CLOUDFLARE_PURGE_TOKEN": "purge-credential",
                "KAEDE_API_WORKERS": "8",
            },
            "kaede-test",
        )["items"]
        index = {(o["kind"], o["metadata"]["name"]): o for o in items}

        def env(role, kind="Deployment"):
            obj = index[(kind, role)]
            ref = obj["spec"]["template"]["spec"]["containers"][0]["envFrom"][0][
                "secretRef"
            ]["name"]
            return {
                k: base64.b64decode(v).decode()
                for k, v in index[("Secret", ref)]["data"].items()
            }

        api_pod = index[("Deployment", "api")]["spec"]["template"]["spec"]
        self.assertEqual(env("api")["KAEDE_AFFILIATE_CREDENTIALS"], profiles)
        for role in ("gateway", "worker", "scheduler"):
            self.assertNotIn("KAEDE_AFFILIATE_CREDENTIALS", env(role))
        self.assertEqual(env("api")["KAEDE_VENDOR_DIR"], "/opt/kaede/extensions")
        self.assertIn(
            {
                "name": "extensions",
                "hostPath": {"path": "/srv/extensions", "type": "Directory"},
            },
            api_pod["volumes"],
        )
        self.assertIn(
            {
                "name": "extensions",
                "mountPath": "/opt/kaede/extensions",
                "readOnly": True,
            },
            api_pod["containers"][0]["volumeMounts"],
        )
        public = index[("Deployment", "public")]["spec"]
        public_container = public["template"]["spec"]["containers"][0]
        self.assertEqual(env("public")["KAEDE_VENDOR_DIR"], "/opt/kaede/extensions")
        self.assertIn(
            {"name": "extensions", "mountPath": "/opt/kaede/extensions", "readOnly": True},
            public_container["volumeMounts"],
        )
        # Public pages check that a profile exists, without holding its API secrets.
        self.assertEqual(
            json.loads(env("public")["KAEDE_AFFILIATE_CREDENTIALS"]),
            {
                "uk": {
                    "provider": "awin",
                    "publisher_id": "123",
                    "access_token": "redacted",
                }
            },
        )
        # The stream cap is per process, so exactly one may serve public media.
        self.assertEqual(public["replicas"], 1)
        command = public_container["command"]
        self.assertEqual(command[command.index("--workers") + 1], "1")
        self.assertTrue(
            {
                "KAEDE_ADMIN_TOKEN",
                "KAEDE_CLOUDFLARE_PURGE_TOKEN",
                "KAEDE_GATEWAY_SECRET_KEY",
                "KAEDE_SAFETY_EVIDENCE_KEY",
            }.isdisjoint(env("public"))
        )
        self.assertNotIn(
            env("public")["KAEDE_SECRET_KEY"],
            {self.values["KAEDE_SECRET_KEY"], self.values["KAEDE_GATEWAY_SECRET_KEY"]},
        )
        for role in ("api", "worker"):
            self.assertEqual(
                env(role)["KAEDE_CLOUDFLARE_PURGE_TOKEN"], "purge-credential"
            )
        storage_env = env("storage-init", "Job")
        self.assertIn("KAEDE_MEDIA_S3_SECRET_KEY", storage_env)
        self.assertTrue(
            all(
                k == "KAEDE_ENVIRONMENT" or k.startswith("KAEDE_MEDIA_")
                for k in storage_env
            )
        )
        storage_pod = index[("Job", "storage-init")]["spec"]["template"]["spec"]
        self.assertFalse(any("hostPath" in v for v in storage_pod["volumes"]))
        self.assertEqual(
            index[("NetworkPolicy", "private-data")]["spec"]["ingress"], []
        )
        allowed = {}
        for (kind, _), obj in index.items():
            if kind == "NetworkPolicy":
                spec = obj["spec"]
                for rule in spec["ingress"]:
                    target = spec["podSelector"]["matchLabels"]["app"]
                    ports = [entry["port"] for entry in rule["ports"]]
                    for peer in rule["from"]:
                        for role in peer["podSelector"]["matchExpressions"][0][
                            "values"
                        ]:
                            allowed.setdefault(role, set()).update(
                                (target, port) for port in ports
                            )
        self.assertEqual(allowed["storage-init"], {("garage", 3900)})
        self.assertEqual(allowed["caddy"], {("garage", 3900)})
        self.assertEqual(allowed["scheduler"], {("dragonfly", 6379)})
        self.assertEqual(allowed["migrate"], {("postgres", 5432)})
        self.assertEqual(
            allowed["public"],
            {("postgres", 5432), ("dragonfly", 6379), ("garage", 3900)},
        )
        self.assertNotIn("frontend", allowed)
        self.assertEqual(allowed["garage"], {("garage", 3901)})
        self.assertNotIn("KAEDE_DATABASE_URL", env("scheduler"))
        self.assertNotIn("KAEDE_ADMIN_TOKEN", env("gateway"))
        self.assertNotIn("KAEDE_MEDIA_S3_SECRET_KEY", env("gateway"))
        self.assertNotIn("KAEDE_SAFETY_EVIDENCE_KEY", env("gateway"))
        self.assertNotIn("KAEDE_SAFETY_EVIDENCE_KEY", env("scheduler"))
        self.assertEqual(
            env("gateway")["KAEDE_SECRET_KEY"], self.values["KAEDE_GATEWAY_SECRET_KEY"]
        )
        self.assertNotEqual(
            env("gateway")["KAEDE_SECRET_KEY"], env("api")["KAEDE_SECRET_KEY"]
        )
        for role in ("api", "gateway", "public"):
            obj = index[("Deployment", role)]
            self.assertEqual(
                obj["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"], 0
            )
            pod = obj["spec"]["template"]["spec"]
            self.assertGreaterEqual(obj["spec"]["minReadySeconds"], 10)
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertEqual(
                pod["containers"][0]["readinessProbe"]["httpGet"]["path"],
                "/health/ready",
            )
            self.assertTrue(
                pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"]
            )
        self.assertEqual(
            index[("Deployment", "scheduler")]["spec"]["strategy"]["type"], "Recreate"
        )
        self.assertEqual(index[("Job", "migrate")]["spec"]["backoffLimit"], 0)
        for obj in items:
            if obj["kind"] == "Deployment":
                self.assertNotIn("revisionHistoryLimit", obj["spec"])
            if obj["kind"] in {"Deployment", "StatefulSet", "Job"}:
                self.assertFalse(obj["spec"]["template"]["spec"]["enableServiceLinks"])
            if obj["kind"] == "Service":
                self.assertNotIn("nodePort", obj["spec"]["ports"][0])
                self.assertNotEqual(obj["spec"].get("type"), "LoadBalancer")

    def test_public_paths_reach_the_public_service_before_the_api(self):
        for development in (False, True):
            items = render(self.values, "kaede-test", development=development)["items"]
            edge = next(
                o["data"]["Caddyfile"]
                for o in items
                if o["kind"] == "ConfigMap" and o["metadata"]["name"].startswith("caddy-")
            )
            self.assertIn("reverse_proxy frontend:", edge)
            self.assertNotIn("file_server", edge)
            route = edge.index("@public path ")
            self.assertLess(route, edge.index("@api path "))
            paths = edge[route:].splitlines()[0].removeprefix("@public path ")
            self.assertIn("/media/public/*", paths.split())
            # The policy matchers must cover the same paths as the route.
            self.assertIn(f"@public_pages path {paths}\n", edge)
            self.assertIn(f"@not_public_pages not path {paths}\n", edge)
            # Replacing the policy here would discard the app's stricter one.
            self.assertIn("+Content-Security-Policy", edge)

    def test_external_s3_and_search_do_not_start_bundled_services(self):
        values = self.values | {
            "KAEDE_MEDIA_STORAGE_BACKEND": "s3",
            "KAEDE_MEDIA_S3_ENDPOINT": "http://s3.example.test:9000",
            "KAEDE_SEARCH_ENABLED": "true",
            "KAEDE_SEARCH_URL": "http://search.example.test:7700",
        }
        items = render(values, "kaede-test")["items"]
        names = {o["metadata"]["name"] for o in items}
        self.assertTrue(
            {"garage", "garage-data", "garage-meta", "meilisearch"}.isdisjoint(names)
        )

    def test_configuration_changes_are_immutable_and_infrastructure_is_gated(self):
        before = render(self.values, "kaede-test")["items"]
        after = render(self.values | {"POSTGRES_PASSWORD": "changed"}, "kaede-test")[
            "items"
        ]

        def names(items):
            return {o["metadata"]["name"] for o in items if o["kind"] == "Secret"}

        self.assertNotEqual(names(before), names(after))
        self.assertNotEqual(
            manage.infrastructure_digest(before), manage.infrastructure_digest(after)
        )
        apps = render(self.values, "kaede-test", backend="new-image")["items"]
        self.assertEqual(
            manage.infrastructure_digest(before), manage.infrastructure_digest(apps)
        )

    def test_scanner_build_and_rollout_follow_scanner_inputs(self):
        cfg = {
            "namespace": "kaede-test",
            "image_repository": "registry.test/kaede",
            "image_transport": "registry",
        }
        with tempfile.TemporaryDirectory() as tmp, patch.object(manage, "ROOT", Path(tmp)):
            scanner = Path(tmp) / "deploy/clamav"
            scanner.mkdir(parents=True)
            recipe = scanner / "Dockerfile"
            recipe.write_text("FROM example:v1")
            with patch.object(manage, "run") as run:
                images = manage.build(cfg, self.values, "first")
            self.assertTrue(images[2].startswith("registry.test/kaede/clamav:"))
            self.assertIn(
                ["docker", "build", "--pull", "-t", images[2], str(scanner)],
                [call.args[0] for call in run.call_args_list],
            )
            self.assertEqual(images[2], manage.image_names(cfg, self.values, "second")[2])
            recipe.write_text("FROM example:v2")
            self.assertNotEqual(images[2], manage.image_names(cfg, self.values, "second")[2])
            disabled = self.values | {"KAEDE_MEDIA_SCAN_ENABLED": "false"}
            self.assertEqual(images[:2], manage.image_names(cfg, disabled, "first"))
        items = manage.deployment(cfg, self.values, images)["items"]
        pod = next(
            item["spec"]["template"]["spec"] for item in items
            if item["kind"] == "StatefulSet" and item["metadata"]["name"] == "clamav"
        )
        self.assertEqual(images[2], pod["containers"][0]["image"])
        self.assertTrue(pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(1000, pod["securityContext"]["fsGroup"])

    def test_development_is_one_instance_and_federation_is_explicit(self):
        with (
            patch(
                "dev.read_env_file",
                side_effect=[self.values.copy(), {"KAEDE_DOMAIN": "existing.example"}],
            ),
            patch("pathlib.Path.is_file", return_value=True),
        ):
            configured = development_values(Path("existing.env"))
        self.assertNotIn("KAEDE_ADMIN_TOKEN", configured)
        self.assertNotIn("KAEDE_SECRET_KEY", configured)
        with patch("dev.development_values", return_value=self.values.copy()):
            self.assertEqual(list(instances(False)), ["kaede-dev"])
        self.assertEqual(set(instances(True)), {"kaede-alpha", "kaede-beta"})
        items = render(
            self.values | {"KAEDE_GATEWAY_WORKERS": "6", "KAEDE_API_WORKERS": "8"},
            "kaede-dev",
            development=True,
        )["items"]
        for obj in items:
            if obj["kind"] == "Deployment":
                self.assertEqual(obj["spec"]["revisionHistoryLimit"], 2)
            if obj["kind"] == "Deployment" and obj["metadata"]["name"] in {
                "api",
                "gateway",
                "public",
            }:
                self.assertEqual(obj["spec"]["replicas"], 1)
        self.assertEqual(
            instances(True)["kaede-beta"]["KAEDE_APP_URL"],
            "http://beta.localhost:28181",
        )

    def test_legacy_deployment_fenced_by_adoption(self):
        cfg = {"namespace": "kaede-test"}
        for holder in ("", "active"):
            lease = {
                "metadata": {"resourceVersion": "1"},
                "spec": {"holderIdentity": holder},
            }
            with patch(
                "manage.kubectl", side_effect=["namespace", json.dumps(lease)]
            ) as command:
                with self.assertRaisesRegex(ValueError, "kaedectl"):
                    with manage.deployment_lease(cfg, {}):
                        self.fail("entered managed namespace")
                self.assertEqual(command.call_count, 2)
        with patch(
            "manage.kubectl", return_value='{"data":{"inventory":"signed"}}'
        ) as command:
            with self.assertRaisesRegex(ValueError, "kaedectl"):
                manage.deploy_locked(cfg, {}, "new", (), True, [])
            command.assert_called_once()

    def test_legacy_deployment_releases_only_its_own_version_after_failure(self):
        cfg = {"namespace": "kaede-test"}
        idle = {
            "metadata": {
                "annotations": {"kaede.chat/legacy-idle": "true"},
                "resourceVersion": "41",
            },
            "spec": {},
        }
        with (
            patch("manage.verify_cluster"),
            patch(
                "manage.kubectl",
                side_effect=[
                    "namespace",
                    json.dumps(idle),
                    '{"metadata":{"resourceVersion":"42"}}',
                    "",
                ],
            ) as command,
        ):
            with self.assertRaisesRegex(ValueError, "interrupted"):
                with manage.deployment_lease(cfg, {}):
                    raise ValueError("interrupted")
            held, released = [
                json.loads(call.kwargs["data"]) for call in command.call_args_list[-2:]
            ]
            self.assertEqual(held["metadata"]["resourceVersion"], "41")
            self.assertEqual(held["spec"]["holderIdentity"], "manage.py")
            self.assertEqual(released["metadata"]["resourceVersion"], "42")
            self.assertEqual(
                released["metadata"]["annotations"], idle["metadata"]["annotations"]
            )
            self.assertFalse(released["spec"]["holderIdentity"])

    def test_wrong_cluster_and_migration_refuse_before_workload_changes(self):
        cfg = {
            "namespace": "kaede-test",
            "cluster_uid": "expected",
            "image_repository": "local",
        }
        with patch("manage.kubectl", return_value="wrong"):
            with self.assertRaisesRegex(ValueError, "identity"):
                manage.verify_cluster(cfg)
        current = json.dumps({"data": {"schema": "old", "revision": "previous"}})
        with (
            patch("manage.verify_cluster"),
            patch("manage.deployment_lease"),
            patch("manage.kubectl", return_value=current),
            patch("manage.apply") as apply,
        ):
            with self.assertRaisesRegex(ValueError, "migrations changed"):
                manage.deploy(
                    cfg, self.values, "new", ("backend:new", "frontend:new"), False
                )
            apply.assert_not_called()

    def test_maintenance_stops_writers_before_migration_and_restores_replicas(self):
        cfg = {"namespace": "kaede-test", "context": "test"}
        self.values["AUTO_UPDATE_WAIT_TIMEOUT_SECONDS"] = "420"
        writers = ["api", "gateway", "public", "scheduler", "worker"]
        events = []

        def kubectl(_cfg, *args, **kwargs):
            if args[0] == "get":
                return json.dumps(
                    {}
                    if "configmap" in args
                    else {"items": [{"metadata": {"name": name}} for name in writers]}
                )
            events.append(args)
            return ""

        def apply(_cfg, items, *, force_conflicts=False):
            for obj in items:
                if obj["kind"] == "Deployment":
                    self.assertTrue(force_conflicts)
                    events.append(
                        ("restore", obj["metadata"]["name"], obj["spec"]["replicas"])
                    )
                else:
                    self.assertFalse(force_conflicts)

        def job(_cfg, obj):
            events.append(("job", obj["metadata"]["name"]))

        with (
            patch("manage.verify_cluster"),
            patch("manage.deployment_lease"),
            patch("manage.kubectl", side_effect=kubectl),
            patch("manage.job", side_effect=job),
            patch("manage.wait_workload"),
            patch("manage.apply", side_effect=apply),
        ):
            manage.deploy(
                cfg, self.values, "new", ("backend:new", "frontend:new"), True
            )

        self.assertEqual(
            events[:11],
            [
                ("job", "preflight"),
                *[
                    (
                        "patch",
                        f"deployment/{name}",
                        "--type=merge",
                        '-p={"spec":{"replicas":0}}',
                        "--field-manager=kaede",
                    )
                    for name in writers
                ],
                *[
                    (
                        "wait",
                        "--for=delete",
                        "pod",
                        "-l",
                        f"app={name}",
                        "--field-selector=status.phase!=Succeeded,status.phase!=Failed",
                        "--timeout=420s",
                    )
                    for name in writers
                ],
            ],
        )
        migration = events.index(("job", "migrate"))
        self.assertGreaterEqual(migration, 11)
        for name in writers:
            restored = next(event for event in events if event[:2] == ("restore", name))
            self.assertGreater(restored[2], 0)
            self.assertGreater(events.index(restored), migration)
        rollout = [event[1] for event in events if event[0] == "restore"]
        self.assertLess(rollout.index("public"), rollout.index("caddy"))

    def test_online_migration_failure_and_rollout_recovery(self):
        from migration_safety import manifest
        from test_migration_safety import sources_through

        files = sources_through("9e4a1c3d6f82")
        latest = next(p for p in files if "9e4a1c3d6f82_" in p)
        baseline = manifest({p: source for p, source in files.items() if p != latest})
        for failure in (None, "migration", "rollout"):
            with self.subTest(failure=failure):
                cfg = {"namespace": "kaede-test", "context": "test"}
                objects = manage.deployment(
                    cfg, self.values, ("backend:new", "frontend:new")
                )["items"]
                saved = [copy.deepcopy(o) for o in objects if o["kind"] == "Deployment"]
                for obj in saved:
                    obj["spec"]["template"]["spec"]["containers"][0]["image"] = (
                        "old-image"
                    )
                previous = {
                    "data": {
                        "schema": "old-schema",
                        "migration_manifest": baseline,
                        "infrastructure": manage.infrastructure_digest(objects),
                    }
                }
                events = []

                def kubectl(_cfg, *args, **kwargs):
                    self.assertNotIn("patch", args)
                    return json.dumps(
                        previous
                        if "configmap" in args
                        else {"items": copy.deepcopy(saved)}
                    )

                def job(_cfg, obj):
                    name = obj["metadata"]["name"]
                    events.append(("job", name))
                    if name == "migrate":
                        command = obj["spec"]["template"]["spec"]["containers"][0][
                            "command"
                        ]
                        self.assertIn("online=true", command)
                        self.assertIn("approved=9e4a1c3d6f82", command)
                        self.assertNotIn("bootstrap", " ".join(command))
                        if failure == "migration":
                            raise ValueError("migration failed")

                failed = False

                def wait(_cfg, obj):
                    nonlocal failed
                    if obj["kind"] == "Deployment":
                        events.append(("ready", obj["metadata"]["name"]))
                        if failure == "rollout" and not failed:
                            failed = True
                            raise subprocess.CalledProcessError(1, "rollout")

                with (
                    patch("manage.verify_cluster"),
                    patch("manage.deployment_lease"),
                    patch("manage.sources", return_value=files),
                    patch("manage.kubectl", side_effect=kubectl),
                    patch("manage.job", side_effect=job),
                    patch("manage.wait_workload", side_effect=wait),
                    patch("manage.apply") as apply,
                ):
                    if failure:
                        with self.assertRaises(
                            (ValueError, subprocess.CalledProcessError)
                        ):
                            manage.deploy(
                                cfg,
                                self.values,
                                "new",
                                ("backend:new", "frontend:new"),
                                False,
                            )
                    else:
                        manage.deploy(
                            cfg,
                            self.values,
                            "new",
                            ("backend:new", "frontend:new"),
                            False,
                        )
                    applied = [o for call in apply.call_args_list for o in call.args[1]]
                    releases = [
                        o for o in applied if o["metadata"]["name"] == "kaede-release"
                    ]
                    if failure:
                        self.assertFalse(releases)
                    else:
                        self.assertEqual(
                            releases[0]["data"]["migration_manifest"], manifest(files)
                        )
                        self.assertLess(
                            events.index(("job", "migrate")),
                            events.index(("ready", "worker")),
                        )
                        self.assertLess(
                            events.index(("ready", "worker")),
                            events.index(("ready", "api")),
                        )
                    if not failure:
                        self.assertEqual(
                            [event for event in events if event[0] == "ready"][-1],
                            ("ready", "frontend"),
                        )
                    if failure == "migration":
                        self.assertFalse(
                            any(o["kind"] == "Deployment" for o in applied)
                        )
                    if failure == "rollout":
                        self.assertEqual(apply.call_args.args[1], saved)

    def test_apply_conflict_takeover_is_explicit(self):
        items = [{"apiVersion": "apps/v1", "kind": "Deployment"}]
        for force in (False, True):
            with self.subTest(force=force), patch("manage.kubectl") as kubectl:
                manage.apply({}, items, force_conflicts=force)
                self.assertEqual("--force-conflicts" in kubectl.call_args.args, force)
                self.assertIn("--server-side", kubectl.call_args.args)
                self.assertEqual(
                    json.loads(kubectl.call_args.kwargs["data"])["items"], items
                )

    def test_failed_compatible_rollout_restores_previous_application(self):
        cfg = {
            "namespace": "kaede-test",
            "cluster_uid": "expected",
            "image_repository": "local",
        }
        objects = manage.deployment(cfg, self.values, ("backend:new", "frontend:new"))[
            "items"
        ]
        saved = [copy.deepcopy(o) for o in objects if o["kind"] == "Deployment"]
        for obj in saved:
            obj["spec"]["template"]["spec"]["containers"][0]["image"] = "old-image"
        current = {
            "data": {
                "schema": manage.schema_digest(),
                "infrastructure": manage.infrastructure_digest(objects),
            }
        }

        def kubectl(cfg, *args, **kwargs):
            return json.dumps(current if "configmap" in args else {"items": saved})

        failed = False

        def wait(cfg, obj):
            nonlocal failed
            if obj["kind"] == "Deployment" and not failed:
                failed = True
                raise manage.subprocess.CalledProcessError(1, "rollout")

        with (
            patch("manage.verify_cluster"),
            patch("manage.deployment_lease"),
            patch("manage.kubectl", side_effect=kubectl),
            patch("manage.job"),
            patch("manage.wait_workload", side_effect=wait),
            patch("manage.apply") as apply,
        ):
            with self.assertRaises(manage.subprocess.CalledProcessError):
                manage.deploy(
                    cfg, self.values, "new", ("backend:new", "frontend:new"), False
                )
            self.assertEqual(apply.call_args.args[1], saved)
            self.assertFalse(
                any(
                    call.kwargs.get("force_conflicts", False)
                    for call in apply.call_args_list
                )
            )


if __name__ == "__main__":
    unittest.main()
