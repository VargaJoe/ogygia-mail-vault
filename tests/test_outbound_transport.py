from __future__ import annotations

import ssl
import time
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

from ogygia.outbound_transport import (
    MAX_ATTACHMENT_BYTES, MAX_BODY_BYTES, SMTPTransport, build_mime,
    envelope_addresses, file_sent, normalize_message, parse_addresses,
)

try:
    from tests.outbound_fixtures import IMAPSink, SMTPSink
except ModuleNotFoundError:
    from outbound_fixtures import IMAPSink, SMTPSink

IDENTITY = {"address": "sender@example.test", "name": "Árvíztűrő feladó"}
MESSAGE_ID = "<disposable-message-1@ogygia.test>"


def message(**changes):
    return {"to": ["Recipient <to@example.test>"], "cc": [], "bcc": [],
            "subject": "Próba 🐱", "body": "Szia!\n. Dot-stuffing test\n", **changes}


def mime(**changes):
    return build_mime(message(**changes), IDENTITY, [], MESSAGE_ID)


class MIMECompositionTests(unittest.TestCase):
    def test_unicode_headers_body_threading_and_attachments_round_trip(self):
        attachment = {"filename": "Árvíz.txt", "content_type": "text/plain", "data": b"attachment bytes"}
        raw = build_mime(message(cc=["Másik <cc@árvíz.hu>"], bcc=["Secret <hidden@example.test>"],
                                 in_reply_to="<parent@example.test>", references=["<first@example.test>", "<parent@example.test>"]),
                         IDENTITY, [attachment], MESSAGE_ID)
        parsed = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(parsed["Subject"], "Próba 🐱")
        self.assertEqual(parsed["From"].addresses[0].display_name, IDENTITY["name"])
        self.assertEqual(parsed["Cc"].addresses[0].domain, "xn--rvz-dla6d.hu")
        self.assertEqual(parsed["Message-ID"], MESSAGE_ID)
        self.assertEqual(parsed["In-Reply-To"], "<parent@example.test>")
        self.assertEqual(parsed["References"], "<first@example.test> <parent@example.test>")
        self.assertIsNone(parsed["Bcc"])
        self.assertNotIn(b"hidden@example.test", raw)
        self.assertEqual(parsed.get_body(preferencelist=("plain",)).get_content().replace("\r\n", "\n"), message()["body"])
        part = next(parsed.iter_attachments())
        self.assertEqual(part.get_filename(), "Árvíz.txt")
        self.assertEqual(part.get_payload(decode=True), b"attachment bytes")
        raw.decode("ascii")  # No SMTPUTF8 or 8BITMIME extension is needed.

    def test_html_sanitizer_drops_active_content_and_all_attributes(self):
        raw = mime(html_body='<p onclick="alert(1)" style="color:red">Safe <strong>text</strong></p>'
                            '<script>private script</script><img src="https://remote.test/a">'
                            '<a href="javascript:alert(1)">label</a><svg>SVG payload</svg>')
        content = BytesParser(policy=policy.default).parsebytes(raw).get_body(preferencelist=("html",)).get_content()
        self.assertIn("<p>Safe <strong>text</strong></p>", content)
        self.assertIn("label", content)
        for unsafe in ("onclick", "style=", "script", "img", "href", "remote.test", "SVG payload"):
            self.assertNotIn(unsafe, content)

    def test_plain_text_default_and_bcc_only_message(self):
        parsed = BytesParser(policy=policy.default).parsebytes(mime(to=[], bcc=["hidden@example.test"]))
        self.assertEqual(parsed.get_content_type(), "text/plain")
        self.assertIsNone(parsed["To"])
        self.assertIsNone(parsed["Bcc"])

    def test_address_canonicalization_and_envelope_deduplication(self):
        self.assertEqual(parse_addresses('Árvíz <one@ÁRVÍZ.hu>, two@example.test'),
                         ['Árvíz <one@xn--rvz-dla6d.hu>', 'two@example.test'])
        self.assertEqual(envelope_addresses(["A <one@example.test>", "B <one@example.test>"]), ["one@example.test"])

    def test_address_injection_and_unsupported_mailboxes_rejected(self):
        for value in ("one@example.test\r\nBcc: stolen@example.test", "a@example.test\x00", "ü@example.test",
                      "invalid", "a@-example.test", "a@example..test", '"quoted local"@example.test',
                      "Friends: a@example.test;", "a@example.test> junk", "a@example.test\nRCPT TO:<evil@test.test>"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_addresses(value)

    def test_header_and_attachment_injection_rejected(self):
        for changes in ({"subject": "safe\r\nBcc: hidden@example.test"}, {"in_reply_to": "<parent@example.test>\nInjected: yes"},
                        {"references": ["invalid-id"]}, {"body": "nul\x00body"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                mime(**changes)
        for filename in ("../secret.txt", "C:\\secret.txt", "x/y.txt", "x:y.txt", "evil\r\nHeader.txt", ".."):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                build_mime(message(), IDENTITY, [{"filename": filename, "data": b"x"}], MESSAGE_ID)
        with self.assertRaises(ValueError):
            build_mime(message(), IDENTITY, [{"filename": "ok.txt", "content_type": "text/plain;\r\nX: yes", "data": b"x"}], MESSAGE_ID)

    def test_size_and_count_limits_are_enforced_before_serialization(self):
        for changes in ({"to": [f"user{i}@example.test" for i in range(101)]}, {"body": "x" * (MAX_BODY_BYTES + 1)},
                        {"body": "x" * MAX_BODY_BYTES, "html_body": "a"}):
            with self.subTest(keys=list(changes)), self.assertRaises(ValueError):
                normalize_message(message(**changes))
        for attachments in ([{"filename": "ok", "data": b"x"}] * 11,
                            [{"filename": "ok", "data": b"x" * (MAX_ATTACHMENT_BYTES + 1)}],
                            [{"filename": "ok", "data": b"x" * MAX_ATTACHMENT_BYTES}] * 3):
            with self.assertRaises(ValueError):
                build_mime(message(), IDENTITY, attachments, MESSAGE_ID)


class SMTPRealSocketTests(unittest.TestCase):
    def test_unbounded_multiline_provider_reply_hits_byte_budget(self):
        class OversizedReply(SMTPSink):
            def handle(self, connection):
                self.send(connection, b"220-" + b"x" * 400 + b"\r\n")
                for _ in range(3000):
                    self.send(connection, b"220-" + b"x" * 400 + b"\r\n")
        with OversizedReply() as sink:
            started = time.monotonic()
            result = SMTPTransport(sink.settings()).test_connection()
            self.assertEqual(result["status"], "failed")
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(sink.messages, [])

    def test_oversized_imap_literal_is_rejected_before_appending(self):
        class OversizedLiteral(IMAPSink):
            def handle(self, connection):
                self.send(connection, b"* OK {2097152}\r\n")
        with OversizedLiteral() as sink:
            account = {"imap_host": "127.0.0.1", "imap_port": sink.port,
                       "imap_user": "fixture", "imap_pass": "fixture", "use_ssl": False}
            started = time.monotonic()
            result = file_sent(account, sink.settings(), mime(), MESSAGE_ID)
            self.assertEqual(result["status"], "failed")
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(sink.messages, [])

    def test_connection_check_never_submits_mail(self):
        with SMTPSink() as sink:
            result = SMTPTransport(sink.settings()).test_connection()
            self.assertEqual(result["status"], "connected")
            self.assertEqual([command for command, _ in sink.commands], ["EHLO", "NOOP"])
            self.assertEqual(sink.messages, [])

    def test_smtp_greeting_avoids_unbounded_reverse_dns_lookup(self):
        with SMTPSink() as sink, patch("socket.getfqdn", side_effect=RuntimeError("unbounded reverse DNS")):
            result = SMTPTransport(sink.settings()).test_connection()
            self.assertEqual(result["status"], "connected")

    def test_real_loopback_submission_dot_stuffing_and_bcc_privacy(self):
        with SMTPSink() as sink:
            raw = mime(bcc=["hidden@example.test"])
            result = SMTPTransport(sink.settings()).submit(raw, IDENTITY["address"], ["to@example.test", "hidden@example.test"])
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(sink.messages, [raw])
            self.assertEqual(result["accepted"], ["to@example.test", "hidden@example.test"])
            self.assertNotIn(b"hidden@example.test", sink.messages[0])

    def test_partial_recipient_refusal_is_reported_without_provider_text(self):
        with SMTPSink(rcpt_codes={"refused@example.test": 550, "temporary@example.test": 450}) as sink:
            callback_events = []
            result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"],
                ["to@example.test", "refused@example.test", "temporary@example.test"],
                lambda accepted, refused: callback_events.append((accepted, refused, len(sink.messages))))
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(result["accepted"], ["to@example.test"])
            self.assertEqual(result["refused"], {"refused@example.test": 550, "temporary@example.test": 450})
            self.assertEqual(callback_events, [(result["accepted"], result["refused"], 0)])
            self.assertFalse(result["retryable"])
            self.assertNotIn("private-provider", str(result))

    def test_all_recipients_refused_never_reaches_data(self):
        with SMTPSink(rcpt_codes={"to@example.test": 450}) as sink:
            result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"], ["to@example.test"])
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["retryable"])
            self.assertNotIn("DATA", [c for c, _ in sink.commands])

    def test_sender_rejection_never_reaches_recipient_or_data(self):
        with SMTPSink(mail_code=550) as sink:
            result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"], ["to@example.test"])
            self.assertEqual(result["error_code"], "smtp_sender_rejected")
            self.assertFalse(result["retryable"])
            self.assertNotIn("RCPT", [c for c, _ in sink.commands])

    def test_before_data_abort_and_persistence_failure_send_no_message(self):
        def fail(*args):
            raise RuntimeError("private vault failure with password")
        for callback, code in ((lambda *args: False, "submission_aborted"), (fail, "submission_state_failed")):
            with self.subTest(code=code), SMTPSink() as sink:
                result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"], ["to@example.test"], callback)
                self.assertEqual(result["error_code"], code)
                self.assertNotIn("DATA", [c for c, _ in sink.commands])
                self.assertEqual(sink.messages, [])
                self.assertNotIn("password", str(result))

    def test_disconnect_before_data_is_safely_retryable(self):
        with SMTPSink(disconnect="rcpt") as sink:
            result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"], ["to@example.test"])
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["retryable"])
            self.assertEqual(sink.messages, [])

    def test_total_smtp_deadline_bounds_multiple_recipient_round_trips(self):
        with SMTPSink(delays={"RCPT": 0.1}) as sink, patch("ogygia.outbound_transport.OPERATION_TIMEOUT", 0.15):
            started = time.monotonic()
            result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"], ["one@example.test", "two@example.test"])
            elapsed = time.monotonic() - started
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["retryable"])
            self.assertLess(elapsed, 0.5)
            self.assertNotIn("DATA", [c for c, _ in sink.commands])

    def test_dns_lookup_is_bounded_by_the_operation_deadline(self):
        def slow_dns(*args):
            time.sleep(0.2)
            return []
        with patch("ogygia.outbound_transport.socket.getaddrinfo", slow_dns), patch("ogygia.outbound_transport.OPERATION_TIMEOUT", 0.05):
            transport = SMTPTransport({"host": "example.test", "port": 465})
            started = time.monotonic()
            result = transport.test_connection()
            self.assertEqual(result["status"], "failed")
            self.assertLess(time.monotonic() - started, 0.15)

    def test_disconnect_during_or_after_data_is_unknown_and_never_retried(self):
        for phase in ("data", "during_data", "after_data"):
            with self.subTest(phase=phase), SMTPSink(disconnect=phase) as sink:
                result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"], ["to@example.test"])
                self.assertEqual(result["status"], "delivery_unknown")
                self.assertFalse(result["retryable"])
                self.assertEqual(sum(c == "DATA" for c, _ in sink.commands), 1)
                self.assertEqual(len(sink.messages), 1 if phase == "after_data" else 0)

    def test_explicit_data_rejections_are_definite_failures(self):
        for stage in ("pre", "post"):
            for code in (450, 550):
                parameters = {"pre_data_code" if stage == "pre" else "data_code": code}
                with self.subTest(stage=stage, code=code), SMTPSink(**parameters) as sink:
                    result = SMTPTransport(sink.settings()).submit(mime(), IDENTITY["address"], ["to@example.test"])
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["retryable"], code == 450)
                    self.assertEqual(result["error_code"], "smtp_data_rejected")
                    self.assertNotIn("private-provider", str(result))

    def test_ssl_and_starttls_use_verified_tls_and_authenticate(self):
        for mode in ("ssl", "starttls"):
            with self.subTest(mode=mode), SMTPSink(tls=mode) as sink:
                transport = SMTPTransport(sink.settings(auth="password", username="test-user", password="public-password"),
                                          tls_context=sink.client_context)
                result = transport.submit(mime(), IDENTITY["address"], ["to@example.test"])
                self.assertEqual(result["status"], "accepted")
                self.assertTrue(sink.authenticated)
                if mode == "starttls":
                    self.assertEqual([c for c, _ in sink.commands][:4], ["EHLO", "STARTTLS", "EHLO", "AUTH"])

    def test_untrusted_ssl_certificate_fails_without_mail_or_auth(self):
        with SMTPSink(tls="ssl") as sink:
            result = SMTPTransport(sink.settings(auth="password", username="test-user", password="public-password")).test_connection()
            self.assertEqual(result["error_code"], "smtp_tls")
            self.assertEqual(sink.commands, [])

    def test_trusted_certificate_with_wrong_hostname_still_fails(self):
        with SMTPSink(tls="ssl") as sink:
            result = SMTPTransport(sink.settings(host="127.0.0.1"), tls_context=sink.client_context).test_connection()
            self.assertEqual(result["error_code"], "smtp_tls")
            self.assertEqual(sink.commands, [])

    def test_starttls_is_required_without_cleartext_auth_fallback(self):
        with SMTPSink(tls="starttls", advertise_starttls=False) as sink:
            result = SMTPTransport(sink.settings(auth="imap", username="test-user", password="private-password"),
                                   tls_context=sink.client_context).submit(mime(), IDENTITY["address"], ["to@example.test"])
            self.assertEqual(result["status"], "failed")
            self.assertNotIn("AUTH", [c for c, _ in sink.commands])
            self.assertNotIn("MAIL", [c for c, _ in sink.commands])
            self.assertNotIn("private-password", str(result))

    def test_auth_failure_returns_only_stable_code(self):
        with SMTPSink(tls="ssl", auth_code=535) as sink:
            result = SMTPTransport(sink.settings(auth="password", username="test-user", password="private-password"),
                                   tls_context=sink.client_context).test_connection()
            self.assertEqual(result["error_code"], "smtp_auth")
            self.assertFalse(result["retryable"])
            self.assertNotIn("private", str(result))
            self.assertEqual(sink.messages, [])

    def test_transport_rejects_invalid_envelopes_or_bcc_header_before_connection(self):
        with SMTPSink() as sink:
            transport = SMTPTransport(sink.settings())
            for raw, sender, recipients in ((mime(), "safe@example.test\nMAIL FROM:evil@test.test", ["to@example.test"]),
                                            (b"Bcc: hidden@example.test\r\n\r\ntext\r\n", IDENTITY["address"], ["to@example.test"])):
                with self.subTest(sender=sender):
                    self.assertEqual(transport.submit(raw, sender, recipients)["status"], "failed")
            self.assertEqual(sink.commands, [])

    def test_settings_reject_remote_cleartext_and_unverified_tls_contexts(self):
        for settings in ({"host": "example.test", "port": 25, "tls": "loopback"},
                         {"host": "localhost", "port": 25, "tls": "loopback", "auth": "password"},
                         {"host": "localhost\r\n", "port": 25}, {"host": "localhost", "port": 0},
                         {"host": "localhost", "port": 25, "timeout": float("inf")}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                SMTPTransport(settings)
        with self.assertRaises(ValueError):
            SMTPTransport({"host": "localhost", "port": 465}, tls_context=ssl._create_unverified_context())
        transport = SMTPTransport({"host": "localhost", "port": 25, "tls": "loopback", "timeout": 120})
        self.assertEqual(transport.timeout, 30)


class SentFilingRealSocketTests(unittest.TestCase):
    def test_append_and_message_id_deduplication_never_append_twice(self):
        with IMAPSink() as sink:
            callbacks = []
            first = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID, lambda: callbacks.append("before"))
            second = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID, lambda: callbacks.append("unexpected"))
            self.assertEqual(first["status"], "filed")
            self.assertFalse(first["deduplicated"])
            self.assertTrue(second["deduplicated"])
            self.assertEqual(callbacks, ["before"])
            self.assertEqual(len(sink.messages), 1)
            self.assertEqual(sum(c == "APPEND" for c, _ in sink.commands), 1)
            self.assertTrue(any(c == "EXAMINE" and a == '"Sent Messages"' for c, a in sink.commands))

    def test_unknown_append_acknowledgement_is_resolved_by_search_on_retry(self):
        with IMAPSink(disconnect_after_append=True) as sink:
            first = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID)
            self.assertEqual(first["status"], "filing_unknown")
            self.assertFalse(first["retryable"])
            retry = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID)
            self.assertEqual(retry["status"], "filed")
            self.assertTrue(retry["deduplicated"])
            self.assertEqual(len(sink.messages), 1)

    def test_total_imap_deadline_aborts_before_append(self):
        with IMAPSink(delays={"LOGIN": 0.1, "UID": 0.1}) as sink, patch("ogygia.outbound_transport.OPERATION_TIMEOUT", 0.15):
            started = time.monotonic()
            result = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID)
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["retryable"])
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertNotIn("APPEND", [c for c, _ in sink.commands])

    def test_explicit_append_rejection_is_definite_filing_failure(self):
        with IMAPSink(append_ok=False) as sink:
            result = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["error_code"], "imap_append_rejected")
            self.assertNotIn("private-imap", str(result))
            self.assertEqual(sink.messages, [])

    def test_folder_search_or_auth_failures_cannot_append(self):
        for options, code in (({"select_ok": False}, "imap_folder"), ({"search_ok": False}, "imap_search"),
                              ({"login_ok": False}, "imap_auth")):
            with self.subTest(code=code), IMAPSink(**options) as sink:
                result = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID)
                self.assertEqual(result["error_code"], code)
                self.assertNotIn("APPEND", [c for c, _ in sink.commands])
                self.assertEqual(sink.messages, [])

    def test_filing_requires_explicit_enable_folder_and_safe_target(self):
        with IMAPSink() as sink:
            for settings in (sink.settings(sent_enabled=False), sink.settings(sent_folder=""),
                             sink.settings(sent_folder="Sent\r\nAPPEND INBOX")):
                self.assertEqual(file_sent(sink.account(), settings, mime(), MESSAGE_ID)["status"], "failed")
            self.assertEqual(file_sent(sink.account(imap_host="example.test"), sink.settings(), mime(), MESSAGE_ID)["status"], "failed")
            self.assertEqual(sink.commands, [])

    def test_before_append_state_failure_never_files_message(self):
        def fail():
            raise RuntimeError("private-vault-diagnostic")
        with IMAPSink() as sink:
            result = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID, fail)
            self.assertEqual(result["error_code"], "filing_state_failed")
            self.assertNotIn("APPEND", [c for c, _ in sink.commands])
            self.assertNotIn("private-vault", str(result))

    def test_ssl_and_starttls_filing_use_verified_connections(self):
        for mode in ("ssl", "starttls"):
            with self.subTest(mode=mode), IMAPSink(tls=mode) as sink:
                result = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID, tls_context=sink.client_context)
                self.assertEqual(result["status"], "filed")
                self.assertEqual(len(sink.messages), 1)
                if mode == "starttls":
                    commands = [c for c, _ in sink.commands]
                    self.assertLess(commands.index("STARTTLS"), commands.index("LOGIN"))

    def test_untrusted_tls_filing_never_authenticates_or_appends(self):
        with IMAPSink(tls="ssl") as sink:
            result = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID)
            self.assertEqual(result["error_code"], "imap_tls")
            self.assertEqual(sink.commands, [])

    def test_sent_starttls_requires_advertised_support_without_login_fallback(self):
        with IMAPSink(tls="starttls", advertise_starttls=False) as sink:
            result = file_sent(sink.account(), sink.settings(), mime(), MESSAGE_ID, tls_context=sink.client_context)
            self.assertEqual(result["error_code"], "imap_tls_required")
            self.assertFalse(result["retryable"])
            self.assertNotIn("LOGIN", [c for c, _ in sink.commands])

    def test_sent_certificate_with_wrong_hostname_never_authenticates(self):
        with IMAPSink(tls="ssl") as sink:
            result = file_sent(sink.account(imap_host="127.0.0.1"), sink.settings(), mime(), MESSAGE_ID,
                               tls_context=sink.client_context)
            self.assertEqual(result["error_code"], "imap_tls")
            self.assertEqual(sink.commands, [])

    def test_smtp_acceptance_is_independent_of_sent_filing_failure(self):
        with SMTPSink() as smtp, IMAPSink(append_ok=False) as imap:
            raw = mime()
            submitted = SMTPTransport(smtp.settings()).submit(raw, IDENTITY["address"], ["to@example.test"])
            filed = file_sent(imap.account(), imap.settings(), raw, MESSAGE_ID)
            self.assertEqual(submitted["status"], "accepted")
            self.assertEqual(filed["status"], "failed")
            self.assertEqual(len(smtp.messages), 1)
            self.assertEqual(sum(c == "DATA" for c, _ in smtp.commands), 1)


if __name__ == "__main__":
    unittest.main()
