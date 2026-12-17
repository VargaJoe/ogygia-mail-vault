"""SQLCipher and real socket service proofs; all recipients are disposable .test addresses."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from ogygia.key_admin import GrantRequest, change_managed, create_managed, revoke_managed, validate_principal
from ogygia.outbound_service import OutboundService
from ogygia.outbound_store import OutboundConflict
from ogygia.permissions import PERMISSIONS
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.vault_runtime import VaultMaintenanceBusy, vault_runtime
from ogygia.workspace_api import WorkspaceContext
from tests.outbound_fixtures import IMAPSink, SMTPSink


class PausedRecipientSink(SMTPSink):
    """Hold a real RCPT acknowledgement so the worker has not reached DATA."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.recipient_reached = threading.Event()
        self.release_recipient = threading.Event()

    def send(self, connection, data):
        if "recipient-diagnostic" in (data.decode("ascii") if isinstance(data, bytes) else data):
            self.recipient_reached.set()
            if not self.release_recipient.wait(8):
                raise TimeoutError("Test did not release the paused RCPT acknowledgement.")
        super().send(connection, data)

    def __exit__(self, *args):
        self.release_recipient.set()
        super().__exit__(*args)


class PausedSearchSink(IMAPSink):
    """Pause the real Message-ID search reply before the APPEND authority check."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.search_reached = threading.Event()
        self.release_search = threading.Event()

    def send(self, connection, data):
        text = data.decode("ascii") if isinstance(data, bytes) else data
        if text.startswith("* SEARCH "):
            self.search_reached.set()
            if not self.release_search.wait(8):
                raise TimeoutError("Test did not release the paused IMAP SEARCH acknowledgement.")
        super().send(connection, data)

    def __exit__(self, *args):
        self.release_search.set()
        super().__exit__(*args)


@unittest.skipUnless(_HAS_SQLCIPHER, "These integration proofs require actual SQLCipher.")
class OutboundStorageTests(unittest.TestCase):
    PASSWORD = "public-disposable-outbound-vault-password"

    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="ogygia-outbound-storage-", dir=build)
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "outbound.cbox"
        self.vault = OgygiaStorage(self.path)
        self.vault.open(self.PASSWORD)
        self.addCleanup(self.vault.close)
        # The indexer owns a separate handle that close() intentionally leaves
        # running. Finish it before deleting the disposable vault on Windows.
        self.addCleanup(self.vault.stop_search_index)
        self.services = []
        self.addCleanup(self.close_services)
        self.owner = WorkspaceContext(self.vault, None, {"type": "owner", "id": "owner-session-one"}, set(PERMISSIONS))
        self.account = self.vault.add_account({"name": "Disposable allowed", "imap_host": "imap.example.test",
            "imap_user": "sender@example.test", "imap_pass": "public-disposable-imap-password"})
        self.foreign = self.vault.add_account({"name": "Disposable foreign", "imap_host": "imap.example.test",
            "imap_user": "foreign@example.test"})
        self.configure()
        self.configure(account_id=self.foreign)

    def close_services(self):
        for service in self.services:
            service.join(timeout=10)
            service.shutdown()

    def service(self, **kwargs):
        service = OutboundService(**kwargs)
        self.services.append(service)
        return service

    def configure(self, sink=None, *, account_id=None, imap=None, **overrides):
        aid = self.account if account_id is None else account_id
        settings = {"host": "127.0.0.1", "port": 2525, "tls": "loopback", "auth": "none", "timeout": 5,
            "identities": [{"id": "primary", "address": "sender@example.test", "name": "Disposable Sender", "signature": "Fixture signature"},
                           {"id": "other", "address": "alternate@example.test", "name": "Alternate", "signature": ""}],
            "sent_enabled": False, "sent_folder": "Sent", "sent_tls": "loopback"}
        if sink is not None:
            settings.update(sink.settings(timeout=5))
        if imap is not None:
            self.vault.update_account(aid, imap.account())
            settings.update(imap.settings(timeout=5))
        settings.update(overrides)
        self.vault.outbound_save_settings(aid, settings)
        return settings

    def message(self, **overrides):
        return {"account_id": self.account, "sender_id": "primary", "to": ["recipient@example.test"], "cc": [], "bcc": [],
            "subject": "Disposable outbound", "body": "Private draft body fixture", "html_body": "", "mode": "new",
            "origin_email_id": None, "in_reply_to": "", "references": [], "attachments": [], **overrides}

    @staticmethod
    def attachment(value=b"private-attachment-fixture", name="fixture.txt"):
        return {"filename": name, "content_type": "text/plain", "data_base64": base64.b64encode(value).decode("ascii")}

    def context(self, key_id):
        identity = "agent_" + hashlib.sha256(str(self.path.resolve()).encode()).hexdigest()[:24] + "_" + str(key_id)
        initiator = {"type": "agent", "id": identity}
        live = validate_principal(self.vault, initiator)
        self.assertIsNotNone(live)
        initiator["fingerprint"] = live["fingerprint"]
        return WorkspaceContext(self.vault, live["account_ids"], initiator, live["permissions"], live["sender_ids"])

    def issue(self, *, caller=None, permissions=("draft", "send"), account_ids=None, sender_ids=None):
        created = create_managed(caller or self.owner, GrantRequest(name="Disposable integration key", permissions=list(permissions),
            account_ids=list(account_ids) if account_ids is not None else [self.account],
            sender_ids=list(sender_ids) if sender_ids is not None else [f"{self.account}:primary"]))
        return created["id"], self.context(created["id"])

    def enqueue(self, service, ctx=None, *, key="disposable-idempotency", message=None, draft=None):
        request = {"idempotency_key": key}
        if draft is not None:
            request.update(draft_id=draft["id"], revision=draft["revision"])
        else:
            request["message"] = message or self.message()
        return self.vault.outbound_enqueue(ctx or self.owner, request, service.live)

    def job(self, identity, ctx=None):
        return self.vault.outbound_job(ctx or self.owner, identity)

    def snapshot(self, identity):
        payload, mime = self.vault._get_conn().execute("SELECT payload,mime FROM outbound_jobs WHERE id=?", (identity,)).fetchone()
        return json.loads(payload), bytes(mime)

    def expire(self, identity):
        with self.vault.outbound_transaction() as conn:
            conn.execute("UPDATE outbound_jobs SET lease_until=0 WHERE id=?", (identity,))

    @staticmethod
    def commands(sink, verb):
        return [argument for command, argument in sink.commands if command == verb]

    def test_ciphertext_database_and_wal_keep_drafts_blobs_smtp_secrets_and_snapshots_private(self):
        markers = [b"outbound-subject-private-marker-407", b"outbound-body-private-marker-911",
                   b"outbound-smtp-password-private-marker-138", b"outbound-blob-private-marker-219"]
        conn = self.vault._get_conn()
        self.assertTrue(conn.execute("PRAGMA cipher_version").fetchone()[0])
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.configure(password=markers[2].decode())
        draft = self.vault.outbound_save_draft(self.owner, self.message(subject=markers[0].decode(), body=markers[1].decode()))
        draft = self.vault.outbound_add_blob(self.owner, draft["id"], draft["revision"], self.attachment(markers[3]))
        submitted = self.enqueue(self.service(), draft=draft)
        database, wal = self.path.read_bytes(), Path(str(self.path) + "-wal").read_bytes()
        self.assertNotEqual(database[:16], b"SQLite format 3\x00")
        self.assertGreater(len(wal), 32, "The encrypted WAL was not exercised.")
        for marker in markers:
            self.assertNotIn(marker, database)
            self.assertNotIn(marker, wal)
        self.vault.close()
        reopened = OgygiaStorage(self.path)
        self.addCleanup(reopened.close)
        reopened.open(self.PASSWORD)
        ctx = WorkspaceContext(reopened, None, self.owner.initiator, set(PERMISSIONS))
        restored = reopened.outbound_draft(ctx, draft["id"])
        self.assertEqual(restored["body"], markers[1].decode())
        self.assertEqual(reopened.outbound_blob(ctx, draft["id"], restored["attachments"][0]["id"])["data"], markers[3])
        self.assertEqual(reopened.outbound_settings(self.account)["password"], markers[2].decode())
        self.assertEqual(reopened.outbound_job(ctx, submitted["id"])["subject"], markers[0].decode())

    def test_authorization_precedes_payload_and_blob_read_or_decode(self):
        _, own = self.issue()
        _, sibling = self.issue()
        draft = self.vault.outbound_save_draft(own, self.message())
        draft = self.vault.outbound_add_blob(own, draft["id"], draft["revision"], self.attachment())
        blob = draft["attachments"][0]["id"]
        denied = [self.owner, sibling,
            WorkspaceContext(self.vault, {self.foreign}, own.initiator, own.permissions, own.sender_ids),
            WorkspaceContext(self.vault, {self.account}, own.initiator, own.permissions, {f"{self.account}:other"})]
        conn = self.vault._get_conn()
        for ctx in denied:
            with self.subTest(principal=ctx.initiator["id"], accounts=ctx.allowed_account_ids, senders=ctx.sender_ids):
                statements = []
                conn.set_trace_callback(statements.append)
                try:
                    with self.assertRaises(PermissionError):
                        self.vault.outbound_draft(ctx, draft["id"])
                    with self.assertRaises(PermissionError):
                        self.vault.outbound_blob(ctx, draft["id"], blob)
                    with patch("ogygia.outbound_store.decode_attachment", side_effect=AssertionError("Forbidden bytes decoded")):
                        with self.assertRaises(PermissionError):
                            self.vault.outbound_add_blob(ctx, draft["id"], draft["revision"], self.attachment())
                finally:
                    conn.set_trace_callback(None)
                reads = "\n".join(statements).lower()
                self.assertNotIn("select payload", reads)
                self.assertNotIn("select data", reads)
                self.assertNotIn("select filename", reads)
                self.assertEqual(self.vault.outbound_drafts(ctx), [])

    def test_list_window_applies_account_and_sender_ceilings_before_limit(self):
        service = self.service()
        target_draft = self.vault.outbound_save_draft(self.owner, self.message())
        target_job = self.enqueue(service, key="older-visible-job")
        third = self.vault.add_account({"name": "Third disposable account", "imap_host": "imap.example.test",
                                        "imap_user": "third@example.test"})
        self.configure(account_id=third)
        for index in range(99):
            self.vault.outbound_save_draft(self.owner, self.message(sender_id="other", subject=f"Other sender {index}"))
        for aid in (self.foreign, third):
            for index in range(100):
                self.vault.outbound_save_draft(self.owner, self.message(account_id=aid, subject=f"Other account {index}"))
        for index in range(201):
            job = self.enqueue(service, key=f"newer-foreign-job-{index}", message=self.message(account_id=self.foreign))
            self.vault.outbound_control(self.owner, job["id"], "cancel")
        self.assertEqual(self.vault.outbound_draft(self.owner, target_draft["id"])["id"], target_draft["id"])
        self.assertEqual([job["id"] for job in self.vault.outbound_outbox(self.owner, self.account)], [target_job["id"]])
        self.assertIn(target_draft["id"], [draft["id"] for draft in self.vault.outbound_drafts(self.owner, self.account)])
        for account_scope, sender_scope in (({self.account}, {f"{self.account}:primary"}),
                                           (None, {f"{self.account}:primary"}),
                                           ({self.account}, None)):
            narrowed = WorkspaceContext(self.vault, account_scope, self.owner.initiator, self.owner.permissions, sender_scope)
            with self.subTest(accounts=account_scope, senders=sender_scope):
                drafts = self.vault.outbound_drafts(narrowed)
                self.assertIn(target_draft["id"], [draft["id"] for draft in drafts])
                self.assertTrue(all(draft["account_id"] == self.account for draft in drafts))
                self.assertEqual([job["id"] for job in self.vault.outbound_outbox(narrowed)], [target_job["id"]])
                if sender_scope is not None:
                    self.assertEqual([draft["id"] for draft in drafts], [target_draft["id"]])
        for account_scope, sender_scope in ((set(), None), (None, set()), (None, {"-"})):
            denied = WorkspaceContext(self.vault, account_scope, self.owner.initiator, self.owner.permissions, sender_scope)
            statements = []
            conn = self.vault._get_conn()
            conn.set_trace_callback(statements.append)
            try:
                self.assertEqual(self.vault.outbound_drafts(denied), [])
                self.assertEqual(self.vault.outbound_outbox(denied), [])
            finally:
                conn.set_trace_callback(None)
            self.assertNotIn("select payload", "\n".join(statements).lower())
        for aid in (self.foreign, third):
            self.configure(account_id=aid, identities=[])
        visible = self.vault.outbound_drafts(self.owner)
        self.assertIn(target_draft["id"], [draft["id"] for draft in visible])
        self.assertTrue(all(draft["account_id"] == self.account for draft in visible))

    def test_principal_isolation_owner_sessions_share_but_delegate_rotation_keeps_ownership(self):
        first_id, first = self.issue()
        _, sibling = self.issue()
        service = self.service()
        draft = self.vault.outbound_save_draft(first, self.message())
        submitted = self.enqueue(service, first, draft=draft)
        for other in [self.owner, sibling]:
            with self.subTest(other=other.initiator["id"]):
                self.assertEqual(self.vault.outbound_drafts(other), [])
                self.assertEqual(self.vault.outbound_outbox(other), [])
                for operation in [lambda: self.vault.outbound_draft(other, draft["id"]),
                                  lambda: self.vault.outbound_job(other, submitted["id"]),
                                  lambda: self.vault.outbound_control(other, submitted["id"], "cancel")]:
                    with self.assertRaises(PermissionError):
                        operation()
        revoke_managed(self.owner, first_id, rotate=True)
        replacement = self.context(first_id)
        self.assertEqual(replacement.initiator["id"], first.initiator["id"])
        self.assertNotEqual(replacement.initiator["fingerprint"], first.initiator["fingerprint"])
        self.assertEqual(self.vault.outbound_draft(replacement, draft["id"])["body"], draft["body"])
        with self.assertRaises(PermissionError):
            service.live(first, self.account, "primary")
        owner_draft = self.vault.outbound_save_draft(self.owner, self.message())
        second_owner = WorkspaceContext(self.vault, None, {"type": "owner", "id": "owner-session-two"}, set(PERMISSIONS))
        self.assertEqual(self.vault.outbound_draft(second_owner, owner_draft["id"])["id"], owner_draft["id"])

    def test_revocation_after_request_authorization_precedes_enqueue_draft_content_and_blob_access(self):
        key_id, authorized = self.issue()
        draft = self.vault.outbound_save_draft(authorized, self.message())
        draft = self.vault.outbound_add_blob(authorized, draft["id"], draft["revision"], self.attachment())
        revoke_managed(self.owner, key_id)
        statements = []
        conn = self.vault._get_conn()
        conn.set_trace_callback(statements.append)
        try:
            with self.assertRaises(PermissionError):
                self.enqueue(self.service(), authorized, draft=draft)
        finally:
            conn.set_trace_callback(None)
        reads = "\n".join(statements).lower()
        self.assertNotIn("select payload", reads, "Live authority must be checked before draft content.")
        self.assertNotIn("select filename,content_type,data", reads, "Live authority must be checked before blob bytes.")
        with patch("ogygia.outbound_store.decode_attachment", side_effect=AssertionError("Revoked inline bytes decoded")):
            with self.assertRaises(PermissionError):
                self.enqueue(self.service(), authorized, key="revoked-inline", message=self.message(attachments=[self.attachment()]))
        self.assertEqual(self.vault._get_conn().execute("SELECT count(*) FROM outbound_jobs").fetchone()[0], 0)

    def test_stale_revision_rejects_draft_update_attachment_changes_and_enqueue(self):
        draft = self.vault.outbound_save_draft(self.owner, self.message())
        changed = self.vault.outbound_add_blob(self.owner, draft["id"], draft["revision"], self.attachment())
        blob = changed["attachments"][0]["id"]
        operations = [lambda: self.vault.outbound_save_draft(self.owner, self.message(body="Stale overwrite"), draft["id"], draft["revision"]),
                      lambda: self.vault.outbound_add_blob(self.owner, draft["id"], draft["revision"], self.attachment(b"stale")),
                      lambda: self.vault.outbound_blob(self.owner, draft["id"], blob, remove_revision=draft["revision"]),
                      lambda: self.vault.outbound_delete_draft(self.owner, draft["id"], draft["revision"]),
                      lambda: self.enqueue(self.service(), draft=draft)]
        for operation in operations:
            with self.assertRaises(OutboundConflict) as failed:
                operation()
            self.assertEqual(failed.exception.revision, changed["revision"])
        self.assertEqual(self.vault.outbound_draft(self.owner, draft["id"])["revision"], changed["revision"])
        self.assertEqual(self.vault.outbound_blob(self.owner, draft["id"], blob)["data"], b"private-attachment-fixture")
        self.assertEqual(self.vault.outbound_outbox(self.owner), [])

    def test_concurrent_independent_handles_allow_only_one_revision_update(self):
        draft = self.vault.outbound_save_draft(self.owner, self.message())
        ready = threading.Barrier(2)
        def write(body):
            handle = OgygiaStorage(self.path)
            try:
                handle.open(self.PASSWORD)
                ctx = WorkspaceContext(handle, None, self.owner.initiator, set(PERMISSIONS))
                ready.wait(8)
                try:
                    saved = handle.outbound_save_draft(ctx, self.message(body=body), draft["id"], draft["revision"])
                    return "saved", saved["body"], saved["revision"]
                except OutboundConflict as exc:
                    return "conflict", body, exc.revision
            finally:
                handle.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, ["First concurrent body", "Second concurrent body"]))
        self.assertEqual(sorted(result[0] for result in results), ["conflict", "saved"])
        self.assertEqual({result[2] for result in results}, {2})
        winner = next(result[1] for result in results if result[0] == "saved")
        self.assertEqual(self.vault.outbound_draft(self.owner, draft["id"])["body"], winner)

    def test_draft_and_attachment_edits_cannot_mutate_enqueued_bytes(self):
        with SMTPSink() as sink:
            self.configure(sink)
            service = self.service()
            draft = self.vault.outbound_save_draft(self.owner, self.message(body="Original snapshot body"))
            draft = self.vault.outbound_add_blob(self.owner, draft["id"], draft["revision"], self.attachment(b"Original snapshot attachment"))
            submitted = self.enqueue(service, draft=draft)
            original_payload, original_mime = self.snapshot(submitted["id"])
            changed = self.vault.outbound_save_draft(self.owner, self.message(body="Edited draft body"), draft["id"], draft["revision"])
            self.vault.outbound_blob(self.owner, changed["id"], changed["attachments"][0]["id"], remove_revision=changed["revision"])
            changed = self.vault.outbound_draft(self.owner, changed["id"])
            self.vault.outbound_delete_draft(self.owner, changed["id"], changed["revision"])
            self.assertEqual(self.snapshot(submitted["id"]), (original_payload, original_mime))
            service.launch(self.vault, submitted["id"])
            service.join()
            self.assertEqual(self.job(submitted["id"])["status"], "accepted")
            self.assertEqual(sink.messages, [original_mime])
            parsed = BytesParser(policy=policy.default).parsebytes(sink.messages[0])
            self.assertEqual(parsed.get_body(preferencelist=("plain",)).get_content().strip(), "Original snapshot body")
            self.assertEqual([part.get_payload(decode=True) for part in parsed.iter_attachments()], [b"Original snapshot attachment"])

    def test_idempotency_replays_same_job_conflicts_on_changed_request_and_is_principal_bound(self):
        service = self.service()
        request = {"idempotency_key": "same-key", "message": self.message(attachments=[self.attachment()])}
        original = copy.deepcopy(request)
        first = self.vault.outbound_enqueue(self.owner, request, service.live)
        second = self.vault.outbound_enqueue(self.owner, request, service.live)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(request, original)
        altered = copy.deepcopy(request)
        altered["message"]["body"] = "Different request body"
        with self.assertRaises(OutboundConflict):
            self.vault.outbound_enqueue(self.owner, altered, service.live)
        _, delegate = self.issue(permissions=("send",))
        own_job = self.vault.outbound_enqueue(delegate, request, service.live)
        self.assertNotEqual(own_job["id"], first["id"])
        self.assertEqual(len(self.vault.outbound_outbox(self.owner)), 1)
        self.assertEqual(len(self.vault.outbound_outbox(delegate)), 1)
        saved = self.vault.outbound_save_draft(self.owner, self.message())
        with self.assertRaises(PermissionError):
            self.enqueue(service, WorkspaceContext(self.vault, None, self.owner.initiator, {"send"}), key="draft-without-grant", draft=saved)

    def test_competing_service_workers_use_durable_cas_for_one_smtp_transaction(self):
        with SMTPSink() as sink:
            self.configure(sink)
            first, second = self.service(), self.service()
            submitted = self.enqueue(first)
            ready = threading.Barrier(2)
            original_claim = OgygiaStorage.outbound_claim
            def competing_claim(handle, identity, worker):
                ready.wait(8)
                return original_claim(handle, identity, worker)
            with patch.object(OgygiaStorage, "outbound_claim", competing_claim):
                first.launch(self.vault, submitted["id"])
                second.launch(self.vault, submitted["id"])
                first.join()
                second.join()
            self.assertEqual(self.job(submitted["id"])["status"], "accepted")
            self.assertEqual(len(sink.messages), 1)
            self.assertEqual(len(self.commands(sink, "MAIL")), 1)
            self.assertEqual(len(self.commands(sink, "DATA")), 1)

    def test_cancel_during_rcpt_prevents_data_and_stays_cancelled(self):
        with PausedRecipientSink() as sink:
            self.configure(sink)
            service = self.service()
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            try:
                self.assertTrue(sink.recipient_reached.wait(8))
                self.assertEqual(self.job(submitted["id"])["status"], "preparing")
                cancelled = self.vault.outbound_control(self.owner, submitted["id"], "cancel")
                self.assertEqual(cancelled["status"], "cancelled")
            finally:
                sink.release_recipient.set()
                service.join()
            self.assertEqual(self.job(submitted["id"])["status"], "cancelled")
            self.assertEqual(self.commands(sink, "DATA"), [])
            self.assertEqual(sink.messages, [])

    def test_explicitly_launched_worker_finishes_with_independent_encrypted_handle_after_owner_lock(self):
        with PausedRecipientSink() as sink:
            self.configure(sink)
            service = self.service()
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            try:
                self.assertTrue(sink.recipient_reached.wait(8))
                self.vault.close()
            finally:
                sink.release_recipient.set()
                service.join()
            self.assertEqual(len(sink.messages), 1)
            reopened = OgygiaStorage(self.path)
            self.addCleanup(reopened.close)
            reopened.open(self.PASSWORD)
            owner = WorkspaceContext(reopened, None, self.owner.initiator, set(PERMISSIONS))
            self.assertEqual(reopened.outbound_job(owner, submitted["id"])["status"], "accepted")

    def test_rekey_maintenance_rejects_a_real_outbound_worker_lease_and_releases_after_completion(self):
        with PausedRecipientSink() as sink:
            self.configure(sink)
            service = self.service()
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            try:
                self.assertTrue(sink.recipient_reached.wait(8))
                with self.assertRaisesRegex(VaultMaintenanceBusy, "Finish active vault requests"), vault_runtime.maintenance(self.vault):
                    self.fail("Master-password maintenance entered while an outbound worker held a request lease.")
                self.assertEqual(self.job(submitted["id"])["status"], "preparing")
                self.assertEqual(self.commands(sink, "DATA"), [])
            finally:
                sink.release_recipient.set()
                service.join()
            self.assertEqual(self.job(submitted["id"])["status"], "accepted")
            self.assertEqual(len(sink.messages), 1)
            # The same guard used by rekey becomes available after the independent
            # worker handle has released its path lease.
            with vault_runtime.maintenance(self.vault):
                self.assertTrue(self.vault._get_conn().execute("PRAGMA cipher_version").fetchone()[0])

    def test_saturated_worker_capacity_keeps_durable_queue_and_next_tick_sends_once(self):
        with SMTPSink() as sink:
            self.configure(sink)
            service = self.service()
            submitted = self.enqueue(service)
            before = self.job(submitted["id"])
            # Fill only the bounded scheduler bookkeeping; delivery itself still
            # runs through SQLCipher and the real SMTP socket after capacity frees.
            occupied = [("disposable-capacity-fixture", str(index), False) for index in range(80)]
            with service._lock:
                self.assertEqual(service._active, {})
                service._active.update({target: None for target in occupied})
            try:
                self.assertFalse(service.launch(self.vault, submitted["id"]))
                self.assertEqual(service.tick(self.vault), 0)
                waiting = self.job(submitted["id"])
                self.assertEqual(waiting["status"], "queued")
                self.assertEqual(waiting["revision"], before["revision"])
                self.assertIsNone(waiting["error_code"])
                self.assertFalse(waiting["retryable"])
                self.assertEqual(sink.commands, [])
            finally:
                with service._lock:
                    for target in occupied:
                        service._active.pop(target, None)
            self.assertEqual(service.tick(self.vault), 1)
            service.join()
            self.assertEqual(service.tick(self.vault), 0)
            self.assertEqual(self.job(submitted["id"])["status"], "accepted")
            self.assertEqual(len(self.commands(sink, "DATA")), 1)
            self.assertEqual(len(sink.messages), 1)

    def test_live_authority_changes_at_rcpt_block_data_for_revoke_rotation_and_ancestor_ceilings(self):
        cases = ["revoke", "rotate", "ancestor_revoke", "ancestor_accounts", "ancestor_senders", "disabled_account", "removed_identity"]
        for action in cases:
            with self.subTest(action=action), PausedRecipientSink() as sink:
                self.vault.update_account(self.account, {"enabled": True})
                self.configure(sink)
                parent_id, parent = self.issue(permissions=("draft", "send", "manage_keys"), account_ids={self.account, self.foreign},
                    sender_ids={f"{self.account}:primary", f"{self.account}:other", f"{self.foreign}:primary"})
                child_id, child = self.issue(caller=parent)
                service = self.service()
                submitted = self.enqueue(service, child, key="live-" + action)
                service.launch(self.vault, submitted["id"])
                try:
                    self.assertTrue(sink.recipient_reached.wait(8), "The real SMTP worker never reached RCPT.")
                    self.assertEqual(self.job(submitted["id"], child)["status"], "preparing")
                    if action in {"revoke", "rotate"}:
                        revoke_managed(self.owner, child_id, rotate=action == "rotate")
                    elif action == "ancestor_revoke":
                        revoke_managed(self.owner, parent_id)
                    elif action.startswith("ancestor_"):
                        account_ids = [self.foreign] if action == "ancestor_accounts" else [self.account, self.foreign]
                        sender_ids = [f"{self.foreign}:primary"] if action == "ancestor_accounts" else [f"{self.account}:other", f"{self.foreign}:primary"]
                        change_managed(self.owner, parent_id, GrantRequest(name="Narrowed parent", permissions=["draft", "send", "manage_keys"],
                            account_ids=account_ids, sender_ids=sender_ids))
                    elif action == "disabled_account":
                        self.vault.update_account(self.account, {"enabled": False})
                    else:
                        settings = self.vault.outbound_settings(self.account)
                        settings["identities"] = [identity for identity in settings["identities"] if identity["id"] != "primary"]
                        self.vault.outbound_save_settings(self.account, settings)
                finally:
                    sink.release_recipient.set()
                    service.join()
                result = self.job(submitted["id"], child)
                self.assertEqual(result["status"], "cancelled")
                self.assertEqual(result["error_code"], "authority_or_settings_changed")
                self.assertFalse(result["retryable"])
                self.assertEqual(self.commands(sink, "DATA"), [])
                self.assertEqual(sink.messages, [])
                with self.assertRaises(OutboundConflict):
                    self.vault.outbound_control(child, submitted["id"], "retry")

    def test_restart_tick_honors_fresh_revoke_narrowing_disable_rotation_and_cancel(self):
        cases = ["revoke", "rotate", "accounts", "senders", "disabled_account", "cancel"]
        with SMTPSink() as sink:
            for action in cases:
                with self.subTest(action=action):
                    self.vault.update_account(self.account, {"enabled": True})
                    self.configure(sink)
                    key_id, ctx = self.issue(account_ids={self.account, self.foreign},
                        sender_ids={f"{self.account}:primary", f"{self.foreign}:primary"})
                    submitted = self.enqueue(self.service(), ctx, key="tick-authority-" + action)
                    if action in {"revoke", "rotate"}:
                        revoke_managed(self.owner, key_id, rotate=action == "rotate")
                    elif action in {"accounts", "senders"}:
                        change_managed(self.owner, key_id, GrantRequest(name="Narrowed before restart", permissions=["draft", "send"],
                            account_ids=[self.foreign] if action == "accounts" else [self.account, self.foreign],
                            sender_ids=[f"{self.foreign}:primary"]))
                    elif action == "disabled_account":
                        self.vault.update_account(self.account, {"enabled": False})
                    else:
                        self.vault.outbound_control(ctx, submitted["id"], "cancel")
                    restarted = self.service()
                    self.assertEqual(restarted.tick(self.vault), 0 if action == "cancel" else 1)
                    restarted.join()
                    self.assertEqual(self.job(submitted["id"], ctx)["status"], "cancelled")
            self.assertEqual(sink.commands, [])
            self.assertEqual(sink.messages, [])

    def test_lost_final_acknowledgement_is_unknown_and_never_automatically_retried(self):
        with SMTPSink(disconnect="after_data") as sink:
            self.configure(sink)
            service = self.service()
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            service.join()
            result = self.job(submitted["id"])
            self.assertEqual(result["status"], "delivery_unknown")
            self.assertFalse(result["retryable"])
            self.assertEqual(len(sink.messages), 1, "The sink must retain the message while losing the acknowledgement.")
            before = list(sink.commands)
            service.launch(self.vault, submitted["id"])
            service.join()
            self.assertEqual(self.service().tick(self.vault), 0)
            with self.assertRaises(OutboundConflict):
                self.vault.outbound_control(self.owner, submitted["id"], "retry")
            with self.assertRaises(OutboundConflict):
                self.vault.outbound_control(self.owner, submitted["id"], "resolve", {"decision": "retry"})
            self.assertEqual(sink.commands, before)
            self.assertEqual(len(self.vault.outbound_outbox(self.owner)), 1)

    def test_crash_after_real_smtp_acceptance_recovers_submitting_as_unknown_without_replay(self):
        with SMTPSink() as sink:
            self.configure(sink)
            def interrupted(outcome):
                self.assertEqual(outcome["status"], "accepted")
                raise SystemExit("Injected process loss before durable SMTP outcome.")
            service = self.service(after_smtp=interrupted)
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            service.join()
            self.assertEqual(len(sink.messages), 1)
            self.assertEqual(self.job(submitted["id"])["status"], "submitting")
            self.expire(submitted["id"])
            restarted = self.service()
            restarted.recover(self.vault)
            recovered = self.job(submitted["id"])
            self.assertEqual(recovered["status"], "delivery_unknown")
            self.assertFalse(recovered["retryable"])
            self.assertEqual(restarted.tick(self.vault), 0)
            restarted.join()
            self.assertEqual(len(self.commands(sink, "DATA")), 1)
            self.assertEqual(len(sink.messages), 1)

    def test_restart_tick_recovers_only_definitely_unsent_and_keeps_held_jobs_explicit(self):
        with SMTPSink() as sink:
            self.configure(sink)
            service = self.service()
            uncertain = self.enqueue(service, key="expired-submitting")
            paused = self.enqueue(service, key="expired-preparing")
            queued = self.enqueue(service, key="previous-process-queue")
            held = self.enqueue(service, key="restore-held-job")
            failed = self.enqueue(service, key="explicit-safe-retry-only")
            with self.vault.outbound_transaction() as conn:
                conn.execute("UPDATE outbound_jobs SET status='awaiting_unlock' WHERE id=?", (held["id"],))
                conn.execute("UPDATE outbound_jobs SET status='failed',result=? WHERE id=?", (json.dumps({"retryable": True}), failed["id"]))
            self.assertTrue(self.vault.outbound_claim(uncertain["id"], "dead-submitting-worker"))
            self.assertTrue(self.vault.outbound_transition(uncertain["id"], "dead-submitting-worker", "submitting", {"accepted": ["recipient@example.test"]}))
            self.assertTrue(self.vault.outbound_claim(paused["id"], "dead-pre-data-worker"))
            self.expire(uncertain["id"])
            self.expire(paused["id"])
            # Reopen the SQLCipher file as a new process would. Authorization for
            # already queued bytes survives, while held restore work stays held.
            self.vault.close()
            self.vault.open(self.PASSWORD)
            restarted = self.service()
            restarted.recover(self.vault)
            self.assertEqual(self.job(uncertain["id"])["status"], "delivery_unknown")
            for job in [paused, queued]:
                self.assertEqual(self.job(job["id"])["status"], "queued")
            self.assertEqual(restarted.tick(self.vault), 2)
            restarted.join()
            with self.assertRaises(OutboundConflict):
                self.vault.outbound_control(self.owner, uncertain["id"], "resume")
            for job in [paused, queued]:
                self.assertEqual(self.job(job["id"])["status"], "accepted")
            self.assertEqual(len(sink.messages), 2)
            self.assertEqual(restarted.tick(self.vault), 0)
            self.assertEqual(self.job(held["id"])["status"], "awaiting_unlock")
            self.assertEqual(self.job(failed["id"])["status"], "failed")
            self.vault.outbound_control(self.owner, held["id"], "resume")
            self.assertEqual(restarted.tick(self.vault), 1)
            restarted.join()
            self.assertEqual(self.job(held["id"])["status"], "accepted")
            self.assertEqual(len(sink.messages), 3)

    def test_partial_acceptance_explicit_retry_targets_only_refused_recipients_once(self):
        accepted, refused = "accepted@example.test", "refused@example.test"
        with SMTPSink(rcpt_codes={refused: 550}) as sink:
            self.configure(sink)
            service = self.service()
            original = self.enqueue(service, message=self.message(to=[accepted, refused]))
            service.launch(self.vault, original["id"])
            service.join()
            result = self.job(original["id"])
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(result["accepted"], [accepted])
            self.assertEqual(result["refused"], {refused: 550})
            with self.assertRaises(ValueError):
                self.vault.outbound_control(self.owner, original["id"], "retry", {"recipients": [accepted]})
            retry = self.vault.outbound_control(self.owner, original["id"], "retry")
            with self.assertRaises(OutboundConflict):
                self.vault.outbound_control(self.owner, original["id"], "retry")
            payload, mime = self.snapshot(retry["id"])
            self.assertEqual(payload["envelope"], [refused])
            self.assertEqual(mime, self.snapshot(original["id"])[1])
            sink.rcpt_codes[refused] = 250
            previous = len(self.commands(sink, "RCPT"))
            service.launch(self.vault, retry["id"])
            service.join()
            self.assertEqual(self.job(retry["id"])["accepted"], [refused])
            self.assertEqual(self.commands(sink, "RCPT")[previous:], [f"TO:<{refused}>"])
            self.assertEqual(len(sink.messages), 2)

    def test_failed_and_uncertain_sent_filing_retry_without_any_new_smtp_transaction(self):
        for failure in ["refused_append", "lost_append_ack"]:
            with self.subTest(failure=failure), SMTPSink() as smtp, IMAPSink(
                    append_ok=failure != "refused_append", disconnect_after_append=failure == "lost_append_ack") as imap:
                self.configure(smtp, imap=imap)
                service = self.service()
                submitted = self.enqueue(service, key="filing-" + failure)
                service.launch(self.vault, submitted["id"])
                service.join()
                first = self.job(submitted["id"])
                self.assertEqual(first["status"], "accepted")
                self.assertIn(first["filing_status"], {"failed", "filing_unknown"})
                self.assertEqual(len(smtp.messages), 1)
                smtp_commands = list(smtp.commands)
                imap.append_ok = True
                service.launch(self.vault, submitted["id"], filing_only=True)
                service.join()
                self.assertEqual(self.job(submitted["id"])["filing_status"], "filed")
                self.assertEqual(smtp.commands, smtp_commands)
                self.assertEqual(len(imap.messages), 1)
                self.assertEqual(len(self.commands(imap, "APPEND")), 2 if failure == "refused_append" else 1)
                self.assertEqual(self.vault._get_conn().execute("SELECT count(*) FROM emails WHERE account_id=? AND uid=?",
                    (self.account, "outbound:" + submitted["id"])).fetchone()[0], 1)

    def test_current_rotated_key_explicitly_reauthorizes_safe_retry_and_sent_filing(self):
        accepted, refused = "accepted@example.test", "refused@example.test"
        for kind in ["failed_safe", "partial"]:
            options = {"mail_code": 450} if kind == "failed_safe" else {"rcpt_codes": {refused: 550}}
            with self.subTest(kind=kind), SMTPSink(**options) as smtp, IMAPSink(append_ok=False) as imap:
                self.configure(smtp, imap=imap)
                key_id, original_ctx = self.issue()
                service = self.service()
                message = self.message(to=[accepted, refused]) if kind == "partial" else self.message(to=[refused])
                original = self.enqueue(service, original_ctx, key="rotated-original-" + kind, message=message)
                untouched = self.enqueue(service, original_ctx, key="rotated-untouched-" + kind)
                original_snapshot = self.snapshot(original["id"])
                service.launch(self.vault, original["id"])
                service.join()
                first = self.job(original["id"], original_ctx)
                self.assertEqual(first["status"], "failed" if kind == "failed_safe" else "accepted")
                if kind == "failed_safe":
                    self.assertTrue(first["retryable"])
                    self.assertEqual(smtp.messages, [])
                else:
                    self.assertEqual(first["accepted"], [accepted])
                    self.assertEqual(first["refused"], {refused: 550})

                revoke_managed(self.owner, key_id, rotate=True)
                current_ctx = self.context(key_id)
                self.assertNotEqual(current_ctx.initiator["fingerprint"], original_ctx.initiator["fingerprint"])
                # Rotation alone cannot silently authorize a previously queued job.
                previous_smtp = list(smtp.commands)
                service.launch(self.vault, untouched["id"])
                service.join()
                self.assertEqual(self.job(untouched["id"], current_ctx)["status"], "cancelled")
                self.assertEqual(smtp.commands, previous_smtp)

                retry = self.vault.outbound_control(current_ctx, original["id"], "retry")
                self.assertEqual(retry["status"], "queued")
                smtp.mail_code = 250
                smtp.rcpt_codes[refused] = 250
                previous_rcpt = len(self.commands(smtp, "RCPT"))
                previous_messages = len(smtp.messages)
                service.launch(self.vault, retry["id"])
                service.join()
                delivered = self.job(retry["id"], current_ctx)
                self.assertEqual(delivered["status"], "accepted")
                self.assertEqual(delivered["accepted"], [refused])
                self.assertEqual(delivered["filing_status"], "failed")
                self.assertEqual(self.commands(smtp, "RCPT")[previous_rcpt:], [f"TO:<{refused}>"])
                self.assertEqual(len(smtp.messages), previous_messages + 1)
                self.assertEqual(self.snapshot(original["id"]), original_snapshot)
                self.assertEqual(self.snapshot(retry["id"])[1], original_snapshot[1])

                revoke_managed(self.owner, key_id, rotate=True)
                filing_ctx = self.context(key_id)
                previous_smtp = list(smtp.commands)
                previous_imap = list(imap.commands)
                service.launch(self.vault, retry["id"], filing_only=True)
                service.join()
                self.assertEqual(self.job(retry["id"], filing_ctx)["filing_error"], "authority_changed")
                self.assertEqual(imap.commands, previous_imap)
                self.assertEqual(smtp.commands, previous_smtp)
                imap.append_ok = True
                self.vault.outbound_authorize_filing(filing_ctx, retry["id"])
                service.launch(self.vault, retry["id"], filing_only=True)
                service.join()
                filed = self.job(retry["id"], filing_ctx)
                self.assertEqual(filed["filing_status"], "filed")
                self.assertNotIn("authorization", filed)
                self.assertEqual(smtp.commands, previous_smtp)
                self.assertEqual(len(imap.messages), 1)
                self.assertEqual(self.vault._get_conn().execute("SELECT count(*) FROM emails WHERE account_id=? AND uid=?",
                    (self.account, "outbound:" + retry["id"])).fetchone()[0], 1)

    def test_frozen_sender_address_mutation_at_rcpt_cancels_before_data(self):
        with PausedRecipientSink() as sink:
            self.configure(sink)
            service = self.service()
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            try:
                self.assertTrue(sink.recipient_reached.wait(8))
                settings = self.vault.outbound_settings(self.account)
                settings["identities"][0]["address"] = "replacement-sender@example.test"
                self.vault.outbound_save_settings(self.account, settings)
            finally:
                sink.release_recipient.set()
                service.join()
            self.assertEqual(self.commands(sink, "MAIL"), ["FROM:<sender@example.test>"])
            self.assertEqual(self.commands(sink, "DATA"), [])
            self.assertEqual(sink.messages, [])
            self.assertEqual(self.job(submitted["id"])["status"], "cancelled")

    def test_frozen_smtp_target_mutation_at_rcpt_cancels_instead_of_using_either_target(self):
        with PausedRecipientSink() as original, SMTPSink() as replacement:
            self.configure(original)
            service = self.service()
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            try:
                self.assertTrue(original.recipient_reached.wait(8))
                settings = self.vault.outbound_settings(self.account)
                settings["port"] = replacement.port
                self.vault.outbound_save_settings(self.account, settings)
            finally:
                original.release_recipient.set()
                service.join()
            self.assertEqual(self.commands(original, "DATA"), [])
            self.assertEqual(original.messages, [])
            self.assertEqual(replacement.commands, [])
            self.assertEqual(replacement.messages, [])
            self.assertEqual(self.job(submitted["id"])["status"], "cancelled")

    def test_sent_settings_withdrawal_folder_or_target_mutation_at_search_prevents_append(self):
        for mutation in ["withdraw", "folder", "imap_target"]:
            with self.subTest(mutation=mutation), SMTPSink() as smtp, PausedSearchSink() as original, IMAPSink() as replacement:
                self.configure(smtp, imap=original)
                service = self.service()
                submitted = self.enqueue(service, key="sent-search-" + mutation)
                service.launch(self.vault, submitted["id"])
                try:
                    self.assertTrue(original.search_reached.wait(8), "Real Sent filing never reached Message-ID SEARCH.")
                    self.assertEqual(self.job(submitted["id"])["status"], "accepted")
                    if mutation == "imap_target":
                        self.vault.update_account(self.account, {"imap_port": replacement.port})
                    else:
                        settings = self.vault.outbound_settings(self.account)
                        settings["sent_enabled" if mutation == "withdraw" else "sent_folder"] = False if mutation == "withdraw" else "Changed Sent Destination"
                        self.vault.outbound_save_settings(self.account, settings)
                finally:
                    original.release_search.set()
                    service.join()
                self.assertEqual(self.commands(original, "APPEND"), [])
                self.assertEqual(original.messages, [])
                self.assertEqual(replacement.commands, [])
                self.assertEqual(replacement.messages, [])
                self.assertEqual(len(smtp.messages), 1)
                result = self.job(submitted["id"])
                self.assertEqual(result["status"], "accepted")
                self.assertNotEqual(result["filing_status"], "filed")

    def test_unknown_resolution_retains_real_rcpt_accepted_subset_and_refusals(self):
        accepted, refused = "accepted@example.test", "refused@example.test"
        with SMTPSink(disconnect="after_data", rcpt_codes={refused: 550}) as sink:
            self.configure(sink)
            service = self.service()
            submitted = self.enqueue(service, message=self.message(to=[accepted, refused]))
            service.launch(self.vault, submitted["id"])
            service.join()
            before = self.job(submitted["id"])
            self.assertEqual(before["status"], "delivery_unknown")
            self.assertEqual(before["accepted"], [accepted])
            self.assertEqual(before["refused"], {refused: 550})
            resolved = self.vault.outbound_control(self.owner, submitted["id"], "resolve",
                {"decision": "assume_accepted", "acknowledge_duplicate_risk": True})
            self.assertEqual(resolved["status"], "accepted")
            self.assertEqual(resolved["accepted"], [accepted])
            self.assertEqual(resolved["refused"], {refused: 550})
            self.assertEqual(len(sink.messages), 1)
            self.assertEqual(len(self.commands(sink, "DATA")), 1)

    def test_assume_accepted_with_remote_sent_disabled_still_creates_local_sent(self):
        with SMTPSink(disconnect="after_data") as sink:
            self.configure(sink, sent_enabled=False)
            service = self.service()
            submitted = self.enqueue(service)
            service.launch(self.vault, submitted["id"])
            service.join()
            self.assertEqual(self.job(submitted["id"])["status"], "delivery_unknown")
            conn = self.vault._get_conn()
            query = "SELECT count(*) FROM emails WHERE account_id=? AND uid=? AND folder='Sent'"
            values = (self.account, "outbound:" + submitted["id"])
            self.assertEqual(conn.execute(query, values).fetchone()[0], 0)
            self.vault.outbound_control(self.owner, submitted["id"], "resolve",
                {"decision": "assume_accepted", "acknowledge_duplicate_risk": True})
            before = list(sink.commands)
            service.launch(self.vault, submitted["id"], filing_only=True)
            service.join()
            self.assertEqual(conn.execute(query, values).fetchone()[0], 1)
            self.assertEqual(self.job(submitted["id"])["filing_status"], "disabled")
            self.assertEqual(sink.commands, before)
            self.assertEqual(len(sink.messages), 1)

    def test_accepted_pending_crash_recovery_explicit_filing_only_creates_local_sent_without_smtp_replay(self):
        with SMTPSink() as sink:
            self.configure(sink, sent_enabled=False)
            service = self.service()
            submitted = self.enqueue(service)
            # DATA really succeeds and its accepted state commits before this
            # injected process loss interrupts the first local Sent write.
            with patch.object(OutboundService, "_local_sent", side_effect=SystemExit("Crash after accepted state commit.")):
                service.launch(self.vault, submitted["id"])
                service.join()
            accepted = self.job(submitted["id"])
            self.assertEqual(accepted["status"], "accepted")
            self.assertEqual(accepted["filing_status"], "pending")
            conn = self.vault._get_conn()
            query = "SELECT count(*) FROM emails WHERE account_id=? AND uid=? AND folder='Sent'"
            values = (self.account, "outbound:" + submitted["id"])
            self.assertEqual(conn.execute(query, values).fetchone()[0], 0)
            self.assertEqual(len(sink.messages), 1)
            before = list(sink.commands)
            restarted = self.service()
            restarted.recover(self.vault)
            restarted.launch(self.vault, submitted["id"], filing_only=True)
            restarted.join()
            self.assertEqual(conn.execute(query, values).fetchone()[0], 1)
            self.assertEqual(self.job(submitted["id"])["filing_status"], "disabled")
            self.assertEqual(sink.commands, before)
            self.assertEqual(len(sink.messages), 1)

    def test_acceptance_and_independent_filing_retry_create_one_local_sent_attachment_set(self):
        with SMTPSink() as sink:
            self.configure(sink, sent_enabled=False)
            service, filing_service = self.service(), self.service()
            attachment_bytes = b"Single immutable local Sent attachment"
            submitted = self.enqueue(service, message=self.message(attachments=[self.attachment(attachment_bytes)]))
            uid = "outbound:" + submitted["id"]
            first_lookup = threading.Event()
            concurrent_lookups = threading.Barrier(2)
            has_uid = OgygiaStorage.has_uid

            def pause_missing_lookup(handle, value, account_id=0):
                exists = has_uid(handle, value, account_id)
                if value == uid and not exists:
                    first_lookup.set()
                    # Without serialization, both real handles observe the
                    # missing row before either inserts it. With serialization,
                    # only the first lookup waits; the next sees its commit.
                    try:
                        concurrent_lookups.wait(5)
                    except threading.BrokenBarrierError:
                        pass
                return exists

            with patch.object(OgygiaStorage, "has_uid", pause_missing_lookup):
                service.launch(self.vault, submitted["id"])
                self.assertTrue(first_lookup.wait(8), "SMTP acceptance did not reach local Sent creation.")
                self.assertEqual(self.job(submitted["id"])["status"], "accepted")
                self.vault.outbound_authorize_filing(self.owner, submitted["id"])
                filing_service.launch(self.vault, submitted["id"], filing_only=True)
                service.join(timeout=10)
                filing_service.join(timeout=10)

            rows = self.vault._get_conn().execute(
                "SELECT id FROM emails WHERE account_id=? AND uid=? AND folder='Sent'", (self.account, uid)).fetchall()
            self.assertEqual(len(rows), 1)
            attachments = self.vault.get_attachments(rows[0][0])
            self.assertEqual(len(attachments), 1)
            self.assertEqual(self.vault.get_attachment_data(attachments[0]["id"]), attachment_bytes)
            self.assertEqual(self.job(submitted["id"])["filing_status"], "disabled")
            self.assertEqual(len(sink.messages), 1)
            self.assertEqual(len(self.commands(sink, "DATA")), 1)

    def test_failed_partial_and_unknown_retry_controls_enforce_the_enqueue_active_quota(self):
        for kind in ["failed", "partial", "unknown"]:
            options = {"mail_code": 450} if kind == "failed" else {"rcpt_codes": {"refused@example.test": 550}} if kind == "partial" else {"disconnect": "after_data"}
            with self.subTest(kind=kind), SMTPSink(**options) as sink:
                self.configure(sink)
                service = self.service()
                message = self.message(to=["accepted@example.test", "refused@example.test"]) if kind == "partial" else self.message()
                original = self.enqueue(service, key="quota-original-" + kind, message=message)
                service.launch(self.vault, original["id"])
                service.join()
                self.assertEqual(self.job(original["id"])["status"], {"failed": "failed", "partial": "accepted", "unknown": "delivery_unknown"}[kind])
                queued = [self.enqueue(service, key=f"quota-{kind}-{index}") for index in range(50)]
                conn = self.vault._get_conn()
                self.assertEqual(conn.execute("SELECT count(*) FROM outbound_jobs WHERE status='queued' AND account_id=?", (self.account,)).fetchone()[0], 50)
                before = self.job(original["id"])
                total = conn.execute("SELECT count(*) FROM outbound_jobs").fetchone()[0]
                operation = "resolve" if kind == "unknown" else "retry"
                data = {"decision": "retry", "acknowledge_duplicate_risk": True} if kind == "unknown" else None
                with self.assertRaises(ValueError):
                    self.vault.outbound_control(self.owner, original["id"], operation, data)
                self.assertEqual(self.job(original["id"]), before)
                self.assertEqual(conn.execute("SELECT count(*) FROM outbound_jobs").fetchone()[0], total)
                self.assertEqual(conn.execute("SELECT count(*) FROM outbound_jobs WHERE status='queued' AND account_id=?", (self.account,)).fetchone()[0], 50)
                for job in queued:
                    self.vault.outbound_control(self.owner, job["id"], "cancel")


if __name__ == "__main__":
    unittest.main()
