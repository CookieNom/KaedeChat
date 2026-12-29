from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
NGINX_EXAMPLE = ROOT / "deploy" / "nginx" / "kaede.conf.example"


def directives(block: str) -> list[list[str]]:
    return [
        shlex.split(clause.strip()) for clause in block.split(";") if clause.strip()
    ]


class NginxGatewayRoutingTests(unittest.TestCase):
    def test_both_gateway_paths_preserve_websocket_upgrades(self) -> None:
        config = re.sub(r"(?m)#.*$", "", NGINX_EXAMPLE.read_text(encoding="utf-8"))
        locations = re.findall(r"location\s+~\s+(\S+)\s*\{([^{}]*)\}", config)
        for path in ("/gateway", "/api/v1/bots/gateway"):
            with self.subTest(path=path):
                matches = [
                    (pattern, block)
                    for pattern, block in locations
                    if re.search(pattern, path)
                ]
                self.assertEqual(len(matches), 1)
                pattern, block = matches[0]
                policy = directives(block)
                self.assertIn(["proxy_set_header", "Upgrade", "$http_upgrade"], policy)
                self.assertIn(
                    ["proxy_set_header", "Connection", "$kaede_connection_upgrade"],
                    policy,
                )
                self.assertIn(["proxy_pass", "http://kaede_caddy"], policy)
                self.assertIn(["proxy_read_timeout", "3600s"], policy)
                self.assertIn(["proxy_buffering", "off"], policy)
                self.assertIn(["limit_conn", "kaede_gateway_connections", "20"], policy)
                for ordinary in (
                    "/api/v1/bots/token",
                    "/api/v1/bot-workers/targets",
                    "/api/v1/bots/gateway/extra",
                    "/gateway/extra",
                    "/",
                ):
                    self.assertIsNone(re.search(pattern, ordinary))


class NginxVoiceRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config = re.sub(r"(?m)#.*$", "", NGINX_EXAMPLE.read_text(encoding="utf-8"))
        cls.livekit = re.search(
            r"location\s+~\s+\^/livekit\(\?:/\|\$\)\s*\{([^{}]*)\}", cls.config
        ).group(1)
        cls.policy = directives(cls.livekit)

    def test_livekit_has_a_dedicated_websocket_location(self) -> None:
        self.assertIn(["proxy_set_header", "Upgrade", "$http_upgrade"], self.policy)
        connection = next(
            item[2]
            for item in self.policy
            if item[:2] == ["proxy_set_header", "Connection"]
        )
        mapping = re.search(
            r"map\s+\$http_upgrade\s+" + re.escape(connection) + r"\s*\{([^{}]*)\}",
            self.config,
        )
        self.assertIsNotNone(mapping)
        self.assertIn(["default", "upgrade"], directives(mapping.group(1)))
        self.assertIn(["", "close"], directives(mapping.group(1)))
        self.assertIn(["proxy_buffering", "off"], self.policy)
        timeout = next(
            item[1] for item in self.policy if item[0] == "proxy_read_timeout"
        )
        self.assertRegex(timeout, r"^[1-9]\d*[smhd]?$")

    def test_livekit_handshakes_have_dedicated_admission_limits(self) -> None:
        connection = next(item for item in self.policy if item[0] == "limit_conn")
        request = next(item for item in self.policy if item[0] == "limit_req")
        self.assertGreater(int(connection[2]), 0)
        request_zone = next(
            value.removeprefix("zone=")
            for value in request[1:]
            if value.startswith("zone=")
        )
        self.assertIn("nodelay", request)
        self.assertTrue(
            any(value.startswith("burst=") and int(value[6:]) > 0 for value in request)
        )
        self.assertRegex(
            self.config,
            r"limit_conn_zone\s+\$binary_remote_addr\s+zone="
            + re.escape(connection[1])
            + r":[1-9]\d*[kKmM]?\s*;",
        )
        self.assertRegex(
            self.config,
            r"limit_req_zone\s+\$binary_remote_addr\s+zone="
            + re.escape(request_zone)
            + r":[1-9]\d*[kKmM]?\s+rate=[1-9]\d*r/[sm]\s*;",
        )
        outside = self.config.replace(self.livekit, "")
        self.assertNotRegex(
            outside, r"limit_conn\s+" + re.escape(connection[1]) + r"\s"
        )
        self.assertNotRegex(
            outside, r"limit_req\s+zone=" + re.escape(request_zone) + r"\s"
        )


class NginxPublicPagesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config = re.sub(r"(?m)#.*$", "", NGINX_EXAMPLE.read_text(encoding="utf-8"))
        media = re.search(r"location /media/public/ \{(.*?)\n    \}", cls.config, re.S)
        cls.media = directives(re.sub(r"limit_except[^{]*\{[^{}]*\}", "", media.group(1)))
        cls.page_pattern, page = re.search(
            r"location ~ (\S*discover\S*) \{([^{}]*)\}", cls.config
        ).groups()
        cls.pages = directives(page)

    def test_media_streams_without_disk_and_drops_stalled_clients(self) -> None:
        for directive in (
            ["proxy_buffering", "off"],
            ["proxy_max_temp_file_size", "0"],
            ["proxy_cache", "off"],
            ["send_timeout", "30s"],
        ):
            self.assertIn(directive, self.media)

    def test_locations_keep_trusted_headers_and_inherited_security_headers(self) -> None:
        for policy in (self.media, self.pages):
            for name, value in (
                ("X-Forwarded-For", "$remote_addr"),
                ("X-Forwarded-Proto", "https"),
                ("X-Kaede-Edge-Secret", "replace-with-kaede-edge-secret"),
            ):
                self.assertIn(["proxy_set_header", name, value], policy)
            # One add_header here would drop every server-level security header.
            self.assertNotIn("add_header", [item[0] for item in policy])

    def test_limits_are_separate_from_other_traffic(self) -> None:
        for policy in (self.media, self.pages):
            connection = next(item[1] for item in policy if item[0] == "limit_conn")
            request = next(item[1] for item in policy if item[0] == "limit_req")
            self.assertEqual(len(re.findall(rf"limit_conn {connection} ", self.config)), 1)
            self.assertEqual(len(re.findall(rf"limit_req {request} ", self.config)), 1)

    def test_managed_edge_matches_public_limits_and_inherits_trusted_headers(
        self,
    ) -> None:
        edge = (ROOT / "deploy/compose/nginx.conf").read_text(encoding="utf-8")
        for zone in re.findall(
            r"limit_\w+_zone [^;]+zone=kaede_public_[^;]+;", self.config
        ):
            self.assertIn(
                zone.replace("$binary_remote_addr", "$http_x_forwarded_for"), edge
            )
        for route, policy in (
            ("/media/public/", self.media),
            ("~ " + self.page_pattern, self.pages),
        ):
            block = edge.split("location " + route + " {", 1)[1].split(
                "\n        }", 1
            )[0]
            if policy is self.media:
                self.assertIn("limit_except GET { deny all; }", block)
            managed = directives(re.sub(r"limit_except[^{]*\{[^{}]*\}", "", block))
            for directive in policy:
                if directive[0] in {
                    "limit_conn",
                    "limit_req",
                    "client_max_body_size",
                    "proxy_buffering",
                    "proxy_max_temp_file_size",
                    "proxy_cache",
                    "send_timeout",
                }:
                    self.assertIn(directive, managed)
            # A per-location header would discard the authenticated parent headers.
            self.assertNotIn("proxy_set_header", [item[0] for item in managed])
            self.assertIn(["proxy_pass", "$internal"], managed)

    def test_page_limits_do_not_cover_signed_in_routes(self) -> None:
        for path in ("/discover", "/communities/a", "/api/v1/public/reports"):
            self.assertIsNotNone(re.search(self.page_pattern, path))
        for path in ("/api/v1/publications", "/api/v1/users", "/discovery", "/"):
            self.assertIsNone(re.search(self.page_pattern, path))


if __name__ == "__main__":
    unittest.main()
