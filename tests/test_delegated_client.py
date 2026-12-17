"""Real SQLCipher fixtures for delegated first-party client boundaries."""
from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from ogygia import server
from ogygia.permissions import PERMISSIONS
from ogygia.remote_images import RemoteImage
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER, sqlcipher
from ogygia.sync_jobs import SyncJobService
from ogygia.vault_runtime import VaultRuntime


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires real SQLCipher")
class DelegatedClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.vault = OgygiaStorage(self.directory / "fixture.cbox")
        self.vault.open("disposable-client-password")
        self.vault.stop_search_index()
        self.a = self.vault.add_account({"name": "Allowed", "imap_host": "imap.example.test",
                                         "imap_user": "a@example.test", "imap_pass": "stored-fixture-secret"})
        self.b = self.vault.add_account({"name": "Foreign", "imap_host": "foreign.example.test",
                                         "imap_user": "b@example.test", "imap_pass": "foreign-fixture-secret"})
        self.message = self.vault.store_email({"uid": "INBOX/1", "account_id": self.a, "subject": "Allowed",
                            "body": "Allowed body", "labels": "allowed-label", "received_date": "2026-01-01"})
        self.foreign = self.vault.store_email({"uid": "INBOX/1", "account_id": self.b, "subject": "Foreign",
                            "body": "Foreign body", "labels": "foreign-label", "received_date": "2026-10-01"})
        self.vault.upsert_folder("INBOX", account_id=self.a)
        self.vault.upsert_folder("INBOX", account_id=self.b)
        self.image = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (80).to_bytes(4, "big") + (60).to_bytes(4, "big")
        conn = self.vault._get_conn()
        self.attachment = conn.execute("INSERT INTO attachments(email_id,filename,content_type,data,size) VALUES(?,?,?,?,?)",
                            (self.message, "allowed.png", "image/png", self.image, len(self.image))).lastrowid
        self.foreign_attachment = conn.execute("INSERT INTO attachments(email_id,filename,content_type,data,size) VALUES(?,?,?,?,?)",
                            (self.foreign, "foreign.png", "image/png", self.image, len(self.image))).lastrowid
        conn.commit()
        self.keys = {}
        for permission in sorted(PERMISSIONS):
            identity, raw = self.vault.add_api_key({"name": permission, "permissions": permission, "account_ids": str(self.a)})
            self.keys[permission] = (identity, {"Authorization": "Bearer " + raw})
        self.dir_patch = patch.object(server, "_VAULT_DIR", self.directory)
        self.dir_patch.start()
        self.jobs = SyncJobService(auto_scheduler=False)
        self.jobs_patch = patch("ogygia.sync_jobs.sync_jobs", self.jobs)
        self.jobs_patch.start()
        server._vault_sessions["client-owner"] = self.vault
        self.client = TestClient(server.app)
        self.client.cookies.set(server._SESSION_COOKIE, "client-owner")

    def tearDown(self):
        self.client.close()
        self.jobs.shutdown(stop_workers=True)
        self.jobs_patch.stop()
        self.dir_patch.stop()
        for vault, _, _ in list(server._agent_vault_cache.values()):
            vault.close()
        server._agent_vault_cache.clear()
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        self.vault.stop_search_index()
        self.vault.close()
        self.tmp.cleanup()

    def headers(self, permission="read"):
        return self.keys[permission][1]

    def test_read_bootstrap_is_scoped_and_matches_capability_discovery(self):
        response = self.client.get("/agent/client/bootstrap", headers=self.headers())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        payload = response.json()
        self.assertEqual([row["id"] for row in payload["messages"]], [self.message])
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["labels"], ["allowed-label"])
        self.assertEqual([row["id"] for row in payload["accounts"]], [self.a])
        self.assertEqual(next(row for row in payload["folders"] if row["name"] == "INBOX")["message_count"], 1)
        self.assertNotIn("imap_pass", payload["accounts"][0])
        self.assertNotIn("vault_path", payload["status"])
        self.assertEqual(payload["capabilities"], self.client.get("/agent/capabilities", headers=self.headers()).json())
        self.assertIn("remote-write-previews", payload["capabilities"]["features"])
        self.assertEqual(payload["capabilities"]["permissions"], ["read"])

    def test_every_nonread_grant_has_metadata_without_retrieving_mail_or_credentials(self):
        original_get_conn = OgygiaStorage._get_conn
        blocked = []

        def authorize(action, table, column, *_):
            if action == sqlcipher.SQLITE_READ and (table in {"emails", "attachments", "folders", "label_usage"}
                    or table == "accounts" and column in {"imap_pass", "imap_host", "imap_user", "imap_port"}):
                blocked.append((table, column))
                return sqlcipher.SQLITE_DENY
            return sqlcipher.SQLITE_OK

        def guarded(storage):
            connection = original_get_conn(storage)
            connection.set_authorizer(authorize)
            return connection

        for permission in sorted(PERMISSIONS - {"read"}):
            with self.subTest(permission=permission):
                # Cold discovery/migration is separately owned by storage; the
                # accepted client response must never query restricted data.
                self.assertEqual(self.client.get("/agent/capabilities", headers=self.headers(permission)).status_code, 200)
                with patch.object(OgygiaStorage, "_get_conn", guarded):
                    bootstrap = self.client.get("/agent/client/bootstrap", headers=self.headers(permission))
                    metadata = self.client.get("/agent/status/metadata", headers=self.headers(permission))
                self.assertEqual(bootstrap.status_code, 200, bootstrap.text)
                self.assertEqual(metadata.status_code, 200, metadata.text)
                value = bootstrap.json()
                self.assertEqual(value["accounts"], [{"id": self.a, "name": "Allowed"}])
                for field in ("messages", "folders", "labels"):
                    self.assertEqual(value[field], [])
                self.assertIsNone(value["total"])
                self.assertEqual(value["capabilities"]["permissions"], [permission])
                self.assertEqual(metadata.json()["accounts"], value["accounts"])
                self.assertEqual(self.client.get("/agent/messages", headers=self.headers(permission)).status_code, 403)
        self.assertEqual(blocked, [])

    def test_invalid_missing_and_owner_bearers_never_fall_back_to_owner_cookie(self):
        for path in ("/agent/client/bootstrap", "/agent/status/metadata", "/agent/inline-images/1"):
            for headers in ({}, {"Authorization": "Bearer invalid"}, {"Authorization": "Bearer client-owner"}):
                with self.subTest(path=path, headers=bool(headers)):
                    self.assertEqual(self.client.get(path, headers=headers).status_code, 401)
        response = self.client.get("/api/status", headers=self.headers())
        self.assertTrue(response.json()["locked"])

    def test_warm_revoke_rotation_and_parent_narrowing_apply_to_client_discovery(self):
        parent = self.client.post("/api/keys", json={"name": "Parent", "permissions": ["read", "manage_keys"],
                                                  "account_ids": [self.a, self.b]}).json()
        child = self.client.post("/agent/keys", headers={"Authorization": "Bearer " + parent["key"]},
                                json={"name": "Child", "permissions": ["read"], "account_ids": [self.a]}).json()
        child_headers = {"Authorization": "Bearer " + child["key"]}
        self.assertEqual(self.client.get("/agent/client/bootstrap", headers=child_headers).json()["total"], 1)
        narrowed = self.client.put(f"/api/keys/{parent['id']}", json={"name": "Parent", "permissions": ["read", "manage_keys"],
                                                                   "account_ids": [self.b]})
        self.assertEqual(narrowed.status_code, 200, narrowed.text)
        empty = self.client.get("/agent/client/bootstrap", headers=child_headers).json()
        self.assertEqual(empty["capabilities"]["account_ids"], [])
        self.assertEqual(empty["messages"], [])
        self.assertEqual(empty["accounts"], [])
        self.assertEqual(empty["total"], 0)
        self.assertEqual(self.client.get("/agent/status/metadata", headers=child_headers).json()["accounts"], [])
        rotated = self.client.post(f"/api/keys/{child['id']}/rotate").json()
        self.assertEqual(self.client.get("/agent/client/bootstrap", headers=child_headers).status_code, 401)
        child_headers = {"Authorization": "Bearer " + rotated["key"]}
        self.assertEqual(self.client.get("/agent/status/metadata", headers=child_headers).status_code, 200)
        self.client.post(f"/api/keys/{parent['id']}/revoke")
        self.assertEqual(self.client.get("/agent/status/metadata", headers=child_headers).status_code, 401)

    def test_inline_images_authorize_parent_before_any_blob_read(self):
        read = self.client.get(f"/agent/inline-images/{self.attachment}", headers=self.headers())
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.content, self.image)
        self.assertEqual(read.headers["x-content-type-options"], "nosniff")
        self.assertIn("no-store", read.headers["cache-control"])
        with patch.object(OgygiaStorage, "get_attachment_data", side_effect=AssertionError("unauthorized blob read")):
            self.assertEqual(self.client.get(f"/agent/inline-images/{self.foreign_attachment}", headers=self.headers()).status_code, 403)
            self.assertEqual(self.client.get(f"/agent/inline-images/{self.attachment}", headers=self.headers("sync")).status_code, 403)

    def test_remote_images_require_read_and_preserve_privacy_filter(self):
        with patch("ogygia.remote_images.fetch_remote_image", return_value=RemoteImage(self.image, "image/png")) as fetch:
            response = self.client.post("/agent/remote-images", headers=self.headers(), json={"url": "https://images.example.test/image.png"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, self.image)
            self.assertEqual(fetch.call_count, 1)
            denied = self.client.post("/agent/remote-images", headers=self.headers("sync"), json={"url": "https://images.example.test/image.png"})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(fetch.call_count, 1)

    def test_scoped_account_route_does_not_load_unrelated_accounts_or_passwords(self):
        # The old compatibility route loaded SELECT * for every account first.
        with patch.object(OgygiaStorage, "list_accounts", side_effect=AssertionError("unscoped accounts retrieval")):
            response = self.client.get("/agent/accounts", headers=self.headers())
            labels = self.client.get(f"/agent/labels?account_id={self.a}", headers=self.headers())
            denied_labels = self.client.get(f"/agent/labels?account_id={self.b}", headers=self.headers())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["accounts"]], [self.a])
        self.assertNotIn("imap_pass", response.text)
        self.assertEqual(labels.status_code, 200, labels.text)
        self.assertEqual(labels.json()["labels"], ["allowed-label"])
        self.assertEqual(denied_labels.status_code, 403)


