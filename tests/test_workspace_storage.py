from __future__ import annotations

import json
import base64
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ogygia.local_read import _INDEXERS, _INDEXERS_LOCK
from ogygia.storage import OgygiaStorage, StorageBusyError, sqlcipher, _SCHEMA_VERSION
from ogygia.workspace_store import _SUMMARY


class WorkspaceStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = OgygiaStorage(Path(self.tmp.name) / "workspace.cbox")
        self.vault.open("disposable-test-password")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.vault.stop_search_index()
        self.vault._ensure_list_metadata_index(self.vault._get_conn())
        self.a = self.account("Allowed")
        self.b = self.account("Other")

    def account(self, name):
        return self.vault.add_account({"name": name, "imap_host": "imap.example.test", "imap_user": name + "@example.test"})

    def message(self, uid, account=None, **extra):
        return self.vault.store_email({"uid": uid, "account_id": self.a if account is None else account, "date": "2026-10-01T10:00:00Z", "subject": "Project status", "sender": "sender@example.test", "recipients": "to@example.test", "body": "private full body", **extra})

    def test_scope_precedes_count_and_paging_and_empty_scope(self):
        allowed = [self.message(str(i)) for i in range(3)]
        for i in range(8):
            self.message("other" + str(i), self.b)
        page = self.vault.query_messages(account_ids=[self.a], limit=2)
        self.assertEqual(page["count"], 3)
        self.assertEqual([m["id"] for m in page["items"]], list(reversed(allowed))[0:2])
        self.assertEqual(self.vault.count_messages(account_ids=[self.a]), 3)
        self.assertEqual(self.vault.count_messages({"subject": "Project"}, account_ids=[self.a]), 3)
        self.assertEqual(self.vault.count_messages({"is_read": False}, account_ids=[self.a]), 3)
        self.assertEqual(self.vault.query_messages(account_ids=[])["count"], 0)
        with self.assertRaises(PermissionError):
            self.vault.query_messages({"account_ids": [self.a, self.b]}, account_ids=[self.a])

    def test_label_page_reads_compact_metadata_and_tracks_edits(self):
        own = self.message("wide-row", labels="Review", body="large message " * 16000,
                           html_body="<p>large html</p>" * 16000)
        self.message("foreign-row", self.b, labels="Review")
        conn = self.vault._get_conn()
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            page = self.vault.query_messages({"labels": ["Review"], "all_folders": True},
                                             account_ids=[self.a], limit=1)
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(page["count"], 1)
        self.assertEqual([row["id"] for row in page["items"]], [own])
        self.assertNotIn("body", page["items"][0])
        summary_sql = next(sql for sql in statements if sql.startswith("SELECT " + _SUMMARY))
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + summary_sql)]
        self.assertTrue(any("COVERING INDEX idx_workspace_list_metadata" in step for step in plan), plan)
        self.vault.mark_read(own, True)
        self.vault.add_label(own, "Reviewed")
        self.vault.remove_label(own, "Review")
        updated = self.vault.query_messages({"label": "Reviewed"}, account_ids=[self.a])["items"][0]
        self.assertEqual(updated["id"], own)
        self.assertTrue(updated["is_read"])
        self.assertEqual(updated["labels"], "Reviewed")
        self.assertGreater(updated["workspace_revision"], page["items"][0]["workspace_revision"])
        self.assertEqual(self.vault.query_messages({"label": "Review"}, account_ids=[self.a])["count"], 0)

    def _drop_metadata_index(self):
        self.vault.stop_search_index()
        conn = self.vault._get_conn()
        conn.execute("DROP INDEX idx_workspace_list_metadata")
        conn.commit()

    def _wait_metadata_index(self):
        deadline = time.monotonic() + 5
        while not self.vault.search_index_status()["metadata_ready"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.vault.search_index_status()["metadata_ready"])
        self.vault.stop_search_index()

    def _assert_same_page(self, actual, expected):
        self.assertEqual(actual["items"], expected["items"])
        self.assertEqual(actual["count"], expected["count"])
        if expected["next_cursor"] is None:
            self.assertIsNone(actual["next_cursor"])
        else:
            self.assertEqual(self.vault._decode_cursor(actual["next_cursor"], "messages"),
                             self.vault._decode_cursor(expected["next_cursor"], "messages"))

    def _gate_actual_create(self, entered, release, connections=None, *, honor_stop=True, spill=False):
        original = OgygiaStorage._build_list_metadata_index
        wal_path = Path(str(self.vault.vault_path) + "-wal")
        initial_wal_bytes = [0]

        class ConnectionGate:
            def __init__(self, conn):
                self.conn = conn
                self.creating = False

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def execute(self, sql, *args):
                if "CREATE INDEX IF NOT EXISTS idx_workspace_list_metadata" in sql:
                    self.creating = True
                return self.conn.execute(sql, *args)

            def set_progress_handler(self, callback, interval):
                if callback is None:
                    return self.conn.set_progress_handler(None, interval)

                def progress():
                    spilled = not spill or (wal_path.exists() and wal_path.stat().st_size > initial_wal_bytes[0])
                    if self.creating and spilled and not release.is_set():
                        entered.set()
                        while not release.wait(0.01):
                            if honor_stop and callback():
                                return 1
                    return callback()

                return self.conn.set_progress_handler(progress, 100 if spill else interval)

        def build(storage, conn, stop):
            if connections is not None:
                connections.append(conn)
            if spill:
                conn.execute("PRAGMA cache_size=8")
                conn.execute("PRAGMA cache_spill=8")
                initial_wal_bytes[0] = wal_path.stat().st_size if wal_path.exists() else 0
            return original(storage, ConnectionGate(conn), stop)

        return patch.object(OgygiaStorage, "_build_list_metadata_index", build)

    def test_existing_schema_17_body_ready_cold_open_is_available_during_actual_metadata_create(self):
        for i in range(80):
            self.message("existing-" + str(i), labels="Review")
        self.message("foreign-existing", self.b, labels="Review")
        filters = {"all_folders": True, "labels": ["Review"]}
        expected = self.vault.query_messages(filters, account_ids=[self.a], limit=2)
        self._drop_metadata_index()
        checkpoint = self.vault._get_conn().execute("SELECT checkpoint FROM read_search_state").fetchone()[0]
        self.vault.close()
        entered, release = threading.Event(), threading.Event()
        try:
            with self._gate_actual_create(entered, release):
                started = time.monotonic()
                self.vault.open("disposable-test-password")
                self.assertLess(time.monotonic() - started, 2)
                self.assertTrue(entered.wait(3), "CREATE INDEX did not execute in the background")
                started = time.monotonic()
                status = self.vault.search_index_status(account_ids=[self.a])
                self.assertLess(time.monotonic() - started, 2)
                self.assertTrue(status["ready"])
                self.assertFalse(status["metadata_ready"])
                self.assertEqual(status["metadata_phase"], "building")
                self.assertEqual(status["total"], 80)
                started = time.monotonic()
                before = self.vault.query_messages(filters, account_ids=[self.a], limit=2)
                self.assertLess(time.monotonic() - started, 2)
                self._assert_same_page(before, expected)
                continuation = self.vault.query_messages(filters, account_ids=[self.a], limit=2, cursor=before["next_cursor"])
                self.assertEqual(self.vault.query_messages(filters, account_ids=[])["count"], 0)
                self.assertEqual(self.vault.count_messages(filters, account_ids=[self.a]), 80)
                release.set()
                self._wait_metadata_index()
                self._assert_same_page(self.vault.query_messages(filters, account_ids=[self.a], limit=2), expected)
                self._assert_same_page(self.vault.query_messages(filters, account_ids=[self.a], limit=2, cursor=before["next_cursor"]), continuation)
                self.assertEqual(self.vault._get_conn().execute("SELECT checkpoint FROM read_search_state").fetchone()[0], checkpoint)
        finally:
            release.set()
            self.vault.stop_search_index()

    def test_new_vault_schema_does_not_create_metadata_index_in_foreground(self):
        vault = OgygiaStorage(Path(self.tmp.name) / "new-background.cbox")
        try:
            with patch.object(OgygiaStorage, "start_search_index"):
                vault.open("disposable-test-password")
            self.assertFalse(vault._list_metadata_index_ready(vault._get_conn()))
            self.assertEqual(vault.query_messages()["items"], [])
            vault.start_search_index()
            deadline = time.monotonic() + 5
            while not vault.search_index_status()["metadata_ready"] and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(vault.search_index_status()["metadata_ready"])
        finally:
            vault.stop_search_index()
            vault.close()

    def test_cancelled_actual_metadata_create_rolls_back_and_reopens_cleanly(self):
        for i in range(80):
            self.message("cancel-" + str(i))
        expected = self.vault.query_messages(account_ids=[self.a], limit=2)
        self._drop_metadata_index()
        entered, release = threading.Event(), threading.Event()
        connections = []
        try:
            with self._gate_actual_create(entered, release, connections):
                self.vault.start_search_index()
                self.assertTrue(entered.wait(3))
                self.assertNotIn(connections[0], self.vault._connections)
                self.vault.stop_search_index()
                self.assertNotIn(connections[0], self.vault._connections)
                with self.assertRaises(sqlcipher.ProgrammingError):
                    connections[0].execute("SELECT 1")
                self.assertFalse(self.vault._list_metadata_index_ready(self.vault._get_conn()))
                self.assertIsNone(self.vault.search_index_status()["metadata_error_code"])
                self._assert_same_page(self.vault.query_messages(account_ids=[self.a], limit=2), expected)
                self.assertEqual(self.vault._get_conn().execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            release.set()
            self.vault.stop_search_index()
        self.vault.close()
        self.vault.open("disposable-test-password")
        self._wait_metadata_index()
        self._assert_same_page(self.vault.query_messages(account_ids=[self.a], limit=2), expected)
        self.assertEqual(self.vault._get_conn().execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_close_leaves_metadata_worker_owned_connections_for_explicit_stop(self):
        for i in range(80):
            self.message("deferred-close-" + str(i))
        self._drop_metadata_index()
        entered, release = threading.Event(), threading.Event()
        connections = []
        try:
            with self._gate_actual_create(entered, release, connections, honor_stop=False):
                self.vault.start_search_index()
                self.assertTrue(entered.wait(3))
                with _INDEXERS_LOCK:
                    thread = _INDEXERS[str(self.vault.vault_path.resolve()).casefold()][0]
                self.vault.close()
                self.assertFalse(self.vault.is_open)
                self.assertNotIn(connections[0], self.vault._connections)
                self.assertTrue(thread.is_alive())
                # Maintenance still refuses to proceed while an independent
                # worker's I/O opcode has not yet observed interruption.
                with patch.object(thread, "join"):
                    with self.assertRaisesRegex(RuntimeError, "not stopped safely"):
                        self.vault.stop_search_index()
                self.assertTrue(thread.is_alive())
                release.set()
                self.vault.stop_search_index()
                self.assertNotIn(connections[0], self.vault._connections)
                with self.assertRaises(sqlcipher.ProgrammingError):
                    connections[0].execute("SELECT 1")
        finally:
            release.set()
            self.vault.stop_search_index()

    def _open_raw_fixture(self):
        conn = sqlcipher.connect(str(self.vault.vault_path), check_same_thread=False)
        conn.execute("PRAGMA key='disposable-test-password'")
        conn.execute("PRAGMA cipher_compatibility=4")
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        return conn

    def test_delete_to_wal_keeps_scoped_reads_available_after_actual_index_spill(self):
        for i in range(80):
            self.message("spill-" + str(i), subject="M" * 8192, labels="Review")
        self.message("spill-foreign", self.b, labels="Review")
        _, private_key = self.vault.add_api_key({"name": "spill-read-fixture", "permissions": "read", "account_ids": str(self.a)})
        filters = {"all_folders": True, "labels": ["Review"]}
        expected = self.vault.query_messages(filters, account_ids=[self.a], limit=2)
        self._drop_metadata_index()
        self.vault.close()
        old = self._open_raw_fixture()
        try:
            self.assertEqual(old.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
        finally:
            old.close()
        entered, release = threading.Event(), threading.Event()
        connections = []
        try:
            with self._gate_actual_create(entered, release, connections, spill=True):
                started = time.monotonic()
                self.vault.open("disposable-test-password")
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(self.vault._get_conn().execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertTrue(entered.wait(5), "CREATE did not spill actual index pages to WAL")
                started = time.monotonic()
                status = self.vault.search_index_status(account_ids=[self.a])
                self._assert_same_page(self.vault.query_messages(filters, account_ids=[self.a], limit=2), expected)
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(status["total"], 80)
                self.assertTrue(status["ready"])
                self.assertFalse(status["metadata_ready"])
                with ThreadPoolExecutor(max_workers=1) as executor:
                    def cold_read():
                        mode = self.vault._get_conn().execute("PRAGMA journal_mode").fetchone()[0]
                        return (mode, self.vault.query_messages(filters, account_ids=[self.a], limit=2),
                                self.vault.search_index_status(account_ids=[self.a]))
                    mode, page, cold_status = executor.submit(cold_read).result(timeout=2)
                self.assertEqual(mode, "wal")
                self._assert_same_page(page, expected)
                self.assertEqual(cold_status["total"], 80)
                self.assertTrue(cold_status["ready"])
                self.assertFalse(cold_status["metadata_ready"])
                owner = OgygiaStorage(self.vault.vault_path)
                scoped = OgygiaStorage(self.vault.vault_path)
                try:
                    started = time.monotonic()
                    owner.open("disposable-test-password")
                    self._assert_same_page(owner.query_messages(filters, account_ids=[self.a], limit=2), expected)
                    self.assertLess(time.monotonic() - started, 2)
                    started = time.monotonic()
                    slot = scoped.open_with_private_key(private_key)
                    self.assertEqual(slot["permissions"], "read")
                    self.assertEqual(slot["account_ids"], str(self.a))
                    self._assert_same_page(scoped.query_messages(filters, account_ids=[self.a], limit=2), expected)
                    self.assertEqual(scoped.search_index_status(account_ids=[self.a])["total"], 80)
                    self.assertLess(time.monotonic() - started, 2)
                finally:
                    owner.close()
                    scoped.close()
                self.assertFalse(self.vault.search_index_status()["metadata_ready"])
                self.vault.stop_search_index()
                self.assertNotIn(connections[0], self.vault._connections)
                self.assertFalse(self.vault._list_metadata_index_ready(self.vault._get_conn()))
                self.assertEqual(self.vault._get_conn().execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(self.vault._get_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
        finally:
            release.set()
            self.vault.stop_search_index()
        self.vault.close()
        self.vault.open("disposable-test-password")
        self._wait_metadata_index()
        self.assertEqual(self.vault._get_conn().execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self._assert_same_page(self.vault.query_messages(filters, account_ids=[self.a], limit=2), expected)
        self.assertEqual(self.vault._get_conn().execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_busy_wal_transition_is_typed_and_retires_failed_open(self):
        self.message("wal-busy")
        self.vault.close()
        reader = self._open_raw_fixture()
        try:
            self.assertEqual(reader.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM emails").fetchone()
            with self.assertRaises(StorageBusyError):
                self.vault.open("disposable-test-password")
            self.assertFalse(self.vault.is_open)
            self.assertFalse(self.vault._connections)
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM emails").fetchone()[0], 1)
        finally:
            reader.rollback()
            reader.close()
        self.vault.open("disposable-test-password")
        self.assertEqual(self.vault._get_conn().execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_schema_16_still_initializes_read_tables_without_foreground_index_build(self):
        own = self.message("upgrade-owned", labels="Review")
        self.message("upgrade-foreign", self.b, labels="Review")
        self._drop_metadata_index()
        conn = self.vault._get_conn()
        conn.execute("DROP TABLE read_search_indexed")
        conn.execute("DROP TABLE read_search_state")
        conn.execute("UPDATE vault_meta SET value='16' WHERE key='schema_version'")
        conn.commit()
        self.vault.close()
        with patch.object(OgygiaStorage, "start_search_index"):
            self.vault.open("disposable-test-password")
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT value FROM vault_meta WHERE key='schema_version'").fetchone()[0], str(_SCHEMA_VERSION))
        self.assertEqual(conn.execute("SELECT phase FROM read_search_state").fetchone()[0], "pending")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM read_search_indexed").fetchone()[0], 0)
        self.assertFalse(self.vault._list_metadata_index_ready(conn))
        page = self.vault.query_messages({"labels": ["Review"]}, account_ids=[self.a])
        self.assertEqual(page["count"], 1)
        self.assertEqual(page["items"][0]["id"], own)
        self.vault.start_search_index()
        deadline = time.monotonic() + 5
        while not self.vault.search_index_status()["ready"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self._wait_metadata_index()
        self.assertTrue(self.vault.search_index_status()["ready"])
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_query_count_rich_filters_cc_and_all_folders(self):
        expected = self.message("match", folder="Archive", cc="copy@example.test", labels="Review", is_read=True, is_flagged=True, has_attachments=True)
        self.message("no-match")
        filters = {"all_folders": True, "folders": ["Archive"], "account_ids": [self.a], "recipient": "copy@example.test", "body": "private", "subject": "Project", "sender": "sender@", "is_read": True, "is_flagged": True, "labels": ["Review"], "has_attachment": True, "date_from": "2026-09-30", "date_to": "2026-10-01"}
        self.assertEqual(self.vault.count_messages(filters), 1)
        self.assertEqual(self.vault.query_messages(filters)["items"][0]["id"], expected)
        self.assertEqual(self.vault.email_count(search_to="copy@", all_folders=True), 1)
        self.assertEqual(self.vault.list_emails(search_to="copy@", all_folders=True)[0]["id"], expected)
        self.assertEqual(len(self.vault.list_emails(all_folders=True)), 2)
        self.assertEqual(self.vault.query_messages({"all_folders": True})["count"], 2)
        self.assertEqual(self.vault.count_messages({"all_folders": True, "has_attachment": False}), 1)

    def test_cursor_ties_snapshot_tampering_and_scope_binding(self):
        original = [self.message(str(i)) for i in range(5)]
        first = self.vault.query_messages(account_ids=[self.a], limit=2)
        decoded = base64.urlsafe_b64decode(first["next_cursor"] + "=" * (-len(first["next_cursor"]) % 4))
        self.assertNotIn(b'"maximum"', decoded)
        self.assertNotIn(b'"scope"', decoded)
        self.message("new")
        second = self.vault.query_messages(account_ids=[self.a], limit=2, cursor=first["next_cursor"])
        third = self.vault.query_messages(account_ids=[self.a], limit=2, cursor=second["next_cursor"])
        self.assertEqual([m["id"] for p in (first, second, third) for m in p["items"]], list(reversed(original)))
        self.assertEqual(second["count"], 5)
        self.assertIsNone(third["next_cursor"])
        with self.assertRaises(ValueError):
            self.vault.query_messages(account_ids=[self.b], cursor=first["next_cursor"])
        with self.assertRaises(ValueError):
            self.vault.query_messages(account_ids=[self.a], cursor="x" + first["next_cursor"])
        asc = self.vault.query_messages({"sort": "date_asc"}, account_ids=[self.a], limit=2)
        self.assertEqual([m["id"] for m in asc["items"]], original[:2])

    def test_substring_search_treats_wildcards_literally(self):
        self.message("one", subject="100% done")
        self.message("two", subject="1000 done")
        self.assertEqual(self.vault.count_messages({"subject": "100%"}), 1)

    def test_saved_views_are_durable_and_scope_safe(self):
        global_view = self.vault.save_saved_view({"name": "Global", "filters": {"all_folders": True}})
        limited = self.vault.save_saved_view({"name": "Mine", "filters": {"subject": "Project"}}, account_ids=[self.a])
        self.assertEqual(limited["filters"]["account_ids"], [self.a])
        self.assertEqual([v["id"] for v in self.vault.list_saved_views(account_ids=[self.a])], [limited["id"]])
        self.assertIsNone(self.vault.get_saved_view(global_view["id"], account_ids=[self.a]))
        with self.assertRaises(PermissionError):
            self.vault.delete_saved_view(global_view["id"], account_ids=[self.a])
        with self.assertRaises(PermissionError):
            self.vault.save_saved_view({"name": "Widen", "filters": {"account_ids": [self.b]}}, view_id=limited["id"], account_ids=[self.a])
        self.vault.close()
        self.vault.open("disposable-test-password")
        self.assertEqual(self.vault.get_saved_view(limited["id"])["name"], "Mine")
        self.vault.delete_saved_view(limited["id"], account_ids=[self.a])
        self.assertIsNone(self.vault.get_saved_view(limited["id"]))

    def test_thread_transitive_parents_siblings_references_and_collisions(self):
        root = self.message("root", message_id="<root@example.test>")
        child = self.message("child", message_id="<child@example.test>", in_reply_to="<root@example.test>")
        grandchild = self.message("grand", message_id="<grand@example.test>", references_="<child@example.test>")
        sibling = self.message("sibling", message_id="<sibling@example.test>", in_reply_to="<root@example.test>")
        duplicate = self.message("duplicate", message_id="<root@example.test>")
        unrelated = self.message("unrelated", message_id="<root@example.test.extra>")
        self.message("other-account", self.b, message_id="<root@example.test>")
        thread = self.vault.get_thread_for_email(grandchild, account_ids=[self.a])
        self.assertEqual({m["id"] for m in thread}, {root, child, grandchild, sibling, duplicate})
        self.assertNotIn(unrelated, {m["id"] for m in thread})
        self.assertEqual(len(self.vault.get_thread("<child@example.test>", self.a)), 5)
        with self.assertRaises(PermissionError):
            self.vault.get_thread_for_email(root, account_ids=[self.b])

    def test_batch_dryrun_bounded_snapshot_scope_and_atomic_validation(self):
        first, second = self.message("one"), self.message("two")
        foreign = self.message("foreign", self.b)
        request = {"selector": {"all_folders": True, "account_ids": [self.a]}, "action": "move", "value": "Review", "dry_run": True}
        preview = self.vault.bulk_messages(request, account_ids=[self.a])
        self.assertEqual(preview["changed"], 2)
        self.assertEqual(self.vault.get_email(first)["folder"], "INBOX")
        later = self.message("new-after-preview")
        applied = self.vault.bulk_messages({"message_ids": preview["message_ids"], "action": "move", "value": "Review"}, account_ids=[self.a])
        self.assertEqual(applied["changed"], 2)
        self.assertEqual(self.vault.get_email(later)["folder"], "INBOX")
        with self.assertRaises(PermissionError):
            self.vault.bulk_messages({"message_ids": [first, foreign], "action": "read"}, account_ids=[self.a])
        self.assertEqual(self.vault.get_email(first)["is_read"], 0)
        with self.assertRaises(ValueError):
            self.vault.bulk_messages({"selector": {"all_folders": True}, "action": "read", "max_items": 1}, account_ids=[self.a])
        with self.assertRaises(ValueError):
            self.vault.bulk_messages({"message_ids": [first, second], "action": "move", "value": ""})
        self.assertEqual(self.vault.get_email(first)["folder"], "Review")

    def test_batch_idempotency_durable_undo_and_optimistic_conflict(self):
        first, second = self.message("one"), self.message("two")
        request = {"message_ids": [first, second], "action": "read", "idempotency_key": "read-request"}
        operation = self.vault.bulk_messages(request, account_ids=[self.a])
        replay = self.vault.bulk_messages(request, account_ids=[self.a])
        self.assertTrue(replay["replayed"])
        self.assertEqual(operation["operation_id"], replay["operation_id"])
        with self.assertRaises(ValueError):
            self.vault.bulk_messages({**request, "action": "unread"}, account_ids=[self.a])
        # Even a write which changes back to the previous value is a conflict.
        self.vault.mark_flagged(second, True)
        self.vault.mark_flagged(second, False)
        self.vault.close()
        self.vault.open("disposable-test-password")
        with self.assertRaises(PermissionError):
            self.vault.undo_bulk(operation["operation_id"], account_ids=[self.b])
        undone = self.vault.undo_bulk(operation["operation_id"], account_ids=[self.a])
        self.assertEqual(undone["items"], [{"id": first, "status": "undone"}, {"id": second, "status": "conflict"}])
        self.assertEqual(self.vault.get_email(first)["is_read"], 0)
        self.assertEqual(self.vault.get_email(second)["is_read"], 1)
        self.assertTrue(self.vault.undo_bulk(operation["operation_id"], account_ids=[self.a])["replayed"])
        history = self.vault.list_operations(account_ids=[self.a])
        self.assertEqual(history[0]["operation_id"], operation["operation_id"])
        self.assertIsNotNone(history[0]["undone_at"])
        self.assertEqual(self.vault.list_operations(account_ids=[self.b]), [])

    def test_move_labels_read_and_undo_keep_aggregates(self):
        email_id = self.message("one", labels="Old")
        for action, value in (("read", None), ("move", "Review"), ("label_add", "New"), ("label_remove", "Old")):
            result = self.vault.bulk_messages({"message_ids": [email_id], "action": action, "value": value})
            self.assertEqual(result["changed"], 1)
            self.vault.undo_bulk(result["operation_id"])
            self.assertEqual(self.vault.get_email(email_id)["folder"], "INBOX")
            self.assertEqual(self.vault.get_email(email_id)["labels"], "Old")
            folders = {f["name"]: f for f in self.vault.list_folders(self.a)}
            self.assertEqual(folders["INBOX"]["message_count"], 1)
            self.assertEqual(folders["INBOX"]["unread_count"], 1)
            self.assertEqual(self.vault.list_labels(self.a), ["Old"])
            self.assertEqual(self.vault.count_messages({"label": "Old"}), 1)

    def test_legacy_trash_spam_restore_and_missing_id_keep_counts_and_labels(self):
        email_id = self.message("one", labels="Restored")
        self.vault.phantom_email(email_id)
        self.assertEqual(self.vault.list_labels(self.a), [])
        self.vault.delete_email(email_id)
        self.vault.delete_email(email_id)
        self.vault.delete_email(999999)
        folders = {f["name"]: f for f in self.vault.list_folders(self.a)}
        self.assertEqual(folders["Trash"]["message_count"], 1)
        self.assertEqual(folders["Trash"]["unread_count"], 1)
        self.assertEqual(self.vault.list_labels(self.a), ["Restored"])
        self.vault.phantom_email(email_id)
        self.vault.mark_spam(email_id)
        self.vault.mark_spam(email_id)
        self.vault.mark_spam(999999)
        folders = {f["name"]: f for f in self.vault.list_folders(self.a)}
        self.assertEqual(folders["Trash"]["message_count"], 0)
        self.assertEqual(folders["Spam"]["message_count"], 1)
        self.assertEqual(self.vault.list_labels(self.a), ["Restored"])

    def test_hard_delete_account_and_reset_remove_attachments(self):
        email_id = self.message("one")
        self.vault.store_attachment(email_id, {"filename": "one.txt", "data": b"one"})
        conn = self.vault._get_conn()
        conn.execute("UPDATE emails SET is_deleted=1 WHERE id=?", (email_id,))
        conn.commit()
        self.assertEqual(self.vault.reset_deleted_emails(self.a), 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0], 0)
        second = self.message("two")
        self.vault.store_attachment(second, {"filename": "two.txt", "data": b"two"})
        self.vault.delete_account(self.a)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0], 0)

    def rule(self, name, field, value, label):
        return self.vault.add_filter({"name": name, "account_id": self.a, "criteria": json.dumps({"field": field, "op": "contains", "value": value}), "action": "label", "action_value": label})

    def test_filter_index_cumulative_rules_preview_and_apply(self):
        first = self.rule("first", "subject", "Project", "First")
        second = self.rule("second", "labels", "First", "Second")
        email_id = self.message("one")
        preview = self.vault.preview_filters({"message_ids": [email_id], "filter_ids": [first, second]}, account_ids=[self.a])
        self.assertEqual(preview["items"][0]["after"]["labels"], "First,Second")
        self.assertEqual(self.vault.list_labels(self.a), [])
        self.vault.apply_existing_filters({"message_ids": [email_id], "filter_ids": [first, second]}, account_ids=[self.a])
        self.assertEqual(self.vault.list_labels(self.a), ["First", "Second"])
        self.assertEqual(self.vault.count_messages({"label": "Second"}), 1)
        fresh = self.message("two")
        self.vault.apply_filters(fresh, self.a)
        self.assertEqual(self.vault.get_email(fresh)["labels"], "First,Second")
        self.assertEqual(self.vault.count_messages({"label": "Second"}), 2)

    def test_events_scope_local_import_privacy_and_retention_resync(self):
        own = self.message("own")
        self.message("foreign", self.b)
        self.vault.mark_read(own)
        self.vault.append_event("job.progress", account_id=self.a, payload={"job_id": "job", "body": "secret body", "credential": "secret", "state": "running"})
        page = self.vault.list_events(account_ids=[self.a], limit=1)
        initial_cursor = page["events"][0]["cursor"]
        self.assertEqual(len(page["events"]), 1)
        rest = self.vault.list_events(account_ids=[self.a], cursor=page["next_cursor"])
        self.assertTrue(all(event["account_id"] == self.a for event in rest["events"]))
        self.assertNotIn("secret", json.dumps(rest))
        self.assertTrue(any(event["kind"] == "message.updated" for event in rest["events"]))
        for index in range(4):
            self.vault.append_event("job.progress", account_id=self.b, payload={"count": index})
        self.vault.prune_events(retention=2)
        expired = self.vault.list_events(account_ids=[self.a], cursor=initial_cursor)
        self.assertTrue(expired["resync_required"])
        self.assertEqual(expired["events"], [])
        with self.assertRaises(ValueError):
            self.vault.list_events(account_ids=[self.b], cursor=expired["next_cursor"])

    def test_event_trigger_retention_is_bounded_and_unrelated_events_advance_cursor(self):
        self.message("own")
        first = self.vault.list_events(account_ids=[self.a])
        cursor = first["next_cursor"]
        conn = self.vault._get_conn()
        conn.executemany("INSERT INTO workspace_events(kind,account_id,payload,created_at) VALUES('message.imported',?,'{}','2026-10-01T00:00:00Z')", [(self.b,)] * 10005)
        conn.commit()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM workspace_events").fetchone()[0], 10000)
        expired = self.vault.list_events(account_ids=[self.a], cursor=cursor)
        self.assertTrue(expired["resync_required"])
        current = self.vault.list_events(account_ids=[self.a], cursor=expired["next_cursor"])
        self.assertFalse(current["resync_required"])
        self.assertEqual(current["events"], [])

    def test_import_rollback_leaves_no_identity_attachment_or_event(self):
        original = self.vault.store_attachment
        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("fixture attachment failure")
        self.vault.store_attachment = fail
        with self.assertRaises(RuntimeError):
            self.vault.store_synced_message({"email": {"account_id": self.a, "uid": "atomic", "folder": "INBOX"}, "attachments": [{"filename": "one.txt", "data": b"one"}]})
        self.vault.store_attachment = original
        self.assertFalse(self.vault.has_uid("atomic", self.a))
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM attachments").fetchone()[0], 0)
        self.assertEqual(self.vault.list_events(account_ids=[self.a])["events"], [])

    def test_query_and_event_snapshots_preserve_callers_transaction(self):
        conn = self.vault._get_conn()
        conn.execute("BEGIN IMMEDIATE")
        self.vault.append_event("job.progress", account_id=self.a, payload={"job_id": "uncommitted"}, _commit=False)
        self.assertEqual(len(self.vault.list_events(account_ids=[self.a])["events"]), 1)
        self.vault.query_messages(account_ids=[self.a])
        self.assertTrue(conn.in_transaction)
        conn.rollback()
        self.assertEqual(self.vault.list_events(account_ids=[self.a])["events"], [])

    def test_sync_import_transaction_event_attachment_and_uid_atomicity(self):
        parsed = {"email": {"account_id": self.a, "uid": "sync", "folder": "INBOX", "body": "private"}, "attachments": [{"filename": "one.txt", "data": b"one"}]}
        email_id = self.vault.store_synced_message(parsed)
        self.assertIsNone(self.vault.store_synced_message(parsed))
        self.assertEqual(len(self.vault.get_attachments(email_id)), 1)
        self.assertEqual(sum(e["kind"] == "message.imported" for e in self.vault.list_events(account_ids=[self.a])["events"]), 1)

    def test_v15_migration_backfill_owner_and_private_key_idempotent(self):
        email_id = self.message("old", message_id="<old@example.test>", labels="Existing")
        conn = self.vault._get_conn()
        conn.execute("DELETE FROM email_labels")
        conn.execute("DELETE FROM label_usage")
        conn.execute("DELETE FROM email_thread_tokens")
        conn.execute("UPDATE folders SET message_count=42,unread_count=42")
        self.vault.set_meta("schema_version", "15")
        self.vault.close()
        self.vault.open("disposable-test-password")
        from ogygia.storage import _SCHEMA_VERSION
        self.assertEqual(self.vault.get_meta("schema_version"), str(_SCHEMA_VERSION))
        self.assertEqual(self.vault.count_messages({"label": "Existing"}), 1)
        self.assertEqual(len(self.vault.get_thread_for_email(email_id)), 1)
        self.assertEqual(next(f for f in self.vault.list_folders(self.a) if f["name"] == "INBOX")["message_count"], 1)
        try:
            from nacl.public import PrivateKey  # noqa: F401
        except ImportError:
            self.skipTest("PyNaCl unavailable for key-open path")
        _, key = self.vault._keyring.add_key_slot("disposable-test-password", "test", "read", str(self.a))
        self.vault.set_meta("schema_version", "15")
        self.vault.close()
        self.vault.open_with_private_key(key)
        self.assertEqual(self.vault.get_meta("schema_version"), str(_SCHEMA_VERSION))
        self.assertEqual(self.vault.list_labels(self.a), ["Existing"])
        self.vault.close()
        self.vault.open_with_private_key(key)
        self.assertEqual(self.vault.count_messages({"label": "Existing"}), 1)

    def test_mailbox_mapping_and_clone_survive_owner_lock(self):
        self.vault.set_mailbox_role(self.a, "archive", "Server Archive", "special_use")
        self.vault.set_mailbox_role(self.a, "archive", "User Archive", "user")
        self.assertEqual(self.vault.get_mailbox_role(self.a, "archive"), "User Archive")
        clone = self.vault.clone_open()
        self.addCleanup(clone.close)
        self.vault.close()
        self.assertEqual(clone.get_mailbox_role(self.a, "archive"), "User Archive")
        self.assertEqual(len(clone.list_accounts()), 2)

    def test_account_role_settings_roundtrip_clear_and_atomic_validation(self):
        created = self.vault.add_account({"name": "Mapped", "imap_host": "imap.example.test", "imap_user": "mapped@example.test", "mailbox_roles": {"archive": "Configured Archive"}})
        self.assertEqual(self.vault.get_account(created)["mailbox_roles"], {"archive": "Configured Archive"})
        self.vault.set_mailbox_role(created, "archive", "Server Archive", "special_use")
        self.vault.update_account(created, {"mailbox_roles": {"archive": "Updated Archive", "trash": "Deleted"}})
        self.assertEqual(self.vault.get_mailbox_role(created, "archive"), "Updated Archive")
        self.assertEqual(next(a for a in self.vault.list_accounts() if a["id"] == created)["mailbox_roles"], {"archive": "Updated Archive", "trash": "Deleted"})
        with self.assertRaises(ValueError):
            self.vault.update_account(created, {"name": "Must not write", "mailbox_roles": {"invalid-role": "x"}})
        self.assertEqual(self.vault.get_account(created)["name"], "Mapped")
        count = len(self.vault.list_accounts())
        with self.assertRaises(ValueError):
            self.vault.add_account({"imap_host": "imap.example.test", "imap_user": "invalid@example.test", "mailbox_roles": {"archive": "bad\nmailbox"}})
        self.assertEqual(len(self.vault.list_accounts()), count)
        self.vault.update_account(created, {"mailbox_roles": {"archive": ""}})
        self.assertEqual(self.vault.get_account(created)["mailbox_roles"], {"trash": "Deleted"})
        self.assertEqual(self.vault.get_mailbox_role(created, "archive"), "Server Archive")


if __name__ == "__main__":
    unittest.main()
