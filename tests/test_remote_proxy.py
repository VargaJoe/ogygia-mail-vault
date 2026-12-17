from __future__ import annotations

import socket
import os
import unittest
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from fastapi.testclient import TestClient

from ogygia import server

from ogygia.remote_proxy import ProxyTarget, relay_request, validate_dns_server, validate_server_url


class RemoteProxyValidationTests(unittest.TestCase):
    def test_dns_server_must_be_an_ip_address(self) -> None:
        self.assertEqual(validate_dns_server(" 192.0.2.53 "), "192.0.2.53")
        self.assertEqual(validate_dns_server("2001:db8::53"), "2001:db8::53")
        with self.assertRaisesRegex(ValueError, "IPv4 or IPv6"):
            validate_dns_server("resolver.example.test")
        with self.assertRaises(ValueError):
            validate_dns_server("192.0.2.53:53")

    def test_server_url_keeps_hostname_for_tls(self) -> None:
        self.assertEqual(
            validate_server_url("https://ogygia.example.test/api/"),
            "https://ogygia.example.test",
        )
        self.assertEqual(
            validate_server_url("https://ogygia.example.test:8443/base"),
            "https://ogygia.example.test:8443/base",
        )
        self.assertEqual(validate_server_url("https://ogygia.example.test/base/agent/"),
                         "https://ogygia.example.test/base")

    def test_relay_rejects_namespace_escape_before_dns_or_network(self) -> None:
        target = ProxyTarget("https://ogygia.example.test", "192.0.2.53", time.time())
        with patch("ogygia.remote_proxy.resolve_with_dns", side_effect=AssertionError("must validate before DNS")):
            for path in ("../health", "%2e%2e/health", "%252e%252e/health", "%252525252e%252525252e/health", "//other.example.test", "messages\\..\\health", "info?override=1", "info\r\n"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    relay_request(target, "GET", path, "", {}, b"", api_namespace="agent")
            with self.assertRaises(ValueError):
                relay_request(target, "GET", "health", "", {}, b"", api_namespace="private")

    def test_server_url_rejects_credentials_and_query(self) -> None:
        with self.assertRaises(ValueError):
            validate_server_url("https://user:pass@ogygia.example.test")
        with self.assertRaises(ValueError):
            validate_server_url("https://ogygia.example.test?target=other")

    def test_relay_uses_resolved_address_but_preserves_remote_host(self) -> None:
        observed: dict[str, str] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                observed["path"] = self.path
                observed["host"] = self.headers["Host"]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *_args) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        target = ProxyTarget(
            f"http://ogygia.example.test:{server.server_port}/base",
            "192.0.2.53",
            time.time(),
        )
        try:
            with patch("ogygia.remote_proxy.resolve_with_dns", return_value=["127.0.0.1"]):
                status, headers, body = relay_request(
                    target, "GET", "info", "fresh=1", {"Accept": "application/json"}, b""
                )
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()

        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(body, b'{"ok":true}')
        self.assertEqual(observed["path"], "/base/api/info?fresh=1")
        self.assertEqual(observed["host"], f"ogygia.example.test:{server.server_port}")

    def test_relay_retries_connection_but_not_a_transmitted_mutation(self) -> None:
        observed = {"attempts": 0, "connections": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                observed["attempts"] += 1
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

            def log_message(self, *_args) -> None:
                pass

        upstream = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        target = ProxyTarget(
            f"http://ogygia.example.test:{upstream.server_port}",
            "192.0.2.53",
            time.time(),
        )
        real_create_connection = socket.create_connection

        def connect(address, timeout=None):
            observed["connections"] += 1
            if observed["connections"] == 1:
                raise OSError("first resolved address unavailable")
            return real_create_connection(address, timeout=timeout)

        try:
            with (
                patch(
                    "ogygia.remote_proxy.resolve_with_dns",
                    return_value=["127.0.0.2", "127.0.0.1", "127.0.0.1"],
                ),
                patch("ogygia.remote_proxy.socket.create_connection", side_effect=connect),
                self.assertRaisesRegex(OSError, "after connecting"),
            ):
                relay_request(
                    target,
                    "POST",
                    "messages/7/move",
                    "",
                    {"Content-Type": "application/json"},
                    b'{"folder":"Archive"}',
                )
        finally:
            upstream.shutdown()
            thread.join(timeout=2)
            upstream.server_close()

        self.assertEqual(observed["connections"], 2)
        self.assertEqual(observed["attempts"], 1)

    def test_agent_relay_preserves_bearer_and_omits_browser_credentials_and_upstream_cookies(self):
        observed = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                observed.update(path=self.path, authorization=self.headers.get("Authorization"),
                                cookie=self.headers.get("Cookie"), origin=self.headers.get("Origin"),
                                referer=self.headers.get("Referer"))
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "owner=must-not-return")
                self.end_headers()
                self.wfile.write(b'{"detail":"Read permission required"}')

            def log_message(self, *_args):
                pass

        upstream = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        target = ProxyTarget(f"http://ogygia.example.test:{upstream.server_port}/base", "192.0.2.53", time.time())
        try:
            with patch("ogygia.remote_proxy.resolve_with_dns", return_value=["127.0.0.1"]):
                status, headers, content = relay_request(target, "GET", "client/bootstrap", "", {
                    "Authorization": "Bearer disposable-agent", "Cookie": "owner=local-only",
                    "Origin": "http://localhost", "Referer": "http://localhost/"}, b"", api_namespace="agent")
        finally:
            upstream.shutdown()
            thread.join(2)
            upstream.server_close()
        self.assertEqual(observed["path"], "/base/agent/client/bootstrap")
        self.assertEqual(observed["authorization"], "Bearer disposable-agent")
        for field in ("cookie", "origin", "referer"):
            self.assertIsNone(observed[field])
        self.assertEqual(status, 403)
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn(b"Read permission required", content)


