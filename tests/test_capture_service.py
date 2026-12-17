"""Real authenticated SMTP sockets, encrypted commits and service revocation."""
from __future__ import annotations

import base64
import io
import logging
import os
import smtplib
import socket
import ssl
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from ogygia.capture_service import CaptureService
from ogygia.services import BackgroundServices
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from tests.outbound_fixtures import write_test_certificate


def available_port():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


def _cleanup_capture_fixture(temporary):
    workspace = Path(__file__).resolve().parents[1]
    build = (workspace / ".build").resolve()
    target = Path(temporary.name).resolve()
    if (not build.is_relative_to(workspace) or target.parent != build
            or not target.name.startswith("capture-smtp-")):
        raise RuntimeError("Refusing cleanup outside the disposable capture fixture directory.")
    deadline = time.monotonic() + 2
    while True:
        try:
            temporary.cleanup()
            return
        except PermissionError as exc:
            # Scoped handle diagnostics reproduced an external Windows sharing
            # hold after every SQLCipher connection closed and no file handles
            # remained in our process. Allow only that transient teardown case.
            remaining = deadline - time.monotonic()
            if os.name != "nt" or getattr(exc, "winerror", None) != 32 or remaining <= 0:
                raise
            threading.Event().wait(min(0.05, remaining))


