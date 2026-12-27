"""Disposable vault, loopback callback and in-process provider doubles only."""
import base64
import hashlib
import http.client
import json
import os
import smtplib
import ssl
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi.testclient import TestClient

from ogygia import mail_oauth as oauth, oauth_login, server
from ogygia.outbound_service import outbound_service
from ogygia.outbound_transport import SMTPTransport, file_sent
from ogygia.storage import OgygiaStorage
from ogygia.sync import ProviderError, SyncEngine, SyncStopped


class MailAuthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.vault = OgygiaStorage(self.directory / "fixture.cbox")
        self.vault.open("test-only")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.session = "fixture-owner"
        self.addCleanup(oauth_login.cancel, self.session)
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)
        self.client.cookies.set(server._SESSION_COOKIE, self.session)
        for override in (
                patch.dict(os.environ, OGYGIA_GMAIL_CLIENT_ID="google.test",
                           OGYGIA_GMAIL_CLIENT_SECRET="fixture-client", OGYGIA_OUTLOOK_CLIENT_ID="ms.test"),
                patch.object(server, "_VAULT_DIR", self.directory),
                patch.dict(server._vault_sessions, {self.session: self.vault}),
                patch.dict(server._session_last_seen, {self.session: time.time()})):
            override.start()
            self.addCleanup(override.stop)
        self.https = self.mock("ogygia.mail_oauth.http.client.HTTPSConnection")
        self.imap = self.mock("ogygia.sync.imaplib.IMAP4_SSL")
        self.tokens = dict(access_token="fixture-access", refresh_token="fixture-refresh",
                           token_type="Bearer", expires_in=3600)
        self.response = self.https.return_value.getresponse.return_value
        self.response.status = 200
        self.response.read.side_effect = lambda _: json.dumps(self.tokens).encode()
        self.imap.return_value.capability.return_value = ("OK", [b"IDLE"])
        self.user = "inbox@example.test"
        self.aid = self.vault.add_account(dict(imap_user=self.user, imap_host="imap.gmail.com",
                                               imap_pass="fixture-password"))
        self.base = f"/api/accounts/{self.aid}"

    def mock(self, name):
        override = patch(name)
        self.addCleanup(override.stop)
        return override.start()

    def account(self):
        return self.vault.get_account(self.aid)

    def start(self, provider="gmail"):
        result = self.client.post(self.base + "/oauth/start", json={"provider": provider})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("fixture-client", result.text)
        self.flow = {"flow": result.json()["flow"]}
        self.params = parse_qs(urlsplit(result.json()["url"]).query)
        self.callback = urlsplit(self.params["redirect_uri"][0])
        self.assertEqual(self.params["code_challenge_method"], ["S256"])
        self.assertEqual(self.params["scope"], [oauth.PROVIDERS[provider].scope])
        self.assertNotIn("code_verifier", self.params)

    def callback_request(self, **params):
        self.assertIn(self.callback.hostname, ("127.0.0.1", "localhost"))
        conn = http.client.HTTPConnection(self.callback.hostname, self.callback.port, timeout=3)
        try:
            conn.request("GET", "/?" + urlencode(params))
            response = conn.getresponse()
            self.assertNotIn(b"fixture-code", response.read())
            return response.status
        finally:
            conn.close()

    def finish(self):
        return self.client.post(self.base + "/oauth/finish", json=self.flow)

    def connect(self, provider="gmail"):
        self.start(provider)
        self.assertEqual(self.callback_request(state=self.params["state"][0], code="fixture-code"), 200)
        result = self.finish()
        self.assertEqual(result.json(), {"status": "connected", "provider": provider})
        post = parse_qs(self.https.return_value.request.call_args.args[2])
        digest = hashlib.sha256(post["code_verifier"][0].encode()).digest()
        self.assertEqual(self.params["code_challenge"], [base64.urlsafe_b64encode(digest).decode().rstrip("=")])
        self.assertEqual(post["redirect_uri"], self.params["redirect_uri"])
        self.assertEqual("client_secret" in post, provider == "gmail")
        self.assertEqual(self.finish().status_code, 400)
        self.assertEqual(self.account()["imap_pass"], "")

    def test_password_compatibility_and_v21_upgrade(self):
        conn = self.vault._get_conn()
        conn.execute("DROP TABLE mail_oauth")
        for field in ("oauth_provider", "auth_revision", "idle_enabled"):
            conn.execute("ALTER TABLE accounts DROP COLUMN " + field)
        conn.execute("UPDATE vault_meta SET value='21' WHERE key='schema_version'")
        conn.commit()
        self.vault.close()
        self.vault.open("test-only")
        self.assertEqual(self.account()["idle_enabled"], 0)
        self.assertFalse(self.account()["oauth_provider"])
        SyncEngine(self.vault)._connect(self.account())
        self.imap.return_value.login.assert_called_once_with(self.user, "fixture-password")
        self.imap.return_value.authenticate.assert_not_called()
        self.https.assert_not_called()

    def test_callback_state_owner_denial_and_shutdown(self):
        self.start()
        self.assertEqual(self.finish().json(), {"status": "waiting"})
        self.assertEqual(self.callback_request(state="other", code="fixture-code"), 400)
        self.assertEqual(self.client.post(self.base + "/oauth/finish", json={"flow": "other"}).status_code, 400)
        other = TestClient(server.app)
        self.addCleanup(other.close)
        self.assertEqual(other.post(self.base + "/oauth/finish", json=self.flow).status_code, 403)
        self.assertEqual(self.callback_request(state=self.params["state"][0], error="denied"), 200)
        self.assertEqual(self.finish().status_code, 400)
        self.assertEqual(self.account()["imap_pass"], "fixture-password")
        self.start()
        listener = oauth_login._pending[self.session]
        self.client.post("/api/lock")
        self.assertFalse(listener.thread.is_alive())
        self.assertNotIn(self.session, oauth_login._pending)
        self.https.assert_not_called()

    def test_cancel_during_verification_cannot_replace_the_password(self):
        self.start()
        self.callback_request(state=self.params["state"][0], code="fixture-code")
        verifying, release = threading.Event(), threading.Event()

        def wait_for_cancel(*args):
            verifying.set()
            self.assertTrue(release.wait(10))

        with patch.object(oauth_login, "_verify", wait_for_cancel), ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.finish)
            try:
                self.assertTrue(verifying.wait(10))
                self.assertEqual(self.finish().status_code, 400)
                cancelled = self.client.post("/api/oauth/cancel", json=self.flow)
                self.assertEqual(cancelled.status_code, 200)
            finally:
                release.set()
            self.assertEqual(result.result().status_code, 400)
        self.assertEqual(self.account()["imap_pass"], "fixture-password")
        self.assertNotIn(self.session, oauth_login._pending)
        self.assertEqual(self.https.call_count, 1)

    def test_stopped_sync_does_not_report_provider_failure_or_log_in(self):
        stopped = threading.Event()
        client = self.imap.return_value

        def open_and_stop(*args, **kwargs):
            stopped.set()
            return client

        self.imap.side_effect = open_and_stop
        engine = SyncEngine(self.vault, stop_event=stopped)
        with self.assertRaises(SyncStopped):
            engine._connect_retry(self.account(), {})
        client.login.assert_not_called()
        client.logout.assert_called_once()

    def test_secrets_and_provider_binding(self):
        self.connect()
        for path in ("/api/accounts", self.base, self.base + "/settings", f"/api/outbound/accounts/{self.aid}/smtp"):
            result = self.client.get(path)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertNotIn("fixture-", result.text)
        self.assertNotIn("access_token", self.account())
        self.assertNotIn("fixture-access", json.dumps(self.vault.list_accounts()))
        for path in self.directory.glob("fixture.cbox*"):
            self.assertNotIn(b"fixture-refresh", path.read_bytes())
        for data in ({"imap_host": "mail.example.test"}, {"use_ssl": False}, {"imap_pass": "replacement"}):
            self.assertEqual(self.client.put(self.base, json=data).status_code, 400)
        engine = SyncEngine(self.vault)
        engine._connect(self.account())
        self.assertEqual(self.imap.call_args.kwargs["ssl_context"].verify_mode, ssl.CERT_REQUIRED)
        mechanism, respond = self.imap.return_value.authenticate.call_args.args
        self.assertEqual(mechanism, "XOAUTH2")
        self.assertEqual(respond(b""), b"user=inbox@example.test\x01auth=Bearer fixture-access\x01\x01")
        self.assertEqual(respond(b"error"), b"")
        self.imap.return_value.login.assert_not_called()
        self.assertEqual(self.client.delete(self.base + "/oauth").status_code, 200)
        self.assertFalse(self.vault._get_conn().execute("SELECT 1 FROM mail_oauth").fetchone())
        self.vault.update_account(self.aid, {"imap_pass": "replacement"})
        self.assertEqual(self.account()["imap_pass"], "replacement")

    def test_refresh_rotates_once_across_workers_and_cannot_restore_revoked_grant(self):
        self.connect()
        ref = oauth.Credential.for_account(self.vault, self.account())
        conn = self.vault._get_conn()
        conn.execute("UPDATE mail_oauth SET expires_at=0")
        conn.commit()
        self.tokens.update(access_token="rotated", refresh_token="rotated-refresh")
        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(lambda _: ref.access(), range(3))), ["rotated"] * 3)
        self.assertEqual(self.https.call_count, 2)
        self.assertEqual(conn.execute("SELECT refresh_token FROM mail_oauth").fetchone()[0], "rotated-refresh")
        conn.execute("UPDATE mail_oauth SET expires_at=0")
        conn.commit()
        del self.tokens["refresh_token"]
        ref.access()
        self.assertEqual(conn.execute("SELECT refresh_token FROM mail_oauth").fetchone()[0], "rotated-refresh")
        conn.execute("UPDATE mail_oauth SET expires_at=0")
        conn.commit()

        def during_refresh(*args, **kwargs):
            oauth.bind(self.vault, self.account())
            return "obsolete", "obsolete", 3600

        with patch.object(oauth, "exchange", during_refresh), self.assertRaises(oauth.OAuthError):
            ref.access()
        self.assertFalse(conn.execute("SELECT 1 FROM mail_oauth").fetchone())

    def test_gmail_smtp_auth_challenge_is_acknowledged_without_repeating_the_bearer(self):
        self.connect()
        settings = self.vault.outbound_settings(self.aid) | dict(
            host="smtp.gmail.com", port=465, tls="ssl", auth="imap")
        self.vault.outbound_save_settings(self.aid, settings)
        resolved = outbound_service._smtp_settings(self.vault, self.aid)
        smtp = smtplib.SMTP(local_hostname="localhost")
        smtp.esmtp_features = {"auth": "XOAUTH2"}
        smtp.ehlo_resp = b"fixture"
        with patch("ogygia.outbound_transport._BoundedSMTPSSL", return_value=smtp), \
                patch.object(smtp, "docmd", side_effect=[(334, b"e30="), (535, b"fixture-access")]) as commands:
            result = SMTPTransport(resolved).test_connection()
        self.assertEqual(result["error_code"], "smtp_auth")
        self.assertNotIn("fixture-access", str(result))
        initial, response = commands.call_args_list
        self.assertEqual(initial.args[0], "AUTH")
        mechanism, payload = initial.args[1].split()
        self.assertEqual(mechanism, "XOAUTH2")
        self.assertIn(b"Bearer fixture-access", base64.b64decode(payload))
        self.assertEqual(response.args, ("",))

    def test_refresh_errors_distinguish_outage_from_revoked_access_before_delivery(self):
        self.connect()
        settings = self.vault.outbound_settings(self.aid) | dict(
            host="smtp.gmail.com", port=465, tls="ssl", auth="imap")
        self.vault.outbound_save_settings(self.aid, settings)
        resolved = outbound_service._smtp_settings(self.vault, self.aid)
        conn = self.vault._get_conn()
        conn.execute("UPDATE mail_oauth SET expires_at=0")
        conn.commit()
        smtp = self.mock("ogygia.outbound_transport._BoundedSMTPSSL").return_value
        smtp.esmtp_features = {"auth": "XOAUTH2"}
        for status, retry in ((503, True), (429, True), (400, False)):
            self.response.status = status
            with self.assertRaises(ProviderError) as failed:
                SyncEngine(self.vault)._connect(self.account())
            self.assertEqual(failed.exception.retryable, retry)
            result = SMTPTransport(resolved).submit(b"Subject: fixture\r\n\r\ntext\r\n", self.user, [self.user])
            self.assertEqual(result["error_code"], "smtp_network" if retry else "smtp_auth")
            self.assertEqual(result["retryable"], retry)
        smtp.data.assert_not_called()
        smtp.login.assert_not_called()

    def test_outlook_smtp_and_sent_use_the_same_bound_grant(self):
        self.vault.update_account(self.aid, {"imap_host": "outlook.office365.com"})
        self.connect("outlook")
        settings = self.vault.outbound_settings(self.aid) | dict(
            host="smtp-mail.outlook.com", auth="imap", sent_enabled=True)
        self.vault.outbound_save_settings(self.aid, settings)
        resolved = outbound_service._smtp_settings(self.vault, self.aid)
        for invalid in (dict(host="smtp.example.test"), dict(port=25), dict(tls="ssl")):
            with self.assertRaises(oauth.OAuthError):
                SMTPTransport(resolved | invalid)
        smtp = self.mock("ogygia.outbound_transport._BoundedSMTP").return_value
        smtp.esmtp_features = {"auth": "LOGIN XOAUTH2"}
        smtp.auth.return_value = (235, b"OK")
        smtp.noop.return_value = (250, b"OK")
        self.assertEqual(self.client.post(f"/api/outbound/accounts/{self.aid}/smtp/test").status_code, 200)
        smtp.starttls.assert_called_once()
        smtp.login.assert_not_called()
        mechanism, respond = smtp.auth.call_args.args
        self.assertEqual(mechanism, "XOAUTH2")
        self.assertIn("Bearer fixture-access", respond())
        self.assertEqual(respond(b"error"), "")
        target, account = outbound_service._filing_target(self.vault, self.aid)
        imap = self.mock("ogygia.outbound_transport._BoundedIMAPSSL").return_value
        imap.select.return_value = ("OK", [])
        imap.uid.return_value = ("OK", [b"1"])
        result = file_sent(account, target, b"Subject: fixture\r\n\r\nbody\r\n", "<id@example.test>")
        self.assertEqual(result["status"], "filed", result)
        imap.authenticate.assert_called_once()
        imap.login.assert_not_called()
        self.vault.delete_account(self.aid)
        self.assertFalse(self.vault._get_conn().execute("SELECT 1 FROM mail_oauth").fetchone())

    def test_unsuccessful_exchange_and_account_change_preserve_previous_login(self):
        for status in (302, 400, 200):
            self.start()
            self.response.status = status
            self.callback_request(state=self.params["state"][0], code="fixture-code")
            if status == 200:
                self.vault.update_account(self.aid, {"imap_pass": "fixture-password"})
            result = self.finish()
            self.assertEqual(result.status_code, 400)
            self.assertNotIn("fixture-", result.text)
            self.assertEqual(self.account()["imap_pass"], "fixture-password")
        self.assertEqual(self.https.call_count, 3)
