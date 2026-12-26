from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ogygia.storage import OgygiaStorage
from ogygia.sync import SyncEngine
from ogygia.sync_jobs import SyncBusyError, SyncJobService


class Mailbox:
    def __init__(self, *, capabilities=(), block_uid=None):
        self.capabilities = capabilities
        self.uids = ["1", "2"]
        self.validity = 100
        self.block_uid = block_uid
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.commands = []
        self.flags = b"\\Seen \\Flagged"
        self.deleted = {"99"}  # unrelated message already marked \Deleted
        self.copy_ok = True
        self.confirm_copy = True
        self.copy_uid_ack = b"900 1 101"
        self.move_ok = True
        self.expunge_ok = True
        self.expunge_exception = False
        self.identity_after_expunge_exception = None
        self.disconnect_after_expunge_exception = False
        self.disconnected = False
        self.consume_uidvalidity = False
        self.uidvalidity_available = False
        self.listing = [b'(\\Archive) "/" "Server archive"', b'(\\Sent) "/" "Sent Mail"']

    def login(self, *_):
        return "OK", []

    def list(self):
        return "OK", self.listing

    def select(self, folder, readonly=True):
        if self.disconnected:
            raise ConnectionError("fixture connection unavailable")
        self.selected = folder
        self.uidvalidity_available = True
        return "OK", [str(len(self.uids)).encode()]

    def response(self, code):
        if code == "UIDVALIDITY":
            if self.consume_uidvalidity and not self.uidvalidity_available:
                return code, [None]
            self.uidvalidity_available = False
            return code, [str(self.validity).encode()]
        if code == "COPYUID":
            return code, [self.copy_uid_ack] if self.confirm_copy else [None]
        raise AssertionError(code)

    def uid(self, command, *args):
        command = command.upper()
        self.commands.append((command, *args))
        if command == "SEARCH":
            return "OK", [" ".join(self.uids).encode()]
        if command == "FETCH":
            uid = str(args[0])
            if uid == self.block_uid:
                self.blocked.set()
                if not self.release.wait(8):
                    raise RuntimeError("test worker timeout")
            return "OK", [(b"1 (FLAGS (" + self.flags + b") BODY[] {80})",
                            b"Subject: Fixture\r\nFrom: sender@example.test\r\n\r\nPrivate body")]
        if command == "MOVE":
            if self.move_ok:
                self.uids.remove(str(args[0]))
            return "OK" if self.move_ok else "NO", []
        if command == "COPY":
            return "OK" if self.copy_ok else "NO", [b"[COPYUID " + self.copy_uid_ack + b"]"] if self.confirm_copy else [b"done"]
        if command == "STORE":
            if "Deleted" in args[-1]:
                if str(args[1]).startswith("-"):
                    self.deleted.discard(str(args[0]))
                else:
                    self.deleted.add(str(args[0]))
            return "OK", []
        if command == "EXPUNGE":
            if self.expunge_exception:
                if self.identity_after_expunge_exception is not None:
                    self.validity = self.identity_after_expunge_exception
                self.disconnected = self.disconnect_after_expunge_exception
                raise ConnectionError("fixture UID EXPUNGE failed")
            if self.expunge_ok:
                self.deleted.discard(str(args[0]))
                self.uids.remove(str(args[0]))
            return "OK" if self.expunge_ok else "NO", []
        raise AssertionError(command)

    def fetch(self, sequence_set, query):
        first = int(sequence_set.split(":")[0])
        return "OK", [f"{index} (UID {uid})".encode() for index, uid in enumerate(self.uids[first - 1:], first)]

    def close(self):
        raise AssertionError("CLOSE would expunge unrelated deleted messages")

    def expunge(self):
        raise AssertionError("Unqualified EXPUNGE is unsafe")

    def logout(self):
        self.commands.append(("LOGOUT",))


class WorkspaceSyncTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.vault = self.new_vault("first")
        self.account = self.add_account(self.vault, "first")
        self.remote = Mailbox()

        def factory(vault, **kwargs):
            engine = SyncEngine(vault, **kwargs)
            engine._connect = lambda _account: setattr(engine, "_imap", self.remote)
            return engine

        self.service = SyncJobService(engine_factory=factory, auto_scheduler=False)
        self.service.principal_validator = lambda vault, issuer: {"permissions": {"sync"}, "account_ids": None}
        self.addCleanup(lambda: self.service.shutdown(stop_workers=True))
        self.service_vault = OgygiaStorage(self.vault.vault_path)
        self.service_vault.open("fixture-password")
        self.addCleanup(self.service_vault.close)
        self.service.register_service(self.service_vault)

    def new_vault(self, name):
        vault = OgygiaStorage(Path(self.temporary.name) / (name + ".cbox"))
        vault.open("fixture-password")
        self.addCleanup(vault.close)
        self.addCleanup(vault.stop_search_index)
        return vault

    @staticmethod
    def add_account(vault, name):
        return vault.add_account({"name": name, "imap_host": "imap.example.test",
                                  "imap_user": "user@example.test", "imap_pass": "fixture-secret",
                                  "sync_folders": "INBOX", "max_messages": 0})

    def start(self, **kwargs):
        return self.service.start(self.vault, {"type": "owner", "id": "owner"},
                                  account_id=self.account, **kwargs)

    def await_worker(self):
        threads = [control["thread"] for control in self.service._active.values()]
        for thread in threads:
            thread.join(8)
            self.assertFalse(thread.is_alive())

    def test_completed_history_persists_and_new_only_flags_preserve_local_edits(self):
        job = self.start(run_async=False)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["progress"]["phase"], "complete")
        self.assertEqual(job["progress"]["percent"], 100)
        self.assertIsNotNone(job["progress"]["started_at"])
        self.assertEqual(job["result"], {str(self.account): {"INBOX": 2}})
        stored = self.vault._get_conn().execute("SELECT id,is_read,is_flagged FROM emails ORDER BY id").fetchall()
        self.assertEqual([(row[1], row[2]) for row in stored], [(1, 1), (1, 1)])
        self.vault.mark_read(stored[0][0], False)
        self.vault.mark_flagged(stored[0][0], False)
        before = self.vault.get_email(stored[0][0])
        repeat = self.start(run_async=False)
        self.assertEqual(repeat["result"], {str(self.account): {"INBOX": 0}})
        self.assertEqual(self.vault.get_email(stored[0][0]), before)
        self.vault.close()
        self.vault.open("fixture-password")
        self.assertEqual(len(self.service.list_jobs(self.vault)), 2)
        payload = " ".join(row[0] for row in self.vault._get_conn().execute("SELECT payload FROM sync_jobs"))
        self.assertNotIn("fixture-secret", payload)
        self.assertNotIn("fixture-password", payload)
        self.assertNotIn("Private body", payload)

    def test_graceful_shutdown_waits_for_active_worker_to_persist_and_close(self):
        self.remote.block_uid = "2"
        job = self.start()
        self.assertTrue(self.remote.blocked.wait(5))
        worker = next(iter(self.service._active.values()))["thread"]
        self.assertFalse(worker.daemon, "An accepted job cannot be killed by ordinary app exit")
        finished = threading.Event()
        shutdown = threading.Thread(target=lambda: (self.service.shutdown(stop_workers=True, wait=True), finished.set()))
        shutdown.start()
        try:
            self.assertFalse(finished.wait(.1), "Shutdown must wait for the provider operation boundary")
        finally:
            self.remote.release.set()
            shutdown.join(8)
        self.assertTrue(finished.is_set())
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.service.get(self.vault, job["id"])["status"], "cancelled")
        self.assertEqual(self.vault._get_conn().execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_shutdown_in_completion_close_window_still_joins_worker(self):
        closing, release, finished = threading.Event(), threading.Event(), threading.Event()
        original_close = OgygiaStorage.close

        def delayed_close(vault):
            if threading.current_thread().name.startswith("ogygia-sync-"):
                closing.set()
                release.wait(5)
            return original_close(vault)

        with patch.object(OgygiaStorage, "close", delayed_close):
            self.start()
            self.assertTrue(closing.wait(5))
            shutdown = threading.Thread(target=lambda: (self.service.shutdown(stop_workers=True, wait=True), finished.set()))
            shutdown.start()
            try:
                self.assertFalse(finished.wait(.1), "The completion receipt alone does not mean storage is closed")
            finally:
                release.set()
                shutdown.join(8)
        self.assertTrue(finished.is_set())
        self.assertFalse(self.service._active)

    def test_stop_after_partial_commit_and_retry_rescans_missing_only(self):
        self.remote.block_uid = "2"
        first = self.start()
        self.assertTrue(self.remote.blocked.wait(5))
        stopped = self.service.stop(self.vault, first["id"])
        self.assertEqual(stopped["status"], "stopping")
        self.remote.release.set()
        self.await_worker()
        self.assertEqual(self.service.get(self.vault, first["id"])["status"], "cancelled")
        stopped_job = self.service.get(self.vault, first["id"])
        self.assertEqual(stopped_job["result"], {str(self.account): {"INBOX": 1}})
        self.assertEqual(stopped_job["progress"]["phase"], "cancelled")
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM emails").fetchone()[0], 1)
        self.remote = Mailbox()
        retry = self.service.retry(self.vault, first["id"], {"type": "owner", "id": "owner"}, run_async=False)
        self.assertEqual(retry["status"], "completed")
        self.assertEqual(retry["retry_of"], first["id"])
        self.assertEqual([command[1] for command in self.remote.commands if command[0] == "FETCH"], ["2"])
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM emails").fetchone()[0], 2)

    def test_failed_worker_job_is_retryable_and_durable_errors_do_not_include_credentials(self):
        self.remote.uid = lambda *_: (_ for _ in ()).throw(RuntimeError("fixture-secret Private body"))
        failed = self.start(run_async=False)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["progress"]["phase"], "failed")
        self.assertTrue(failed["warnings"])
        self.assertNotIn("fixture-secret", json.dumps(failed))
        self.remote = Mailbox()
        retried = self.service.retry(self.vault, failed["id"], "owner", run_async=False)
        self.assertEqual(retried["status"], "completed")

    def test_restart_marks_unfinished_jobs_interrupted_then_identity_safe_retry(self):
        job = self.start(run_async=False)
        job.update(status="running", finished_at=None)
        self.service._save(self.vault, job)
        restarted = SyncJobService(engine_factory=self.service._engine_factory, auto_scheduler=False)
        history = restarted.list_jobs(self.vault)
        self.assertEqual(history[0]["status"], "interrupted")
        self.remote.validity = 200
        resumed = restarted.retry(self.vault, job["id"], "owner", run_async=False)
        self.assertEqual(resumed["result"], {str(self.account): {"INBOX": 2}})
        self.assertEqual(resumed["warnings"][0]["warning_code"], "uidvalidity_changed")
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM emails").fetchone()[0], 4)

    def test_one_worker_per_vault_and_independent_vaults(self):
        self.remote.block_uid = "1"
        first = self.start()
        self.assertTrue(self.remote.blocked.wait(5))
        with self.assertRaises(SyncBusyError) as caught:
            self.start()
        self.assertEqual(caught.exception.job_id, first["id"])
        other = self.new_vault("other")
        other_account = self.add_account(other, "other")
        second = self.service.start(other, "owner", account_id=other_account)
        self.assertNotEqual(second["id"], first["id"])
        self.remote.release.set()
        self.await_worker()
        self.assertEqual(self.service.get(other, second["id"])["status"], "completed")

    def test_scoped_history_hides_broader_account_jobs(self):
        other_account = self.add_account(self.vault, "other")
        broad = self.service.start(self.vault, "owner", run_async=False)
        self.assertIsNone(self.service.get(self.vault, broad["id"], {self.account}))
        self.assertEqual(self.service.list_jobs(self.vault, {self.account}), [])
        scoped = self.start(run_async=False)
        self.assertEqual([job["id"] for job in self.service.list_jobs(self.vault, {self.account})], [scoped["id"]])
        with self.assertRaises(ValueError):
            self.service.retry(self.vault, broad["id"], "agent", allowed_account_ids={self.account})
        self.assertIsNotNone(self.service.get(self.vault, broad["id"], {self.account, other_account}))

    def test_owner_and_scheduler_actor_ids_never_expose_session_bearer_credentials(self):
        token = "live-owner-session-bearer-credential"
        job = self.service.start(self.vault, {"type": "owner", "id": token},
                                 account_id=self.account, run_async=False)
        self.assertNotIn(token, json.dumps(self.service.get(self.vault, job["id"], {self.account})))
        self.service.configure(self.vault, token, enabled=True, interval_seconds=60)
        self.remote = Mailbox()
        scheduled = self.service.scheduler_tick(time.time() + 120)
        self.assertEqual(len(scheduled), 1)
        self.await_worker()
        self.assertNotIn(token, json.dumps(scheduled))
        self.assertNotIn(token, json.dumps(self.service.scheduler_status(self.vault)))

    def test_owner_logout_preserves_schedules_and_independent_agent_worker(self):
        self.service.register_owner(self.vault, "owner", time.time() + 3600)
        self.service.configure(self.vault, "owner", enabled=True, interval_seconds=60)
        self.remote.block_uid = "1"
        job = self.service.start(self.vault, {"type": "agent", "id": 7}, account_id=self.account)
        self.assertTrue(self.remote.blocked.wait(5))
        self.service.unregister_owner("owner")
        self.assertEqual(self.service.owner_snapshots(self.vault), [])
        self.vault.close()
        self.assertEqual(self.service.scheduler_tick(time.time() + 120), [])
        observer = OgygiaStorage(self.vault.vault_path)
        observer.open("fixture-password")
        self.addCleanup(observer.close)
        self.assertFalse(self.service.scheduler_status(observer)["paused"])
        self.remote.release.set()
        self.await_worker()
        self.assertEqual(self.service.get(observer, job["id"])["status"], "completed")
        self.remote = Mailbox()
        scheduled = self.service.scheduler_tick(time.time() + 120)
        self.assertEqual(len(scheduled), 1)
        self.await_worker()
        self.assertEqual(self.service.get(observer, scheduled[0]["id"])["status"], "completed")
        self.service.unregister_service(self.service_vault)
        self.assertEqual(self.service.scheduler_tick(time.time() + 240), [])
        self.assertEqual(self.service.scheduler_status(observer)["pause_reason"], "service_unavailable")

    def test_key_maintenance_rejects_active_worker_and_allows_another_vault(self):
        self.remote.block_uid = "1"
        self.start()
        self.assertTrue(self.remote.blocked.wait(5))
        with self.assertRaises(SyncBusyError):
            with self.service.maintenance(self.vault):
                self.fail("Active worker key must not rotate")
        other = self.new_vault("maintenance")
        with self.service.maintenance(other):
            self.assertTrue(other.is_open)
        self.remote.release.set()
        self.await_worker()

    def test_scheduler_collision_pending_due_run_and_expiry(self):
        self.service.configure(self.vault, "owner", enabled=True, interval_seconds=60)
        future = time.time() + 120
        self.remote.block_uid = "1"
        self.start()
        self.assertTrue(self.remote.blocked.wait(5))
        self.assertEqual(self.service.scheduler_tick(future), [])
        self.remote.release.set()
        self.await_worker()
        self.remote = Mailbox()
        scheduled = self.service.scheduler_tick(future)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0]["initiator"]["type"], "scheduler")
        self.await_worker()
        status = self.service.scheduler_status(self.vault)
        self.assertEqual(status["last_job_id"], scheduled[0]["id"])
        self.assertEqual(status["last_job"]["status"], "completed")
        self.service.register_owner(self.vault, "owner", future + 1)
        expired = self.service.scheduler_tick(future + 80)
        self.assertEqual(len(expired), 1)
        self.await_worker()
        self.assertEqual(self.service.owner_snapshots(now=future + 80), [])
        self.assertFalse(self.service.scheduler_status(self.vault)["paused"])
        self.service.configure(self.vault, "owner", enabled=False)
        self.assertEqual(self.service.scheduler_tick(future + 200), [])
        self.assertEqual(self.service.scheduler_status(self.vault)["pause_reason"], "disabled")

    def test_special_use_wins_over_fallback_and_user_mapping_is_preserved(self):
        self.remote.listing.append(b'() "/" "Archive"')
        self.start(run_async=False)
        archive = next(row for row in self.vault.list_mailbox_roles(self.account) if row["role"] == "archive")
        self.assertEqual(archive["mailbox"], "Server archive")
        self.assertEqual(archive["source"], "special_use")
        self.vault.set_mailbox_role(self.account, "archive", "Personal archive", source="user")
        self.start(run_async=False)
        self.assertEqual(self.vault.get_mailbox_role(self.account, "archive"), "Personal archive")

    def archive(self, capabilities):
        self.vault.update_account(self.account, {"sync_archive": 1})
        self.remote.uids = ["1"]
        self.remote.capabilities = capabilities
        return self.start(run_async=False)

    def test_archive_move_preserves_unrelated_deleted_and_never_closes_selected_mailbox(self):
        job = self.archive((b"MOVE",))
        self.assertEqual(job["warnings"], [])
        self.assertIn(("MOVE", "1", '"Server archive"'), self.remote.commands)
        self.assertEqual(self.remote.deleted, {"99"})
        self.assertEqual(self.remote.uids, [])

    def test_archive_copy_requires_confirmation_and_uidplus_targeted_expunge(self):
        job = self.archive((b"UIDPLUS",))
        self.assertEqual(job["warnings"], [])
        self.assertIn(("COPY", "1", '"Server archive"'), self.remote.commands)
        self.assertIn(("EXPUNGE", "1"), self.remote.commands)
        self.assertEqual(self.remote.deleted, {"99"})

    def test_archive_unsupported_failed_copy_or_missing_copyuid_preserves_source(self):
        for mode in ("unsupported", "copy_failed", "unconfirmed"):
            with self.subTest(mode=mode):
                self.remote = Mailbox()
                self.remote.validity = {"unsupported": 101, "copy_failed": 102, "unconfirmed": 103}[mode]
                self.remote.copy_ok = mode != "copy_failed"
                self.remote.confirm_copy = mode != "unconfirmed"
                job = self.archive(()) if mode == "unsupported" else self.archive((b"UIDPLUS",))
                self.assertTrue(job["warnings"])
                self.assertEqual(self.remote.uids, ["1"])
                self.assertEqual(self.remote.deleted, {"99"})
                self.assertFalse(any(command[0] in {"STORE", "EXPUNGE"} for command in self.remote.commands))

    def test_archive_rejected_targeted_expunge_clears_only_our_deleted_flag(self):
        self.remote.expunge_ok = False
        job = self.archive((b"UIDPLUS",))
        self.assertTrue(job["warnings"])
        self.assertEqual(self.remote.uids, ["1"])
        self.assertEqual(self.remote.deleted, {"99"})

    def test_archive_raised_targeted_expunge_clears_only_our_deleted_flag(self):
        self.remote.expunge_exception = True
        self.remote.consume_uidvalidity = True
        job = self.archive((b"UIDPLUS",))
        self.assertTrue(job["warnings"])
        self.assertEqual(self.remote.uids, ["1"])
        self.assertEqual(self.remote.deleted, {"99"})
        self.assertIn(("STORE", "1", "-FLAGS.SILENT", "(\\Deleted)"), self.remote.commands)

    def test_archive_cleanup_never_uses_source_uid_after_identity_changes(self):
        self.remote.expunge_exception = True
        self.remote.identity_after_expunge_exception = 999
        job = self.archive((b"UIDPLUS",))
        self.assertTrue(job["warnings"])
        self.assertEqual(self.remote.uids, ["1"])
        self.assertEqual(self.remote.deleted, {"1", "99"})
        self.assertFalse(any(command[0] == "STORE" and command[2].startswith("-") for command in self.remote.commands))

    def test_archive_network_unavailable_keeps_warning_when_cleanup_cannot_run(self):
        self.remote.expunge_exception = True
        self.remote.disconnect_after_expunge_exception = True
        job = self.archive((b"UIDPLUS",))
        self.assertEqual(job["warnings"][0]["warning_code"], "archive_failed")
        self.assertEqual(self.remote.uids, ["1"])
        self.assertEqual(self.remote.deleted, {"1", "99"})
        self.assertFalse(any(command[0] == "STORE" and command[2].startswith("-") for command in self.remote.commands))

    def test_invalid_copyuid_acknowledgement_never_deletes_source(self):
        self.remote.copy_uid_ack = b"0 1 0"
        job = self.archive((b"UIDPLUS",))
        self.assertTrue(job["warnings"])
        self.assertEqual(self.remote.uids, ["1"])
        self.assertEqual(self.remote.deleted, {"99"})
        self.assertFalse(any(command[0] in {"STORE", "EXPUNGE"} for command in self.remote.commands))

    def test_archive_verifies_source_uidvalidity_before_mutation(self):
        original = self.remote.response
        calls = 0

        def response(code):
            nonlocal calls
            if code == "UIDVALIDITY":
                calls += 1
                if calls > 1:
                    return code, [b"999"]
            return original(code)

        self.remote.response = response
        job = self.archive((b"MOVE",))
        self.assertTrue(job["warnings"])
        self.assertFalse(any(command[0] == "MOVE" for command in self.remote.commands))
        self.assertEqual(self.remote.uids, ["1"])

    def test_message_import_failure_terminal_job_is_failed_with_retry_warning(self):
        with patch.object(OgygiaStorage, "store_synced_message", side_effect=RuntimeError("fixture-secret")):
            job = self.start(run_async=False)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["warnings"][0]["warning_code"], "message_import_failed")
        self.assertEqual(job["result"], {str(self.account): {"INBOX": 0}})
        self.assertNotIn("fixture-secret", json.dumps(job))

    def test_archive_failure_retains_preexisting_deleted_flag_on_target(self):
        for raised in (False, True):
            with self.subTest(expunge_raised=raised):
                self.remote = Mailbox()
                self.remote.validity = 100 + int(raised)
                self.remote.flags += b" \\Deleted"
                self.remote.deleted.add("1")
                self.remote.expunge_ok = False
                self.remote.expunge_exception = raised
                self.archive((b"UIDPLUS",))
                self.assertEqual(self.remote.deleted, {"1", "99"})
                self.assertFalse(any(command[0] == "STORE" and command[2].startswith("-") for command in self.remote.commands))

    def test_archive_refreshes_consumed_select_uidvalidity_response_before_source_mutation(self):
        self.remote.consume_uidvalidity = True
        self.vault.update_account(self.account, {"sync_mark_read": 1})
        job = self.archive((b"UIDPLUS",))
        self.assertEqual(job["warnings"], [])
        self.assertIn(("EXPUNGE", "1"), self.remote.commands)
        self.assertEqual(self.remote.deleted, {"99"})

    def test_imap_connections_have_bounded_io_timeout(self):
        engine = SyncEngine(self.vault, io_timeout=15)
        with patch("ogygia.sync.imaplib.IMAP4_SSL") as connect:
            engine._connect(self.vault.get_account(self.account))
        self.assertEqual(connect.call_args.kwargs["timeout"], 15.0)
        self.assertTrue(connect.call_args.kwargs["ssl_context"].check_hostname)


if __name__ == "__main__":
    unittest.main()
