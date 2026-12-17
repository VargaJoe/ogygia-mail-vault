"""Real SQLCipher snapshots restore mail/evidence without restoring execution."""
from __future__ import annotations

import base64
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from ogygia import vault_transfer
from ogygia.outbound_service import OutboundService
from ogygia.outbound_store import OutboundConflict
from ogygia.permissions import PERMISSIONS
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER, sqlcipher
from ogygia.sync_jobs import SyncJobService
from ogygia.vault_runtime import vault_runtime
from ogygia.workspace_api import WorkspaceContext
from tests.outbound_fixtures import IMAPSink, SMTPSink


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires actual SQLCipher")
class RestoreRecoveryTests(unittest.TestCase):
    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="restore-recovery-", dir=build)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.vault = OgygiaStorage(self.directory / "source.cbox")
        self.vault.open("fixture-source-password")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.ctx = WorkspaceContext(self.vault, None, {"type": "owner", "id": "fixture-owner"}, set(PERMISSIONS))
        self.a, self.b = [self.vault.add_account({"name": name, "imap_host": "imap.example.test",
                            "imap_user": name + "@example.test"}) for name in ("a", "b")]
        self.service = OutboundService()
        self.addCleanup(self.service.shutdown)
        self.sync = SyncJobService(auto_scheduler=False)
        self.addCleanup(lambda: self.sync.shutdown(stop_workers=True))

    def validate(self):
        backup = vault_transfer.create_backup(self.ctx, "fixture-backup-password")
        package = self.directory / ".ogygia-transfers" / (backup["id"] + ".zip")
        with package.open("rb") as stream:
            return vault_transfer.validate_restore(self.ctx, stream, "fixture-backup-password")

    def commit(self, transfer, name="restored.cbox"):
        return vault_transfer.commit_restore(self.ctx, transfer["id"], vault_transfer.CommitRequest(
            vault_name=name, backup_password="fixture-backup-password", new_password="fixture-restored-password"))

    def test_restore_stops_rekey_restarted_index_before_publishing_staged_files(self):
        self.vault.stop_search_index()
        conn = self.vault._get_conn()
        conn.execute("DROP INDEX IF EXISTS idx_workspace_list_metadata")
        conn.commit()
        validated = self.validate()
        original_build = OgygiaStorage._build_list_metadata_index
        original_start = OgygiaStorage.start_search_index
        original_publish = vault_transfer._publish_pair
        entered = threading.Event()
        connections, staged_paths = [], []

        def staged(storage):
            return (storage.vault_path.parent.name.startswith("restore-")
                    and storage.vault_path.parent.parent.name == ".ogygia-transfers")

        def held_build(storage, connection, stop):
            if not staged(storage):
                return original_build(storage, connection, stop)

            def hold_create(statement):
                if "CREATE INDEX IF NOT EXISTS idx_workspace_list_metadata" in statement:
                    connections.append(connection)
                    staged_paths.append(storage.vault_path)
                    entered.set()
                    stop.wait(5)

            connection.set_trace_callback(hold_create)
            try:
                return original_build(storage, connection, stop)
            finally:
                connection.set_trace_callback(None)

        def started(storage):
            if staged(storage):
                entered.clear()
            original_start(storage)
            if staged(storage):
                self.assertTrue(entered.wait(3), "The staged index did not acquire its actual SQLCipher writer")

        def publish(stage, target):
            from ogygia.local_read import _INDEXERS, _INDEXERS_LOCK
            self.assertEqual(2, len(connections), "Both initial open and rekey must start staged indexing")
            with _INDEXERS_LOCK:
                self.assertNotIn(str((stage / "vault.cbox").resolve()).casefold(), _INDEXERS)
            for connection in connections:
                with self.assertRaises(sqlcipher.ProgrammingError):
                    connection.execute("SELECT 1")
            return original_publish(stage, target)

        try:
            with patch.object(OgygiaStorage, "_build_list_metadata_index", held_build), \
                 patch.object(OgygiaStorage, "start_search_index", started), \
                 patch.object(vault_transfer, "_publish_pair", publish):
                result = self.commit(validated)
            self.assertEqual("committed", result["status"])
            self.assertTrue((self.directory / "restored.cbox").is_file())
            self.assertFalse(any(path.exists() for path in staged_paths))
        finally:
            for path in staged_paths:
                OgygiaStorage(path).stop_search_index()

    def test_restored_archive_work_requires_explicit_resume_from_new_owner_session(self):
        raw = b"From: fixture@example.test\r\nSubject: Paused restored archive\r\n\r\nSynthetic body\r\n"
        source = {"initiator": self.ctx.initiator}
        job = self.vault.create_archive_import(format="eml", filename="fixture.eml", bytes=len(raw), account_id=self.a, **source)
        self.vault.upload_archive_chunk(job["id"], 0, raw, **source)
        self.vault.preview_archive_import(job["id"], **source)
        self.vault.advance_archive_import(job["id"], **source)
        self.vault.commit_archive_import(job["id"], **source)
        result = self.commit(self.validate())
        self.assertEqual(result["recovery_summary"]["paused_archive_jobs"], 1)
        restored = OgygiaStorage(self.directory / "restored.cbox")
        restored.open("fixture-restored-password")
        self.addCleanup(restored.close)
        self.addCleanup(restored.stop_search_index)
        owner = {"initiator": {"type": "owner", "id": "fresh-owner-session"}}
        self.assertEqual(restored.get_archive_job(job["id"], **owner)["status"], "cancelled")
        restored.advance_archive_import(job["id"], **owner)
        self.assertEqual(restored._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0], 0)
        restored.control_archive_job(job["id"], "retry", **owner)
        self.assertEqual(restored.advance_archive_import(job["id"], **owner)["imported"], 1)
        self.assertEqual(self.vault.get_archive_job(job["id"], **source)["status"], "importing")

    def test_full_snapshot_preserves_bytes_and_delivery_evidence_and_open_does_no_remote_work(self):
        with SMTPSink() as smtp, IMAPSink() as imap:
            self.vault.update_account(self.a, {**imap.account(), "sync_mark_read": True, "sync_archive": True})
            self.vault.outbound_save_settings(self.a, {**smtp.settings(), **imap.settings(),
                "identities": [{"id": "primary", "address": "sender@example.test", "name": "Fixture", "signature": ""}],
                "sent_enabled": True, "sent_folder": "Sent"})
            message = {"account_id": self.a, "sender_id": "primary", "to": ["recipient@example.test"],
                "cc": [], "bcc": ["hidden@example.test"], "subject": "Unicode árvíztűrő", "body": "Encrypted recovery fixture"}
            draft = self.vault.outbound_save_draft(self.ctx, message)
            blob = b"\x00\xffbinary attachment recovery\x00"
            draft = self.vault.outbound_add_blob(self.ctx, draft["id"], draft["revision"], {
                "filename": "fixture.bin", "content_type": "application/octet-stream",
                "data_base64": base64.b64encode(blob).decode()})
            states = ("queued", "preparing", "submitting", "accepted", "delivery_unknown", "failed", "cancelled")
            jobs = {}
            for state in states:
                job = self.vault.outbound_enqueue(self.ctx, {"draft_id": draft["id"], "revision": draft["revision"],
                    "idempotency_key": "fixture-" + state}, self.service.live)
                result = {"accepted": ["recipient@example.test"], "refused": {"hidden@example.test": {"code": 550}},
                    "filing_status": "filing" if state == "accepted" else "pending", "retryable": state == "failed",
                    "filing_owner": "old-worker", "filing_until": time.time() + 3600,
                    "authorization": dict(self.ctx.initiator)}
                conn = self.vault._get_conn()
                conn.execute("UPDATE outbound_jobs SET status=?,result=?,lease_owner='old-worker',lease_until=? WHERE id=?",
                    (state, json.dumps(result), time.time() + 3600, job["id"]))
                conn.commit()
                jobs[state] = (job["id"], conn.execute("SELECT payload,mime FROM outbound_jobs WHERE id=?", (job["id"],)).fetchone())
            raw = b"From: sender@example.test\r\nSubject: Original\r\n\r\nOriginal MIME bytes\x00\xff"
            mids = [self.vault.store_email({"uid": "INBOX/" + str(aid), "account_id": aid,
                    "subject": "Fixture", "body": "Mail", "raw_mime": raw}) for aid in (self.a, self.b)]
            self.vault.add_label(mids[0], "Recovery fixture")
            rule = self.vault.add_filter({"name": "Fixture rule", "account_id": self.a,
                "criteria": '[{"field":"subject","op":"contains","value":"Fixture"}]', "action": "label", "action_value": "Fixture"})
            self.sync.configure(self.vault, "fixture-owner", enabled=True, interval_seconds=30)
            conn = self.vault._get_conn()
            conn.execute("CREATE TABLE IF NOT EXISTS account_remote_policy(account_id INTEGER PRIMARY KEY,enabled INTEGER NOT NULL)")
            conn.execute("INSERT OR REPLACE INTO account_remote_policy VALUES(?,1)", (self.a,))
            conn.execute("CREATE TABLE IF NOT EXISTS delegated_sync_schedules(id TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            delegated = {"id": "fixture", "enabled": True, "account_ids": [self.a], "interval_seconds": 30,
                         "issuer": self.ctx.initiator, "next_run_at": None, "folders": None,
                         "last_run_at": None, "last_job_id": None}
            conn.execute("INSERT INTO delegated_sync_schedules VALUES('fixture',?)", (json.dumps(delegated),))
            conn.commit()
            old_key, old_secret = self.vault.add_api_key({"name": "Old key", "permissions": "read,send"})
            validated = self.validate()
            self.assertFalse((self.directory / "restored.cbox").exists(), "Validate must not publish a vault")
            committed = self.commit(validated)
            self.assertEqual(committed["recovery_summary"], {"paused_submissions": 2, "uncertain_submissions": 1, "disabled_schedules": 2, "paused_archive_jobs": 0})
            restored = OgygiaStorage(self.directory / "restored.cbox")
            self.addCleanup(restored.close)
            self.addCleanup(restored.stop_search_index)
            restored.open("fixture-restored-password")
            self.assertTrue(restored._get_conn().execute("PRAGMA cipher_version").fetchone()[0])
            ctx = WorkspaceContext(restored, None, {"type": "owner", "id": "restored-owner"}, set(PERMISSIONS))
            self.service.recover(restored)
            self.sync.unregister_owner("fixture-owner")
            self.sync.register_owner(restored, "restored-owner")
            self.assertEqual(self.sync.scheduler_tick(now=time.time() + 7200), [])
            self.assertFalse(self.sync.scheduler_status(restored)["enabled"])
            self.assertFalse(json.loads(restored._get_conn().execute("SELECT payload FROM delegated_sync_schedules").fetchone()[0])["enabled"])
            self.assertEqual(restored._get_conn().execute("SELECT enabled FROM account_remote_policy").fetchone()[0], 0)
            self.assertFalse(restored.get_account(self.a)["sync_mark_read"])
            self.assertFalse(restored.get_account(self.a)["sync_archive"])
            self.assertFalse(restored.outbound_settings(self.a)["sent_enabled"])
            self.assertEqual(restored.list_api_keys(), [])
            for mid, aid in zip(mids, (self.a, self.b)):
                self.assertEqual(restored.get_original_mime_scoped(mid), raw)
                self.assertEqual(restored.get_email(mid)["account_id"], aid)
            self.assertEqual(restored._get_conn().execute("SELECT * FROM filters WHERE id=?", (rule,)).fetchone(),
                             self.vault._get_conn().execute("SELECT * FROM filters WHERE id=?", (rule,)).fetchone())
            self.assertEqual(restored._get_conn().execute("SELECT * FROM email_labels").fetchall(),
                             self.vault._get_conn().execute("SELECT * FROM email_labels").fetchall())
            self.assertEqual(restored.outbound_draft(ctx, draft["id"])["body"], message["body"])
            self.assertEqual(restored.outbound_blob(ctx, draft["id"], draft["attachments"][0]["id"])["data"], blob)
            for state, (identity, original) in jobs.items():
                current = restored.outbound_job(ctx, identity)
                expected = "awaiting_unlock" if state in {"queued", "preparing"} else "delivery_unknown" if state == "submitting" else state
                self.assertEqual(current["status"], expected)
                self.assertEqual(current["accepted"], ["recipient@example.test"])
                self.assertEqual(current["refused"], {"hidden@example.test": {"code": 550}})
                row = restored._get_conn().execute("SELECT payload,mime,result,lease_owner,lease_until FROM outbound_jobs WHERE id=?", (identity,)).fetchone()
                self.assertEqual(row[:2], original)
                self.assertNotIn("authorization", json.loads(row[2]))
                self.assertEqual(row[3:], (None, None))
                self.assertFalse(restored.outbound_claim(identity, "new-worker"))
            self.assertEqual(restored.outbound_job(ctx, jobs["accepted"][0])["filing_status"], "filing_unknown")
            with self.assertRaises(OutboundConflict):
                restored.outbound_control(ctx, jobs["accepted"][0], "resume")
            with self.assertRaises(OutboundConflict):
                restored.outbound_control(ctx, jobs["delivery_unknown"][0], "retry")
            self.assertEqual(smtp.commands, [])
            self.assertEqual(imap.commands, [])
            self.assertEqual(smtp.messages, [])
            self.assertEqual(imap.messages, [])
            # Explicit resume is the sole transition back to sendable work.
            self.assertEqual(restored.outbound_control(ctx, jobs["queued"][0], "resume")["status"], "queued")
            rejected = OgygiaStorage(restored.vault_path)
            self.addCleanup(rejected.close)
            self.addCleanup(rejected.stop_search_index)
            with self.assertRaises(Exception):
                rejected.open_with_private_key(old_secret)
            self.assertTrue(next(k for k in self.vault.list_api_keys() if k["id"] == old_key))
            self.assertTrue(self.sync.scheduler_status(self.vault)["enabled"])
            self.assertTrue(self.vault.outbound_settings(self.a)["sent_enabled"])

    def test_pair_publication_failure_removes_only_owned_link_and_retry_succeeds(self):
        validated = self.validate()
        original_link = vault_transfer._publish_no_replace
        calls = []

        def interrupted(source, target):
            calls.append(Path(target))
            if len(calls) == 2:
                raise OSError("Synthetic publication failure")
            original_link(source, target)

        with patch.object(vault_transfer, "_publish_no_replace", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "Synthetic"):
                self.commit(validated)
        self.assertFalse((self.directory / "restored.cbox").exists())
        self.assertFalse((self.directory / "restored.cbox.keys").exists())
        self.assertEqual(vault_transfer._get(self.ctx, validated["id"])["status"], "validated")
        self.assertEqual(self.commit(validated)["status"], "committed")

    def test_orphan_sidecars_wal_and_shm_are_never_overwritten(self):
        validated = self.validate()
        for suffix in (".keys", "-wal", "-shm"):
            target = self.directory / ("orphan.cbox" + suffix)
            target.write_bytes(b"preserve unrelated fixture")
            with self.assertRaises(HTTPException) as caught:
                self.commit(validated, "orphan.cbox")
            self.assertEqual(caught.exception.detail["code"], "target_exists")
            self.assertEqual(target.read_bytes(), b"preserve unrelated fixture")
            self.assertFalse((self.directory / "orphan.cbox").exists())
            target.unlink()

    def test_request_lease_excludes_snapshot_and_source_gate_is_released_on_failure(self):
        handles = []
        token = vault_runtime.request_handles.set(handles)
        try:
            vault_runtime.lease(self.vault)
            # A second request owns this lease, unlike the transfer request.
            vault_runtime.request_handles.reset(token)
            token = vault_runtime.request_handles.set([])
            with self.assertRaises(HTTPException) as caught:
                vault_transfer.create_backup(self.ctx, "fixture-backup-password")
            self.assertEqual(caught.exception.detail["code"], "vault_busy")
        finally:
            vault_runtime.release(handles)
            vault_runtime.request_handles.reset(token)
        self.assertEqual(self.validate()["status"], "validated")

    def reopen_source(self):
        path = self.vault.vault_path
        self.vault.stop_search_index()
        self.vault.close()
        self.vault = OgygiaStorage(path)
        self.vault.open("fixture-source-password")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.ctx = WorkspaceContext(self.vault, None, {"type": "owner", "id": "fixture-owner"}, set(PERMISSIONS))

    def test_process_interruption_between_pair_members_recovers_after_source_reopen(self):
        class ProcessStopped(BaseException):
            pass

        validated = self.validate()
        target = self.directory / "restored.cbox"

        def first_member_then_process_stopped(stage, destination):
            vault_transfer._publish_no_replace(stage / "vault.cbox.keys", destination.with_suffix(".cbox.keys"))
            raise ProcessStopped()

        with patch.object(vault_transfer, "_publish_pair", side_effect=first_member_then_process_stopped):
            with self.assertRaises(ProcessStopped):
                self.commit(validated)
        self.assertFalse(target.exists())
        self.assertTrue(target.with_suffix(".cbox.keys").exists())
        self.reopen_source()
        journal = vault_transfer._get(self.ctx, validated["id"])
        self.assertEqual(journal["status"], "publishing")
        self.assertNotIn("fixture-restored-password", json.dumps(journal))
        self.assertNotIn("fixture-backup-password", json.dumps(journal))
        with self.assertRaises(HTTPException) as caught:
            self.commit(validated, "other-target.cbox")
        self.assertEqual(caught.exception.detail["code"], "restore_state")
        self.assertEqual(self.commit(validated)["status"], "committed")
        restored = OgygiaStorage(target)
        try:
            restored.open("fixture-restored-password")
            self.assertEqual(len(restored.list_accounts()), 2)
            self.assertEqual(restored.list_api_keys(), [])
        finally:
            restored.stop_search_index()
            restored.close()

    def test_process_interruption_after_pair_before_metadata_finishes_from_hash_journal(self):
        class ProcessStopped(BaseException):
            pass

        validated = self.validate()
        original_save = vault_transfer._save

        def stop_before_commit(ctx, identity, kind, result):
            if result["status"] == "committed":
                raise ProcessStopped()
            original_save(ctx, identity, kind, result)

        with patch.object(vault_transfer, "_save", side_effect=stop_before_commit):
            with self.assertRaises(ProcessStopped):
                self.commit(validated)
        target = self.directory / "restored.cbox"
        pair_before = (target.read_bytes(), target.with_suffix(".cbox.keys").read_bytes())
        self.reopen_source()
        self.assertEqual(vault_transfer._get(self.ctx, validated["id"])["status"], "publishing")
        self.assertEqual(self.commit(validated)["status"], "committed")
        self.assertEqual((target.read_bytes(), target.with_suffix(".cbox.keys").read_bytes()), pair_before)
        self.assertEqual(self.commit(validated), vault_transfer._get(self.ctx, validated["id"]))

    def test_interrupted_restore_preserves_unknown_target_instead_of_cleaning_it(self):
        class ProcessStopped(BaseException):
            pass

        validated = self.validate()
        original_save = vault_transfer._save

        def stop_before_commit(ctx, identity, kind, result):
            if result["status"] == "committed":
                raise ProcessStopped()
            original_save(ctx, identity, kind, result)

        with patch.object(vault_transfer, "_save", side_effect=stop_before_commit):
            with self.assertRaises(ProcessStopped):
                self.commit(validated)
        target = self.directory / "restored.cbox"
        sidecar = target.with_suffix(".cbox.keys").read_bytes()
        target.write_bytes(b"unrelated changed target fixture")
        self.reopen_source()
        with self.assertRaises(HTTPException) as caught:
            self.commit(validated)
        self.assertEqual(caught.exception.detail["code"], "target_exists")
        self.assertEqual(target.read_bytes(), b"unrelated changed target fixture")
        self.assertEqual(target.with_suffix(".cbox.keys").read_bytes(), sidecar)
        self.assertEqual(vault_transfer._get(self.ctx, validated["id"])["status"], "publishing")
