import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import server_history
import server_infra
import server_mirrors

spec = importlib.util.spec_from_file_location(
    "server_release", Path(__file__).with_name("server-release.py")
)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class ServerReleaseTests(unittest.TestCase):
    def test_published_server_history_across_pages(self):
        def release(tag, **overrides):
            return dict(
                tag_name=tag, published_at="2026-12-01", draft=False, prerelease=False
            ) | overrides

        pages = [
            [release("desktop-v2.0.0"), release("server-v1.11.0", draft=True)],
            [release("server-v1.9.0"), release("server-v1.10.0")],
            [release("server-v1.12.0-rc", prerelease=True)],
        ]
        self.assertEqual(
            server_history.baselines(pages, "server-v1.12.0"),
            ["server-v1.10.0", "server-v1.9.0"],
        )
        self.assertEqual(server_history.baselines([[]], "server-v0.1.0"), [])
        for invalid in (
            [],
            pages + [pages[1]],
            [[release("server-v1.12.0")]],
            [[release("server-v1.12.0", draft=True)]],
            [[release("server-v1.12.0", prerelease=True)]],
            [[release("server-v1.13.0")]],
            [[release("server-v1.10.0", published_at=None)]],
        ):
            with self.assertRaises(ValueError):
                server_history.baselines(invalid, "server-v1.12.0")

    def test_reporter_uses_audited_redis_wheel(self):
        backend = server.ROOT / "backend"
        packages = tomllib.loads((backend / "uv.lock").read_text())["package"]
        redis, = [package for package in packages if package["name"] == "redis"]
        wheel, = [w for w in redis["wheels"] if w["url"].endswith("py3-none-any.whl")]
        self.assertIn(
            f"redis=={redis['version']} --hash={wheel['hash']}",
            (backend / "Dockerfile.capacity").read_text(),
        )

    def test_only_explicitly_approved_digests_and_licenses_can_be_mirrored(self):
        pins = {"server": "repo:1@sha256:" + "a" * 64}
        grant = {"source": pins["server"], "license": "Example"}
        rules = {"approved_licenses": [], "images": {"server": grant}}
        with self.assertRaises(ValueError):
            server_mirrors.policy(pins, rules)
        rules["approved_licenses"] = ["Example"]
        self.assertEqual(server_mirrors.policy(pins, rules), rules["images"])
        grant["source"] += "0"
        with self.assertRaises(ValueError):
            server_mirrors.policy(pins, rules)

    @patch.object(server_mirrors, "inspect_index", return_value={})
    def test_patched_services_are_excluded_from_upstream_staging(self, inspect):
        pins = json.loads((server.ROOT / "deploy/server-images.json").read_text())
        with patch.object(server_mirrors, "policy", return_value={}) as approvals, \
                patch("builtins.print") as output, patch.object(Path, "write_text") as write:
            server_mirrors.stage()
            expected = set(pins) - {"livekit", "prometheus"}
            self.assertEqual({call.args[0] for call in output.call_args_list}, expected)
            self.assertEqual(set(json.loads(write.call_args.args[0])), expected)
            approvals.return_value = {"livekit": {}}
            with self.assertRaisesRegex(ValueError, "cannot mirror"):
                server_mirrors.stage()

    @unittest.skipUnless(os.name == "posix", "image scans run on Linux")
    def test_image_scan_checks_runtime_inventory_and_redacts_secrets(self):
        script = Path(__file__).resolve().with_name("scan-server-images.sh")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pins.json").write_text(json.dumps({"test": "example@sha256:" + "a" * 64}))
            scanner = root / "trivy"
            scanner.write_text("""#!/bin/sh
while [ "$#" -gt 0 ]; do
    case "$1" in
        --severity) exit 1 ;;
        --output) report=$2 ;;
    esac
    shift
done
cp fixture.json "$report"
""")
            scanner.chmod(0o700)

            def run(results, vendors=True, patched=False):
                report = {"Metadata": {"ImageConfig": {"os": "linux", "architecture": "amd64"},
                                       "OS": {"Family": "ubuntu", "Name": "26.04"}},
                          "Results": results}
                (root / "fixture.json").write_text(json.dumps(report))
                return subprocess.run(
                    ["bash", str(script), "pins.json", "amd64"], cwd=root,
                    env={**os.environ, "SERVER_CNPG_IMAGE_DIGEST": "",
                         "SERVER_CNPG_BUILD_PATCHED": str(patched).lower(), "CNPG": "cnpg" if patched else "",
                         "VENDORS": str(vendors).lower(), "BACKEND": "api",
                         "FRONTEND": "web", "CAPACITY": "reporter", "CLAMAV": "scanner",
                         "LIVEKIT": "voice", "PROMETHEUS": "metrics"},
                    text=True, capture_output=True,
                )

            missing = run(None)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("Missing inventory", missing.stderr)
            self.assertNotIn("Secret scan failed", missing.stderr)
            self.assertNotIn("jq: error", missing.stderr)
            inventory = {"Class": "os-pkgs", "Packages": [{"Name": "example"}]}
            self.assertEqual(run([inventory]).returncode, 0)
            secret = run([inventory, {"Secrets": [{"Match": "synthetic-private-data",
                        "Severity": "MEDIUM", "RuleID": "test-key"}]}])
            self.assertNotEqual(secret.returncode, 0)
            self.assertIn("Secret scan failed", secret.stderr)
            self.assertIn("Rule test-key: 1", secret.stderr)
            self.assertNotIn("synthetic-private-data", secret.stdout + secret.stderr)

            pins = json.loads((script.parents[2] / "deploy/server-images.json").read_text())
            pg = pins["cnpg-postgres"]
            placeholder = {"Class": "secret", "Target": "/etc/ssl/private/ssl-cert-snakeoil.key",
                           "Secrets": [{"RuleID": "private-key", "Match": "synthetic-private-data"}]}
            (root / "pins.json").write_text(json.dumps({"cnpg-postgres": pg}))
            accepted = run([inventory, placeholder])
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("Reviewed Debian placeholder", accepted.stdout)
            self.assertNotIn("synthetic-private-data", accepted.stdout + accepted.stderr)
            for hits in ([placeholder | {"Target": "/controller/certificates/server.key"}],
                         [placeholder | {"Secrets": [{"RuleID": "other"}]}],
                         [placeholder, placeholder],
                         [placeholder, {"Secrets": [{"RuleID": "other"}]}]):
                rejected = run([inventory, *hits])
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("Secret scan failed", rejected.stderr)
                self.assertNotIn("synthetic-private-data", rejected.stdout + rejected.stderr)
            for role, image in (("postgres", pg), ("cnpg-postgres", pg.split("@")[0] + "@sha256:" + "a" * 64)):
                (root / "pins.json").write_text(json.dumps({role: image}))
                self.assertNotEqual(run([inventory, placeholder]).returncode, 0)

            packages = [{"Name": "pip"}, {"Name": "redis"}, {"Name": "nginx"}]
            runtime = {"Class": "lang-pkgs", "Packages": packages}
            binaries = [{"Class": "lang-pkgs", "Type": "gobinary", "Target": target,
                         "Packages": [{"Name": "stdlib", "Version": "v1.27.5"}]}
                        for target in ("livekit-server", "bin/prometheus", "bin/promtool")]
            partial = run([inventory, runtime], vendors=False)
            self.assertNotEqual(partial.returncode, 0)
            self.assertIn("required package: uvicorn", partial.stderr)
            self.assertIn("required package: nginx", partial.stderr)
            inventory["Packages"].append({"Name": "nginx"})
            packages.append({"Name": "uvicorn"})
            inventory["Packages"].append({"Name": "ffmpeg-doc"})
            for package in ("ffmpeg", "libvips42"):
                incomplete = run([inventory, runtime], vendors=False)
                self.assertNotEqual(incomplete.returncode, 0)
                self.assertIn(package, incomplete.stderr)
                inventory["Packages"].append({"Name": package})
            media = [{"Name": name} for name in ("onnxruntime", "pillow", "pyvips", "rembg")]
            for missing_package in media:
                partial_runtime = {"Class": "lang-pkgs", "Packages": packages + [
                    package for package in media if package != missing_package
                ]}
                incomplete = run([inventory, partial_runtime], vendors=False)
                self.assertNotEqual(incomplete.returncode, 0)
                self.assertIn(missing_package["Name"], incomplete.stderr)
            packages.extend(media)
            inventory["Type"] = "ubuntu"
            for package in ("clamav-daemon", "clamav-freshclam", "libxml2-16"):
                incomplete = run([inventory, runtime], vendors=False)
                self.assertNotEqual(incomplete.returncode, 0)
                self.assertIn("Scanner inventory", incomplete.stderr)
                inventory["Packages"].append({"Name": package})
            xml = inventory["Packages"][-1]
            for version in ("2.9.14", "2.12.7+dfsg+really2.9.14-2.1+deb13u3", "unknown"):
                xml["Version"] = version
                old = run([inventory, runtime], vendors=False)
                self.assertNotEqual(old.returncode, 0)
                self.assertIn("ClamAV requires libxml2-16", old.stderr)
            xml["Version"] = "2.15.2+dfsg-0.1ubuntu0.3"
            finding = {"Severity": "CRITICAL", "VulnerabilityID": "test-finding"}
            runtime["Vulnerabilities"] = [finding]
            incomplete = run([inventory, runtime, *binaries[:-1]], vendors=False)
            self.assertIn("Missing inventory or incorrect platform for prometheus", incomplete.stderr)
            managers = [dict(binaries[0], Target=f"operator/manager_{arch}") for arch in ("amd64", "arm64")]
            for manager in managers:
                partial = run([inventory, runtime, *binaries, manager], vendors=False, patched=True)
                self.assertIn("Missing inventory or incorrect platform for cnpg", partial.stderr)
            complete = run([inventory, runtime, *binaries, *managers], vendors=False, patched=True)
            self.assertEqual(complete.returncode, 0, complete.stderr)
            unscored = run([inventory, runtime, *binaries], vendors=False)
            self.assertEqual(unscored.returncode, 0, unscored.stderr)
            self.assertIn("unscored", unscored.stdout)
            finding["CVSS"] = {"vendor": {"V3Score": 6.0}}
            self.assertEqual(run([inventory, runtime, *binaries], vendors=False).returncode, 0)
            finding["Severity"] = "MEDIUM"
            finding["CVSS"]["nvd"] = {"V2Score": 6.1, "V3Score": 5.5}
            blocked = run([inventory, runtime, *binaries], vendors=False)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("BLOCKING\tMEDIUM\ttest-finding", blocked.stdout)
            for score in (-1, 11, "invalid"):
                finding["CVSS"] = {"vendor": {"V4Score": score}}
                invalid = run([inventory, runtime, *binaries], vendors=False)
                self.assertNotEqual(invalid.returncode, 0)
                self.assertIn("invalid CVSS score", invalid.stderr)

            # A package list from another layer cannot stand in for Garage.
            (root / "pins.json").write_text(json.dumps({"garage": "example@sha256:" + "a" * 64}))
            unverified = run([inventory])
            self.assertNotEqual(unverified.returncode, 0)
            self.assertIn("Cannot verify Garage layer", unverified.stderr)

            # Matching the approved image alone cannot establish which Rust
            # lock to scan when the platform report lacks a source revision.
            (root / "pins.json").write_text(json.dumps({"meilisearch": pins["meilisearch"]}))
            unverified = run([inventory])
            self.assertNotEqual(unverified.returncode, 0)
            self.assertIn("Cannot verify Meilisearch revision", unverified.stderr)

            # An image may contain its own Cargo.lock. Only the supplemental,
            # checksum-verified download qualifies for a runtime exception.
            embedded = {"Type": "cargo", "Target": "Cargo.lock", "Vulnerabilities": [
                {"Severity": "MEDIUM", "VulnerabilityID": "CVE-2026-140014",
                 "PkgName": "cookie", "InstalledVersion": "0.16.2", "FixedVersion": "0.18.3",
                 "CVSS": {"ghsa": {"V3Score": 6.5}}}]}
            embedded_scan = run([inventory, embedded])
            self.assertIn("BLOCKING\tMEDIUM\tCVE-2026-140014", embedded_scan.stdout)

            rules = json.loads((script.parents[1] / "server-image-exceptions.json").read_text())
            postgres = rules["postgres"]["image"]
            (root / "pins.json").write_text(json.dumps({"postgres": postgres}))
            tls = {"Severity": "CRITICAL", "VulnerabilityID": "CVE-2025-68121", "CVSS": {"nvd": {"V3Score": 10}},
                   "PkgName": "stdlib", "InstalledVersion": "v1.24.6"}
            gosu = {"Type": "gobinary", "Target": "usr/local/bin/gosu", "Vulnerabilities": [tls]}
            reviewed = run([inventory, gosu])
            self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
            self.assertIn("REVIEWED\tCRITICAL\tCVE-2025-68121", reviewed.stdout)
            for change in ({"Target": "other"}, {"Type": "other"},
                           {"Vulnerabilities": [dict(tls, InstalledVersion="v1.24.7")]},
                           {"Vulnerabilities": [dict(tls, VulnerabilityID="new-finding")]}):
                blocked = run([inventory, gosu, gosu | change])
                self.assertNotEqual(blocked.returncode, 0)
                self.assertEqual(blocked.stdout.count("REVIEWED"), 1)
            (root / "pins.json").write_text(json.dumps({"postgres": postgres.split("@")[0] + "@sha256:" + "b" * 64}))
            self.assertNotEqual(run([inventory, gosu]).returncode, 0)

            # Exercise expiry independently of the dates in the live exception file.
            local = root / ".github" / "scripts" / script.name
            local.parent.mkdir(parents=True)
            local.write_bytes(script.read_bytes())
            script = local
            (root / "pins.json").write_text(json.dumps({"postgres": postgres}))
            match = ["stdlib", "v1.24.6", "test-temp", 7.5, ""]
            target = {"type": "gobinary", "target": "usr/local/bin/gosu", "matches": [match]}
            pin = {"image": postgres, "targets": [target]}
            temporary = {"expires": "2099-01-01T00:00:00Z", "images": {"postgres": pin}}
            policy = root / ".github" / "server-image-exceptions.json"
            policy.write_text(json.dumps({"_temporary": temporary}))
            issue = dict(tls, VulnerabilityID="test-temp", CVSS={"nvd": {"V3Score": 7.5}})
            report = gosu | {"Vulnerabilities": [issue]}
            accepted = run([inventory, report])
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("TEMPORARY until 2099-01-01", accepted.stdout)
            for change in ({"FixedVersion": "v1.24.7"}, {"CVSS": {"nvd": {"V3Score": 9.1}}},
                           {"InstalledVersion": "v1.24.5"}, {"VulnerabilityID": "other"}):
                rejected = run([inventory, report | {"Vulnerabilities": [issue | change]}])
                self.assertIn("BLOCKING", rejected.stdout)
            self.assertIn("BLOCKING", run([inventory, report | {"Target": "other"}]).stdout)

            # The same OS match must still block on every other service, or
            # after changing the recipe, even when the version stays constant.
            scanner_recipe = root / "deploy/clamav/Dockerfile"
            for recipe in (root / "backend/Dockerfile", scanner_recipe):
                recipe.parent.mkdir(parents=True)
                recipe.write_bytes(b"FROM test")
            temporary["builds"] = {"clamav": {
                "type": "ubuntu", "release": "26.04", "matches": [match],
                "dockerfile_sha256": hashlib.sha256(scanner_recipe.read_bytes()).hexdigest(),
            }}
            policy.write_text(json.dumps({"_temporary": temporary}))
            os_match = inventory | {"Vulnerabilities": [issue]}
            fixture = [os_match, {"Class": "lang-pkgs", "Packages": packages}, *binaries]
            scoped = run(fixture, vendors=False)
            self.assertEqual(scoped.stdout.count("TEMPORARY"), 1, scoped.stderr)
            self.assertEqual(scoped.stdout.count("BLOCKING"), 5)
            scanner_recipe.write_bytes(b"FROM changed")
            self.assertEqual(run(fixture, vendors=False).stdout.count("BLOCKING"), 6)
            scanner_recipe.write_bytes(b"FROM test")
            temporary["expires"] = "2000-01-01T00:00:00Z"
            policy.write_text(json.dumps({"_temporary": temporary}))
            self.assertEqual(run(fixture, vendors=False).stdout.count("BLOCKING"), 6)
            self.assertIn("BLOCKING", run([inventory, report]).stdout)

    @patch.object(server_mirrors, "inspect_index")
    def test_controller_variants_require_the_scanned_index(self, inspect):
        digest = "sha256:" + "a" * 64
        repo = "ghcr.io/cloudnative-pg/cloudnative-pg"
        pin = f"{repo}:1.31.0@{digest}"
        image = f"  image: {pin}\n  env:\n  - name: OPERATOR_IMAGE_NAME\n    value: {pin}\n"
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            server_mirrors.verify_controller(assets, "")
            single = assets / "platform-cloudnative-pg-1.31.0.yaml"
            ha = assets / "platform-cloudnative-pg-ha-1.31.0.yaml"
            single.write_text(image)
            with self.assertRaises(ValueError):
                server_mirrors.verify_controller(assets, digest)
            for changed in (image[:-2] + "b", image + "  image: another:latest\n"):
                ha.write_text(changed)
                with self.assertRaises(ValueError):
                    server_mirrors.verify_controller(assets, digest)
            ha.write_text(image)
            with self.assertRaises(ValueError):
                server_mirrors.verify_controller(assets, "")
            inspect.assert_not_called()
            server_mirrors.verify_controller(assets, digest)
            inspect.assert_called_once_with(f"{repo}@{digest}", digest)
            patched = "ghcr.io/cookienom/kaedechat/cnpg"
            single.write_text(image.replace(repo, patched))
            ha.write_text(image.replace(repo, patched, 1))
            with self.assertRaises(ValueError):
                server_mirrors.verify_controller(assets, digest, patched=True)
            ha.write_text(single.read_text())
            with self.assertRaises(ValueError):
                server_mirrors.verify_controller(assets, digest)
            server_mirrors.verify_controller(assets, digest, patched=True)
            inspect.assert_called_with(f"{patched}@{digest}", digest)

    @patch("server_mirrors.subprocess.run")
    @patch("server_mirrors.subprocess.check_output")
    def test_assembled_images_keep_the_scanned_builds_and_attestations(self, inspect, copy):
        repo = "registry.example/kaede/capacity"
        registry = {}

        def store(**manifest):
            raw = json.dumps(manifest).encode()
            digest = "sha256:" + hashlib.sha256(raw).hexdigest()
            registry[f"{repo}@{digest}"] = raw
            return digest

        inspect.side_effect = lambda cmd: registry[cmd[-1]]

        def copy_proof(cmd, **kwargs):
            proof = cmd[-2].removeprefix("docker://")
            blobs = Path(cmd[-1].removeprefix("oci:")) / "blobs" / "sha256"
            blobs.mkdir(parents=True)
            (blobs / proof.split(":")[-1]).write_bytes(registry[proof])
            for layer in json.loads(registry[proof])["layers"]:
                (blobs / layer["digest"][7:]).write_bytes(registry[repo + "@" + layer["digest"]])

        copy.side_effect = copy_proof
        predicates = ["https://spdx.dev/Document", "https://slsa.dev/provenance/v1"]

        def build(arch, evidence, subject=None):
            image = store(architecture=arch)
            proof = store(subject=image, layers=[
                {"mediaType": "application/vnd.in-toto+json",
                 "digest": store(predicateType=value, predicate={"test": True},
                                 subject=[{"digest": {"sha256": subject or image[7:]}}]),
                 "annotations": {"in-toto.io/predicate-type": value}}
                for value in evidence
            ])
            return [
                {"digest": image, "platform": {"os": "linux", "architecture": arch}},
                {"digest": proof, "platform": {"os": "unknown", "architecture": "unknown"},
                 "annotations": {"vnd.docker.reference.type": "attestation-manifest",
                                 "vnd.docker.reference.digest": image}},
            ]

        def ref(entries):
            return repo + "@" + store(manifests=entries)

        amd = build("amd64", predicates)
        arm = build("arm64", predicates)
        merged = store(manifests=arm + amd)
        verify = server_mirrors.verify_application
        verify(repo, merged, ref(amd), ref(arm))
        unrelated = build("arm64", predicates, subject=amd[0]["digest"][7:])
        with self.assertRaisesRegex(ValueError, "does not describe"):
            verify(repo, store(manifests=amd + unrelated), ref(amd), ref(unrelated))
        with self.assertRaisesRegex(ValueError, "linux/amd64"):
            verify(repo, merged, ref(arm), ref(amd))
        for replaced in (amd, amd + arm + amd, amd + [arm[0] | {"digest": amd[0]["digest"]}, arm[1]]):
            with self.assertRaisesRegex(ValueError, "differs"):
                verify(repo, store(manifests=replaced), ref(amd), ref(arm))
        for predicate in predicates:
            incomplete = build("arm64", [predicate])
            with self.assertRaisesRegex(ValueError, "SBOM or provenance"):
                verify(repo, store(manifests=amd + incomplete), ref(amd), ref(incomplete))
        pin = f"{repo}@{merged}"
        with patch.dict("os.environ", CAPACITY_IMAGE=pin):
            verify(repo, merged, pin, pin)
            with self.assertRaisesRegex(ValueError, "capacity scan"):
                verify(repo, merged, pin, ref(arm))
        registry[pin] = b"{}"
        with self.assertRaisesRegex(ValueError, "digest"):
            verify(repo, merged, ref(amd), ref(arm))

    def test_rehearsal_requires_statements_for_the_loaded_image(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            blobs = root / "blobs" / "sha256"
            blobs.mkdir(parents=True)

            def store(**data):
                raw = json.dumps(data).encode()
                key = hashlib.sha256(raw).hexdigest()
                (blobs / key).write_bytes(raw)
                return {"digest": "sha256:" + key}

            platform = {"os": "linux", "architecture": "amd64"}
            config = store(**platform)
            image = store(config=config) | {"platform": platform}

            def publish(subject):
                layers = []
                for kind in ("https://spdx.dev/Document", "https://slsa.dev/provenance/v1"):
                    blob = store(predicateType=kind, predicate={"test": True},
                                 subject=[{"digest": {"sha256": subject}}])
                    layers.append(blob | {"mediaType": "application/vnd.in-toto+json",
                                          "annotations": {"in-toto.io/predicate-type": kind}})
                proof = store(layers=layers) | {
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "annotations": {"vnd.docker.reference.type": "attestation-manifest",
                                    "vnd.docker.reference.digest": image["digest"]},
                }
                index = store(manifests=[image, proof])
                (root / "index.json").write_text(json.dumps({"manifests": [index]}))
                return blobs / layers[0]["digest"][7:]

            publish("a" * 64)
            with self.assertRaisesRegex(ValueError, "does not describe"):
                server_mirrors.verify_layout(root, "amd64")
            sbom = publish(image["digest"][7:])
            self.assertEqual(server_mirrors.verify_layout(root, "amd64"), config["digest"])
            sbom.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                server_mirrors.verify_layout(root, "amd64")

    def test_missing_or_changed_platform_blocks_staging(self):
        entries = [
            {
                "platform": {"os": "linux", "architecture": cpu},
                "digest": "sha256:" + digit * 64,
            }
            for cpu, digit in [("amd64", "a"), ("arm64", "b")]
        ]

        def check(images, corrupt=False):
            raw = json.dumps({"manifests": images}).encode()
            digest = "sha256:" + hashlib.sha256(raw).hexdigest()
            return server_mirrors.platforms(raw, "changed" if corrupt else digest)

        self.assertEqual(set(check(entries)), {"amd64", "arm64"})
        for case in [entries[:1], entries + entries]:
            with self.assertRaises(ValueError):
                check(case)
        with self.assertRaises(ValueError):
            check(entries, corrupt=True)

    def test_signed_inputs_bind_baseline_channel_and_infrastructure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            assets = root / "assets"
            assets.mkdir()
            pins = json.loads(server_infra.PINS.read_text())
            for target in server_infra.TARGETS:
                for name in server_infra.expected(target, pins) | {
                    f"pulumi-sources-{target}.json"
                }:
                    (assets / name).write_bytes(b"test")
            for name in (
                "linux-amd64",
                "linux-arm64",
                "darwin-amd64",
                "darwin-arm64",
                "windows-amd64.exe",
            ):
                (assets / ("kaedectl-" + name)).write_bytes(b"test")
            for name in ("kaede.schema.json", "image-sources.json"):
                (assets / name).write_text("{}")
            images = root / "images.json"
            base = json.loads((server.ROOT / "deploy/server-images.json").read_text())
            for role in ("frontend", "backend", "capacity", "clamav", "livekit", "prometheus"):
                base[role] = "test/" + role + "@sha256:" + "e" * 64
            images.write_text(json.dumps(base))
            previous = root / "server-v1.2.3/migrations.json"
            previous.parent.mkdir()
            migrations = server.safety.sources(server.ROOT)
            self.assertIn("backend/migrations/env.py", migrations)
            self.assertTrue(all("\\" not in path for path in migrations))
            previous.write_text(server.safety.manifest(migrations), newline="")
            server.write(previous.with_name("release.json"), {
                "version": "1.2.3", "migration_sha256": server.digest(previous), "queue_protocol": 1,
                "renderer_sha256": "a" * 64, "source": "b" * 40,
            })
            prior_channel = previous.with_name("channel.json")
            withdrawal = "f" * 64
            prior_index = {
                "format": 1, "version": "1.2.3", "source": "b" * 40,
                "manifest_sha256": server.digest(previous.with_name("release.json")),
                "revoked": [withdrawal],
            }
            server.write(prior_channel, prior_index)
            revocations = root / "revoked.json"
            self.enterContext(patch.object(server, "REVOCATIONS", revocations))
            server.write(revocations, [])
            args = SimpleNamespace(
                tag="server-v1.2.4",
                source="a" * 40,
                assets=assets,
                images=images,
                baseline=[previous],
            )
            helper = assets / "kaedectl-infra-linux-arm64"
            helper.unlink()
            with self.assertRaisesRegex(ValueError, "infrastructure"):
                server.assemble(args)
            helper.write_bytes(b"test")
            with self.assertRaisesRegex(ValueError, "platform"):
                server.assemble(args)
            gateway = assets / "platform-gateway-api-1.4.1.yaml"
            gateway.write_bytes(b"example")
            (assets / "gateway-api-source.json").write_text("{}")
            controller = assets / "platform-cloudnative-pg-1.31.0.yaml"
            controller.write_text("single")
            with self.assertRaisesRegex(ValueError, "CloudNativePG"):
                server.assemble(args)
            ha = assets / "platform-cloudnative-pg-ha-1.31.0.yaml"
            ha.write_text("replicated")
            with patch.object(args, "baseline", []):
                server.assemble(args)
            first = json.loads((assets / "release.json").read_text())
            schema = first["migration_sha256"]
            self.assertEqual(first["minimum_upgrade"], first["version"])
            self.assertEqual(server.setup_paths("0" * 64), {})
            history = [rev for rev, _ in server.safety.revision_history(migrations)]
            for revision, head in {
                "fbbde11f015e510c65fa3a3658d36e51d78f9d18": "f627bce216a9",
                "74cbda8d11056d9b759502cc92162be5a1848e9d": "b97ea46d35c1",
                "de9e4d78d9672e7e391264a6ae3f8a7effc81fc1": "b97ea46d35c1",
                "fbe7db1f49fc1f00fd0271bcd72a6e65f63b9636": "b97ea46d35c1",
                "267b036e5ea49af85469cb14c36c105a50f47601": "b97ea46d35c1",
            }.items():
                path = first["setup_restore_paths"][revision]
                self.assertEqual(path["target_sha256"], schema)
                self.assertEqual(path["revisions"], history[history.index(head) + 1:])
            self.assertEqual(first["paths"], [{
                "baseline_sha256": schema, "target_sha256": schema, "revisions": []
            }])
            for name in ("channel.json", "release.json", "SHA256SUMS"):
                (assets / name).unlink()
            with self.assertRaisesRegex(ValueError, "retain all withdrawals"):
                server.assemble(args)
            server.write(revocations, [withdrawal, "d" * 64])
            server.assemble(args)
            manifest = assets / "release.json"
            release = json.loads(manifest.read_text())
            channel = json.loads((assets / "channel.json").read_text())
            self.assertEqual(channel["manifest_sha256"], server.digest(manifest))
            self.assertEqual(channel["revoked"], [withdrawal, "d" * 64])
            self.assertEqual(release["queue_protocol"], 1)
            self.assertEqual(release["renderer_sha256"], server.server_renderer.fingerprint())
            self.assertEqual(release["minimum_installer"], "1.2.4")
            self.assertEqual(release["artifacts"][gateway.name], server.digest(gateway))
            self.assertEqual(release["artifacts"][ha.name], server.digest(ha))
            self.assertEqual(release["artifacts"][controller.name], server.digest(controller))
            self.assertEqual(release["minimum_upgrade"], "1.2.3")
            self.assertEqual(
                release["paths"][0]["baseline_sha256"], server.digest(previous)
            )
            self.assertEqual(
                release["paths"][0]["target_sha256"], release["migration_sha256"]
            )
            self.assertEqual(release["artifacts"][helper.name], server.digest(helper))

            for name in ("channel.json", "release.json", "SHA256SUMS"):
                (assets / name).unlink()
            previous_manifest = previous.with_name("release.json")
            metadata = json.loads(previous_manifest.read_text())
            metadata["renderer_sha256"] = release["renderer_sha256"]
            server.write(previous_manifest, metadata)
            source = server.digest(previous_manifest)
            with self.assertRaisesRegex(ValueError, "channel does not match"):
                server.assemble(args)
            server.write(prior_channel, prior_index | {"manifest_sha256": source})
            approvals = root / "maintenance.json"
            with patch.object(server, "APPROVALS", approvals):
                server.write(approvals, {"1.2.4": {source: ["wrong"]}})
                with self.assertRaisesRegex(ValueError, "maintenance chain"):
                    server.assemble(args)
                server.write(approvals, {"1.2.4": {source: []}})
                server.assemble(args)
            self.assertEqual(json.loads(manifest.read_text())["maintenance_paths"][source]["revisions"], [])
            self.assertEqual(json.loads(manifest.read_text())["minimum_installer"], "1.2.3")
