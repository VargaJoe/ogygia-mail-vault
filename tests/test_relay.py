"""SQLCipher-backed relay policy, authority and disposable SMTP integration."""
from __future__ import annotations

import json
import tempfile
import unittest
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from ogygia.outbound_service import OutboundService
from ogygia.outbound_store import OutboundConflict
from ogygia.key_admin import validate_principal
from ogygia.permissions import PERMISSIONS
from ogygia.relay_mime import split_mime
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.workspace_api import WorkspaceContext
from tests.outbound_fixtures import SMTPSink


@unittest.skipUnless(_HAS_SQLCIPHER, "Relay integration requires actual SQLCipher.")
class RelayTests(unittest.TestCase):
    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="relay-integration-", dir=build)
        self.addCleanup(self.temporary.cleanup)
        self.vault = OgygiaStorage(Path(self.temporary.name) / "relay.cbox")
        self.vault.open("public-disposable-relay-vault-password")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.owner = WorkspaceContext(self.vault, None, {"type": "owner", "id": "owner"}, set(PERMISSIONS))
        self.box = self.vault.capture_create({"name": "Disposable relay", "enabled": True})
        self.account = self.box["id"]
        self.services = []
        self.addCleanup(self.close_services)
        self.configure()

    def close_services(self):
        for service in self.services:
            service.join(10)
            service.shutdown()

    def service(self, **kwargs):
        service = OutboundService(**kwargs)
        self.services.append(service)
        return service

    def configure(self, sink=None, **overrides):
        settings = {"host": "127.0.0.1", "port": 2525, "tls": "loopback", "auth": "none", "timeout": 5,
                    "identities": [{"id": "primary", "address": "relay@example.test", "name": "Relay", "signature": ""}],
                    "sent_enabled": False, "sent_folder": "Sent", "sent_tls": "loopback"}
        if sink:
            settings.update(sink.settings())
        settings.update(overrides)
        self.vault.outbound_save_settings(self.account, settings)
        return settings

    def policy(self, **overrides):
        current = self.vault.relay_policy(self.account)
        data = {key: current[key] for key in ("enabled", "automatic", "mode", "destinations", "allowed_recipients", "sender_id", "revision")}
        data.update(enabled=True, sender_id="primary", destinations=["qa@example.test"])
        data.update(overrides)
        return self.vault.relay_save_policy(self.owner, self.account, data)

    @staticmethod
    def raw(extra=b""):
        return (b"From: Original <original@example.test>\r\nTo: allowed@example.test, denied@elsewhere.test\r\n"
                b"Cc: carbon@example.test\r\nBcc: blind@example.test\r\nSubject: Relay fixture\r\n"
                b"Message-ID: <original@example.test>\r\n" + extra + b"\r\nOriginal body\r\n")

    def capture(self, raw=None, recipients=None):
        return self.vault.capture_accept(self.account, raw or self.raw(), "bounce@example.test",
            recipients or ["allowed@example.test", "denied@elsewhere.test", "blind@example.test"],
            expected_revision=self.vault.capture_get(self.account)["revision"])

    def release(self, event, service, *, key="disposable-manual-release", revision=None):
        return self.vault.relay_release(self.owner, self.account, event["id"], {
            "policy_revision": revision or self.vault.relay_policy(self.account)["revision"],
            "idempotency_key": key}, service.live)

    def test_policy_defaults_revision_owner_authority_and_rules(self):
        first = self.vault.relay_policy(self.account)
        self.assertEqual((first["enabled"], first["automatic"], first["revision"]), (False, False, 1))
        changed = self.policy(mode="original", allowed_recipients=["*@example.test", "*"])
        self.assertEqual(changed["revision"], 2)
        self.assertTrue(changed["allow_all_warning"])
        self.assertEqual(changed["authorizer"], "owner")
        with self.assertRaises(OutboundConflict):
            self.policy(revision=1)
        agent = WorkspaceContext(self.vault, {self.account}, {"type": "agent", "id": "fixture"}, set(PERMISSIONS))
        with self.assertRaises(PermissionError):
            self.vault.relay_save_policy(agent, self.account, {})
        self.assertEqual(self.vault.relay_policy(self.account), changed)

    def test_capture_account_uses_separate_smtp_and_never_imap_sent(self):
        self.assertEqual(self.vault.get_account(self.account)["enabled"], 0)
        self.assertEqual(self.vault.outbound_identity(self.owner, self.account, "primary", enabled=True)["address"], "relay@example.test")
        for overrides in ({"auth": "imap"}, {"sent_enabled": True}):
            with self.assertRaises(ValueError):
                self.configure(**overrides)
        self.vault.capture_update(self.account, {"enabled": False})
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.vault.outbound_identity(self.owner, self.account, "primary", enabled=True)

    def test_same_capture_account_can_submit_normal_outbound_to_disposable_sink(self):
        with SMTPSink() as sink:
            self.configure(sink)
            service = self.service()
            request = {"idempotency_key": "capture-normal-outgoing", "message": {
                "account_id": self.account, "sender_id": "primary", "to": ["qa@example.test"],
                "subject": "Disposable same-account outgoing", "body": "Fixture body", "attachments": []}}
            job = self.vault.outbound_enqueue(self.owner, request, service.live)
            service.launch(self.vault, job["id"])
            service.join(10)
            result = self.vault.outbound_job(self.owner, job["id"])
            self.assertEqual(result["status"], "accepted", result)
            self.assertEqual(result["filing_status"], "disabled")
            self.assertEqual(len(sink.messages), 1)
            self.assertFalse(any(command == "APPEND" for command, _ in sink.commands))

    def test_partial_selection_uses_envelope_and_read_send_sender_source_scopes(self):
        self.policy(mode="original", allowed_recipients=["*@example.test"])
        event = self.capture()
        source, raw = self.vault._relay_source(self.owner, self.account, event["id"])
        plan = self.vault._relay_plan(self.owner, source, raw)
        self.assertEqual(plan["recipients"], ["allowed@example.test", "blind@example.test"])
        self.assertEqual(plan["skipped_recipients"], ["denied@elsewhere.test"])
        self.assertTrue(plan["can_release"])
        for permissions in ({"read"}, {"send"}):
            ctx = WorkspaceContext(self.vault, {self.account}, {"type": "owner"}, permissions)
            with self.assertRaises(PermissionError):
                self.vault._relay_source(ctx, self.account, event["id"])
        ctx = WorkspaceContext(self.vault, set(), {"type": "owner"}, {"read", "send"})
        with self.assertRaises(PermissionError):
            self.vault._relay_source(ctx, self.account, event["id"])
        ctx = WorkspaceContext(self.vault, {self.account}, {"type": "owner"}, {"read", "send"}, set())
        with self.assertRaises(PermissionError):
            self.vault._relay_plan(ctx, source, raw)

    def test_loop_and_no_allowed_targets_keep_capture_but_cannot_release(self):
        self.policy(mode="original", allowed_recipients=["*@other.test"])
        event = self.capture()
        source, raw = self.vault._relay_source(self.owner, self.account, event["id"])
        self.assertEqual(self.vault._relay_plan(self.owner, source, raw)["reason"], "no_allowed_recipients")
        event = self.capture(self.raw(b"X-Ogygia-Relay: fixture-loop\r\n"))
        source, raw = self.vault._relay_source(self.owner, self.account, event["id"])
        self.assertEqual(self.vault._relay_plan(self.owner, source, raw)["reason"], "relay_loop")
        self.assertEqual(len(self.vault.capture_query(self.account)), 2)

    def test_manual_original_partial_preserves_headers_cid_html_attachment_and_body_bytes(self):
        with SMTPSink() as sink:
            self.configure(sink)
            self.policy(mode="original", allowed_recipients=["*@example.test"])
            raw = EmailMessage(policy=policy.SMTP)
            raw["From"] = "Original <original@example.test>"
            raw["To"] = "allowed@example.test, denied@elsewhere.test"
            raw["Cc"] = "carbon@example.test"
            raw["Bcc"] = "blind@example.test"
            raw["Message-ID"] = "<retained-original@example.test>"
            raw["Subject"] = "Unchanged fixture subject"
            raw["Reply-To"] = "App reply <app-reply@example.test>"
            raw["Return-Path"] = "<old-bounce@example.test>"
            raw.set_content("Unchanged plain body")
            raw.add_alternative('<table><tr><td><img src="cid:logo"></td></tr></table>', subtype="html")
            raw.get_payload()[1].add_related(b"\x00\xffinline-logo", maintype="image", subtype="png", cid="<logo>")
            raw.add_attachment(b"\x00\xffattachment", maintype="application", subtype="octet-stream", filename="fixture.bin")
            original = raw.as_bytes()
            event = self.capture(original)
            preview = self.vault.relay_preview(self.owner, self.account, event["id"])
            self.assertEqual(preview["from_address"], "relay@example.test")
            self.assertEqual(preview["headers"]["from"], str(raw["From"]))
            self.assertIn("denied@elsewhere.test", preview["headers"]["to"])
            service = self.service()
            first, repeated = self.release(event, service), self.release(event, service)
            self.assertEqual(first["id"], repeated["id"])
            self.assertEqual(first["relay"]["skipped_recipients"], ["denied@elsewhere.test"])
            service.launch(self.vault, first["id"])
            service.join(10)
            self.assertEqual(self.vault.outbound_job(self.owner, first["id"])["status"], "accepted")
            self.assertEqual(len(sink.messages), 1)
            sent = BytesParser(policy=policy.default).parsebytes(sink.messages[0])
            self.assertEqual(str(sent["From"]), str(raw["From"]))
            self.assertEqual(str(sent["Message-ID"]), str(raw["Message-ID"]))
            self.assertEqual(str(sent["To"]), str(raw["To"]))
            self.assertEqual(str(sent["Cc"]), str(raw["Cc"]))
            self.assertEqual(str(sent["Subject"]), str(raw["Subject"]))
            self.assertIsNone(sent["Return-Path"])
            self.assertEqual(str(sent["Reply-To"]), str(raw["Reply-To"]))
            self.assertIsNone(sent["Bcc"])
            self.assertEqual(split_mime(sink.messages[0])[1], split_mime(original)[1])
            self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), original)
            self.assertEqual([argument for command, argument in sink.commands if command == "RCPT"],
                             ["TO:<allowed@example.test>", "TO:<blind@example.test>"])
            self.assertIn(("MAIL", "FROM:<relay@example.test>"), sink.commands)

    def test_manual_fixed_changes_only_envelope_and_generates_only_missing_message_id(self):
        with SMTPSink() as sink:
            self.configure(sink)
            self.policy(destinations=["qa@example.test"])
            original = self.raw().replace(b"Message-ID: <original@example.test>\r\n", b"")
            event = self.capture(original)
            service = self.service()
            job = self.release(event, service)
            service.launch(self.vault, job["id"])
            service.join(10)
            sent = BytesParser(policy=policy.default).parsebytes(sink.messages[0])
            self.assertEqual(str(sent["To"]), "allowed@example.test, denied@elsewhere.test")
            self.assertEqual(str(sent["Cc"]), "carbon@example.test")
            self.assertIsNone(sent["Reply-To"])
            self.assertIsNone(sent["Bcc"])
            self.assertEqual(str(sent["From"]), "Original <original@example.test>")
            self.assertTrue(sent["Message-ID"])
            self.assertEqual(split_mime(sink.messages[0])[1], split_mime(original)[1])
            self.assertEqual([argument for command, argument in sink.commands if command == "RCPT"], ["TO:<qa@example.test>"])

    def test_policy_or_capture_disable_cancels_queued_and_blocks_stale_manual_release(self):
        with SMTPSink() as sink:
            self.configure(sink)
            settings = self.policy()
            event = self.capture()
            service = self.service()
            job = self.release(event, service)
            self.policy(enabled=False)
            service.launch(self.vault, job["id"])
            service.join(10)
            self.assertEqual(self.vault.outbound_job(self.owner, job["id"])["status"], "cancelled")
            self.assertEqual(sink.messages, [])
            with self.assertRaises(OutboundConflict):
                self.release(event, service, key="stale-policy-release", revision=settings["revision"])
            self.policy()
            job = self.release(event, service, key="capture-disabled-release")
            self.vault.capture_update(self.account, {"enabled": False})
            service.launch(self.vault, job["id"])
            service.join(10)
            self.assertEqual(self.vault.outbound_job(self.owner, job["id"])["status"], "cancelled")
            self.assertEqual(sink.messages, [])

    def test_uncertainty_never_replays_and_stale_policy_blocks_explicit_retry(self):
        with SMTPSink(disconnect="after_data") as sink:
            self.configure(sink)
            self.policy()
            event = self.capture()
            service = self.service()
            job = self.release(event, service)
            service.launch(self.vault, job["id"])
            service.join(10)
            self.assertEqual(self.vault.outbound_job(self.owner, job["id"])["status"], "delivery_unknown")
            self.assertEqual(len(sink.messages), 1)
            service.tick(self.vault)
            service.join(10)
            self.assertEqual(len(sink.messages), 1)
            self.policy(destinations=["different@example.test"])
            with self.assertRaises(PermissionError):
                self.vault.outbound_control(self.owner, job["id"], "resolve", {"decision": "retry", "acknowledge_duplicate_risk": True})

    def test_duplicate_inbound_events_are_distinct_and_no_policy_target_rejects_source(self):
        self.policy(mode="original", allowed_recipients=["*@none.test"])
        first, second = self.capture(), self.capture()
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.vault.get_original_mime_scoped(first["email_id"]), self.raw())
        with self.assertRaises(ValueError):
            self.release(first, self.service())
        self.assertEqual(len(self.vault.capture_query(self.account)), 2)
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0], 0)

    def test_known_failure_retries_same_bytes_and_partial_retry_only_refused_targets(self):
        for partial in (False, True):
            with self.subTest(partial=partial), SMTPSink(mail_code=250 if partial else 450,
                    rcpt_codes={"blind@example.test": 450} if partial else {}) as sink:
                self.configure(sink)
                self.policy(mode="original", allowed_recipients=["*@example.test"])
                event = self.capture()
                service = self.service()
                job = self.release(event, service, key="known-retry-" + str(partial))
                service.launch(self.vault, job["id"])
                service.join(10)
                initial = self.vault.outbound_job(self.owner, job["id"])
                self.assertEqual(initial["status"], "accepted" if partial else "failed")
                self.assertEqual(bool(initial["refused"]), partial)
                sink.mail_code, sink.rcpt_codes = 250, {}
                retry = self.vault.outbound_control(self.owner, job["id"], "retry")
                self.assertEqual(retry["id"] != job["id"], partial)
                service.launch(self.vault, retry["id"])
                service.join(10)
                result = self.vault.outbound_job(self.owner, retry["id"])
                self.assertEqual(result["status"], "accepted", result)
                self.assertEqual(result["accepted"], ["blind@example.test"] if partial else ["allowed@example.test", "blind@example.test"])
                if partial:
                    self.assertEqual(split_mime(sink.messages[0])[1], split_mime(sink.messages[1])[1])
                self.assertFalse(any("denied@elsewhere.test" in argument for command, argument in sink.commands if command == "RCPT"))

    def test_queued_manual_survives_cold_reopen_and_unknown_outcome_does_not_replay(self):
        with SMTPSink() as sink:
            self.configure(sink)
            self.policy()
            event = self.capture()
            service = self.service()
            job = self.release(event, service)
            self.vault.stop_search_index()
            self.vault.close()
            self.vault.open("public-disposable-relay-vault-password")
            restarted = self.service()
            restarted.tick(self.vault)
            restarted.join(10)
            self.assertEqual(self.vault.outbound_job(self.owner, job["id"])["status"], "accepted")
            self.assertEqual(len(sink.messages), 1)
            sink.disconnect = "after_data"
            uncertain = self.release(event, restarted, key="unknown-before-restart")
            restarted.launch(self.vault, uncertain["id"])
            restarted.join(10)
            self.assertEqual(self.vault.outbound_job(self.owner, uncertain["id"])["status"], "delivery_unknown")
            self.vault.stop_search_index()
            self.vault.close()
            self.vault.open("public-disposable-relay-vault-password")
            restarted.tick(self.vault)
            restarted.join(10)
            self.assertEqual(len(sink.messages), 2)
            self.assertEqual(self.vault.outbound_job(self.owner, uncertain["id"])["status"], "delivery_unknown")

    def test_delegated_read_revocation_sender_narrowing_and_source_purge_cancel_before_smtp(self):
        for change in ("read", "sender", "purge"):
            with self.subTest(change=change), SMTPSink() as sink:
                self.configure(sink)
                self.policy()
                event = self.capture()
                key_id, _ = self.vault.add_api_key({"name": "Scoped relay " + change, "permissions": "read,send",
                                                   "account_ids": str(self.account)})
                initiator = {"type": "agent", "id": "agent_" + str(key_id)}
                live = validate_principal(self.vault, initiator)
                initiator["fingerprint"] = live["fingerprint"]
                ctx = WorkspaceContext(self.vault, live["account_ids"], initiator, live["permissions"], live.get("sender_ids"))
                service = self.service()
                job = self.vault.relay_release(ctx, self.account, event["id"], {
                    "policy_revision": self.vault.relay_policy(self.account)["revision"], "idempotency_key": "revoke-" + change}, service.live)
                if change == "purge":
                    self.vault.capture_cleanup(self.account)
                else:
                    data = self.vault._keyring.load()
                    slot = next(slot for slot in data["key_slots"] if slot["id"] == key_id)
                    slot["permissions" if change == "read" else "sender_ids"] = "send" if change == "read" else f"{self.account}:other"
                    self.vault._keyring.save(data)
                service.launch(self.vault, job["id"])
                service.join(10)
                row = self.vault._get_conn().execute("SELECT status FROM outbound_jobs WHERE id=?", (job["id"],)).fetchone()
                self.assertEqual(row[0], "cancelled")
                self.assertEqual(sink.messages, [])

    def test_automatic_distinct_arrivals_are_atomic_queued_idempotent_and_use_same_partial_policy(self):
        with SMTPSink() as sink:
            self.configure(sink)
            self.policy(automatic=True, mode="original", allowed_recipients=["*@example.test"])
            first, second = self.capture(), self.capture()
            a, b = [self.vault.capture_relay_result(event["id"]) for event in (first, second)]
            self.assertEqual((a["status"], b["status"]), ("queued", "queued"))
            self.assertNotEqual(a["job_id"], b["job_id"])
            self.assertEqual(sink.messages, [])  # Acceptance never starts SMTP inline.
            with self.vault._capture_transaction() as conn:
                self.vault._relay_capture(conn, first | {"account_id": self.account}, self.raw())
            self.assertEqual(self.vault.capture_relay_result(first["id"])["job_id"], a["job_id"])
            self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0], 2)
            service = self.service()
            service.tick(self.vault)
            service.join(10)
            self.assertEqual(len(sink.messages), 2)
            for event in (first, second):
                result = self.vault.capture_relay_result(event["id"])
                self.assertEqual(result["status"], "accepted")
                self.assertEqual(result["accepted"], ["allowed@example.test", "blind@example.test"])
                self.assertEqual(result["skipped_recipients"], ["denied@elsewhere.test"])
                self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), self.raw())

    def test_auto_default_off_no_backfill_and_disable_immediately_cancels_queued(self):
        with SMTPSink() as sink:
            self.configure(sink)
            historical = self.capture()
            self.policy(automatic=True)
            self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0], 0)
            new = self.capture()
            queued = self.vault.capture_relay_result(new["id"])
            self.assertEqual(queued["status"], "queued")
            self.policy(automatic=False)
            cancelled = self.vault.capture_relay_result(new["id"])
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertEqual(cancelled["error_code"], "relay_policy_changed")
            held = self.capture()
            self.assertIsNone(self.vault.capture_relay_result(held["id"])["job_id"])
            self.policy(automatic=True)
            with self.vault._capture_transaction() as conn:
                self.vault._relay_capture(conn, historical | {"account_id": self.account}, self.raw())
                self.vault._relay_capture(conn, held | {"account_id": self.account}, self.raw())
            service = self.service()
            service.tick(self.vault)
            service.join(10)
            self.assertEqual(sink.messages, [])
            self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0], 1)

    def test_auto_outbox_pressure_partial_enqueue_failure_loop_and_mime_preserve_capture(self):
        self.policy(automatic=True)
        cases = [(patch.object(self.vault, "_outbound_capacity", side_effect=ValueError("Outbox limit reached.")), None, "outbox_full"),
                 (patch.object(self.vault, "_outbound_audit", side_effect=RuntimeError("injected audit failure")), None, "relay_enqueue_failed"),
                 (patch("ogygia.relay.MAX_MIME_BYTES", 100), None, "message_too_large")]
        for context, raw, reason in cases:
            with self.subTest(reason=reason), context:
                event = self.capture(raw)
            result = self.vault.capture_relay_result(event["id"])
            self.assertEqual((result["status"], result["reason"]), ("suppressed", reason))
            self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), self.raw())
        loop_raw = self.raw(b"X-Ogygia-Relay: already-relayed\r\n")
        loop = self.capture(loop_raw)
        self.assertEqual(self.vault.capture_relay_result(loop["id"])["reason"], "relay_loop")
        self.assertEqual(self.vault.get_original_mime_scoped(loop["email_id"]), loop_raw)
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0], 0)
        self.assertEqual(len(self.vault.capture_query(self.account)), 4)

    def test_automatic_policy_disable_before_data_aborts_but_submitting_receipt_is_retained(self):
        from tests.test_outbound_storage import PausedRecipientSink

        with PausedRecipientSink() as sink:
            self.configure(sink)
            self.policy(automatic=True)
            event = self.capture()
            job = self.vault.capture_relay_result(event["id"])
            service = self.service()
            service.launch(self.vault, job["job_id"])
            self.assertTrue(sink.recipient_reached.wait(5))
            self.policy(automatic=False)
            sink.release_recipient.set()
            service.join(10)
            self.assertEqual(self.vault.capture_relay_result(event["id"])["status"], "cancelled")
            self.assertEqual(sink.messages, [])
        with SMTPSink() as sink:
            self.configure(sink)
            self.policy(automatic=True)
            event = self.capture()
            service = self.service(after_smtp=lambda outcome: self.policy(automatic=False))
            service.tick(self.vault)
            service.join(10)
            self.assertEqual(self.vault.capture_relay_result(event["id"])["status"], "accepted")
            self.assertEqual(len(sink.messages), 1)

    def test_restore_disables_automatic_authorization_and_pauses_jobs_without_losing_source(self):
        from ogygia.vault_transfer import _pause_restored_work

        with SMTPSink() as sink:
            self.configure(sink)
            policy_before = self.policy(automatic=True)
            first, second = self.capture(), self.capture()
            queued = self.vault.capture_relay_result(first["id"])["job_id"]
            uncertain = self.vault.capture_relay_result(second["id"])["job_id"]
            with self.vault.outbound_transaction() as conn:
                conn.execute("UPDATE outbound_jobs SET status='submitting',lease_owner='fixture',lease_until=9999999999 WHERE id=?", (uncertain,))
            _pause_restored_work(self.vault)
            policy_after = self.vault.relay_policy(self.account)
            self.assertFalse(policy_after["enabled"])
            self.assertFalse(policy_after["automatic"])
            self.assertIsNone(policy_after["authorizer"])
            self.assertEqual(policy_after["revision"], policy_before["revision"] + 1)
            self.assertFalse(self.vault.capture_get(self.account)["enabled"])
            self.assertEqual(self.vault.outbound_job(self.owner, queued)["status"], "awaiting_unlock")
            self.assertEqual(self.vault.outbound_job(self.owner, uncertain)["status"], "delivery_unknown")
            self.assertEqual(self.vault.get_original_mime_scoped(first["email_id"]), self.raw())
            service = self.service()
            service.tick(self.vault)
            service.join(10)
            self.assertEqual(sink.messages, [])
            with self.assertRaises(PermissionError):
                self.vault.outbound_control(self.owner, queued, "resume")

    def test_source_disable_then_reenable_cannot_resurrect_old_queued_automatic_or_manual(self):
        with SMTPSink() as sink:
            self.configure(sink)
            self.policy(automatic=True)
            event = self.capture()
            automatic = self.vault.capture_relay_result(event["id"])["job_id"]
            service = self.service()
            manual = self.release(event, service)
            self.vault.capture_update(self.account, {"enabled": False})
            self.vault.capture_update(self.account, {"enabled": True})
            service.tick(self.vault)
            service.join(10)
            self.assertEqual(self.vault.outbound_job(self.owner, automatic)["status"], "cancelled")
            self.assertEqual(self.vault.outbound_job(self.owner, manual["id"])["status"], "cancelled")
            self.assertEqual(sink.messages, [])

    def test_auto_no_allowed_targets_retains_exact_suppression_reason_and_skipped_envelope(self):
        self.policy(automatic=True, mode="original", allowed_recipients=["*@none.test"])
        event = self.capture()
        result = self.vault.capture_relay_result(event["id"])
        self.assertEqual(result["reason"], "no_allowed_recipients")
        self.assertEqual(result["skipped_recipients"], ["allowed@example.test", "denied@elsewhere.test", "blind@example.test"])
        self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), self.raw())

    def test_capture_explicit_mode_keeps_nested_savepoint_and_restores_mode_after_outer_rollback(self):
        conn = self.vault._get_conn()
        original_mode = conn.isolation_level
        conn.execute("CREATE TABLE relay_transaction_canary(value TEXT)")
        conn.commit()
        with self.assertRaisesRegex(RuntimeError, "outer rollback canary"):
            with self.vault._capture_transaction() as transaction:
                self.assertIsNone(transaction.isolation_level)
                transaction.execute("INSERT INTO relay_transaction_canary VALUES('outer')")
                transaction.execute("SAVEPOINT relay_driver_canary")
                transaction.execute("INSERT INTO relay_transaction_canary VALUES('inner')")
                transaction.execute("RELEASE relay_driver_canary")
                raise RuntimeError("outer rollback canary")
        self.assertEqual(conn.execute("SELECT value FROM relay_transaction_canary").fetchall(), [])
        self.assertEqual(conn.isolation_level, original_mode)
        self.assertFalse(conn.in_transaction)
        with self.vault._capture_transaction() as transaction:
            transaction.execute("INSERT INTO relay_transaction_canary VALUES('committed')")
        self.assertEqual(conn.isolation_level, original_mode)
        self.assertEqual(conn.execute("SELECT value FROM relay_transaction_canary").fetchall(), [("committed",)])

    def test_capture_refuses_pending_caller_transaction_without_committing_it_or_changing_mode(self):
        conn = self.vault._get_conn()
        conn.execute("CREATE TABLE relay_pending_canary(value TEXT)")
        conn.commit()
        original_mode = conn.isolation_level
        conn.execute("INSERT INTO relay_pending_canary VALUES('must remain uncommitted')")
        self.assertTrue(conn.in_transaction)
        with self.assertRaisesRegex(RuntimeError, "existing transaction"):
            with self.vault._capture_transaction():
                self.fail("Capture must not enter a caller-owned transaction.")
        self.assertTrue(conn.in_transaction)
        self.assertEqual(conn.isolation_level, original_mode)
        conn.rollback()
        self.assertEqual(conn.execute("SELECT value FROM relay_pending_canary").fetchall(), [])

    def test_failure_after_successful_relay_enqueue_rolls_back_capture_job_raw_and_audit_together(self):
        self.policy(automatic=True)
        conn = self.vault._get_conn()
        tables = ("emails", "attachments", "email_original_mime", "capture_events", "capture_recipients",
                  "capture_relay", "outbound_jobs", "outbound_audit")
        before = {table: conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in tables}
        original_hook = self.vault._relay_capture
        original_mode = conn.isolation_level

        def fail_after_relay(*args, **kwargs):
            original_hook(*args, **kwargs)
            raise RuntimeError("injected failure after successful relay enqueue")

        with patch.object(self.vault, "_relay_capture", side_effect=fail_after_relay):
            with self.assertRaisesRegex(RuntimeError, "after successful relay enqueue"):
                self.capture()
        self.assertEqual({table: conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in tables}, before)
        self.assertEqual(conn.isolation_level, original_mode)
        self.assertFalse(conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
