"""Production DB-API transaction compatibility at the real SMTP boundary."""
from unittest.mock import patch
import smtplib
import unittest
from email import policy
from email.parser import BytesParser

from ogygia.outbound_service import OutboundService
from ogygia.relay_mime import split_mime
from ogygia.storage import _HAS_SQLCIPHER
from ogygia.permissions import PERMISSIONS
from ogygia.workspace_api import WorkspaceContext
from tests.outbound_fixtures import SMTPSink
from tests import test_capture_service as capture_fixture


@unittest.skipUnless(_HAS_SQLCIPHER, "SMTP transaction compatibility requires actual SQLCipher.")
class CaptureCommitCompatibilityTests(unittest.TestCase):
    # Reuse the real disposable listener fixture without inheriting/repeating
    # its independent SMTP acceptance tests.
    PASSWORD = capture_fixture.CaptureServiceTests.PASSWORD
    setUp = capture_fixture.CaptureServiceTests.setUp
    client = capture_fixture.CaptureServiceTests.client
    send = capture_fixture.CaptureServiceTests.send
    raw = staticmethod(capture_fixture.CaptureServiceTests.raw)
    registered_handle = capture_fixture.CaptureServiceTests.registered_handle

    def test_shared_incoming_smtp_automatic_queue_drains_to_real_sink_with_driver_atomicity(self):
        peer = self.vault.capture_create({"name": "Shared automatic peer", "enabled": True, "port": self.box["port"]})
        self.manager.tick(self.services)
        self.assertEqual(self.manager.status(self.vault, peer["id"])["state"], "running")
        owner = WorkspaceContext(self.vault, None, {"type": "owner", "id": "owner"}, set(PERMISSIONS))
        with SMTPSink() as sink:
            for box, address, mode, destinations, rules in (
                    (self.box, "relay-a@example.test", "original", [], ["visible@example.test"]),
                    (peer, "relay-b@example.test", "fixed", ["qa@example.test"], [])):
                self.vault.outbound_save_settings(box["id"], sink.settings() | {
                    "identities": [{"id": "primary", "address": address, "name": "", "signature": ""}],
                    "sent_enabled": False, "sent_folder": "Sent", "sent_tls": "loopback"})
                self.vault.relay_save_policy(owner, box["id"], {"enabled": True, "automatic": True,
                    "mode": mode, "destinations": destinations, "allowed_recipients": rules,
                    "sender_id": "primary", "revision": 1})
            originals = {"automatic-original": self.raw("automatic-original"), "automatic-fixed": self.raw("automatic-fixed")}
            self.assertEqual(self.send(self.client(), originals["automatic-original"]), {})
            self.assertEqual(self.send(self.client(box=peer), originals["automatic-fixed"]), {})
            events = [self.vault.capture_query(box["id"])[0] for box in (self.box, peer)]
            jobs = [self.vault.capture_relay_result(event["id"]) for event in events]
            self.assertEqual([job["status"] for job in jobs], ["queued", "queued"])
            self.assertNotEqual(jobs[0]["job_id"], jobs[1]["job_id"])
            self.assertEqual(jobs[0]["skipped_recipients"], ["blind@example.test"])
            self.assertEqual(sink.messages, [])
            outbound = OutboundService()
            try:
                outbound.tick(self.vault)
                outbound.join(10)
            finally:
                outbound.shutdown(wait=True)
            self.assertEqual(len(sink.messages), 2)
            for wire in sink.messages:
                sent = BytesParser(policy=policy.default).parsebytes(wire)
                raw = originals[str(sent["X-Ogygia-Test-Run"])]
                source = BytesParser(policy=policy.default).parsebytes(raw)
                self.assertEqual(split_mime(wire)[1], split_mime(raw)[1])
                for name in ("From", "To", "Subject", "Message-ID"):
                    self.assertEqual(str(sent[name]), str(source[name]))
            self.assertCountEqual([argument for command, argument in sink.commands if command == "MAIL"],
                                  ["FROM:<relay-a@example.test>", "FROM:<relay-b@example.test>"])
            self.assertCountEqual([argument for command, argument in sink.commands if command == "RCPT"],
                                  ["TO:<visible@example.test>", "TO:<qa@example.test>"])
            for event in events:
                self.assertEqual(self.vault.capture_relay_result(event["id"])["status"], "accepted")
                self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), originals[event["run_id"]])

    def test_failed_final_commit_returns_451_without_capture_ack_or_partial_storage(self):
        handle = self.registered_handle()
        # This fixture adds test-only schema objects. Join the optional metadata
        # index worker first: concurrent CREATE INDEX can invalidate legacy
        # pysqlcipher3's prepared DDL and fail setup before SMTP is exercised.
        self.vault.stop_search_index()
        real_get_conn = handle._get_conn
        connections = []

        def enforcing_connection():
            connection = real_get_conn()
            if connection not in connections:
                self.assertFalse(connection.in_transaction)
                connection.execute("PRAGMA foreign_keys=ON")
                self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                connections.append(connection)
            return connection

        conn = self.vault._get_conn()
        # The insert succeeds. The actual SQLCipher driver's final COMMIT must
        # reject this deferred constraint after capture, relay and audit writes.
        conn.executescript("""
            CREATE TABLE capture_commit_parent(id INTEGER PRIMARY KEY);
            CREATE TABLE capture_commit_child(parent_id INTEGER REFERENCES capture_commit_parent(id)
                DEFERRABLE INITIALLY DEFERRED);
            CREATE TRIGGER capture_deferred_commit_failure AFTER INSERT ON capture_events BEGIN
                INSERT INTO capture_commit_child VALUES(1);
            END;
        """)
        conn.commit()
        with SMTPSink() as sink:
            self.vault.outbound_save_settings(self.box["id"], sink.settings() | {
                "identities": [{"id": "primary", "address": "relay@example.test", "name": "", "signature": ""}],
                "sent_enabled": False, "sent_folder": "Sent", "sent_tls": "loopback"})
            owner = WorkspaceContext(self.vault, None, {"type": "owner", "id": "owner"}, set(PERMISSIONS))
            self.vault.relay_save_policy(owner, self.box["id"], {"enabled": True, "automatic": True,
                "mode": "fixed", "destinations": ["qa@example.test"], "allowed_recipients": [],
                "sender_id": "primary", "revision": 1})
            client = self.client()
            with patch.object(handle, "_get_conn", side_effect=enforcing_connection):
                with self.assertRaises(smtplib.SMTPDataError) as failure:
                    self.send(client)
            self.assertEqual(failure.exception.smtp_code, 451)
            self.assertEqual(self.vault.capture_query(self.box["id"]), [])
            for table in ("emails", "attachments", "email_original_mime", "capture_events", "capture_recipients",
                          "capture_relay", "outbound_jobs", "outbound_audit", "capture_commit_child"):
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0, table)
            self.assertEqual(sink.messages, [])
            self.assertTrue(connections)
            self.assertTrue(all(not connection.in_transaction for connection in connections))
            self.assertTrue(all(connection.isolation_level is not None for connection in connections))
            # A failed commit did not poison the listener's connection or leave
            # explicit mode behind. Independent DATA can commit and ACK again.
            conn.execute("DROP TRIGGER capture_deferred_commit_failure")
            conn.commit()
            self.assertEqual(self.send(client), {})
            self.assertEqual(len(self.vault.capture_query(self.box["id"])), 1)
