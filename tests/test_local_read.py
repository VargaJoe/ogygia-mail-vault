"""Encrypted READ fixtures: indexing/resume, MIME, isolation and byte ranges."""
from __future__ import annotations

import base64
import io
import json
import mailbox
import tempfile
import threading
import time
import unittest
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from ogygia.local_read import (
    ExportQuotaExceeded, ExportTooLarge, LocalReadStorageMixin, install_routes,
    mbox_record, shutdown_search_indexes,
)
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER, sqlcipher
from ogygia.workspace_api import WorkspaceContext


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires a real SQLCipher fixture")
class LocalReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "read.cbox"
        # Also runnable while parent integration hooks are still being patched.
        storage_type = OgygiaStorage if issubclass(OgygiaStorage, LocalReadStorageMixin) else type("ReadFixture", (LocalReadStorageMixin, OgygiaStorage), {})
        self.vault = storage_type(self.path)
        self.vault.open("disposable-read-fixture")
        self.vault.stop_search_index()
        self.vault._init_local_read_schema(self.vault._get_conn())
        self.a = self.vault.add_account({"name": "Allowed", "imap_host": "imap.example.test", "imap_user": "a@example.test"})
        self.b = self.vault.add_account({"name": "Foreign", "imap_host": "imap.example.test", "imap_user": "b@example.test"})
        self.serial = 0
        self.owner = {"type": "owner", "id": "fixture-owner"}
        self.agent = {"type": "api_key", "id": "fixture-agent"}
        self.first = self.message("allowed body", self.a)
        self.foreign = self.message("foreign private body", self.b)
        self.app = FastAPI()

        def context(request: Request, permission: str):
            authorization = request.headers.get("authorization")
            if request.url.path.startswith("/agent/"):
                if authorization not in {"Bearer read", "Bearer sync", "Bearer other"}:
                    raise HTTPException(401, "Invalid bearer")
                if authorization == "Bearer sync":
                    raise HTTPException(403, "Read permission required")
                identity = self.agent if authorization == "Bearer read" else {"type": "api_key", "id": "other-agent"}
                return WorkspaceContext(self.vault, {self.a}, identity, {"read"})
            return WorkspaceContext(self.vault, None, self.owner, {"read"})

        install_routes(self.app, context)
        self.client = TestClient(self.app)
        self.headers = {"Authorization": "Bearer read"}

    def tearDown(self):
        self.vault.stop_search_index()
        self.vault.close()
        self.tmp.cleanup()

    def message(self, body="", account=None, **kwargs):
        self.serial += 1
        data = {"uid": f"INBOX/{self.serial}", "account_id": self.a if account is None else account,
                "subject": f"Fixture {self.serial}", "sender": "Sender <sender@example.test>",
                "recipients": "recipient@example.test", "received_date": "2026-10-02T12:00:00",
                "body": body, **kwargs}
        email_id = self.vault.store_email(data)
        if "raw_mime" in data:
            conn = self.vault._get_conn()
            self.vault._store_raw_mime(conn, email_id, data["raw_mime"])
            conn.commit()
        return email_id

    def legacy_index(self):
        conn = self.vault._get_conn()
        with conn:
            conn.execute("DELETE FROM read_search_tokens")
            conn.execute("DELETE FROM read_search_trigrams")
            conn.execute("DELETE FROM read_search_indexed")
            conn.execute("UPDATE read_search_state SET phase='pending',checkpoint=0")

    def test_metadata_create_failure_does_not_strand_body_backfill(self):
        self.legacy_index()
        conn = self.vault._get_conn()
        conn.execute("DROP INDEX IF EXISTS idx_workspace_list_metadata")
        conn.commit()
        original = type(self.vault)._build_list_metadata_index
        denied_create = threading.Event()

        def deny_metadata_create(worker, connection, stop):
            def authorize(action, name, *_):
                if action == sqlcipher.SQLITE_CREATE_INDEX and name == "idx_workspace_list_metadata":
                    denied_create.set()
                    return sqlcipher.SQLITE_DENY
                return sqlcipher.SQLITE_OK

            connection.set_authorizer(authorize)
            try:
                return original(worker, connection, stop)
            finally:
                # pysqlcipher3 accepts None but leaves a broken authorizer
                # installed. An allow callback is portable across both drivers.
                connection.set_authorizer(lambda *_: sqlcipher.SQLITE_OK)

        with patch.object(type(self.vault), "_build_list_metadata_index", deny_metadata_create):
            self.vault.start_search_index()
            deadline = time.monotonic() + 5
            while not self.vault.search_index_status()["ready"] and time.monotonic() < deadline:
                time.sleep(0.01)
            self.vault.stop_search_index()
        status = self.client.get("/agent/search/status", headers=self.headers).json()
        self.assertTrue(denied_create.is_set(), "The real CREATE INDEX was not denied")
        self.assertTrue(status["ready"])
        self.assertEqual(status["total"], 1)
        self.assertFalse(status["metadata_ready"])
        self.assertEqual(status["metadata_phase"], "error")
        self.assertEqual(status["metadata_error_code"], "index_build_failed")
        self.assertIsNone(status["error_code"])
        self.assertEqual(self.vault.query_messages({"full_text": "allowed"}, account_ids=[self.a])["items"][0]["id"], self.first)
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_literal_substrings_survive_index_and_partial_backfill(self):
        bodies = ['xx Alpha Beta xx', 'literal 100%_\\ value', 'ÁRVÍZ árvíz', 'ab', 'Quoted "needle" data', 'ÁRVÍZ elsewhere', 'foo\x00bar', 'a   b', 'line\nbreak', 'emoji 😀😀😀 test']
        for body in bodies:
            self.message(body)
        filters = ['Alpha', 'pha B', '100%_\\', 'ÁRV', 'árv', 'ab', '"needle"', 'foo\x00bar', '%', '_', '\\', '   ', 'e\nb', '😀😀😀']
        conn = self.vault._get_conn()
        expected = {}
        for term in filters:
            literal = term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            expected[term] = {row[0] for row in conn.execute("SELECT id FROM emails WHERE account_id=? AND body LIKE ? ESCAPE '\\'", (self.a, '%' + literal + '%'))}
        for phase in ("ready", "partial", "complete"):
            if phase == "partial":
                self.legacy_index()
                self.vault.index_search_batch(batch_size=2)
            elif phase == "complete":
                while self.vault.index_search_batch(batch_size=2):
                    pass
            for term in filters:
                with self.subTest(phase=phase, term=term):
                    result = self.vault.query_messages({"body": term}, account_ids=[self.a])
                    self.assertEqual({item["id"] for item in result["items"]}, expected[term])
                    self.assertEqual(result["count"], len(expected[term]))

    def test_checkpoint_resume_and_scoped_progress(self):
        for index in range(5):
            self.message(f"resume {index}")
        self.legacy_index()
        self.assertEqual(self.vault.index_search_batch(batch_size=2), 2)
        checkpoint = self.vault._get_conn().execute("SELECT checkpoint FROM read_search_state").fetchone()[0]
        self.assertGreater(checkpoint, 0)
        self.vault.close()
        with patch.object(type(self.vault), "start_search_index"):
            self.vault.open("disposable-read-fixture")
        self.assertEqual(self.vault._get_conn().execute("SELECT checkpoint FROM read_search_state").fetchone()[0], checkpoint)
        while self.vault.index_search_batch(batch_size=2):
            pass
        status = self.vault.search_index_status(account_ids=[self.a])
        self.assertEqual(status["total"], 6)
        self.assertEqual(status["indexed"], 6)
        self.assertTrue(status["ready"])
        self.assertNotIn("checkpoint", status)
        self.assertNotIn("updated_at", status)

    def test_full_text_is_explicit_and_pending_is_409(self):
        token = self.message("winter avalanche")
        self.assertEqual(self.vault.count_messages({"body": "alan"}, account_ids=[self.a]), 1)
        self.assertEqual(self.vault.count_messages({"full_text": "alan"}, account_ids=[self.a]), 0)
        result = self.client.post("/agent/search/query", headers=self.headers, json={"full_text": "avalanche"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual([item["id"] for item in result.json()["items"]], [token])
        self.assertEqual(self.client.post("/agent/search/query", headers=self.headers, json={"full_text": '"'}).status_code, 400)
        self.legacy_index()
        pending = self.client.post("/agent/search/query", headers=self.headers, json={"full_text": "avalanche"})
        self.assertEqual(pending.status_code, 409)
        self.assertEqual(pending.json()["detail"]["code"], "search_index_building")

    def test_concurrent_imports_and_backfill_remain_atomic(self):
        for index in range(12):
            self.message(f"legacy {index}")
        self.legacy_index()
        failures = []

        def importer():
            try:
                for index in range(10):
                    self.vault.store_synced_message({"email": {"uid": f"concurrent/{index}", "account_id": self.a,
                        "received_date": "2026-10-02", "body": "concurrent imported needle", "folder": "INBOX"},
                        "attachments": [{"filename": "fixture.bin", "data": b"fixture"}]})
            except Exception as exc:
                failures.append(exc)

        thread = threading.Thread(target=importer)
        thread.start()
        while self.vault.index_search_batch(batch_size=2):
            pass
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(self.vault.count_messages({"body": "imported needle"}, account_ids=[self.a]), 10)
        self.assertTrue(self.vault.search_index_status(account_ids=[self.a])["ready"])
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM read_search_tokens").fetchone()[0], conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0])

    def test_background_builder_stops_and_resumes(self):
        for index in range(20):
            self.message(f"background {index}")
        self.legacy_index()
        self.vault.start_search_index()
        deadline = time.monotonic() + 5
        while not self.vault.search_index_status()["ready"] and time.monotonic() < deadline:
            time.sleep(0.02)
        self.vault.stop_search_index()
        self.assertTrue(self.vault.search_index_status()["ready"])

    def test_secondary_handle_close_does_not_cancel_primary_backfill(self):
        for index in range(4):
            self.message(f"two handles {index}")
        self.legacy_index()
        secondary = type(self.vault)(self.path)
        with patch.object(type(self.vault), "start_search_index"):
            secondary.open("disposable-read-fixture")
        entered, release = threading.Event(), threading.Event()
        original_batch = type(self.vault).index_search_batch

        def delayed_batch(worker):
            entered.set()
            release.wait(3)
            return original_batch(worker, batch_size=1)

        try:
            with patch.object(type(self.vault), "index_search_batch", delayed_batch):
                self.vault.start_search_index()
                self.assertTrue(entered.wait(2))
                secondary.close()
                release.set()
                deadline = time.monotonic() + 3
                while not self.vault.search_index_status()["ready"] and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.vault.search_index_status()["ready"])
        finally:
            release.set()
            self.vault.stop_search_index()
            secondary.close()

    def test_creator_close_keeps_index_alive_and_maintenance_can_stop_it(self):
        self.legacy_index()
        entered, release = threading.Event(), threading.Event()
        original = type(self.vault).index_search_batch

        def delayed_batch(worker):
            entered.set()
            release.wait(5)
            return original(worker, batch_size=1)

        observer = type(self.vault)(self.path)
        with patch.object(type(self.vault), "start_search_index"):
            observer.open("disposable-read-fixture")
        try:
            with patch.object(type(self.vault), "index_search_batch", delayed_batch):
                self.vault.start_search_index()
                self.assertTrue(entered.wait(2))
                self.vault.close()
                release.set()
                deadline = time.monotonic() + 5
                while not observer.search_index_status()["ready"] and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(observer.search_index_status()["ready"])
            observer.stop_search_index()
            conn = observer._get_conn()
            conn.execute("DELETE FROM read_search_indexed")
            conn.execute("UPDATE read_search_state SET phase='pending',checkpoint=0")
            conn.execute("DROP INDEX IF EXISTS idx_workspace_list_metadata")
            conn.commit()
            entered.clear()

            def maintenance_wait(worker, connection, stop):
                entered.set()
                stop.wait(5)

            with patch.object(type(self.vault), "_build_list_metadata_index", maintenance_wait):
                observer.start_search_index()
                self.assertTrue(entered.wait(2))
                observer.close()
                # Path-wide stop works even after its request handle closed.
                observer.stop_search_index()
            from ogygia.local_read import _INDEXERS
            self.assertNotIn(str(self.path.resolve()).casefold(), _INDEXERS)
        finally:
            release.set()
            observer.stop_search_index()
            observer.close()

    def test_process_shutdown_drains_index_after_its_request_handle_closed(self):
        self.legacy_index()
        conn = self.vault._get_conn()
        conn.execute("DROP INDEX IF EXISTS idx_workspace_list_metadata")
        conn.commit()
        entered = threading.Event()

        def until_shutdown(worker, connection, stop):
            entered.set()
            stop.wait(5)

        with patch.object(type(self.vault), "_build_list_metadata_index", until_shutdown):
            self.vault.start_search_index()
            self.assertTrue(entered.wait(2))
            self.vault.close()
            shutdown_search_indexes()
        from ogygia.local_read import _INDEXERS
        self.assertNotIn(str(self.path.resolve()).casefold(), _INDEXERS)
        with patch.object(type(self.vault), "start_search_index"):
            self.vault.open("disposable-read-fixture")
        self.assertEqual(self.vault._get_conn().execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_sync_raw_mime_and_attachments_rollback_together_on_failure(self):
        raw = b"Subject: sync fixture\r\n\r\noriginal imported bytes\r\n"
        parsed = {"email": {"uid": "atomic/1", "account_id": self.a, "folder": "INBOX",
                  "received_date": "2026-10-02", "body": "atomic fixture", "raw_mime": raw},
                  "attachments": [{"filename": "fixture.bin", "data": b"attachment fixture"}]}
        with patch.object(self.vault, "store_attachment", side_effect=RuntimeError("fixture interruption")):
            with self.assertRaises(RuntimeError):
                self.vault.store_synced_message(parsed)
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM emails WHERE uid='atomic/1'").fetchone()[0], 0)
        email_id = self.vault.store_synced_message(parsed)
        self.assertEqual(self.vault.get_original_mime_scoped(email_id, account_ids=[self.a]), raw)
        self.assertEqual(self.vault.count_messages({"body": "atomic fixture"}, account_ids=[self.a]), 1)
        self.assertIsNone(self.vault.store_synced_message(parsed))
        self.assertEqual(len(self.vault.get_attachments_scoped(email_id, account_ids=[self.a])), 1)

    def test_content_is_account_scoped_before_retrieval(self):
        traces = []
        self.vault._get_conn().set_trace_callback(traces.append)
        with self.assertRaises(PermissionError):
            self.vault.get_email_scoped(self.foreign, account_ids=[self.a])
        with self.assertRaises(PermissionError):
            self.vault.get_original_mime_scoped(self.foreign, account_ids=[self.a])
        self.assertFalse(any("SELECT e.*" in sql or "SELECT r.mime" in sql for sql in traces))
        metadata = self.vault.get_email_scoped(self.first, account_ids=[self.a], include_content=False)
        self.assertNotIn("body", metadata)
        self.assertNotIn("html_body", metadata)

    def test_raw_original_download_is_byte_exact(self):
        raw = b'From: x@example.test\r\nSubject: =?utf-8?q?Raw?=\r\nMIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nFrom content\r\n\xff\x00\r\n'
        email_id = self.message("decoded", raw_mime=raw)
        result = self.client.get(f"/agent/messages/{email_id}/raw/download", headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.content, raw)
        self.assertEqual(result.headers["x-ogygia-mime-provenance"], "original")
        metadata = self.client.get(f"/api/messages/{email_id}/raw").json()
        self.assertTrue(metadata["original_mime_available"])
        self.assertEqual(metadata["provenance"], "original")
        self.assertEqual(self.client.get(f"/agent/messages/{self.foreign}/raw/download", headers=self.headers).status_code, 403)

    def test_legacy_mime_reconstruction_preserves_html_and_related_attachments(self):
        email_id = self.message("plain fixture", html_body='<p>HTML fixture<img src="cid:fixture"></p>', subject="Unicode árvíz")
        attachment_id = self.vault.store_attachment(email_id, {"filename": "image.png", "content_type": "image/png", "content_id": "fixture", "data": b"image data"})
        self.vault.store_attachment(email_id, {"filename": "doc.bin", "content_type": "application/octet-stream", "data": b"binary\x00data"})
        raw, provenance = self.vault.message_eml(email_id, account_ids=[self.a])
        parsed = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(provenance, "reconstructed")
        self.assertEqual(parsed["X-Ogygia-MIME-Provenance"], "reconstructed")
        self.assertEqual(parsed["Subject"], "Unicode árvíz")
        self.assertIn("plain fixture", parsed.get_body(preferencelist=("plain",)).get_content())
        self.assertIn("HTML fixture", parsed.get_body(preferencelist=("html",)).get_content())
        parts = {part.get_filename(): part for part in parsed.walk() if part.get_filename()}
        self.assertEqual(parts["image.png"].get_payload(decode=True), b"image data")
        self.assertEqual(parts["image.png"]["Content-ID"], "<fixture>")
        self.assertEqual(parts["image.png"].get_content_disposition(), "inline")
        self.assertEqual(parts["doc.bin"].get_payload(decode=True), b"binary\x00data")

    def test_mbox_escape_and_parseable_message_count(self):
        raw = b"From: Sender <sender@example.test>\nDate: Fri, 02 Oct 2026 12:00:00 +0000\nSubject: fixture\n\nFrom raw\n>From quoted\n>>From twice\n"
        record = mbox_record(raw)
        self.assertIn(b"\n>From raw\n>>From quoted\n>>>From twice\n", record)
        target = Path(self.tmp.name) / "fixture.mbox"
        target.write_bytes(record + record)
        box = mailbox.mbox(target, create=False)
        try:
            self.assertEqual(len(box), 2)
            self.assertEqual([message["Subject"] for message in box], ["fixture", "fixture"])
        finally:
            box.close()

    def test_bounded_export_encrypted_spool_and_principal_scope(self):
        raw = b"From: x@example.test\r\nSubject: original\r\n\r\noriginal marker READ-SECRET-MARKER\r\n"
        original_id = self.message("decoded", raw_mime=raw)
        export = self.vault.create_read_export(initiator=self.agent, account_ids=[self.a], message_ids=[self.first, original_id], format="eml")
        download = self.vault.get_read_export(export["id"], initiator=self.agent, account_ids=[self.a], include_content=True)
        with zipfile.ZipFile(io.BytesIO(download["content"])) as archive:
            names = [name for name in archive.namelist() if name.endswith(".eml")]
            contents = [archive.read(name) for name in names]
            self.assertIn(raw, contents)
            manifest = json.loads(archive.read("ogygia-export.json"))
            self.assertEqual({item["provenance"] for item in manifest["messages"]}, {"original", "reconstructed"})
        with self.assertRaises(KeyError):
            self.vault.get_read_export(export["id"], initiator=self.owner, account_ids=None)
        traces = []
        self.vault._get_conn().set_trace_callback(traces.append)
        with self.assertRaises(PermissionError):
            self.vault.get_read_export(export["id"], initiator=self.agent, account_ids=[], include_content=True)
        self.assertFalse(any(sql.startswith("SELECT content ") for sql in traces))
        self.assertNotIn(b"READ-SECRET-MARKER", self.path.read_bytes())
        with self.assertRaises(ExportTooLarge):
            self.vault.create_read_export(initiator=self.agent, account_ids=[self.a], filters={}, max_items=1)
        with self.assertRaises(PermissionError):
            self.vault.create_read_export(initiator=self.agent, account_ids=[self.a], message_ids=[self.first, self.foreign])

    def test_export_byte_bound_checked_before_content_retrieval(self):
        email_id = self.message("small")
        with patch("ogygia.local_read.MAX_EXPORT_BYTES", 5), patch.object(self.vault, "message_eml") as load:
            with self.assertRaises(ExportTooLarge):
                self.vault.create_read_export(initiator=self.owner, message_ids=[email_id])
            load.assert_not_called()

    def test_encrypted_spool_has_per_principal_quota_and_expiry(self):
        for _ in range(3):
            self.vault.create_read_export(initiator=self.agent, account_ids=[self.a], message_ids=[self.first])
        with patch.object(self.vault, "message_eml") as load:
            with self.assertRaises(ExportQuotaExceeded):
                self.vault.create_read_export(initiator=self.agent, account_ids=[self.a], message_ids=[self.first])
            load.assert_not_called()
        response = self.client.post("/agent/exports", headers=self.headers, json={"message_ids": [self.first]})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "900")
        conn = self.vault._get_conn()
        with conn:
            conn.execute("UPDATE read_exports SET expires_at='2000-01-01T00:00:00+00:00'")
        result = self.vault.create_read_export(initiator=self.agent, account_ids=[self.a], message_ids=[self.first])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM read_exports").fetchone()[0], 1)

    def test_export_api_permission_scope_and_identity(self):
        response = self.client.post("/agent/exports", headers=self.headers, json={"message_ids": [self.first], "format": "eml"})
        self.assertEqual(response.status_code, 200)
        export_id = response.json()["id"]
        self.assertEqual(self.client.get(f"/agent/exports/{export_id}/download", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get(f"/agent/exports/{export_id}", headers={"Authorization": "Bearer other"}).status_code, 404)
        self.assertEqual(self.client.post("/agent/exports", headers=self.headers, json={"message_ids": [self.foreign]}).status_code, 403)
        for headers, expected in (({}, 401), ({"Authorization": "Bearer invalid"}, 401), ({"Authorization": "Bearer sync"}, 403)):
            self.assertEqual(self.client.get("/agent/search/status", headers=headers).status_code, expected)
        scoped = self.client.get("/agent/search/status", headers=self.headers).json()
        self.assertEqual(scoped["total"], 1)

    def test_attachment_parent_scope_ranges_and_safe_preview(self):
        attachment_id = self.vault.store_attachment(self.first, {"filename": 'evil\r\nheader.svg', "content_type": "image/svg+xml", "data": b"0123456789", "size": 1})
        path = f"/agent/messages/{self.first}/attachments/{attachment_id}"
        cases = [("bytes=2-5", 206, b"2345", "bytes 2-5/10"), ("bytes=-3", 206, b"789", "bytes 7-9/10"),
                 ("bytes=8-", 206, b"89", "bytes 8-9/10"), ("bytes=0-99", 206, b"0123456789", "bytes 0-9/10")]
        for value, status, content, content_range in cases:
            with self.subTest(value=value):
                response = self.client.get(path, headers={**self.headers, "Range": value})
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.content, content)
                self.assertEqual(response.headers["Content-Range"], content_range)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
        for value in ("bytes=10-20", "bytes=5-2", "bytes=-0", "bytes=1-2,4-5", "invalid"):
            response = self.client.get(path, headers={**self.headers, "Range": value})
            self.assertEqual(response.status_code, 416)
            self.assertEqual(response.headers["Content-Range"], "bytes */10")
        self.assertEqual(self.client.get(path + "/preview", headers=self.headers).status_code, 415)
        self.assertEqual(self.client.get(f"/agent/messages/{self.foreign}/attachments/{attachment_id}", headers=self.headers).status_code, 403)
        second = self.message("another")
        self.assertEqual(self.client.get(f"/agent/messages/{second}/attachments/{attachment_id}", headers=self.headers).status_code, 404)
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jL1sAAAAASUVORK5CYII=")
        png_id = self.vault.store_attachment(self.first, {"filename": "fixture.png", "content_type": "text/html", "data": png})
        preview = self.client.get(f"/agent/messages/{self.first}/attachments/{png_id}/preview", headers=self.headers)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.headers["Content-Type"], "image/png")
        self.assertEqual(preview.content, png)

    def test_delete_removes_original_and_indexes_without_foreign_keys_pragma(self):
        email_id = self.message("unique deletion token", raw_mime=b"Subject: deletion\r\n\r\nbody")
        conn = self.vault._get_conn()
        with conn:
            conn.execute("DELETE FROM emails WHERE id=?", (email_id,))
        for table, field in (("email_original_mime", "email_id"), ("read_search_indexed", "email_id"), ("read_search_tokens", "rowid"), ("read_search_trigrams", "rowid")):
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {field}=?", (email_id,)).fetchone()[0], 0)

    def test_actual_server_worker_routes_and_live_revocation(self):
        from ogygia import server
        from ogygia.vault_requests import VaultRequestRoute

        routes = {route.path: route for route in server.app.routes}
        for path in ("/api/search/status", "/agent/search/query", "/api/exports", "/agent/messages/{email_id}/raw", "/agent/messages/{email_id}/attachments/{attachment_id}"):
            self.assertIsInstance(routes[path], VaultRequestRoute)
        owner_id = "read-fixture-owner-session"
        server._vault_sessions[owner_id] = self.vault
        client = TestClient(server.app)
        client.cookies.set(server._SESSION_COOKIE, owner_id)
        key_id, secret = self.vault.add_api_key({"name": "READ fixture", "permissions": "read", "account_ids": str(self.a)})
        headers = {"Authorization": "Bearer " + secret}
        try:
            with patch.object(server, "_VAULT_DIR", self.path.parent):
                self.assertEqual(client.get("/agent/search/status", headers=headers).json()["total"], 1)
                self.assertEqual(client.get(f"/agent/messages/{self.foreign}/raw", headers=headers).status_code, 403)
                response = client.post("/agent/exports", headers=headers, json={"message_ids": [self.first], "format": "eml"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(client.get("/agent" + response.json()["download_url"], headers=headers).status_code, 200)
                self.assertEqual(client.get("/api/search/status", headers=headers).status_code, 403)
                self.vault.revoke_api_key(key_id)
                self.assertEqual(client.get("/agent/search/status", headers=headers).status_code, 401)
        finally:
            server._vault_sessions.pop(owner_id, None)
            server._session_last_seen.pop(owner_id, None)
            for cached_vault, _, _ in list(server._agent_vault_cache.values()):
                cached_vault.close()
            server._agent_vault_cache.clear()

    def test_selective_search_plan_uses_trigram_candidates_on_large_encrypted_fixture(self):
        conn = self.vault._get_conn()
        rows = [(self.a, f"large/{index}", "2026-10-02", ("unique selective needle" if index == 7777 else "ordinary irrelevant text " + "x" * 500)) for index in range(10000)]
        with conn:
            conn.executemany("INSERT INTO emails(account_id,uid,received_date,body) VALUES(?,?,?,?)", rows)
        where, params, filters, selected = self.vault._query_where({"body": "selective needle"}, [self.a])
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN SELECT e.id" + self.vault._query_source(filters, selected) + where, params)]
        self.assertTrue(any("VIRTUAL TABLE INDEX" in detail for detail in plan), plan)
        self.assertTrue(any("INTEGER PRIMARY KEY" in detail for detail in plan), plan)
        start = time.perf_counter()
        result = self.vault.query_messages({"body": "selective needle"}, account_ids=[self.a])
        indexed_time = time.perf_counter() - start
        start = time.perf_counter()
        legacy_count = conn.execute("SELECT COUNT(*) FROM emails WHERE account_id=? AND body LIKE '%selective needle%'", (self.a,)).fetchone()[0]
        scan_time = time.perf_counter() - start
        self.assertEqual(result["count"], legacy_count)
        self.assertEqual(legacy_count, 1)
        # Measurements are evidence, not a flaky machine-dependent pass gate.
        self.performance = {"rows": len(rows), "indexed_seconds": indexed_time, "scan_seconds": scan_time, "plan": plan}
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