@unittest.skipUnless(_HAS_SQLCIPHER, "SMTP capture integration requires actual SQLCipher.")
class CaptureServiceTests(unittest.TestCase):
    PASSWORD = "public-disposable-capture-service-vault-password"

    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="capture-smtp-", dir=build)
        self.addCleanup(_cleanup_capture_fixture, temporary)
        self.directory = Path(temporary.name)
        environment = patch.dict(os.environ, {"OGYGIA_CAPTURE_TLS_CERT": "", "OGYGIA_CAPTURE_TLS_KEY": "",
            "OGYGIA_SERVICE_IDENTITY": str(self.directory / "disposable-service-identity.json")})
        environment.start()
        self.addCleanup(environment.stop)
        self.vault = OgygiaStorage(self.directory / "smtp.cbox")
        self.vault.open(self.PASSWORD)
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.box = self.vault.capture_create({"name": "Real disposable SMTP", "enabled": True, "port": available_port()})
        self.services, self.manager = BackgroundServices(), CaptureService()
        self.services._mode = "local"
        self.services.configure(self.directory)
        manager_patch = patch("ogygia.capture_service.smtp_capture", self.manager)
        authority_patch = patch("ogygia.services.background_services", self.services)
        manager_patch.start()
        authority_patch.start()
        self.addCleanup(manager_patch.stop)
        self.addCleanup(authority_patch.stop)
        self.addCleanup(self.services.stop)
        self.services.enroll(self.vault)
        self.manager.tick(self.services)
        self.assertEqual(self.manager.status(self.vault, self.box["id"])["state"], "running")

    def client(self, *, login=True, box=None):
        box = self.box if box is None else box
        client = smtplib.SMTP("127.0.0.1", box["port"], timeout=8)
        self.addCleanup(client.close)
        client.ehlo()
        if login:
            client.login(box["username"], box["password"])
        return client

    @staticmethod
    def raw(run_id="real-socket", *, size=0):
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = "header-sender@example.test"
        message["To"] = "visible@example.test"
        message["Subject"] = "Real capture socket"
        message["Message-ID"] = "<repeated-smtp-submission@example.test>"
        message["X-Ogygia-Test-Run"] = run_id
        message.set_content("Captured through real SMTP sockets. " + "x" * size)
        message.add_attachment(b"\x00\xffreal-captured-attachment", maintype="application", subtype="octet-stream", filename="fixture.bin")
        return message.as_bytes()

    def send(self, client, raw=None):
        return client.sendmail("envelope-sender@example.test", ["visible@example.test", "blind@example.test"], raw or self.raw())

    def registered_handle(self):
        return self.services._vaults[self.services._path(self.vault)]

    def test_auth_is_mandatory_and_wrong_credentials_fail_before_any_capture(self):
        client = self.client(login=False)
        code, _ = client.mail("sender@example.test")
        self.assertEqual(code, 530)
        with self.assertRaises(smtplib.SMTPAuthenticationError) as error:
            client.login(self.box["username"], "public-disposable-wrong-password")
        self.assertEqual(error.exception.smtp_code, 535)
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
        client.login(self.box["username"], self.box["password"])
        self.assertEqual(self.send(client), {})

    def test_real_data_keeps_bcc_envelope_raw_attachments_and_duplicate_submissions(self):
        client, raw = self.client(), self.raw()
        self.assertEqual(self.send(client, raw), {})
        self.assertEqual(self.send(client, raw), {})
        events = self.vault.capture_query(self.box["id"], run_id="real-socket", recipient="blind@example.test")
        self.assertEqual(len(events), 2)
        self.assertNotEqual(events[0]["email_id"], events[1]["email_id"])
        event = events[0]
        self.assertEqual(event["mail_from"], "envelope-sender@example.test")
        self.assertEqual(event["rcpt_to"], ["visible@example.test", "blind@example.test"])
        self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), raw)
        self.assertNotIn(b"blind@example.test", raw)
        self.assertIn("Captured through real SMTP", self.vault.get_email(event["email_id"])["body"])
        attachment = self.vault.get_attachments(event["email_id"])[0]
        self.assertEqual(self.vault.get_attachment_data(attachment["id"]), b"\x00\xffreal-captured-attachment")

    def test_protocol_logs_never_expose_envelope_message_or_submit_credentials(self):
        sender, recipient = "capture-private-sender@example.test", "capture-private-bcc@example.test"
        body, attachment = "capture-private-body-canary", b"capture-private-attachment-canary"
        message = EmailMessage(policy=policy.SMTP)
        message["From"], message["To"] = "visible@example.test", "visible@example.test"
        message["Subject"] = "capture-private-subject-canary"
        message.set_content(body)
        message.add_attachment(attachment, maintype="application", subtype="octet-stream", filename="private-canary.bin")
        raw = message.as_bytes()
        password = self.box["password"]
        plain_auth = b"\0" + self.box["username"].encode() + b"\0" + password.encode()
        canaries = (sender, recipient, body, str(message["Subject"]), attachment.decode(),
                    base64.b64encode(attachment).decode(), password,
                    base64.b64encode(password.encode()).decode(), base64.b64encode(plain_auth).decode())
        root, protocol = logging.getLogger(), logging.getLogger("mail.log")
        root_level, protocol_level = root.level, protocol.level
        stream = io.StringIO()
        sink = logging.StreamHandler(stream)
        root.addHandler(sink)
        try:
            # Exercise the same root propagation used by the desktop file log,
            # including installations configured for verbose diagnostics.
            protocol.setLevel(logging.NOTSET)
            for level in (logging.INFO, logging.DEBUG):
                root.setLevel(level)
                with self.subTest(level=level):
                    stream.seek(0)
                    stream.truncate(0)
                    with self.client() as client:
                        self.assertEqual(client.sendmail(sender, ["visible@example.test", recipient], raw), {})
                    logging.getLogger("ogygia.capture_service").info("Synthetic capture health remains available")
                    records = stream.getvalue()
                    self.assertIn("Synthetic capture health remains available", records)
                    for canary in canaries:
                        self.assertNotIn(canary, records)
        finally:
            root.removeHandler(sink)
            root.setLevel(root_level)
            protocol.setLevel(protocol_level)
            sink.close()
        events = self.vault.capture_query(self.box["id"])
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["rcpt_to"], ["visible@example.test", recipient])
        self.assertEqual(self.vault.get_original_mime_scoped(events[0]["email_id"]), raw)

    def test_size_and_quota_return_failure_without_losing_retained_mail(self):
        self.box = {**self.box, **self.vault.capture_update(self.box["id"], {"max_message_bytes": 1024, "max_messages": 1})}
        self.manager.reconcile(self.vault)
        client = self.client()
        with self.assertRaises(smtplib.SMTPSenderRefused) as oversized:
            self.send(client, self.raw(size=2000))
        self.assertEqual(oversized.exception.smtp_code, 552)
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
        self.send(client)
        before = self.vault.capture_query(self.box["id"])
        with self.assertRaises(smtplib.SMTPDataError) as full:
            self.send(client)
        self.assertEqual(full.exception.smtp_code, 452)
        self.assertEqual(self.vault.capture_query(self.box["id"]), before)

    def test_storage_failure_replies_451_and_success_waits_for_committed_event(self):
        client, handle = self.client(), self.registered_handle()
        with patch.object(handle, "store_attachment", side_effect=RuntimeError("public injected storage failure")):
            with self.assertRaises(smtplib.SMTPDataError) as failure:
                self.send(client)
        self.assertEqual(failure.exception.smtp_code, 451)
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
        entered, release = threading.Event(), threading.Event()
        original = handle._capture_event

        def pause_before_commit(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            if not release.wait(8):
                raise TimeoutError("Fixture did not release encrypted commit.")
            return result

        with ThreadPoolExecutor(max_workers=1) as workers:
            with patch.object(handle, "_capture_event", side_effect=pause_before_commit):
                submission = workers.submit(self.send, client)
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertFalse(submission.done())
                    self.assertEqual(self.vault.capture_query(self.box["id"]), [])
                finally:
                    release.set()
                self.assertEqual(submission.result(timeout=8), {})
        self.assertEqual(len(self.vault.capture_query(self.box["id"])), 1)

    def test_existing_authenticated_session_rejects_disable_and_password_rotation(self):
        client = self.client()
        self.assertEqual(client.mail("sender@example.test")[0], 250)
        self.assertEqual(client.rcpt("recipient@example.test")[0], 250)
        self.vault.capture_update(self.box["id"], {}, rotate=True)
        self.assertEqual(client.data(self.raw())[0], 451)
        client.rset()
        self.assertEqual(client.mail("sender@example.test")[0], 451)
        # Test a disabled mailbox against a newly reconciled authenticated
        # connection too; the stale port/session cannot commit new DATA.
        self.box = self.vault.capture_get(self.box["id"], private=True)
        self.manager.reconcile(self.vault)
        client = self.client()
        self.assertEqual(client.mail("sender@example.test")[0], 250)
        self.assertEqual(client.rcpt("recipient@example.test")[0], 250)
        self.vault.capture_update(self.box["id"], {"enabled": False})
        self.assertEqual(client.data(self.raw())[0], 451)
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])

    def test_global_disable_waits_for_accepted_commit_and_blocks_old_session_after_return(self):
        client, handle = self.client(), self.registered_handle()
        entered, release, disabling = threading.Event(), threading.Event(), threading.Event()
        original = handle.capture_accept

        def pause_accepted(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise TimeoutError("Fixture did not release accepted DATA.")
            return original(*args, **kwargs)

        def disable():
            disabling.set()
            return self.services.enroll(self.vault, enabled=False)

        with ThreadPoolExecutor(max_workers=2) as workers:
            with patch.object(handle, "capture_accept", side_effect=pause_accepted):
                submission = workers.submit(self.send, client)
                try:
                    self.assertTrue(entered.wait(5))
                    revocation = workers.submit(disable)
                    self.assertTrue(disabling.wait(5))
                    with self.assertRaises(TimeoutError):
                        revocation.result(timeout=0.1)
                finally:
                    release.set()
                self.assertEqual(submission.result(timeout=8), {})
                self.assertFalse(revocation.result(timeout=8)["running"])
        self.assertEqual(len(self.vault.capture_query(self.box["id"])), 1)
        self.assertEqual(client.mail("sender@example.test")[0], 451)
        self.assertEqual(len(self.vault.capture_query(self.box["id"])), 1)
        self.assertEqual(self.manager.status(self.vault, self.box["id"])["state"], "service_unavailable")

    def test_port_conflict_and_network_without_tls_surface_actionable_status(self):
        conflict = socket.socket()
        self.addCleanup(conflict.close)
        conflict.bind(("127.0.0.1", 0))
        conflict.listen()
        self.vault.capture_update(self.box["id"], {"port": conflict.getsockname()[1]})
        self.manager.reconcile(self.vault)
        self.assertEqual(self.manager.status(self.vault, self.box["id"])["state"], "port_unavailable")
        self.vault.capture_update(self.box["id"], {"host": "0.0.0.0", "allow_network": True, "port": available_port()})
        self.manager.reconcile(self.vault)
        self.assertEqual(self.manager.status(self.vault, self.box["id"])["state"], "tls_unavailable")
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])

    def test_connection_admission_is_global_and_releases_slots(self):
        first = self.client()
        # Lower only the configured limit while retaining the actual admission
        # implementation and two real TCP clients against the live listener.
        with patch("ogygia.capture_service.MAX_CONNECTIONS", 1):
            with self.assertRaises(smtplib.SMTPConnectError) as denied:
                self.client(login=False)
        self.assertEqual(denied.exception.smtp_code, 421)
        self.send(first)
        first.quit()
        client = self.client()
        self.send(client)
        self.assertEqual(len(self.vault.capture_query(self.box["id"])), 2)

    def test_network_starttls_verifies_certificate_and_keeps_one_admission_slot(self):
        certificate = self.directory / "public-test-certificate.pem"
        private_key = self.directory / "public-test-private-key.pem"
        write_test_certificate(certificate, private_key)

        def wait_for_released_connections():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with self.manager._connections_lock:
                    count = self.manager._connections
                if count == 0:
                    return
                threading.Event().wait(0.01)
            self.assertEqual(count, 0, "STARTTLS must release exactly one TCP admission slot.")

        with patch.dict(os.environ, {"OGYGIA_CAPTURE_TLS_CERT": str(certificate),
                                     "OGYGIA_CAPTURE_TLS_KEY": str(private_key)}):
            self.box = {**self.box, **self.vault.capture_update(self.box["id"], {
                "host": "0.0.0.0", "allow_network": True, "port": available_port()})}
            self.manager.reconcile(self.vault)
            self.assertEqual(self.manager.status(self.vault, self.box["id"])["state"], "running")
            wait_for_released_connections()
            context = ssl.create_default_context(cafile=str(certificate))
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            # STARTTLS calls connection_made again on the same protocol. With
            # exactly one process slot it must upgrade rather than re-admit.
            with patch("ogygia.capture_service.MAX_CONNECTIONS", 1):
                for cycle in range(3):
                    with smtplib.SMTP("localhost", self.box["port"], timeout=8) as client:
                        client.ehlo()
                        self.assertEqual(client.mail("sender@example.test")[0], 530)
                        self.assertIn(client.docmd("AUTH", "PLAIN")[0], (530, 538))
                        self.assertEqual(client.starttls(context=context)[0], 220)
                        client.ehlo()
                        client.login(self.box["username"], self.box["password"])
                        raw = self.raw(run_id=f"network-tls-{cycle}")
                        self.assertEqual(self.send(client, raw), {})
                        events = self.vault.capture_query(self.box["id"], run_id=f"network-tls-{cycle}")
                        self.assertEqual(len(events), 1)
                        self.assertEqual(self.vault.get_original_mime_scoped(events[0]["email_id"]), raw)
                        with self.manager._connections_lock:
                            self.assertEqual(self.manager._connections, 1)
                    wait_for_released_connections()
            self.assertEqual(len(self.vault.capture_query(self.box["id"])), 3)
            # The wildcard diagnostic connects to 127.0.0.1. This fixture has
            # only localhost in its SAN, so verification must fail rather than
            # silently disable hostname checks for a configured certificate.
            with self.assertRaisesRegex(ValueError, "TLS hostname"):
                self.manager.self_test(self.vault, self.box["id"])
            self.assertEqual(len(self.vault.capture_query(self.box["id"])), 3)

    def test_self_test_uses_real_smtp_and_exposes_only_capture_event(self):
        event = self.manager.self_test(self.vault, self.box["id"])
        self.assertTrue(event["run_id"].startswith("self-test-"))
        self.assertEqual(event["rcpt_to"], ["recipient@ogygia.test", "bcc@ogygia.test"])
        self.assertEqual(self.vault.capture_query(self.box["id"], run_id=event["run_id"]), [event])
        self.assertNotIn("password", event)
