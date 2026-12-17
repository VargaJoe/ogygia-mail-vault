"""Real SQLCipher HTTP authorization, correlation and source-boundary contracts."""
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from ogygia import server
from ogygia.storage import OgygiaStorage


class CaptureApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.vault = OgygiaStorage(self.directory / "capture-http.cbox")
        self.vault.open("disposable-capture-api-password")
        self.a = self.vault.capture_create({"name": "Allowed", "enabled": True})["id"]
        self.b = self.vault.capture_create({"name": "Foreign", "enabled": True})["id"]
        self.provider = self.vault.add_account({"name": "Ordinary", "imap_host": "imap.example.test", "imap_user": "fixture"})
        self.keys = {}
        grants = {"read": "read", "purge": "purge", "admin": "manage_accounts", "full":
                  "read,purge,manage_accounts,manage_sync,sync,send,draft,remote_write,import", "foreign": "read,purge"}
        for name, permissions in grants.items():
            identity, secret = self.vault.add_api_key({"name": name, "permissions": permissions,
                                                       "account_ids": str(self.b if name == "foreign" else self.a)})
            self.keys[name] = (identity, {"Authorization": "Bearer " + secret})
        self.listener = Mock()
        self.listener.status.return_value = {"state": "disabled", "message": "Fixture listener disabled."}
        self.patches = [patch.object(server, "_VAULT_DIR", self.directory),
                        patch("ogygia.capture_api.service", return_value=self.listener)]
        for item in self.patches:
            item.start()
        server._vault_sessions["capture-api-owner"] = self.vault
        self.client = TestClient(server.app)
        self.client.cookies.set(server._SESSION_COOKIE, "capture-api-owner")

    def tearDown(self):
        self.client.close()
        for vault, _, _ in server._agent_vault_cache.values():
            server.vault_runtime.retire(vault)
        server._agent_vault_cache.clear()
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        for item in reversed(self.patches):
            item.stop()
        self.vault.stop_search_index()
        self.vault.close()
        self.temp.cleanup()

    def request(self, method, path, key="read", **kwargs):
        return self.client.request(method, "/agent/capture" + path, headers=self.keys[key][1], **kwargs)

    def accept(self, run="run-a", recipient="hidden@example.test", mailbox=None):
        identity = mailbox or self.a
        raw = ("From: header@example.test\r\nTo: visible@example.test\r\nSubject: HTTP fixture\r\n"
               "Message-ID: <repeated@example.test>\r\nX-Ogygia-Test-Run: " + run + "\r\n\r\nFixture body\r\n").encode()
        return self.vault.capture_accept(identity, raw, "envelope@example.test", [recipient],
                                         expected_revision=self.vault.capture_get(identity)["revision"])

    def test_owner_credentials_once_revision_conflict_and_admin_denial(self):
        created = self.client.post("/api/capture/mailboxes", json={"name": "Created"})
        self.assertEqual(created.status_code, 201, created.text)
        value = created.json()
        self.assertFalse(value["enabled"])
        self.assertEqual(value["host"], "127.0.0.1")
        self.assertTrue(value["password"])
        self.assertEqual(created.headers["cache-control"], "no-store")
        settings = {key: value[key] for key in ("name", "host", "port", "enabled", "allow_network",
                    "max_message_bytes", "max_messages", "max_bytes", "retention_hours", "revision")}
        updated = self.client.put(f"/api/capture/mailboxes/{value['id']}", json=settings | {"name": "Renamed"})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertNotIn("password", updated.json())
        self.assertEqual(updated.json()["revision"], value["revision"] + 1)
        self.assertEqual(self.client.put(f"/api/capture/mailboxes/{value['id']}", json=settings).status_code, 409)
        rotated = self.client.post(f"/api/capture/mailboxes/{value['id']}/rotate")
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertNotEqual(rotated.json()["password"], value["password"])
        listed = self.client.get("/api/capture/mailboxes")
        self.assertNotIn(rotated.json()["password"], listed.text)
        self.assertNotIn('"password"', listed.text)
        for method, path, payload in [("POST", "/mailboxes", {"name": "Denied"}),
                ("PUT", f"/mailboxes/{self.a}", settings),
                ("POST", f"/mailboxes/{self.a}/rotate", None),
                ("POST", f"/mailboxes/{self.a}/self-test", None)]:
            self.assertEqual(self.request(method, path, "admin", json=payload).status_code, 403)

    def test_validation_literal_bind_network_consent_and_no_http_ingest(self):
        for values in ({"host": "localhost"}, {"host": "0.0.0.0"}, {"port": 25},
                       {"max_messages": 0}, {"retention_hours": 8761}, {"max_bytes": 10 * 1024**3 + 1},
                       {"password": "never-echo-fixture-secret"}):
            result = self.client.post("/api/capture/mailboxes", json={"name": "Invalid"} | values)
            self.assertEqual(result.status_code, 422, result.text)
            self.assertNotIn("never-echo-fixture-secret", result.text)
        valid = self.client.post("/api/capture/mailboxes", json={"name": "Network", "host": "0.0.0.0", "allow_network": True})
        self.assertEqual(valid.status_code, 201, valid.text)
        self.assertEqual(self.client.post(f"/api/capture/mailboxes/{self.a}/messages", content=b"raw mail").status_code, 405)

    def test_read_scope_cursor_correlation_and_private_envelope(self):
        first, second = self.accept(), self.accept(run="run-b", recipient="other@example.test")
        self.accept(mailbox=self.b)
        listed = self.request("GET", "/mailboxes")
        self.assertEqual([value["id"] for value in listed.json()["items"]], [self.a])
        self.assertNotIn('"password"', listed.text)
        self.assertEqual(self.request("GET", "/mailboxes", "purge").status_code, 403)
        result = self.request("GET", f"/mailboxes/{self.a}/messages?run_id=run-a&recipient=HIDDEN@example.test")
        first_public = first | {"relay": self.vault.capture_relay_result(first["id"])}
        self.assertEqual(result.json()["items"], [first_public])
        self.assertEqual(first_public["relay"]["status"], "held")
        self.assertEqual(first_public["relay"]["reason"], "relay_disabled")
        self.assertFalse(result.json()["timed_out"])
        result = self.request("GET", f"/mailboxes/{self.a}/messages?after_id={first['id']}&limit=1")
        self.assertEqual(result.json()["items"], [second | {"relay": self.vault.capture_relay_result(second["id"])}])
        self.assertEqual(self.request("GET", f"/mailboxes/{self.b}/messages").status_code, 403)
        detail = self.client.get(f"/agent/messages/{first['email_id']}", headers=self.keys["read"][1])
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["capture_envelope"], first_public)
        self.assertEqual(self.client.get(f"/api/messages/{first['email_id']}").json()["capture_envelope"], first_public)
        self.assertIn("hidden@example.test", detail.text)
        self.assertEqual(self.client.get(f"/agent/messages/{first['email_id']}", headers=self.keys["foreign"][1]).status_code, 403)

    def test_wait_requires_correlation_and_times_out(self):
        result = self.request("GET", f"/mailboxes/{self.a}/messages?timeout=0.1")
        self.assertEqual(result.status_code, 400)
        result = self.request("GET", f"/mailboxes/{self.a}/messages?timeout=0.1&run_id=missing")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"items": [], "timed_out": True})

    def test_wait_reauthorizes_revocation_before_returning_new_events(self):
        observed = threading.Event()
        real_query = OgygiaStorage.capture_query

        def query(vault, *args, **kwargs):
            value = real_query(vault, *args, **kwargs)
            observed.set()
            return value

        with patch.object(OgygiaStorage, "capture_query", query), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request, "GET", f"/mailboxes/{self.a}/messages?timeout=3&run_id=late")
            self.assertTrue(observed.wait(2), "First authorized polling query did not run")
            self.vault.revoke_api_key(self.keys["read"][0])
            self.accept(run="late")
            result = future.result(timeout=4)
        self.assertIn(result.status_code, (401, 403), result.text)
        self.assertNotIn("envelope@example.test", result.text)

    def test_wait_reauthorizes_scope_narrowing(self):
        observed = threading.Event()
        real_query = OgygiaStorage.capture_query

        def query(vault, *args, **kwargs):
            value = real_query(vault, *args, **kwargs)
            observed.set()
            return value

        with patch.object(OgygiaStorage, "capture_query", query), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request, "GET", f"/mailboxes/{self.a}/messages?timeout=3&run_id=late")
            self.assertTrue(observed.wait(2), "First authorized polling query did not run")
            data = self.vault._keyring.load()
            next(slot for slot in data["key_slots"] if slot["id"] == self.keys["read"][0])["account_ids"] = str(self.b)
            self.vault._keyring.save(data)
            self.accept(run="late")
            result = future.result(timeout=4)
        self.assertEqual(result.status_code, 403, result.text)
        self.assertNotIn("envelope@example.test", result.text)

    def test_cleanup_requires_purge_and_explicit_selection(self):
        first, second = self.accept(), self.accept(run="run-b")
        for path in (f"/mailboxes/{self.a}/messages", f"/mailboxes/{self.a}/messages?clear_all=true&run_id=run-a"):
            self.assertEqual(self.request("DELETE", path, "purge").status_code, 400)
        self.assertEqual(self.request("DELETE", f"/mailboxes/{self.a}/messages?run_id=run-a").status_code, 403)
        self.assertEqual(self.request("DELETE", f"/mailboxes/{self.b}/messages?clear_all=true", "purge").status_code, 403)
        result = self.request("DELETE", f"/mailboxes/{self.a}/messages?run_id=run-a", "purge")
        self.assertEqual(result.json(), {"deleted": 1})
        self.assertIsNone(self.vault.get_email(first["email_id"]))
        self.assertIsNotNone(self.vault.get_email(second["email_id"]))
        self.assertEqual(self.request("DELETE", f"/mailboxes/{self.a}/messages?clear_all=true", "purge").json(), {"deleted": 1})

    def test_capture_source_keeps_imap_import_boundaries_and_requires_outgoing_sender(self):
        smtp_path = f"/agent/outbound/accounts/{self.a}/smtp"
        settings = self.client.get(smtp_path, headers=self.keys["full"][1])
        self.assertEqual(settings.status_code, 200, settings.text)
        self.assertEqual(settings.json()["identities"], [])
        self.assertNotIn("password", settings.json())
        self.assertFalse(settings.json()["credential_configured"])
        self.assertEqual(self.client.get(smtp_path, headers=self.keys["read"][1]).status_code, 403)
        paths = [("PUT", f"/api/accounts/{self.a}", {"enabled": True, "imap_host": "example.test"}),
                 ("DELETE", f"/api/accounts/{self.a}", None),
                 ("PUT", f"/agent/accounts/{self.a}/settings", {"enabled": True}),
                 ("PUT", f"/agent/accounts/{self.a}/sync-policy", {"max_messages": 1}),
                 ("POST", f"/agent/accounts/{self.a}/test-connection", None),
                 ("GET", f"/agent/accounts/{self.a}/remote-folders", None),
                 ("PUT", f"/api/accounts/{self.a}/remote-write", {"enabled": True}),
                 ("POST", f"/agent/outbound/accounts/{self.a}/smtp/test", None),
                 ("POST", "/agent/jobs", {"account_id": self.a}),
                 ("POST", "/agent/sync/schedules", {"enabled": False, "account_ids": [self.a]}),
                 ("POST", "/agent/archive/imports", {"format": "eml", "filename": "fixture.eml", "bytes": 10, "account_id": self.a}),
                 ("POST", "/agent/outbound/drafts", {"account_id": self.a, "sender_id": "primary", "to": ["recipient@example.test"]})]
        with patch("ogygia.sync.imaplib.IMAP4_SSL", side_effect=AssertionError("Capture must never open IMAP")):
            for method, path, payload in paths:
                result = self.client.request(method, path, json=payload, headers=self.keys["full"][1] if path.startswith("/agent/") else {})
                self.assertIn(result.status_code, (400, 403, 409), (path, result.text))
        self.assertEqual(self.vault.get_account(self.a)["source_kind"], "smtp_capture")
        self.assertFalse(self.vault.get_account(self.a)["enabled"])

    def test_self_test_errors_are_safe_and_feature_discoverable(self):
        self.listener.self_test.side_effect = RuntimeError("fixture-provider-password-must-not-leak")
        result = self.client.post(f"/api/capture/mailboxes/{self.a}/self-test")
        self.assertEqual(result.status_code, 409)
        self.assertNotIn("fixture-provider-password", result.text)
        features = self.client.get("/agent/capabilities", headers=self.keys["read"][1]).json()["features"]
        self.assertIn("smtp-test-capture", features)
        schema = self.client.get("/openapi.json").json()
        self.assertTrue(schema["paths"]["/agent/capture/mailboxes"]["get"]["security"])
