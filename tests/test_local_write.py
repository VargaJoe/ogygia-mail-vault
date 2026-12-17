from __future__ import annotations

import json
import tempfile
import threading
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ogygia.local_write import LocalWriteError, LocalWriteStorageMixin, install_routes, revision
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.workspace_api import WorkspaceContext


FixtureStorage = OgygiaStorage if issubclass(OgygiaStorage, LocalWriteStorageMixin) else type(
    "FixtureStorage", (LocalWriteStorageMixin, OgygiaStorage), {})


class LocalWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "local-write.cbox"
        self.vault = FixtureStorage(self.path)
        self.vault.open("disposable-encrypted-fixture")
        self.vault._init_local_write_schema(self.vault._get_conn())
        self.a = self.vault.add_account({"name": "Allowed", "imap_host": "imap.example.test", "imap_user": "a@example.test"})
        self.b = self.vault.add_account({"name": "Foreign", "imap_host": "imap.example.test", "imap_user": "b@example.test"})
        self.ids = [self.vault.store_email({"account_id": aid, "uid": "INBOX/1", "folder": "INBOX",
                    "subject": "Synthetic", "body": "private-body-marker", "html_body": "<p>private</p>",
                    "raw_headers": "X-Fixture: local", "received_date": "2025-01-01T12:00:00Z", "labels": "Old,Keep"})
                    for aid in (self.a, self.b)]
        self.vault.store_attachment(self.ids[0], {"filename": "a.txt", "data": b"private-attachment", "size": 18})
        app = FastAPI()

        def context(request, permission):
            if request.url.path.startswith("/api/"):
                if request.headers.get("x-owner") != "yes":
                    raise HTTPException(401, "Owner required")
                return WorkspaceContext(self.vault, None, {"type": "owner", "id": "fixture-owner"}, {"read", "write", "purge"})
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            permissions = {"write": {"write"}, "purge": {"purge"}, "read": {"read"}, "all": {"read", "write", "purge"}}
            if token not in permissions:
                raise HTTPException(401, "Invalid bearer")
            if permission not in permissions[token]:
                raise HTTPException(403, "Grant missing")
            return WorkspaceContext(self.vault, {self.a}, {"type": "agent", "id": token}, permissions[token])

        install_routes(app, context)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.vault.stop_search_index()
        self.vault.close()
        self.tmp.cleanup()

    def headers(self, grant="all", rev=None):
        result = {"Authorization": "Bearer " + grant}
        if rev is not None:
            result["If-Match"] = str(rev)
        return result

    def state(self, eid=None):
        return self.vault.get_email(eid or self.ids[0])

    def mutate(self, action, value=None, eid=None, **kwargs):
        target = eid or self.ids[0]
        return self.vault.mutate_local_message(target, action, value,
                    expected_revision=kwargs.pop("expected_revision", self.state(target)["workspace_revision"]),
                    account_ids=[self.a], initiator="agent:all", **kwargs)

    def test_fixture_encrypted_and_precondition_parser(self):
        self.assertTrue(_HAS_SQLCIPHER, "These acceptance fixtures require real SQLCipher")
        self.assertNotIn(b"private-body-marker", self.path.read_bytes())
        for value in (0, "0", '"2"'):
            self.assertEqual(revision(value), int(str(value).strip('"')))
        for value in ("*", 'W/"2"', '"2', '2"', True, -1, "1,2"):
            with self.assertRaises(ValueError):
                revision(value)

    def test_missing_stale_preconditions_and_foreign_scope(self):
        eid = self.ids[0]
        initial = self.state()["workspace_revision"]
        self.assertEqual(self.client.patch(f"/agent/messages/{eid}/trash", headers=self.headers()).status_code, 428)
        first = self.client.patch(f"/agent/messages/{eid}/trash", headers=self.headers(rev=initial))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["workspace_revision"], initial + 1)
        stale = self.client.post(f"/agent/messages/{eid}/restore", headers=self.headers(rev=initial))
        self.assertEqual(stale.status_code, 412)
        self.assertEqual(stale.json()["detail"]["current_revision"], initial + 1)
        self.assertNotIn("private", json.dumps(stale.json()))
        self.assertEqual(self.client.patch(f"/agent/messages/{self.ids[1]}/trash", headers=self.headers(rev=0)).status_code, 403)
        self.assertEqual(self.client.patch(f"/agent/messages/{eid}/trash", headers=self.headers("purge", 1)).status_code, 403)

    def test_trash_restores_original_folder_and_legacy_falls_back(self):
        self.vault.create_local_folder(self.a, "Projects")
        self.mutate("move", "Projects")
        original_uid = self.state()["uid"]
        trash = self.mutate("trash")
        self.assertEqual(trash["trash_previous_folder"], "Projects")
        repeat = self.mutate("trash")
        self.assertEqual(repeat["workspace_revision"], trash["workspace_revision"])
        restored = self.mutate("restore")
        self.assertEqual(restored["folder"], "Projects")
        self.assertFalse(restored["restore_fallback"])
        self.assertEqual(self.state()["uid"], original_uid)
        self.mutate("trash")
        with self.vault._get_conn() as conn:
            conn.execute("DELETE FROM folders WHERE account_id=? AND name='Projects'", (self.a,))
        fallback = self.mutate("restore")
        self.assertEqual(fallback["folder"], "INBOX")
        self.assertTrue(fallback["restore_fallback"])

    def test_folder_rename_preserves_imap_identity_and_trash_return(self):
        self.vault.create_local_folder(self.a, "Old folder")
        self.mutate("move", "Old folder")
        self.mutate("trash")
        self.vault._get_conn().execute("UPDATE folders SET imap_name='RemoteMailbox' WHERE account_id=? AND name='Old folder'", (self.a,))
        self.vault._get_conn().commit()
        self.vault.rename_local_folder(self.a, "Old folder", "New folder", account_ids=[self.a])
        self.assertEqual(self.mutate("restore")["folder"], "New folder")
        self.assertEqual(self.state()["uid"], "INBOX/1")
        self.assertEqual(self.vault._get_conn().execute("SELECT imap_name FROM folders WHERE account_id=? AND name='New folder'", (self.a,)).fetchone()[0], "RemoteMailbox")
        with self.assertRaises(LocalWriteError):
            self.vault.rename_local_folder(self.a, "INBOX", "Other")
        with self.assertRaises(PermissionError):
            self.vault.create_local_folder(self.b, "Forbidden", account_ids=[self.a])

    def test_label_merge_indexes_counters_and_explicit_reference_policy(self):
        view = self.vault.save_saved_view({"name": "Old label", "filters": {"account_id": self.a, "label": "Old"}})
        self.vault.add_filter({"name": "Rule", "account_id": self.a, "criteria": json.dumps({"sender": "example.test"}), "action": "label", "action_value": "Old"})
        self.mutate("label_add", "Target")
        merged = self.vault.rename_local_label(self.a, "Old", "Target", merge=True, reference_policy="update", account_ids=[self.a])
        self.assertEqual(merged["count"], 1)
        self.assertEqual(self.state()["labels"], "Target,Keep")
        self.assertEqual(self.vault.get_saved_view(view["id"])["filters"]["label"], "Target")
        self.assertEqual(next(r for r in self.vault.list_filters() if r["account_id"] == self.a)["action_value"], "Target")
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM email_labels WHERE account_id=? AND label='Target'", (self.a,)).fetchone()[0], 1)
        self.assertEqual(self.vault._get_conn().execute("SELECT usage_count FROM label_usage WHERE account_id=? AND label='Target'", (self.a,)).fetchone()[0], 1)
        self.assertEqual(self.vault.get_email(self.ids[1])["labels"], "Old,Keep")

    def test_shared_view_reference_update_conflict_rolls_back(self):
        shared = self.vault.save_saved_view({"name": "Shared", "filters": {"label": "Old"}})
        with self.assertRaises(LocalWriteError) as caught:
            self.vault.rename_local_label(self.a, "Old", "New", reference_policy="update", account_ids=[self.a])
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.state()["labels"], "Old,Keep")
        self.vault.rename_local_label(self.a, "Old", "New", reference_policy="preserve", account_ids=[self.a])
        self.assertEqual(self.vault.get_saved_view(shared["id"])["filters"]["label"], "Old")

    def test_cas_concurrent_writers_one_wins(self):
        barrier = threading.Barrier(2)
        results = []
        initial = self.state()["workspace_revision"]
        def worker(value):
            try:
                # Warm connections before racing only the CAS transaction.
                self.vault._get_conn()
                barrier.wait()
                self.vault.mutate_local_message(self.ids[0], "read", value, expected_revision=initial, account_ids=[self.a])
                results.append("ok")
            except LocalWriteError as exc:
                results.append(exc.status)
        threads = [threading.Thread(target=worker, args=(True,)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
            self.assertFalse(thread.is_alive(), "Concurrent mutation worker must finish")
        self.assertEqual(sorted(map(str, results)), ["412", "ok"])

    def test_bulk_undo_keeps_later_local_mutation(self):
        bulk = self.vault.bulk_messages({"message_ids": [self.ids[0]], "action": "read"}, account_ids=[self.a])
        self.mutate("flag", True)
        undone = self.vault.undo_bulk(bulk["operation_id"], account_ids=[self.a])
        self.assertEqual(undone["items"][0]["status"], "conflict")
        self.assertEqual(self.state()["is_read"], 1)
        self.assertEqual(self.state()["is_flagged"], 1)

    def test_bulk_move_from_trash_undo_retains_original_restore_folder(self):
        self.mutate("trash")
        operation = self.vault.bulk_messages({"message_ids": [self.ids[0]], "action": "move", "value": "Archive"}, account_ids=[self.a])
        undone = self.vault.undo_bulk(operation["operation_id"], account_ids=[self.a])
        self.assertEqual(undone["items"][0]["status"], "undone")
        self.assertEqual(self.state()["folder"], "Trash")
        self.assertEqual(self.mutate("restore")["folder"], "INBOX")

    def test_purge_grant_preview_caller_scope_and_legacy_keys_denied(self):
        payload = {"message_ids": [self.ids[0]]}
        self.assertEqual(self.client.post("/agent/purge/preview", headers=self.headers("write"), json=payload).status_code, 403)
        self.assertEqual(self.client.post("/agent/purge/preview", json=payload).status_code, 401)
        foreign = self.client.post("/agent/purge/preview", headers=self.headers("purge"), json={"message_ids": [self.ids[1]]})
        self.assertEqual(foreign.status_code, 403)
        preview = self.client.post("/agent/purge/preview", headers=self.headers("purge"), json=payload).json()
        caller = self.client.post("/agent/purge/apply", headers=self.headers("all"), json={"preview_id": preview["preview_id"]})
        self.assertEqual(caller.status_code, 404)
        with self.assertRaises(PermissionError):
            self.vault.apply_local_purge(preview["preview_id"], account_ids=[self.b], initiator="agent:purge")

    def test_purge_snapshot_stale_atomic_and_size_bound(self):
        second = self.vault.store_email({"account_id": self.a, "uid": "INBOX/2", "received_date": "2025-01-01", "body": "another"})
        with self.assertRaises(ValueError):
            self.vault.preview_local_purge({"message_ids": [self.ids[0]], "max_bytes": 1}, account_ids=[self.a])
        preview = self.vault.preview_local_purge({"message_ids": [self.ids[0], second]}, account_ids=[self.a])
        self.mutate("read", True, eid=second)
        with self.assertRaises(LocalWriteError) as caught:
            self.vault.apply_local_purge(preview["preview_id"], account_ids=[self.a])
        self.assertEqual(caught.exception.detail["code"], "preview_stale")
        self.assertIsNotNone(self.state())
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM source_uid_tombstones").fetchone()[0], 0)
        preview = self.vault.preview_local_purge({"message_ids": [self.ids[0]]}, account_ids=[self.a])
        self.vault._get_conn().execute("UPDATE attachments SET data=? WHERE email_id=?", (b"changed-length", self.ids[0]))
        self.vault._get_conn().commit()
        with self.assertRaises(LocalWriteError):
            self.vault.apply_local_purge(preview["preview_id"], account_ids=[self.a])

    def test_purge_removes_content_retains_uid_and_durable_audit_after_reopen(self):
        preview = self.vault.preview_local_purge({"message_ids": [self.ids[0]]}, account_ids=[self.a], initiator="agent:all")
        result = self.vault.apply_local_purge(preview["preview_id"], account_ids=[self.a], initiator="agent:all")
        replay = self.vault.apply_local_purge(preview["preview_id"], account_ids=[self.a], initiator="agent:all")
        self.assertTrue(replay["replayed"])
        self.assertIsNone(self.state())
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM attachments WHERE email_id=?", (self.ids[0],)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT uid FROM source_uid_tombstones WHERE account_id=?", (self.a,)).fetchone()[0], "INBOX/1")
        self.assertTrue(self.vault.has_uid("INBOX/1", account_id=self.a))
        self.assertEqual(self.vault.existing_uids(["INBOX/1", "INBOX/never"], account_id=self.a), {"INBOX/1"})
        self.assertEqual(self.vault.store_email({"account_id": self.a, "uid": "INBOX/1", "body": "must-not-reimport"}), 0)
        self.assertIsNotNone(self.vault.get_email(self.ids[1]))
        before = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        conn.execute("INSERT INTO emails(account_id,uid,received_date,body) VALUES(?,?,?,?)", (self.a, "INBOX/1", "2026-10-02", "must-not-reimport"))
        conn.commit()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0], before)
        self.vault.close()
        self.vault.open("disposable-encrypted-fixture")
        audit = self.vault.list_local_audit(account_ids=[self.a])
        self.assertEqual(audit[0]["operation_id"], result["operation_id"])
        self.assertNotIn("private-body-marker", json.dumps(audit))
        self.assertEqual(self.vault.list_local_audit(account_ids=[self.b]), [])

    def test_trash_retention_scoped_bounded_not_reselected_at_apply(self):
        self.mutate("trash")
        self.vault.mutate_local_message(self.ids[1], "trash", expected_revision=0)
        preview = self.vault.preview_local_purge({"mode": "retention", "older_than": "2026-01-01T00:00:00Z"}, account_ids=[self.a])
        self.assertEqual(preview["count"], 1)
        newcomer = self.vault.store_email({"account_id": self.a, "uid": "INBOX/3", "folder": "Trash", "received_date": "2025-01-01"})
        self.vault.apply_local_purge(preview["preview_id"], account_ids=[self.a])
        self.assertIsNotNone(self.vault.get_email(newcomer))
        self.assertIsNotNone(self.vault.get_email(self.ids[1]))

    def test_expired_purge_preview_rejected(self):
        preview = self.vault.preview_local_purge({"message_ids": [self.ids[0]]})
        conn = self.vault._get_conn()
        conn.execute("UPDATE local_purge_previews SET expires_at=? WHERE preview_id=?", ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), preview["preview_id"]))
        conn.commit()
        with self.assertRaises(LocalWriteError) as caught:
            self.vault.apply_local_purge(preview["preview_id"])
        self.assertEqual(caught.exception.detail["code"], "preview_expired")
        self.assertIsNotNone(self.state())

    def test_label_api_bounded_preview_apply_stale_and_caller(self):
        change = {"account_id": self.a, "old_name": "Old", "new_name": "Renamed", "reference_policy": "preserve"}
        self.assertEqual(self.client.post("/agent/labels/rename", headers=self.headers("write"), json=change).status_code, 428)
        preview = self.client.post("/agent/labels/preview", headers=self.headers("write"), json=change)
        self.assertEqual(preview.status_code, 200)
        preview = preview.json()
        self.assertEqual(preview["count"], 1)
        caller = self.client.post("/agent/labels/rename", headers=self.headers("all"), json={**change, "preview_id": preview["preview_id"]})
        self.assertEqual(caller.status_code, 404)
        self.mutate("flag", True)
        stale = self.client.post("/agent/labels/rename", headers=self.headers("write"), json={**change, "preview_id": preview["preview_id"]})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.state()["labels"], "Old,Keep")
        new_preview = self.client.post("/agent/labels/preview", headers=self.headers("write"), json=change).json()
        applied = self.client.post("/agent/labels/rename", headers=self.headers("write"), json={**change, "preview_id": new_preview["preview_id"]})
        self.assertEqual(applied.status_code, 200)
        self.assertEqual(self.state()["labels"], "Renamed,Keep")

    def test_purge_hard_item_bound_and_original_mime_export_invalidation(self):
        with self.assertRaises(ValueError):
            self.vault.preview_local_purge({"message_ids": list(range(1, 1002))})
        conn = self.vault._get_conn()
        conn.execute("CREATE TABLE IF NOT EXISTS email_original_mime(email_id INTEGER PRIMARY KEY,mime BLOB NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS read_exports(id TEXT PRIMARY KEY,principal TEXT,account_scope TEXT,format TEXT,mime_type TEXT,filename TEXT,manifest TEXT,content BLOB,created_at TEXT,expires_at TEXT)")
        conn.execute("INSERT OR REPLACE INTO email_original_mime VALUES(?,?)", (self.ids[0], b"original-private-mime"))
        conn.execute("INSERT INTO read_exports VALUES(?,?,?,?,?,?,?,?,?,?)", ("affected", "owner:test", "[]", "eml", "message/rfc822", "fixture.eml", json.dumps([{"id": self.ids[0], "provenance": "original"}]), b"original-private-mime", "2026-01-01", "2100-01-01"))
        conn.execute("INSERT INTO read_exports VALUES(?,?,?,?,?,?,?,?,?,?)", ("unrelated", "owner:test", "[]", "eml", "message/rfc822", "fixture.eml", json.dumps([{"id": self.ids[1], "provenance": "original"}]), b"foreign-mime", "2026-01-01", "2100-01-01"))
        conn.commit()
        preview = self.vault.preview_local_purge({"message_ids": [self.ids[0]]}, account_ids=[self.a])
        self.assertGreaterEqual(preview["total_bytes"], len(b"original-private-mime") + len(b"private-attachment"))
        self.vault.apply_local_purge(preview["preview_id"], account_ids=[self.a])
        self.assertFalse(conn.execute("SELECT 1 FROM read_exports WHERE id='affected'").fetchone())
        self.assertTrue(conn.execute("SELECT 1 FROM read_exports WHERE id='unrelated'").fetchone())
        self.assertFalse(conn.execute("SELECT 1 FROM email_original_mime WHERE email_id=?", (self.ids[0],)).fetchone())

    def test_owner_parity_foreign_account_create_rename_and_trash(self):
        headers = {"X-Owner": "yes"}
        created = self.client.post("/api/local-folders", headers=headers, json={"account_id": self.b, "name": "Owner local"})
        self.assertEqual(created.status_code, 200)
        rename = self.client.post("/api/local-folders/rename", headers=headers,
                                 json={"account_id": self.b, "old_name": "Owner local", "new_name": "Owner renamed"})
        self.assertEqual(rename.status_code, 200)
        trashed = self.client.patch(f"/api/messages/{self.ids[1]}/trash", headers={**headers, "If-Match": str(self.state(self.ids[1])["workspace_revision"])})
        self.assertEqual(trashed.status_code, 200)
        preview = self.client.post("/api/purge/preview", headers=headers, json={"mode": "trash", "account_id": self.b})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["count"], 1)


