"""Owner/delegated HTTP contracts over SQLCipher and disposable socket providers."""
import base64
import json
import tempfile
import time
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from ogygia import server
from ogygia.outbound_service import OutboundService
from ogygia.storage import OgygiaStorage
from tests.outbound_fixtures import SMTPSink, IMAPSink


class OutboundApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.vault = OgygiaStorage(self.directory / "outbound.cbox")
        self.vault.open("disposable-outbound-password")
        self.smtp, self.imap = SMTPSink(), IMAPSink()
        self.smtp.__enter__()
        self.imap.__enter__()
        self.a, self.b = [self.vault.add_account({"name": name, "imap_host": "localhost",
            "imap_port": self.imap.port, "imap_user": name + "@example.test", "imap_pass": "fixture-imap-secret"}) for name in ("allowed", "foreign")]
        for aid in (self.a, self.b):
            self.vault.outbound_save_settings(aid, self.smtp.settings() | self.imap.settings() | {"identities": [
                {"id": "primary", "address": "self@example.test", "name": "Árvíztűrő", "signature": "Fixture signature"},
                {"id": "alias", "address": "alias@example.test", "name": "Alias", "signature": ""}]})
        self.origin = self.vault.store_email({"uid": "INBOX/1", "account_id": self.a, "sender": "sender@example.test",
            "recipients": "self@example.test,copy@example.test", "cc": "copy@example.test,carbon@example.test",
            "subject": "Fixture source", "body": "Original fixture text", "message_id": "<origin@example.test>",
            "raw_headers": "Reply-To: reply@example.test\r\nMessage-ID: <origin@example.test>\r\n"})
        self.foreign = self.vault.store_email({"uid": "INBOX/1", "account_id": self.b, "sender": "secret@example.test", "body": "foreign body"})
        self.vault.store_attachment(self.origin, {"filename": "original.txt", "content_type": "text/plain", "data": b"original attachment", "size": 19})
        self.keys = {}
        for name, permissions in {"read": "read", "draft": "draft", "send": "send", "full": "read,draft,send",
                "admin": "manage_accounts", "other": "draft,send", "narrow": "read,draft,send"}.items():
            identity, secret = self.vault.add_api_key({"name": name, "permissions": permissions, "account_ids": str(self.a)})
            self.keys[name] = {"id": identity, "headers": {"Authorization": "Bearer " + secret}}
            if name == "narrow":
                ring = self.vault._keyring
                data = ring.load()
                next(s for s in data["key_slots"] if s["id"] == identity)["sender_ids"] = f"{self.a}:primary"
                ring.save(data)
        self.service = OutboundService()
        self.service.recover(self.vault)
        self.patches = [patch.object(server, "_VAULT_DIR", self.directory), patch("ogygia.outbound_service.outbound_service", self.service)]
        for item in self.patches:
            item.start()
        server._vault_sessions["outbound-owner-test"] = self.vault
        self.client = TestClient(server.app)
        self.client.cookies.set(server._SESSION_COOKIE, "outbound-owner-test")

    def tearDown(self):
        self.service.join()
        self.service.shutdown()
        self.client.close()
        for v, _, _ in server._agent_vault_cache.values():
            server.vault_runtime.retire(v)
        server._agent_vault_cache.clear()
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        for item in reversed(self.patches):
            item.stop()
        self.vault.stop_search_index()
        self.vault.close()
        self.smtp.__exit__(None, None, None)
        self.imap.__exit__(None, None, None)
        self.tmp.cleanup()

    def message(self, **values):
        return {"account_id": self.a, "sender_id": "primary", "to": ["recipient@example.test"],
                "cc": [], "bcc": [], "subject": "Fixture outgoing", "body": "Fixture outgoing body", **values}

    def request(self, method, path, key="full", **kwargs):
        return self.client.request(method, "/agent/outbound" + path, headers=self.keys[key]["headers"], **kwargs)

    def draft(self, key="full", **values):
        response = self.request("POST", "/drafts", key, json=self.message(**values))
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_no_implicit_grants_and_send_only_inline_contract(self):
        for method, path, payload in [("GET", f"/identities?account_id={self.a}", None), ("GET", "/drafts", None),
                ("POST", "/drafts", self.message()), ("GET", "/outbox", None),
                ("POST", "/submissions", {"idempotency_key": "read-denied", "message": self.message()})]:
            self.assertEqual(self.request(method, path, "read", json=payload).status_code, 403)
        draft = self.draft("draft")
        self.assertEqual(self.request("POST", "/submissions", "draft", json={"idempotency_key": "draft-denied", "draft_id": draft["id"], "revision": 1}).status_code, 403)
        self.assertEqual(self.request("GET", "/drafts", "send").status_code, 403)
        self.assertEqual(self.request("POST", "/submissions", "send", json={"idempotency_key": "send-draft-denied", "draft_id": draft["id"], "revision": 1}).status_code, 403)
        result = self.request("POST", "/submissions", "send", json={"idempotency_key": "inline-send-only", "message": self.message()})
        self.assertEqual(result.status_code, 202, result.text)
        self.service.join()
        row = self.request("GET", "/outbox/" + result.json()["id"], "send").json()
        self.assertEqual(row["status"], "accepted", row)
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(self.request("GET", "/outbox", "full").json()["outbox"], [])

    def test_principal_account_sender_origin_blob_before_content(self):
        draft = self.draft()
        upload = self.request("POST", f"/drafts/{draft['id']}/attachments", json={"revision": 1, "filename": "safe.txt", "data_base64": base64.b64encode(b"fixture blob").decode()})
        self.assertEqual(upload.status_code, 200, upload.text)
        blob = upload.json()["attachments"][0]["id"]
        for path in [f"/drafts/{draft['id']}", f"/drafts/{draft['id']}/attachments/{blob}"]:
            self.assertEqual(self.request("GET", path, "other").status_code, 403)
        self.assertEqual(self.request("POST", "/drafts", json=self.message(account_id=self.b)).status_code, 403)
        self.assertEqual(self.request("POST", "/drafts", "narrow", json=self.message(sender_id="alias")).status_code, 403)
        self.assertEqual(self.request("POST", "/context", json={"account_id": self.a, "sender_id": "primary", "origin_email_id": self.foreign, "mode": "reply"}).status_code, 403)
        self.assertEqual(self.request("POST", "/context", "draft", json={"account_id": self.a, "sender_id": "primary", "origin_email_id": self.origin, "mode": "reply"}).status_code, 403)
        self.assertEqual(self.request("GET", f"/accounts/{self.a}/smtp").status_code, 403)

    def test_cas_and_immutable_mime_roundtrip_idempotency_and_local_sent(self):
        draft = self.draft(bcc=["hidden@example.test"], subject="Árvíztűrő tükörfúrógép")
        attachment = {"filename": "árvíz.txt", "content_type": "text/plain", "data_base64": base64.b64encode(b"fixture bytes").decode(), "revision": 1}
        saved = self.request("POST", f"/drafts/{draft['id']}/attachments", json=attachment).json()
        self.assertEqual(saved["revision"], 2)
        stale = self.request("PUT", f"/drafts/{draft['id']}", json=self.message(revision=1, body="stale"))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["detail"]["current_revision"], 2)
        submission = {"idempotency_key": "immutable-roundtrip", "draft_id": draft["id"], "revision": 2}
        first = self.request("POST", "/submissions", json=submission)
        self.assertEqual(first.status_code, 202, first.text)
        second = self.request("POST", "/submissions", json=submission)
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(self.request("POST", "/submissions", json=submission | {"revision": 1}).status_code, 409)
        self.request("PUT", f"/drafts/{draft['id']}", json=self.message(revision=2, body="Later draft edit"))
        self.service.join()
        self.assertEqual(len(self.smtp.messages), 1)
        mime = BytesParser(policy=policy.default).parsebytes(self.smtp.messages[0])
        self.assertIsNone(mime.get("Bcc"))
        self.assertTrue(any(command == "RCPT" and "hidden@example.test" in argument
                            for command, argument in self.smtp.commands))
        self.assertIn("Fixture outgoing body", mime.get_body(preferencelist=("plain",)).get_content())
        self.assertNotIn("Later draft edit", str(mime))
        attachments = list(mime.iter_attachments())
        self.assertEqual(attachments[0].get_filename(), "árvíz.txt")
        self.assertEqual(attachments[0].get_payload(decode=True), b"fixture bytes")
        self.assertEqual(len(self.imap.messages), 1)
        sent = self.vault.query_messages({"account_id": self.a, "folder": "Sent"})["items"]
        self.assertEqual(len(sent), 1)

    def test_reply_all_forward_scoped_headers_and_source_unchanged(self):
        before = self.vault.get_email(self.origin)["is_read"]
        args = {"account_id": self.a, "sender_id": "primary", "origin_email_id": self.origin}
        reply = self.request("POST", "/context", json=args | {"mode": "reply_all"}).json()
        self.assertEqual(reply["to"], ["reply@example.test", "copy@example.test"])
        self.assertEqual(reply["cc"], ["carbon@example.test"])
        self.assertEqual(reply["in_reply_to"], "<origin@example.test>")
        self.assertEqual(reply["references"], ["<origin@example.test>"])
        self.assertEqual(reply["bcc"], [])
        forward = self.request("POST", "/context", json=args | {"mode": "forward"}).json()
        self.assertEqual(forward["attachments"][0]["filename"], "original.txt")
        forward.pop("attachments")
        created = self.request("POST", "/drafts", json=forward)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(len(created.json()["attachments"]), 1)
        self.assertEqual(self.vault.get_email(self.origin)["is_read"], before)

    def test_masked_config_no_message_connection_test_and_private_errors(self):
        config = self.smtp.settings() | self.imap.settings() | {"identities": [{"id": "primary", "address": "self@example.test"}]}
        result = self.request("PUT", f"/accounts/{self.a}/smtp", "admin", json=config)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("password", result.json())
        before = len(self.smtp.messages)
        tested = self.request("POST", f"/accounts/{self.a}/smtp/test", "admin")
        self.assertEqual(tested.status_code, 200, tested.text)
        self.assertEqual(len(self.smtp.messages), before)
        invalid = self.request("PUT", f"/accounts/{self.a}/smtp", "admin", json=config | {"port": "SECRET_TOKEN_TEST", "password": "secret-password-should-not-echo"})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("SECRET_TOKEN_TEST", invalid.text)
        self.assertNotIn("secret-password", invalid.text)
        self.assertEqual(invalid.headers["cache-control"], "no-store")
        self.assertEqual(self.request("PUT", f"/accounts/{self.b}/smtp", "admin", json=config).status_code, 403)

    def test_owner_parity_draft_reopen_and_injection_limits(self):
        legacy = self.client.post("/api/api-keys", json={"name": "must-not-expand",
            "permissions": "send", "sender_ids": [f"{self.a}:primary"]})
        self.assertEqual(legacy.status_code, 422)
        response = self.client.post("/api/outbound/drafts", json=self.message())
        self.assertEqual(response.status_code, 201, response.text)
        identity = response.json()["id"]
        server._vault_sessions["outbound-owner-other"] = self.vault
        self.client.cookies.set(server._SESSION_COOKIE, "outbound-owner-other")
        self.assertEqual(self.client.get("/api/outbound/drafts/" + identity).status_code, 200)
        self.assertEqual(self.request("GET", "/drafts/" + identity).status_code, 403)
        for message in [self.message(subject="safe\r\nBcc: injected@example.test"), self.message(to=["r@example.test\r\nX: injected"]),
                        self.message(body="x" * (1048576 + 1))]:
            self.assertIn(self.request("POST", "/drafts", json=message).status_code, (400, 422))
        draft = self.draft()
        bad_file = self.request("POST", f"/drafts/{draft['id']}/attachments", json={"revision": 1, "filename": "../escape.txt", "data_base64": "AA=="})
        self.assertEqual(bad_file.status_code, 400)
        self.assertEqual(self.request("DELETE", f"/drafts/{draft['id']}?revision=1").status_code, 200)
        self.assertEqual(self.request("GET", f"/drafts/{draft['id']}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
