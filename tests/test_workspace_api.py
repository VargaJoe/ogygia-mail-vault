from __future__ import annotations

import tempfile
import threading
import unittest
import io
import re
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from ogygia import server
from ogygia.key_admin import validate_principal
from ogygia.storage import OgygiaStorage
from ogygia.sync import SyncStopped
from ogygia.sync_jobs import SyncJobService


class CompletedEngine:
    def __init__(self, storage, progress_callback=None, stop_event=None):
        self.progress = progress_callback

    def sync(self, account_id, folders=None):
        if self.progress:
            self.progress({"phase": "downloading", "account_id": account_id, "downloaded": 1})
        return {folder: 1 for folder in folders or ["INBOX"]}

    def sync_all_accounts(self, folders=None, account_ids=None):
        return {account: self.sync(account, folders) for account in account_ids}


class BlockingEngine(CompletedEngine):
    entered = threading.Event()

    def __init__(self, storage, progress_callback=None, stop_event=None):
        super().__init__(storage, progress_callback, stop_event)
        self.stop_event = stop_event

    def sync(self, account_id, folders=None):
        self.entered.set()
        if self.stop_event.wait(5):
            raise SyncStopped()
        return {"INBOX": 0}


class WorkspaceApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.vault = OgygiaStorage(self.directory / "first.cbox")
        self.vault.open("disposable-password")
        self.a = self.vault.add_account({"name": "Allowed", "imap_host": "imap.example.test", "imap_user": "a@example.test"})
        self.b = self.vault.add_account({"name": "Foreign", "imap_host": "imap.example.test", "imap_user": "b@example.test"})
        self.a_ids = []
        for index in range(3):
            self.a_ids.append(self.vault.store_email({"uid": f"INBOX/{index+1}", "account_id": self.a,
                "subject": f"Allowed {index}", "received_date": "2026-09-01T12:00:00", "sender": "sender@example.test",
                "cc": "carbon@example.test", "message_id": f"<a{index}@example.test>",
                "references_": " ".join(f"<a{i}@example.test>" for i in range(index))}))
        self.foreign_id = self.vault.store_email({"uid": "INBOX/1", "account_id": self.b,
            "subject": "Foreign newer", "received_date": "2026-10-01T12:00:00", "message_id": "<a0@example.test>"})
        self.vault.upsert_folder("INBOX", account_id=self.a)
        self.vault.upsert_folder("INBOX", account_id=self.b)
        server._vault_sessions["owner-test"] = self.vault
        self.client = TestClient(server.app)
        self.client.cookies.set(server._SESSION_COOKIE, "owner-test")
        self.dir_patch = patch.object(server, "_VAULT_DIR", self.directory)
        self.dir_patch.start()
        self.jobs = SyncJobService(auto_scheduler=False, engine_factory=CompletedEngine)
        self.jobs.principal_validator = validate_principal
        self.service_vault = OgygiaStorage(self.vault.vault_path)
        self.service_vault.open("disposable-password")
        self.jobs.register_service(self.service_vault)
        self.service_patch = patch("ogygia.sync_jobs.sync_jobs", self.jobs)
        self.service_patch.start()
        self.keys = {}
        for permissions in ("read", "write", "sync", "read,write,sync"):
            key_id, raw = self.vault.add_api_key({"name": permissions, "permissions": permissions, "account_ids": str(self.a)})
            self.keys[permissions] = (key_id, {"Authorization": "Bearer " + raw})

    def tearDown(self):
        controls = list(self.jobs._active.values())
        self.jobs.shutdown(stop_workers=True)
        for control in controls:
            if control["thread"] is not None:
                control["thread"].join(5)
        self.service_patch.stop()
        self.dir_patch.stop()
        self.client.close()
        for vault, _, _ in server._agent_vault_cache.values():
            vault.stop_search_index()
            vault.close()
        server._agent_vault_cache.clear()
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        self.service_vault.stop_search_index()
        self.service_vault.close()
        self.vault.stop_search_index()
        self.vault.close()
        self.temporary.cleanup()

    def headers(self, permission="read,write,sync"):
        return self.keys[permission][1]

    def query(self, filters=None, **kwargs):
        return self.client.post("/agent/query", headers=self.headers(), json={"filters": filters or {}, **kwargs})

    def join_workers(self):
        for control in list(self.jobs._active.values()):
            control["thread"].join(5)

    def test_omitted_account_scope_precedes_pagination_count_and_folders(self):
        result = self.client.get("/agent/messages?limit=1", headers=self.headers())
        self.assertEqual(result.status_code, 200)
        self.assertIsInstance(result.json(), list)
        self.assertEqual(result.json()[0]["account_id"], self.a)
        count = self.client.get("/agent/messages/count", headers=self.headers()).json()
        self.assertEqual(count["total"], 3)
        folders = self.client.get("/agent/folders", headers=self.headers()).json()["folders"]
        inbox = next(folder for folder in folders if folder["name"] == "INBOX")
        self.assertEqual(inbox["message_count"], 3)
        self.assertEqual(self.client.get(f"/agent/messages?account_id={self.b}", headers=self.headers()).status_code, 403)

    def test_permission_matrix_for_data_mutation_and_sync(self):
        reads = ["/agent/accounts", "/agent/messages", "/agent/messages/count", "/agent/folders",
                 "/agent/labels", "/agent/views", "/agent/filters", "/agent/events", "/agent/jobs", "/agent/operations",
                 f"/agent/messages/{self.a_ids[0]}", f"/agent/messages/{self.a_ids[0]}/thread",
                 f"/agent/messages/{self.a_ids[0]}/content", f"/agent/messages/{self.a_ids[0]}/attachments"]
        for path in reads:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, headers=self.headers("read")).status_code, 200)
                self.assertEqual(self.client.get(path, headers=self.headers("write")).status_code, 403)
                self.assertEqual(self.client.get(path, headers=self.headers("sync")).status_code, 403)
        mutation = {"message_ids": [self.a_ids[0]], "action": "read"}
        self.assertEqual(self.client.post("/agent/bulk", headers=self.headers("read"), json=mutation).status_code, 403)
        self.assertEqual(self.client.post("/agent/bulk", headers=self.headers("write"), json=mutation).status_code, 200)
        self.assertEqual(self.client.post("/agent/jobs", headers=self.headers("write"), json={}).status_code, 403)
        self.assertEqual(self.client.post("/agent/jobs", headers=self.headers("sync"), json={}).status_code, 200)
        self.join_workers()
        self.assertEqual(self.client.get("/agent/sync/status", headers=self.headers("sync")).status_code, 200)
        self.assertEqual(self.client.get("/agent/sync/status", headers=self.headers("write")).status_code, 403)

    def test_query_count_cursor_cc_and_thread_scope(self):
        first = self.query({"recipient": "carbon@example.test"}, limit=1)
        self.assertEqual(first.status_code, 200)
        first = first.json()
        self.assertEqual(first["count"], 3)
        second = self.query({"recipient": "carbon@example.test"}, limit=1, cursor=first["next_cursor"]).json()
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
        self.assertEqual(second["count"], 3)
        count = self.client.post("/agent/query/count", headers=self.headers(), json={"filters": {"recipient": "carbon@example.test"}})
        self.assertEqual(count.json()["count"], 3)
        self.assertEqual(self.query({"account_ids": [self.b]}).status_code, 403)
        changed = self.query({"search": "different"}, cursor=first["next_cursor"])
        self.assertEqual(changed.status_code, 400)
        thread = self.client.get(f"/agent/messages/{self.a_ids[2]}/thread", headers=self.headers()).json()
        self.assertEqual({item["id"] for item in thread["thread"]}, set(self.a_ids))
        self.assertEqual(self.client.get(f"/agent/messages/{self.foreign_id}/thread", headers=self.headers()).status_code, 403)

    def test_explicit_batch_authorizes_all_chunks_before_any_content_fetch(self):
        conn = self.vault._get_conn()
        conn.executemany("INSERT INTO emails(account_id,uid,received_date,body) VALUES(?,?,?,?)",
                         [(self.a, f"batch/{index}", "2026-01-01", "allowed fixture body") for index in range(501)])
        foreign_last = conn.execute("INSERT INTO emails(account_id,uid,received_date,body) VALUES(?,?,?,?)",
                                   (self.b, "batch/foreign-last", "2026-01-01", "foreign fixture body")).lastrowid
        conn.commit()
        allowed_ids = [row[0] for row in conn.execute("SELECT id FROM emails WHERE account_id=?", (self.a,))]
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            with self.assertRaises(PermissionError):
                self.vault.bulk_messages({"message_ids": [*allowed_ids, foreign_last], "action": "read", "dry_run": True}, account_ids=[self.a])
        finally:
            conn.set_trace_callback(None)
        reads = [" ".join(sql.split()).lower() for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        self.assertGreaterEqual(sum("select id,account_id from emails" in sql for sql in reads), 2, reads)
        self.assertFalse(any(re.search(r"select\s+(?:[a-z]+\.)?\*\s+from\s+emails", sql) for sql in reads), reads)
        self.assertFalse(any(re.search(r"\b(?:body|html_body|raw_headers|mime|data)\b", sql) for sql in reads), reads)

    def test_scoped_thread_anchor_reads_metadata_only_and_denies_foreign_before_content(self):
        conn = self.vault._get_conn()
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            with self.assertRaises(PermissionError):
                self.vault.get_thread_for_email(self.foreign_id, account_ids=[self.a])
        finally:
            conn.set_trace_callback(None)
        reads = [" ".join(sql.split()).lower() for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        self.assertTrue(reads)
        self.assertTrue(all(sql.startswith("select id,account_id from emails") for sql in reads), reads)
        self.assertFalse(any(re.search(r"\b(?:body|html_body|raw_headers|mime|data)\b", sql) for sql in reads), reads)
        statements.clear()
        conn.set_trace_callback(statements.append)
        try:
            thread = self.vault.get_thread_for_email(self.a_ids[0], account_ids=[self.a])
        finally:
            conn.set_trace_callback(None)
        self.assertEqual({item["id"] for item in thread}, set(self.a_ids))
        self.assertTrue(all(item["account_id"] == self.a for item in thread))
        self.assertTrue(all("body" not in item and "html_body" not in item for item in thread))
        reads = [" ".join(sql.split()).lower() for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))]
        self.assertFalse(any(re.search(r"\be\.(?:body|html_body)\b|select\s+(?:[a-z]+\.)?\*\s+from\s+emails", sql) for sql in reads), reads)

    def test_saved_view_scoped_crud(self):
        response = self.client.post("/agent/views", headers=self.headers(), json={"name": "Unread", "filters": {"is_read": False}})
        self.assertEqual(response.status_code, 200)
        view = response.json()
        self.assertEqual(view["filters"]["account_ids"], [self.a])
        global_view = self.client.post("/api/views", json={"name": "Owner all", "filters": {"all_folders": True}}).json()
        views = self.client.get("/agent/views", headers=self.headers()).json()["views"]
        self.assertEqual([v["id"] for v in views], [view["id"]])
        self.assertEqual(self.client.get(f"/agent/views/{global_view['id']}", headers=self.headers()).status_code, 404)
        self.assertEqual(self.client.put(f"/agent/views/{view['id']}", headers=self.headers(), json={"name": "Foreign", "filters": {"account_ids": [self.b]}}).status_code, 403)
        self.assertEqual(self.client.delete(f"/agent/views/{view['id']}", headers=self.headers()).status_code, 200)

    def test_bulk_dryrun_scope_idempotency_undo_and_conflict(self):
        request = {"selector": {"all_folders": True}, "action": "read", "dry_run": True}
        preview = self.client.post("/agent/bulk", headers=self.headers("read"), json=request).json()
        self.assertEqual(preview["message_ids"], sorted(self.a_ids, reverse=True))
        self.assertFalse(self.vault.get_email(self.a_ids[0])["is_read"])
        mutation = {"message_ids": preview["message_ids"], "action": "read", "idempotency_key": "local-test"}
        applied = self.client.post("/agent/bulk", headers=self.headers(), json=mutation).json()
        replay = self.client.post("/agent/bulk", headers=self.headers(), json=mutation).json()
        self.assertEqual(applied["operation_id"], replay["operation_id"])
        self.assertTrue(replay["replayed"])
        operations = self.client.get("/agent/operations", headers=self.headers()).json()["operations"]
        self.assertEqual(operations[0]["operation_id"], applied["operation_id"])
        self.vault.mark_flagged(self.a_ids[0], True)
        undo = self.client.post(f"/agent/bulk/{applied['operation_id']}/undo", headers=self.headers()).json()
        outcomes = {item["id"]: item["status"] for item in undo["items"]}
        self.assertEqual(outcomes[self.a_ids[0]], "conflict")
        self.assertEqual(outcomes[self.a_ids[1]], "undone")
        denied = self.client.post("/agent/bulk", headers=self.headers(), json={"message_ids": [self.a_ids[0], self.foreign_id], "action": "unread"})
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(self.vault.get_email(self.a_ids[0])["is_read"])

    def test_bulk_bounds_and_validation_are_reviewable(self):
        self.assertEqual(self.client.post("/agent/bulk", headers=self.headers(), json={"selector": {}, "action": "read", "max_items": 2}).status_code, 400)
        self.assertEqual(self.client.post("/agent/bulk", headers=self.headers(), json={"message_ids": self.a_ids, "selector": {}, "action": "read"}).status_code, 422)
        self.assertEqual(self.client.post("/agent/bulk", headers=self.headers(), json={"message_ids": self.a_ids, "action": "move"}).status_code, 422)

    def test_rules_preview_apply_snapshot_and_scope(self):
        rule = self.vault.add_filter({"account_id": self.a, "name": "Tag", "criteria": '{"field":"subject","op":"contains","value":"Allowed"}', "action": "label", "action_value": "review"})
        foreign_rule = self.vault.add_filter({"account_id": self.b, "name": "Foreign", "criteria": "{}", "action": "mark_read"})
        preview = self.client.post("/agent/rules/preview", headers=self.headers("read"), json={"filter_ids": [rule]}).json()
        self.assertEqual(len(preview["message_ids"]), 3)
        self.assertFalse(self.vault.get_email(self.a_ids[0])["labels"])
        applied = self.client.post("/agent/rules/apply-existing", headers=self.headers(), json={"filter_ids": [rule], "message_ids": preview["message_ids"]})
        self.assertEqual(applied.status_code, 200)
        self.assertIn("review", self.vault.list_labels(self.a))
        self.assertEqual(self.client.post("/agent/rules/preview", headers=self.headers(), json={"filter_ids": [foreign_rule]}).status_code, 403)

    def test_warm_cache_revoke_and_delete_while_owner_locked(self):
        for operation in ("revoke", "delete"):
            key_id, raw = self.vault.add_api_key({"name": operation, "permissions": "read", "account_ids": str(self.a)})
            headers = {"Authorization": "Bearer " + raw}
            self.assertEqual(self.client.get("/agent/messages", headers=headers).status_code, 200)
            getattr(self.vault, f"{operation}_api_key")(key_id)
            server._vault_sessions.pop("owner-test", None)
            self.assertEqual(self.client.get("/agent/messages", headers=headers).status_code, 401)
        self.assertEqual(self.client.get("/agent/messages", headers=self.headers()).status_code, 200)

    def test_warm_cache_password_rotation_keeps_private_key_working(self):
        self.assertEqual(self.client.get("/agent/messages", headers=self.headers()).status_code, 200)
        rotated = self.client.post("/api/change-password", json={"current_password": "disposable-password", "new_password": "rotated-disposable-password"})
        self.assertEqual(rotated.status_code, 200)
        after = self.client.get("/agent/messages", headers=self.headers())
        self.assertEqual(after.status_code, 200)
        self.assertEqual(len(after.json()), 3)

    def test_agent_survives_owner_lock_and_starting_new_owner(self):
        self.assertEqual(self.client.get("/agent/messages", headers=self.headers()).status_code, 200)
        self.assertEqual(self.client.post("/api/lock").status_code, 200)
        self.assertEqual(self.client.get("/agent/messages", headers=self.headers()).status_code, 200)
        # Restore only for test teardown; owner handle was correctly closed.
        self.vault.open("disposable-password")

    def test_two_vaults_identical_key_slot_identity_and_serialization(self):
        second = OgygiaStorage(self.directory / "second.cbox")
        second.open("other-disposable-password")
        try:
            other_account = second.add_account({"imap_host": "imap.example.test", "imap_user": "other@example.test"})
            for _ in range(3):
                second.add_api_key({"name": "Dummy", "permissions": "read"})
            other_slot, raw = second.add_api_key({"name": "Other", "permissions": "read,sync", "account_ids": str(other_account)})
            self.assertEqual(other_slot, self.keys["read,write,sync"][0])
            self.jobs._engine_factory = BlockingEngine
            BlockingEngine.entered.clear()
            first = self.client.post("/agent/jobs", headers=self.headers(), json={"account_id": self.a})
            self.assertEqual(first.status_code, 200)
            self.assertTrue(BlockingEngine.entered.wait(3))
            second_job = self.client.post("/agent/jobs", headers={"Authorization": "Bearer " + raw}, json={"account_id": other_account})
            self.assertEqual(second_job.status_code, 200)
            self.assertNotEqual(first.json()["initiator"]["id"], second_job.json()["initiator"]["id"])
            self.assertEqual(self.client.post("/agent/jobs", headers=self.headers(), json={}).status_code, 409)
            self.client.post(f"/agent/jobs/{first.json()['id']}/stop", headers=self.headers())
            self.client.post(f"/agent/jobs/{second_job.json()['id']}/stop", headers={"Authorization": "Bearer " + raw})
            self.join_workers()
        finally:
            second.stop_search_index()
            second.close()

    def test_job_history_stop_retry_lock_independence_and_scope(self):
        self.jobs._engine_factory = BlockingEngine
        BlockingEngine.entered.clear()
        job = self.client.post("/agent/jobs", headers=self.headers(), json={"account_id": self.a, "folders": ["INBOX"]}).json()
        self.assertTrue(BlockingEngine.entered.wait(3))
        self.assertEqual(self.client.post("/api/lock").status_code, 200)
        stopped = self.client.post(f"/agent/jobs/{job['id']}/stop", headers=self.headers())
        self.assertEqual(stopped.status_code, 200)
        self.join_workers()
        detail = self.client.get(f"/agent/jobs/{job['id']}", headers=self.headers()).json()
        self.assertEqual(detail["status"], "cancelled")
        self.jobs._engine_factory = CompletedEngine
        retried = self.client.post(f"/agent/jobs/{job['id']}/retry", headers=self.headers()).json()
        self.join_workers()
        self.assertEqual(retried["retry_of"], job["id"])
        self.assertEqual(len(self.client.get("/agent/jobs", headers=self.headers()).json()["jobs"]), 2)
        self.vault.open("disposable-password")
        foreign = self.jobs.start(self.vault, "owner", account_id=self.b, run_async=False)
        self.assertEqual(self.client.get(f"/agent/jobs/{foreign['id']}", headers=self.headers()).status_code, 404)
        self.assertEqual(self.client.post(f"/agent/jobs/{foreign['id']}/stop", headers=self.headers()).status_code, 404)

    def test_foreign_job_collision_does_not_disclose_job_id(self):
        self.jobs._engine_factory = BlockingEngine
        BlockingEngine.entered.clear()
        foreign = self.jobs.start(self.vault, "owner", account_id=self.b)
        self.assertTrue(BlockingEngine.entered.wait(3))
        denied = self.client.post("/agent/jobs", headers=self.headers(), json={"account_id": self.a})
        self.assertEqual(denied.status_code, 409)
        self.assertNotIn("job_id", denied.json()["detail"])
        self.jobs.stop(self.vault, foreign["id"])
        self.join_workers()

    def test_rekey_is_serialized_with_active_job(self):
        self.jobs._engine_factory = BlockingEngine
        BlockingEngine.entered.clear()
        job = self.jobs.start(self.vault, "owner", account_id=self.a)
        self.assertTrue(BlockingEngine.entered.wait(3))
        response = self.client.post("/api/change-password", json={"current_password": "disposable-password", "new_password": "must-not-change"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.vault._password, "disposable-password")
        self.jobs.stop(self.vault, job["id"])
        self.join_workers()

    def test_attachment_scope_and_binding(self):
        allowed = self.vault.store_attachment(self.a_ids[0], {"filename": "allowed.txt", "data": b"allowed"})
        foreign = self.vault.store_attachment(self.foreign_id, {"filename": "foreign.txt", "data": b"foreign"})
        response = self.client.get(f"/agent/messages/{self.a_ids[0]}/attachments/{allowed}", headers=self.headers())
        self.assertEqual(response.content, b"allowed")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get(f"/agent/messages/{self.a_ids[0]}/attachments/{foreign}", headers=self.headers()).status_code, 404)
        self.assertEqual(self.client.get(f"/agent/messages/{self.foreign_id}/attachments/{foreign}", headers=self.headers()).status_code, 403)
        self.assertEqual(self.client.get(f"/agent/messages/{self.a_ids[0]}/attachments/{allowed}", headers=self.headers("write")).status_code, 403)

    def test_owner_autosync_settings_and_mailbox_roles(self):
        self.jobs.register_owner(self.vault, "owner-test")
        settings = {"enabled": True, "interval_seconds": 120, "account_ids": [self.a], "folders": ["INBOX"]}
        configured = self.client.put("/api/autosync", json=settings)
        self.assertEqual(configured.status_code, 200)
        self.assertTrue(configured.json()["enabled"])
        self.assertFalse(configured.json()["paused"])
        self.assertEqual(self.client.get("/api/autosync").json()["account_ids"], [self.a])
        self.assertEqual(self.client.put("/api/autosync", json={**settings, "account_ids": [9999]}).status_code, 404)
        response = self.client.put(f"/api/accounts/{self.a}", json={"mailbox_roles": {"archive": "Archives/2026"}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.vault.get_mailbox_role(self.a, "archive"), "Archives/2026")
        invalid = self.client.put(f"/api/accounts/{self.a}", json={"mailbox_roles": {"unknown_role": "Bad"}})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(self.vault.get_mailbox_role(self.a, "archive"), "Archives/2026")

    def test_scoped_events_expiry_and_cursor_binding(self):
        first = self.client.get("/agent/events?limit=1", headers=self.headers()).json()
        self.assertTrue(all(event["account_id"] == self.a for event in first["events"]))
        cursor = first["next_cursor"]
        for _ in range(5):
            self.vault.append_event("local.changed", self.a, payload={"body": "never audited", "status": "ok"})
            self.vault.append_event("local.changed", self.b)
        self.vault.prune_events(2)
        expired = self.client.get("/agent/events", params={"cursor": cursor}, headers=self.headers()).json()
        self.assertTrue(expired["resync_required"])
        self.assertEqual(expired["events"], [])
        current = self.client.get("/agent/events", headers=self.headers()).json()
        self.assertEqual(len(current["events"]), 1)
        self.assertNotIn("body", current["events"][0]["payload"])
        self.assertEqual(self.client.get("/api/events", params={"cursor": current["next_cursor"]}).status_code, 400)

    def test_key_create_rejects_invalid_permissions_and_account_ids(self):
        for body in ({"permissions": "admin"}, {"permissions": ""}, {"account_ids": "1,nope"},
                     {"account_ids": "9999"}, {"account_ids": ","}, {"name": " "}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/api/api-keys", json=body).status_code, 400)

    def test_capabilities_and_typed_openapi_security(self):
        self.assertEqual(self.client.get("/agent/capabilities").status_code, 401)
        capability = self.client.get("/agent/capabilities", headers=self.headers("sync")).json()
        self.assertEqual(capability["permissions"], ["sync"])
        self.assertEqual(capability["account_ids"], [self.a])
        schema = self.client.get("/openapi.json").json()
        operation = schema["paths"]["/agent/query"]["post"]
        self.assertEqual(operation["security"], [{"AgentBearer": []}])
        self.assertIn("$ref", operation["requestBody"]["content"]["application/json"]["schema"])
        self.assertEqual(schema["components"]["schemas"]["QueryResponse"]["properties"]["items"]["items"]["$ref"], "#/components/schemas/MessageSummary")

    def test_sync_openapi_declares_progress_counters_and_nullable_diagnostics(self):
        from pydantic import ValidationError
        from ogygia.workspace_api import SyncProgress, SyncWarning

        schema = self.client.get("/openapi.json").json()["components"]["schemas"]
        properties = schema["SyncProgress"]["properties"]
        expected_types = {"scanned": "integer", "downloaded_messages": "integer", "committed": "integer",
                          "retry_attempt": "integer", "retry_limit": "integer", "retry_delay_seconds": "number",
                          "error_code": "string", "retryable": "boolean"}
        for field, expected_type in expected_types.items():
            self.assertEqual({branch["type"] for branch in properties[field]["anyOf"]}, {expected_type, "null"})
            self.assertNotIn(field, schema["SyncProgress"].get("required", []))
        for model in ("SyncJob", "SyncWarning"):
            for field, expected_type in (("error_code", "string"), ("retryable", "boolean")):
                self.assertEqual({branch["type"] for branch in schema[model]["properties"][field]["anyOf"]}, {expected_type, "null"})
        # Older persisted progress and nullable diagnostic payloads remain valid.
        legacy = SyncProgress.model_validate({"phase": "queued", "scanned": None, "committed": None,
                                             "downloaded_messages": None, "retryable": None})
        self.assertIsNone(legacy.scanned)
        self.assertIsNone(SyncWarning.model_validate({"warning_code": "uidvalidity_changed"}).error_code)
        with self.assertRaises(ValidationError):
            SyncProgress.model_validate({"phase": "downloading", "committed": -1})

    def test_owner_bearer_never_enters_agent_visible_history(self):
        operation = self.client.post("/api/bulk", json={"message_ids": [self.a_ids[0]], "action": "read"})
        self.assertEqual(operation.status_code, 200)
        job = self.client.post("/api/jobs", json={"account_id": self.a})
        self.assertEqual(job.status_code, 200)
        self.join_workers()
        for path in ("/agent/operations", "/agent/jobs", "/agent/events"):
            response = self.client.get(path, headers=self.headers("read"))
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("owner-test", response.text)

    def test_external_agent_workflow_retry_apply_and_undo(self):
        from scripts.agent_workspace import AgentClient, workflow

        class FailedEngine(CompletedEngine):
            def sync(self, account_id, folders=None):
                raise RuntimeError("Disposable remote fixture failure")

        factories = [FailedEngine, CompletedEngine]
        self.jobs._engine_factory = lambda *args, **kwargs: factories.pop(0)(*args, **kwargs)
        test = self
        raw_key = self.headers()["Authorization"].removeprefix("Bearer ")

        class EndpointAdapter(AgentClient):
            def call(self, path, payload=None):
                response = test.client.request("POST" if payload is not None else "GET", "/agent" + path,
                                               headers={"Authorization": "Bearer " + self.key}, json=payload)
                test.assertEqual(response.status_code, 200)
                return response.json()

            def wait(self, job_id, timeout=180):
                test.join_workers()
                return self.call("/jobs/" + job_id)

        adapter = EndpointAdapter("https://mail.example.test", raw_key)
        output = io.StringIO()
        with redirect_stdout(output):
            state = workflow(adapter, {}, [self.a], "Agent reviewed", apply=True, retry=True)
        self.assertNotIn(raw_key, output.getvalue())
        self.assertNotIn("owner-test", output.getvalue())
        self.assertIn('"status": "completed"', output.getvalue())
        self.assertIn("cursor", state)
        self.assertEqual(len(adapter.call("/jobs")["jobs"]), 2)
        self.assertTrue(all("Agent reviewed" in self.vault.get_email(eid)["labels"] for eid in self.a_ids))
        undo = adapter.call("/bulk/" + state["last_operation_id"] + "/undo", {})
        self.assertEqual({item["status"] for item in undo["items"]}, {"undone"})


if __name__ == "__main__":
    unittest.main()
