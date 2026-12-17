"""Real SMTP -> SQLCipher -> HTTP acceptance across logout and cold restart."""
from __future__ import annotations

import concurrent.futures
import smtplib
import socket
import tempfile
import time
import unittest
from email import policy
from email.message import EmailMessage
from pathlib import Path

from background_service_fixtures import ServerProcess
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def message(run, subject="Capture socket acceptance"):
    item = EmailMessage(policy=policy.SMTP)
    item["From"] = "visible-sender@example.test"
    item["To"] = "visible-recipient@example.test"
    item["Subject"] = subject
    item["Message-ID"] = "<same-submission@example.test>"
    item["X-Ogygia-Test-Run"] = run
    item.set_content("Encrypted capture body sentinel " + run)
    item.add_alternative('<p>Safe HTML <img src="cid:capture-image"></p>', subtype="html")
    item.get_payload()[1].add_related(b"synthetic-image-bytes", maintype="image", subtype="png", cid="<capture-image>")
    item.add_attachment(b"\x00\xffcapture attachment", maintype="application", subtype="octet-stream", filename="capture.bin")
    return item.as_bytes()


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires real SQLCipher")
class CaptureHTTPAcceptanceTests(unittest.TestCase):
    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="capture-http-", dir=build)
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.path = self.directory / "capture.cbox"
        self.password = "disposable-capture-http-password"
        vault = OgygiaStorage(self.path)
        vault.open(self.password)
        try:
            self.a = vault.capture_create({"name": "Project A / test", "port": free_port(), "enabled": True})
            self.b = vault.capture_create({"name": "Project B / test", "port": free_port(), "enabled": True})
            _, self.key = vault.add_api_key({"name": "Capture A test harness", "permissions": "read,purge",
                                             "account_ids": str(self.a["id"])})
            _, self.other_key = vault.add_api_key({"name": "Capture B test harness", "permissions": "read",
                                                   "account_ids": str(self.b["id"])})
        finally:
            vault.stop_search_index()
            vault.close()
        self.server = ServerProcess(self.directory)
        self.addCleanup(self.server.stop)
        self.server.start()
        self.owner = self.unlock()
        self.wait_smtp(self.a)
        self.wait_smtp(self.b)

    def unlock(self):
        response = self.server.client.post("/api/client/unlock", json={"password": self.password, "vault_path": self.path.name})
        self.assertEqual(response.status_code, 200, response.text[:500])
        return response.json()["access_token"]

    def request(self, method, path, *, token=None, **kwargs):
        response = self.server.client.request(method, path, headers={"Authorization": "Bearer " + (token or self.key)}, **kwargs)
        self.assertIn(response.status_code, (200, 201, 202), response.text[:500])
        return response.json()

    def wait_smtp(self, config):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with smtplib.SMTP("127.0.0.1", config["port"], timeout=2) as smtp:
                    smtp.login(config["username"], config["password"])
                    code, _ = smtp.mail("probe@example.test")
                    if code == 250:
                        return
            except (OSError, smtplib.SMTPException):
                pass
            time.sleep(.2)
        self.fail("Capture listener failed to become ready: " + self.server.log_path.read_text(errors="replace")[-1500:])

    @staticmethod
    def send(config, raw):
        with smtplib.SMTP("127.0.0.1", config["port"], timeout=15) as smtp:
            smtp.login(config["username"], config["password"])
            rejected = smtp.sendmail("envelope-sender@example.test",
                                     ["visible-recipient@example.test", "hidden-bcc@example.test"], raw)
            if rejected:
                raise AssertionError("Synthetic capture recipients were rejected")

    def events(self, config, run, *, token=None):
        return self.request("GET", f"/agent/capture/mailboxes/{config['id']}/messages",
                            token=token, params={"run_id": run})["items"]

    def test_socket_envelope_raw_search_logout_parallel_runs_and_cold_restart(self):
        raw = message("initial-run")
        self.send(self.a, raw)
        event = self.events(self.a, "initial-run")[0]
        mid = event["email_id"]
        detail = self.request("GET", f"/agent/messages/{mid}")
        self.assertEqual(detail["capture_envelope"]["mail_from"], "envelope-sender@example.test")
        self.assertEqual(detail["capture_envelope"]["rcpt_to"], ["visible-recipient@example.test", "hidden-bcc@example.test"])
        self.assertNotIn("hidden-bcc", detail["recipients"])
        self.assertIn("Safe HTML", detail["html_body"])
        self.assertEqual(len(detail["attachments"]), 2)
        original = self.server.client.get(f"/agent/messages/{mid}/raw/download", headers={"Authorization": "Bearer " + self.key})
        self.assertEqual(original.status_code, 200)
        self.assertEqual(original.content, raw)
        self.assertEqual(self.request("POST", "/agent/query/count", json={"filters": {
            "account_id": self.a["id"], "all_folders": True, "subject": "Capture socket acceptance"}})["count"], 1)
        # SMTP submit credentials cannot be used as HTTP read credentials.
        self.assertEqual(self.server.client.get("/agent/capture/mailboxes", headers={
            "Authorization": "Bearer " + self.a["password"]}).status_code, 401)

        self.request("POST", "/api/lock", token=self.owner)
        self.send(self.a, raw)
        self.send(self.a, raw)
        self.assertEqual(len(self.events(self.a, "initial-run")), 3)
        runs = [(self.a, "parallel-a"), (self.a, "parallel-b"), (self.b, "parallel-a")]
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda pair: self.send(pair[0], message(pair[1])), runs))
        self.assertEqual(len(self.events(self.a, "parallel-a")), 1)
        self.assertEqual(len(self.events(self.a, "parallel-b")), 1)
        self.assertEqual(len(self.events(self.b, "parallel-a", token=self.other_key)), 1)
        denied = self.server.client.get(f"/agent/capture/mailboxes/{self.b['id']}/messages",
                                        headers={"Authorization": "Bearer " + self.key})
        self.assertEqual(denied.status_code, 403)
        deleted = self.request("DELETE", f"/agent/capture/mailboxes/{self.a['id']}/messages", params={"run_id": "parallel-a"})
        self.assertEqual(deleted["deleted"], 1)
        self.assertEqual(len(self.events(self.a, "parallel-b")), 1)
        self.assertEqual(len(self.events(self.b, "parallel-a", token=self.other_key)), 1)

        self.server.stop()
        self.server.start()
        # No owner unlock or agent access precedes this submission. Only the
        # persisted deployment identity can authorize encrypted reception.
        self.wait_smtp(self.a)
        self.send(self.a, message("cold-start"))
        self.assertEqual(len(self.events(self.a, "cold-start")), 1)
        self.assertTrue(self.server.client.get("/api/status?include_sync=false").json()["locked"])
        self.owner = self.unlock()
        self.request("PUT", "/api/services", token=self.owner, json={"enabled": False})
        with self.assertRaises((OSError, smtplib.SMTPException)):
            self.send(self.a, message("after-service-disable"))
        self.assertEqual(self.events(self.a, "after-service-disable"), [])
        for path in (self.path, Path(str(self.path) + "-wal")):
            if path.exists():
                data = path.read_bytes()
                self.assertNotEqual(data[:16], b"SQLite format 3\x00")
                self.assertNotIn(b"Encrypted capture body sentinel", data)
                self.assertNotIn(self.a["password"].encode(), data)
