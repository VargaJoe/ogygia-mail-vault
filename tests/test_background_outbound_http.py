"""Cold uvicorn recovery sends only definitely-unsent queued mail, over real SMTP."""
from __future__ import annotations

import json
import hashlib
import os
import tempfile
import time
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from background_service_fixtures import ServerProcess
from outbound_fixtures import SMTPSink
from ogygia.key_admin import validate_principal
from ogygia.outbound_service import OutboundService
from ogygia.services import BackgroundServices
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.sync_jobs import sync_jobs
from ogygia.workspace_api import WorkspaceContext


@unittest.skipUnless(_HAS_SQLCIPHER, "Cold recovery acceptance requires actual SQLCipher")
class BackgroundOutboundHTTPTests(unittest.TestCase):
    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="background-outbound-http-", dir=build)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.server = ServerProcess(self.directory)
        self.addCleanup(self.server.stop)

    def seed(self, sink):
        vault = OgygiaStorage(self.directory / "outbound.cbox")
        service = OutboundService()
        manager = BackgroundServices()
        manager.configure(self.directory)
        try:
            vault.open("public-disposable-cold-outbound-password")
            account = vault.add_account({"name": "Disposable cold outbound", "imap_host": "imap.example.test",
                                         "imap_user": "sender@example.test"})
            vault.outbound_save_settings(account, sink.settings() | {"identities": [
                {"id": "primary", "address": "sender@example.test", "name": "Fixture sender", "signature": ""}],
                "sent_enabled": False, "sent_folder": "Sent", "sent_tls": "loopback"})
            key_id, key = vault.add_api_key({"name": "Disposable outbound observer", "permissions": "send",
                                            "account_ids": str(account)})
            principal = "agent_" + hashlib.sha256(str(vault.vault_path.resolve()).casefold().encode()).hexdigest()[:24] + "_" + str(key_id)
            initiator = {"type": "agent", "id": principal}
            live = validate_principal(vault, initiator)
            initiator["fingerprint"] = live["fingerprint"]
            ctx = WorkspaceContext(vault, live["account_ids"], initiator, live["permissions"], live["sender_ids"])
            jobs = {}
            for state in ("queued", "preparing", "submitting", "delivery_unknown", "awaiting_unlock", "failed"):
                jobs[state] = vault.outbound_enqueue(ctx, {"idempotency_key": "cold-recovery-" + state,
                    "message": {"account_id": account, "sender_id": "primary", "to": ["recipient@example.test"],
                                "cc": [], "bcc": [], "subject": "Cold fixture " + state,
                                "body": "Disposable cold recovery body", "attachments": []}}, service.live)["id"]
            with vault.outbound_transaction() as conn:
                for state in ("preparing", "submitting"):
                    conn.execute("UPDATE outbound_jobs SET status=?,lease_owner='dead-process',lease_until=0 WHERE id=?",
                                 (state, jobs[state]))
                for state in ("delivery_unknown", "awaiting_unlock", "failed"):
                    result = {"retryable": state == "failed", "restored_requires_review": state == "awaiting_unlock"}
                    conn.execute("UPDATE outbound_jobs SET status=?,result=? WHERE id=?", (state, json.dumps(result), jobs[state]))
            # Only fixture setup enrolls the deployment. The server that later
            # resumes these jobs is a separate unpatched process with no owner.
            with patch.dict(os.environ, {"OGYGIA_SERVICE_IDENTITY": str(self.directory / ".ogygia-service" / "identity.json")}):
                self.assertTrue(manager.enroll(vault)["running"])
            return key, jobs
        finally:
            manager.stop()
            sync_jobs.shutdown(stop_workers=True)
            service.shutdown()
            vault.stop_search_index()
            vault.close()

    def outbox(self, key):
        response = self.server.client.get("/agent/outbound/outbox", headers={"Authorization": "Bearer " + key})
        self.assertEqual(response.status_code, 200, response.text)
        return {job["id"]: job for job in response.json()["outbox"]}

    def assert_locked(self):
        response = self.server.client.get("/api/status?include_sync=false")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["locked"], "No owner has logged into this process")

    def test_cold_process_drains_safe_queue_without_owner_login_and_never_replays_uncertainty(self):
        with SMTPSink() as sink:
            key, jobs = self.seed(sink)
            self.assertEqual(sink.messages, [])
            self.server.start()
            first_pid = self.server.process.pid
            try:
                # Observe only the SMTP peer until both sends arrive. An agent
                # outbox request must not be what initiates queue recovery.
                deadline = time.monotonic() + 15
                while len(sink.messages) < 2 and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(len(sink.messages), 2, self.server.log_path.read_text(errors="replace")[-1500:])
                self.assert_locked()
                deadline = time.monotonic() + 10
                while True:
                    first = self.outbox(key)
                    if all(first[jobs[state]]["status"] == "accepted" for state in ("queued", "preparing")):
                        break
                    self.assertLess(time.monotonic(), deadline, first)
                    time.sleep(.1)
                expected = {"queued": "accepted", "preparing": "accepted", "submitting": "delivery_unknown",
                            "delivery_unknown": "delivery_unknown", "awaiting_unlock": "awaiting_unlock", "failed": "failed"}
                self.assertEqual({state: first[identity]["status"] for state, identity in jobs.items()}, expected)
                subjects = sorted(str(BytesParser(policy=policy.default).parsebytes(raw)["Subject"]) for raw in sink.messages)
                self.assertEqual(subjects, ["Cold fixture preparing", "Cold fixture queued"])
                self.assertEqual(len([command for command, _ in sink.commands if command == "DATA"]), 2)
            finally:
                self.server.stop()

            self.server.start()
            try:
                self.assertNotEqual(self.server.process.pid, first_pid)
                self.assert_locked()
                # Allow several real coordinator ticks after a second cold
                # start; accepted/unknown/held/failed rows must remain excluded.
                time.sleep(1.25)
                second = self.outbox(key)
                self.assertEqual({identity: value["status"] for identity, value in second.items()},
                                 {identity: value["status"] for identity, value in first.items()})
                self.assertEqual(len(sink.messages), 2)
                self.assertEqual(len([command for command, _ in sink.commands if command == "DATA"]), 2)
                self.assertEqual(sink.errors, [])
            finally:
                self.server.stop()