class LocalWriteServerTests(unittest.TestCase):
    """Verify the production auth and worker-wrapped legacy routes use the service."""
    def setUp(self):
        from ogygia import server
        self.server = server
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.vault = OgygiaStorage(self.directory / "api.cbox")
        self.vault.open("disposable-api-fixture")
        self.a = self.vault.add_account({"name": "Allowed", "imap_host": "imap.example.test", "imap_user": "a@example.test"})
        self.b = self.vault.add_account({"name": "Foreign", "imap_host": "imap.example.test", "imap_user": "b@example.test"})
        self.ids = [self.vault.store_email({"account_id": aid, "uid": "INBOX/1", "received_date": "2026-01-01", "body": "fixture-private-body"}) for aid in (self.a, self.b)]
        self.headers = {}
        for grant in ("read", "write", "purge", "read,write,purge"):
            _, raw = self.vault.add_api_key({"name": grant, "permissions": grant, "account_ids": str(self.a)})
            self.headers[grant] = {"Authorization": "Bearer " + raw}
        self.owner_session = "local-write-owner-fixture"
        server._vault_sessions[self.owner_session] = self.vault
        self.directory_patch = patch.object(server, "_VAULT_DIR", self.directory)
        self.directory_patch.start()
        self.client = TestClient(server.app)

    def tearDown(self):
        self.client.close()
        self.directory_patch.stop()
        for vault, _, _ in self.server._agent_vault_cache.values():
            vault.stop_search_index()
            vault.close()
        self.server._agent_vault_cache.clear()
        self.server._vault_sessions.clear()
        self.server._session_last_seen.clear()
        self.vault.stop_search_index()
        self.vault.close()
        self.tmp.cleanup()

    def test_existing_agent_routes_require_revision_and_return_revision_without_body_fetch(self):
        eid = self.ids[0]
        cases = [("patch", "read", {"is_read": True}), ("patch", "flag", {"is_flagged": True}),
                 ("post", "spam", None), ("patch", "move", {"folder": "Projects"}),
                 ("patch", "labels", {"tags": ["Label"]})]
        for method, action, payload in cases:
            path = f"/agent/messages/{eid}/{action}"
            request = getattr(self.client, method)
            with self.subTest(action=action):
                missing = request(path, headers=self.headers["write"], json=payload)
                self.assertEqual(missing.status_code, 428, missing.text)
                before = self.vault.get_email(eid)["workspace_revision"]
                with patch.object(OgygiaStorage, "get_email", side_effect=AssertionError("Mutation must not load bodies")):
                    response = request(path, headers={**self.headers["write"], "If-Match": str(before)}, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertGreater(response.json()["workspace_revision"], before)
                stale = request(path, headers={**self.headers["write"], "If-Match": str(before)}, json=payload)
                self.assertEqual(stale.status_code, 412, stale.text)
        foreign = self.client.patch(f"/agent/messages/{self.ids[1]}/read", headers={**self.headers["write"], "If-Match": "0"}, json={"is_read": True})
        self.assertEqual(foreign.status_code, 403)

    def test_real_purge_grants_scope_owner_control_and_legacy_protocol_block(self):
        eid = self.ids[0]
        payload = {"message_ids": [eid]}
        self.assertEqual(self.client.post("/agent/purge/preview", json=payload).status_code, 401)
        self.assertEqual(self.client.post("/agent/purge/preview", headers={"Authorization": "Bearer invalid"}, json=payload).status_code, 401)
        for grant in ("read", "write"):
            self.assertEqual(self.client.post("/agent/purge/preview", headers=self.headers[grant], json=payload).status_code, 403)
        self.assertIn(self.client.post("/api/purge/preview", headers=self.headers["purge"], json=payload).status_code, (401, 403))
        foreign = self.client.post("/agent/purge/preview", headers=self.headers["purge"], json={"message_ids": [self.ids[1]]})
        self.assertEqual(foreign.status_code, 403)
        preview = self.client.post("/agent/purge/preview", headers=self.headers["purge"], json=payload)
        self.assertEqual(preview.status_code, 200, preview.text)
        applied = self.client.post("/agent/purge/apply", headers=self.headers["purge"], json={"preview_id": preview.json()["preview_id"]})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertIsNone(self.vault.get_email(eid))
        self.assertTrue(self.vault.has_uid("INBOX/1", account_id=self.a))
        self.client.cookies.set(self.server._SESSION_COOKIE, self.owner_session)
        for route, method in ((f"/api/messages/{self.ids[1]}/purge", "delete"), (f"/api/messages/{self.ids[1]}/phantom", "patch"), (f"/api/phantom-emails/{self.ids[1]}", "delete")):
            self.assertEqual(getattr(self.client, method)(route).status_code, 409, route)


if __name__ == "__main__":
    unittest.main()