class RemoteProxyRouteTests(unittest.TestCase):
    def test_desktop_config_exposes_explicit_agent_namespace_with_no_owner_fallback(self):
        with patch.dict(os.environ, {"OGYGIA_DESKTOP_MODE": "1"}), TestClient(server.app, base_url="http://localhost") as client:
            connection = client.post("/api/desktop/remote-proxy", json={
                "server_url": "https://ogygia.example.test", "dns_server": "192.0.2.53"})
            self.assertEqual(connection.status_code, 200)
            value = connection.json()
            self.assertEqual(value["agent_base"], value["api_base"] + "/agent")
            with patch("ogygia.remote_proxy.relay_request", return_value=(403, {"Content-Type": "application/json"}, b'{"detail":"denied"}')) as relay:
                denied = client.get(value["agent_base"] + "/client/bootstrap", headers={"Authorization": "Bearer disposable-agent"})
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(relay.call_args.args[2], "client/bootstrap")
                self.assertEqual(relay.call_args.kwargs["api_namespace"], "agent")
                self.assertEqual(relay.call_args.args[4]["authorization"], "Bearer disposable-agent")
                client.get(value["api_base"] + "/info")
                self.assertEqual(relay.call_args.args[2], "info")
                self.assertEqual(relay.call_args.kwargs["api_namespace"], "api")
                before = relay.call_count
                self.assertEqual(client.get(value["agent_base"] + "/capabilities", headers={"Origin": "https://other.example.test"}).status_code, 403)
                self.assertEqual(relay.call_count, before)

    def test_agent_relay_remains_unavailable_outside_desktop(self):
        with patch.dict(os.environ, {"OGYGIA_DESKTOP_MODE": "0"}), TestClient(server.app, base_url="http://localhost") as client:
            response = client.get("/api/desktop/remote-proxy/nonexistent/agent/capabilities")
            self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
