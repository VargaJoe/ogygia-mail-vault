"""Real owner/delegated relay HTTP contracts backed by SQLCipher and SMTP."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from ogygia import server
from ogygia.outbound_service import OutboundService
from ogygia.permissions import PERMISSIONS
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.workspace_api import WorkspaceContext
from tests.outbound_fixtures import SMTPSink


@unittest.skipUnless(_HAS_SQLCIPHER, "Relay HTTP integration requires actual SQLCipher.")
class RelayApiTests(unittest.TestCase):
    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        self.temporary = tempfile.TemporaryDirectory(prefix="relay-api-", dir=build)
        self.directory = Path(self.temporary.name)
        self.vault = OgygiaStorage(self.directory / "relay.cbox")
        self.vault.open("public-disposable-relay-api-password")
        self.sink = SMTPSink()
        self.sink.__enter__()
        self.service = OutboundService()
        self.box = self.vault.capture_create({"name": "Disposable HTTP relay", "enabled": True})
        self.account = self.box["id"]
        self.vault.outbound_save_settings(self.account, self.sink.settings() | {
            "identities": [{"id": "primary", "address": "relay@example.test", "name": "Relay", "signature": ""}],
            "sent_enabled": False, "sent_folder": "Sent", "sent_tls": "loopback"})
        self.owner = WorkspaceContext(self.vault, None, {"type": "owner", "id": "owner"}, set(PERMISSIONS))
        self.policy = self.vault.relay_save_policy(self.owner, self.account, {
            "enabled": True, "automatic": False, "mode": "original", "destinations": [],
            "allowed_recipients": ["*@example.test"], "sender_id": "primary", "revision": 1})
        self.event = self.vault.capture_accept(self.account,
            b"From: Original <original@example.test>\r\nTo: allowed@example.test,denied@elsewhere.test\r\n"
            b"Message-ID: <relay-api-original@example.test>\r\nSubject: HTTP relay fixture\r\n\r\nFixture body\r\n",
            "bounce@example.test", ["allowed@example.test", "denied@elsewhere.test"], expected_revision=self.box["revision"])
        self.keys = {}
        for name, permissions in {"read": "read", "send": "send", "purge": "purge", "full": "read,send", "admin": "manage_accounts", "narrow": "read,send"}.items():
            key_id, key = self.vault.add_api_key({"name": name, "permissions": permissions, "account_ids": str(self.account)})
            self.keys[name] = {"Authorization": "Bearer " + key}
            if name == "narrow":
                data = self.vault._keyring.load()
                next(slot for slot in data["key_slots"] if slot["id"] == key_id)["sender_ids"] = f"{self.account}:other"
                self.vault._keyring.save(data)
        self.patches = [patch.object(server, "_VAULT_DIR", self.directory),
                        patch("ogygia.outbound_service.outbound_service", self.service)]
        for item in self.patches:
            item.start()
        server._vault_sessions["relay-api-owner"] = self.vault
        self.client = TestClient(server.app)
        self.client.cookies.set(server._SESSION_COOKIE, "relay-api-owner")
        self.base = f"/api/capture/mailboxes/{self.account}"

    def tearDown(self):
        self.service.join(10)
        self.service.shutdown()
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
        self.sink.__exit__(None, None, None)
        self.temporary.cleanup()

    def path(self, operation):
        return self.base + f"/messages/{self.event['id']}/" + operation

    def test_owner_policy_revision_and_delegate_administration_denial(self):
        response = self.client.get(self.base + "/relay")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["authorizer"], "owner")
        body = {key: self.policy[key] for key in ("enabled", "automatic", "mode", "destinations", "allowed_recipients", "sender_id", "revision")}
        denied = self.client.put(self.base.replace("/api/", "/agent/") + "/relay", json=body, headers=self.keys["admin"])
        self.assertEqual(denied.status_code, 403, denied.text)
        saved = self.client.put(self.base + "/relay", json=body)
        self.assertEqual(saved.status_code, 200, saved.text)
        stale = self.client.put(self.base + "/relay", json=body)
        self.assertEqual(stale.status_code, 409, stale.text)

    def test_preview_requires_read_send_and_sender_scope(self):
        for key in ("read", "send", "purge", "narrow"):
            response = self.client.post(self.path("relay-preview").replace("/api/", "/agent/"), json={}, headers=self.keys[key])
            self.assertEqual(response.status_code, 403, (key, response.text))
            response = self.client.post(self.path("relay").replace("/api/", "/agent/"), json={
                "policy_revision": self.policy["revision"], "idempotency_key": "denied-release-" + key}, headers=self.keys[key])
            self.assertEqual(response.status_code, 403, (key, response.text))
        response = self.client.post(self.path("relay-preview").replace("/api/", "/agent/"), json={}, headers=self.keys["full"])
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertEqual(preview["recipients"], ["allowed@example.test"])
        self.assertEqual(preview["skipped_recipients"], ["denied@elsewhere.test"])
        self.assertIn("denied@elsewhere.test", preview["headers"]["to"])
        self.assertEqual(preview["from_address"], "relay@example.test")
        self.assertEqual(preview["headers"]["from"], "Original <original@example.test>")

    def test_allowlist_changes_exact_domain_subdomain_allow_all_and_invalid_wildcard(self):
        body = {key: self.policy[key] for key in ("enabled", "automatic", "mode", "destinations", "allowed_recipients", "sender_id", "revision")}
        for rules, expected in [(["allowed@example.test"], ["allowed@example.test"]),
                                (["*@elsewhere.test"], ["denied@elsewhere.test"]),
                                (["*@sub.example.test"], []),
                                (["*"], ["allowed@example.test", "denied@elsewhere.test"])]:
            body["allowed_recipients"] = rules
            saved = self.client.put(self.base + "/relay", json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            body["revision"] = saved.json()["revision"]
            preview = self.client.post(self.path("relay-preview"), json={})
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json()["recipients"], expected)
            self.assertEqual(preview.json()["can_release"], bool(expected))
            self.assertEqual(saved.json()["allow_all_warning"], rules == ["*"])
        invalid = self.client.put(self.base + "/relay", json=body | {"allowed_recipients": ["*@bad.*.test"]})
        self.assertEqual(invalid.status_code, 400, invalid.text)

    def test_scoped_agent_can_manually_release_but_purge_is_independent(self):
        response = self.client.post(self.path("relay").replace("/api/", "/agent/"), json={
            "policy_revision": self.policy["revision"], "idempotency_key": "agent-scoped-release"}, headers=self.keys["full"])
        self.assertEqual(response.status_code, 202, response.text)
        self.service.join(10)
        self.assertEqual(len(self.sink.messages), 1)
        denied = self.client.delete(self.base.replace("/api/", "/agent/") + "/messages?clear_all=true", headers=self.keys["full"])
        self.assertEqual(denied.status_code, 403, denied.text)
        allowed = self.client.delete(self.base.replace("/api/", "/agent/") + "/messages?clear_all=true", headers=self.keys["purge"])
        self.assertEqual(allowed.status_code, 200, allowed.text)

    def test_release_is_idempotent_and_read_scoped_capture_lists_safe_actual_outcome(self):
        body = {"policy_revision": self.policy["revision"], "idempotency_key": "http-manual-release"}
        first = self.client.post(self.path("relay"), json=body)
        self.assertEqual(first.status_code, 202, first.text)
        self.service.join(10)
        replay = self.client.post(self.path("relay"), json=body)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(first.json()["id"], replay.json()["id"])
        self.assertEqual(len(self.sink.messages), 1)
        result = self.client.get("/api/outbound/outbox/" + first.json()["id"])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "accepted")
        listed = self.client.get(self.base.replace("/api/", "/agent/") + "/messages", headers=self.keys["read"])
        self.assertEqual(listed.status_code, 200, listed.text)
        relay = listed.json()["items"][0]["relay"]
        self.assertEqual(relay["status"], "accepted")
        self.assertEqual(relay["accepted"], ["allowed@example.test"])
        self.assertEqual(relay["skipped_recipients"], ["denied@elsewhere.test"])
        self.assertNotIn("authorization", relay)
        self.assertNotIn("initiator", relay)


if __name__ == "__main__":
    unittest.main()