class DelegatedImageLeaseTests(unittest.TestCase):
    def test_cancelled_async_auth_worker_releases_a_lease_acquired_after_request_cleanup(self):
        runtime = VaultRuntime()
        outer_handles = []
        entered, resume, worker_released = threading.Event(), threading.Event(), threading.Event()
        fake = SimpleNamespace(vault_path=Path(".build/readonly-image-lease-fixture.cbox"))
        original_release = runtime.release

        def auth(*_args):
            entered.set()
            if not resume.wait(5):
                raise AssertionError("Auth worker was not resumed")
            runtime.lease(fake)

        def release(handles):
            original_release(handles)
            if handles is not outer_handles:
                worker_released.set()

        async def scenario():
            token = runtime.request_handles.set(outer_handles)
            try:
                task = asyncio.create_task(server.delegated_remote_image(
                    server.RemoteImageRequest(url="https://images.example.test/fixture.png"), None))
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                runtime.release(outer_handles)  # middleware has already ended
                self.assertEqual(outer_handles, [])
                resume.set()
                self.assertTrue(await asyncio.to_thread(worker_released.wait, 5))
                self.assertEqual(outer_handles, [])
                self.assertEqual(runtime._leases, {})
                self.assertEqual(runtime._path_leases, {})
            finally:
                resume.set()
                original_release(outer_handles)
                runtime.request_handles.reset(token)

        with (patch.object(server, "vault_runtime", runtime), patch.object(runtime, "release", side_effect=release),
              patch.object(server, "_workspace_context", side_effect=auth),
              patch.object(server, "_remote_image_response", side_effect=AssertionError("cancelled request fetched image")) as fetch):
            asyncio.run(scenario())
            fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
