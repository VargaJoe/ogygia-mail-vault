from __future__ import annotations

import hashlib
import io
import json
import tempfile
import threading
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from ogygia import server
from ogygia.permissions import PERMISSIONS
from ogygia.storage import OgygiaStorage, InvalidPasswordError, StorageError
from ogygia.sync_jobs import SyncJobService


class KeyAdminTransferTests(unittest.TestCase):
    def test_transfer_waiting_context_rejects_key_rotated_after_authentication(self):
        from ogygia.key_admin import revoke_managed
        from ogygia.vault_transfer import _authorize
        slot = next(s for s in self.vault._keyring.load()["key_slots"] if s["id"] == self.whole_id)
        captured = server._agent_workspace_context(self.vault, slot)
        with patch.object(server, "_get_session_id", return_value="transfer-owner"):
            owner = server._owner_workspace_context()
        revoke_managed(owner, self.whole_id, rotate=True)
        for grant in ("backup", "restore"):
            with self.subTest(grant=grant), self.assertRaises(Exception) as rejected:
                _authorize(captured, grant)
            self.assertEqual(rejected.exception.status_code, 401)
            self.assertEqual(rejected.exception.detail["code"], "key_rotated")

    def test_failed_newer_schema_open_retires_connections(self):
        path = self.directory / "newer-schema.cbox"
        created = OgygiaStorage(path)
        created.open("fixture-newer-password")
        self.addCleanup(created.close)
        self.addCleanup(created.stop_search_index)
        _, key = created.add_api_key({"name": "fixture", "permissions": "read"})
        created.set_meta("schema_version", "999")
        created.stop_search_index()
        created.close()
        for operation in (lambda v: v.open("fixture-newer-password"), lambda v: v.open_with_private_key(key)):
            rejected = OgygiaStorage(path)
            with self.assertRaises(StorageError):
                operation(rejected)
            self.assertFalse(rejected.is_open)
            self.assertEqual(len(rejected._connections), 0)
            self.assertIsNone(getattr(rejected._local, "conn", None))
        path.unlink()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.vault = OgygiaStorage(self.directory / "first.cbox")
        self.vault.open("fixture-master-password")
        self.a = self.vault.add_account({"name": "Allowed", "imap_host": "imap.example.test", "imap_user": "a@example.test"})
        self.b = self.vault.add_account({"name": "Foreign", "imap_host": "imap.example.test", "imap_user": "b@example.test"})
        self.mid = self.vault.store_email({"uid": "INBOX/1", "account_id": self.a, "body": "synthetic fixture", "subject": "Fixture"})
        self.service = SyncJobService(auto_scheduler=False)
        self.patches = [patch.object(server, "_VAULT_DIR", self.directory), patch("ogygia.sync_jobs.sync_jobs", self.service)]
        for item in self.patches:
            item.start()
        server._vault_sessions["transfer-owner"] = self.vault
        self.owner = TestClient(server.app)
        self.owner.cookies.set(server._SESSION_COOKIE, "transfer-owner")
        self.agent = TestClient(server.app)
        self.parent_id, self.parent = self.key("read,manage_keys,backup,restore", str(self.a))
        self.whole_id, self.whole = self.key("read,manage_keys,backup,restore")

    def tearDown(self):
        self.service.shutdown(stop_workers=True)
        self.owner.close()
        self.agent.close()
        for vault, _, _ in server._agent_vault_cache.values():
            vault.stop_search_index()
            vault.close()
        server._agent_vault_cache.clear()
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        self.vault.stop_search_index()
        self.vault.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def key(self, permissions, scope=""):
        identity, value = self.vault.add_api_key({"name": "fixture", "permissions": permissions, "account_ids": scope})
        return identity, {"Authorization": "Bearer " + value}

    def issue(self, permissions, scope=None, headers=None):
        return self.agent.post("/agent/keys", headers=headers or self.parent,
                               json={"name": "child", "permissions": permissions, "account_ids": scope})

    def test_actual_server_matrix_all_seven_new_grants_are_independent_and_scoped(self):
        cases = [("manage_keys", "get", "/keys", 200),
                 ("manage_accounts", "get", f"/accounts/{self.a}/settings", 200),
                 ("manage_sync", "get", f"/accounts/{self.a}/sync-policy", 200),
                 ("remote_write", "get", "/remote-actions", 200),
                 ("purge", "post", "/purge/preview", 200),
                 ("backup", "post", "/backups", 201),
                 ("restore", "post", "/restores/validate", 201)]
        foreign_message = self.vault.store_email({"uid": "INBOX/foreign", "account_id": self.b,
                                                 "body": "synthetic foreign fixture"})
        with patch("ogygia.sync.SyncEngine._connect", side_effect=AssertionError("Permission matrix must not contact a provider")) as connect:
            # Every multipart denial uses a genuinely valid encrypted package,
            # so the result demonstrates authorization, not malformed input.
            _, package = self.backup()

            def dispatch(client, case, headers=None, prefix="/agent", foreign=False):
                grant, method, path, _ = case
                kwargs = {"headers": headers} if headers else {}
                if foreign and grant in {"manage_accounts", "manage_sync"}:
                    path = path.replace(f"/accounts/{self.a}/", f"/accounts/{self.b}/")
                if grant == "purge":
                    kwargs["json"] = {"message_ids": [foreign_message if foreign else self.mid]}
                elif grant == "backup":
                    kwargs["json"] = {"backup_password": "fixture-backup-password"}
                elif grant == "restore":
                    kwargs.update(files={"file": ("fixture.zip", package)}, data={"backup_password": "fixture-backup-password"})
                return getattr(client, method)(prefix + path, **kwargs)

            singles = {grant: self.key(grant, "" if grant in {"backup", "restore"} else str(self.a))[1]
                       for grant, _, _, _ in cases}
            for held_grant, headers in singles.items():
                for case in cases:
                    required_grant, _, _, success = case
                    with self.subTest(held=held_grant, required=required_grant):
                        result = dispatch(self.agent, case, headers)
                        self.assertEqual(result.status_code, success if held_grant == required_grant else 403, result.text)

            revoked_id, revoked = self.key(",".join(sorted(PERMISSIONS)))
            self.assertEqual(self.agent.get("/agent/keys", headers=revoked).status_code, 200)
            self.vault.revoke_api_key(revoked_id)
            for identity, headers in (("missing", None), ("invalid", {"Authorization": "Bearer invalid"}), ("revoked-warm", revoked)):
                for case in cases:
                    with self.subTest(identity=identity, required=case[0]):
                        self.assertEqual(dispatch(self.agent, case, headers).status_code, 401)

            for permissions in ("read", "read,sync", "read,sync,write"):
                _, headers = self.key(permissions)
                for case in cases:
                    with self.subTest(legacy=permissions, required=case[0]):
                        self.assertEqual(dispatch(self.agent, case, headers).status_code, 403)

            for case in cases:
                with self.subTest(identity="owner", required=case[0]):
                    result = dispatch(self.owner, case, prefix="/api")
                    self.assertEqual(result.status_code, case[3], result.text)

            for case in cases:
                if case[0] in {"manage_accounts", "manage_sync", "purge"}:
                    with self.subTest(foreign_account=case[0]):
                        self.assertEqual(dispatch(self.agent, case, singles[case[0]], foreign=True).status_code, 403)
                if case[0] in {"backup", "restore"}:
                    _, scoped = self.key(case[0], str(self.a))
                    with self.subTest(account_limited_transfer=case[0]):
                        self.assertEqual(dispatch(self.agent, case, scoped).status_code, 403)
            connect.assert_not_called()

    def test_all_legacy_combinations_deny_admin_backup_restore(self):
        for permissions in ("read", "read,sync", "read,sync,write"):
            _, headers = self.key(permissions)
            for method, route, payload in (("get", "/agent/keys", None),
                        ("post", "/agent/backups", {"backup_password": "fixture-backup-password"}),
                        ("post", "/agent/keys", {"name": "child", "permissions": ["read"]})):
                kwargs = {"headers": headers}
                if payload is not None:
                    kwargs["json"] = payload
                self.assertEqual(getattr(self.agent, method)(route, **kwargs).status_code, 403)
        self.assertEqual(self.agent.get("/agent/keys").status_code, 401)
        self.assertEqual(self.agent.get("/agent/keys", headers={"Authorization": "Bearer invalid"}).status_code, 401)
        # Owner control-plane auth is independent of a whole-vault private key.
        self.assertEqual(self.agent.get("/api/keys", headers=self.whole).status_code, 403)

    def test_delegation_scope_ceiling_self_and_sibling_denial(self):
        self.assertEqual(self.issue(["read", "purge"]).status_code, 403)
        self.assertEqual(self.issue(["read"], [self.b]).status_code, 403)
        created = self.issue(["read"]).json()
        self.assertEqual(created["principal"]["effective_account_ids"], [self.a])
        child_headers = {"Authorization": "Bearer " + created["key"]}
        self.assertEqual(self.agent.get("/agent/accounts", headers=child_headers).json()["accounts"][0]["id"], self.a)
        self.assertEqual(self.agent.post(f"/agent/keys/{self.parent_id}/rotate", headers=self.parent).status_code, 404)
        self.assertEqual(self.agent.post(f"/agent/keys/{self.whole_id}/revoke", headers=self.parent).status_code, 404)
        self.assertEqual(self.agent.get("/agent/keys", headers=child_headers).status_code, 403)

    def test_warm_child_revoke_and_monotonic_deleted_parent_identity(self):
        created = self.issue(["read"]).json()
        child_headers = {"Authorization": "Bearer " + created["key"]}
        self.assertEqual(self.agent.get("/agent/accounts", headers=child_headers).status_code, 200)
        self.owner.delete(f"/api/api-keys/{self.parent_id}")
        self.assertEqual(self.agent.get("/agent/accounts", headers=child_headers).status_code, 401)
        identity, _ = self.key("read,manage_keys")
        self.assertGreater(identity, created["id"])
        self.assertEqual(self.agent.get("/agent/accounts", headers=child_headers).status_code, 401)

    def test_live_narrowing_and_rotation_preserve_principal_and_reject_old_key(self):
        created = self.issue(["read", "manage_keys"]).json()
        headers = {"Authorization": "Bearer " + created["key"]}
        leaf = self.issue(["read"], headers=headers).json()
        leaf_headers = {"Authorization": "Bearer " + leaf["key"]}
        self.assertEqual(self.agent.get("/agent/accounts", headers=leaf_headers).status_code, 200)
        rotated = self.agent.post(f"/agent/keys/{created['id']}/rotate", headers=self.parent).json()
        self.assertEqual(rotated["id"], created["id"])
        self.assertEqual(self.agent.get("/agent/keys", headers=headers).status_code, 401)
        replacement = {"Authorization": "Bearer " + rotated["key"]}
        self.assertEqual(self.agent.get("/agent/keys", headers=replacement).status_code, 200)
        self.assertEqual(self.agent.get("/agent/accounts", headers=leaf_headers).status_code, 200)
        changed = self.agent.put(f"/agent/keys/{created['id']}", headers=self.parent,
                                json={"name": "narrowed", "permissions": ["manage_keys"], "account_ids": [self.a]})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.agent.get("/agent/accounts", headers=leaf_headers).status_code, 403)
        self.agent.post(f"/agent/keys/{created['id']}/revoke", headers=self.parent)
        self.assertEqual(self.agent.get("/agent/keys", headers=replacement).status_code, 401)

    def test_implemented_grants_only_and_validation_does_not_echo_secrets(self):
        for permission in ("draft", "send"):
            result = self.owner.post("/api/keys", json={"name": "fixture", "permissions": [permission]})
            self.assertEqual(result.status_code, 201)
        for permission in ("unknown", "scheduled_send"):
            result = self.owner.post("/api/keys", json={"name": "fixture", "permissions": [permission]})
            self.assertEqual(result.status_code, 400)
        self.assertEqual(self.owner.post("/api/api-keys", json={"name": "fixture", "permissions": ",".join(PERMISSIONS)}).status_code, 200)
        secret = "shortSecret"
        result = self.agent.post("/agent/backups", headers=self.whole, json={"backup_password": secret})
        self.assertEqual(result.status_code, 422)
        self.assertNotIn(secret, result.text)

    def backup(self):
        result = self.agent.post("/agent/backups", headers=self.whole, json={"backup_password": "fixture-backup-password"})
        self.assertEqual(result.status_code, 201, result.text)
        identity = result.json()["id"]
        response = self.agent.get(f"/agent/backups/{identity}/download", headers=self.whole)
        self.assertEqual(response.status_code, 200)
        return identity, response.content

    def test_backup_publishes_before_pending_encrypted_metadata_index_restarts(self):
        from ogygia import vault_transfer
        from ogygia.vault_runtime import vault_runtime

        # Start with a genuine encrypted WAL write and an unfinished metadata
        # index, as on an upgraded vault whose background sort is still pending.
        self.vault.stop_search_index()
        foreign_mid = self.vault.store_email({"uid": "INBOX/foreign-transfer", "account_id": self.b,
                    "body": "synthetic foreign WAL fixture", "subject": "Foreign backup fixture"})
        conn = self.vault._get_conn()
        conn.execute("DROP INDEX IF EXISTS idx_workspace_list_metadata")
        conn.commit()
        self.assertFalse(self.vault._list_metadata_index_ready(conn))
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertGreater(Path(str(self.vault.vault_path) + "-wal").stat().st_size, 0)
        original_slots = self.vault._keyring.load()["key_slots"]

        original_build = OgygiaStorage._build_list_metadata_index
        original_start = OgygiaStorage.start_search_index
        original_stop = OgygiaStorage.stop_search_index
        original_save = vault_transfer._save
        initial_writer = threading.Event()
        restarted_writer = threading.Event()
        release_writer = threading.Event()
        builds = []
        lifecycle = []

        def held_real_index(storage, index_conn, stop):
            if storage.vault_path != self.vault.vault_path:
                return original_build(storage, index_conn, stop)
            # The trace runs after the real builder acquired BEGIN IMMEDIATE
            # and just before its real CREATE INDEX. Holding it therefore keeps
            # an actual SQLCipher writer lock rather than mocking persistence.
            def hold_create(statement):
                if "CREATE INDEX IF NOT EXISTS idx_workspace_list_metadata" in statement:
                    builds.append(statement)
                    (initial_writer if len(builds) == 1 else restarted_writer).set()
                    while not release_writer.is_set() and not stop.is_set():
                        release_writer.wait(0.01)

            index_conn.set_trace_callback(hold_create)
            try:
                return original_build(storage, index_conn, stop)
            finally:
                index_conn.set_trace_callback(None)

        def tracked_stop(storage, **kwargs):
            if storage.vault_path == self.vault.vault_path:
                lifecycle.append("stop")
            return original_stop(storage, **kwargs)

        def tracked_start(storage):
            if storage.vault_path != self.vault.vault_path:
                return original_start(storage)
            lifecycle.append("restart")
            original_start(storage)
            self.assertTrue(restarted_writer.wait(5), "Pending encrypted index did not restart")

        def durable_publication(ctx, identity, kind, result):
            # Keep the unfixed race deterministic and quick: it must fail on
            # the held writer, rather than wait the normal ten-second timeout.
            ctx.vault._get_conn().execute("PRAGMA busy_timeout=50")
            original_save(ctx, identity, kind, result)
            lifecycle.append("publish")
            with vault_runtime.lock:
                self.assertIn(vault_runtime.path(ctx.vault), vault_runtime._maintenance)
            independent = vault_transfer._connection(ctx.vault.vault_path, "fixture-master-password")
            try:
                row = independent.execute("SELECT kind,payload FROM vault_transfers WHERE id=?", (identity,)).fetchone()
                self.assertEqual(row[0], "backup")
                self.assertEqual(json.loads(row[1]), result)
                events = independent.execute("SELECT payload FROM workspace_events WHERE kind='vault_backup'").fetchall()
                self.assertEqual(len(events), 1)
                self.assertEqual(json.loads(events[0][0])["status"], "verified")
            finally:
                independent.close()

        with patch.object(OgygiaStorage, "_build_list_metadata_index", held_real_index), \
             patch.object(OgygiaStorage, "stop_search_index", tracked_stop), \
             patch.object(OgygiaStorage, "start_search_index", tracked_start), \
             patch.object(vault_transfer, "_save", durable_publication), \
             patch("ogygia.sync.SyncEngine._connect", side_effect=AssertionError("Provider connection forbidden")) as connect:
            try:
                original_start(self.vault)
                self.assertTrue(initial_writer.wait(5), "Initial encrypted index did not acquire its writer")
                result = self.owner.post("/api/backups", json={"backup_password": "fixture-backup-password"})
                self.assertEqual(result.status_code, 201, result.text)
                self.assertEqual(lifecycle, ["stop", "publish", "restart"])
                self.assertTrue(restarted_writer.is_set())
                self.assertEqual(len(builds), 2)
            finally:
                release_writer.set()
                original_stop(self.vault)
            connect.assert_not_called()

        identity = result.json()["id"]
        status = self.owner.get(f"/api/backups/{identity}")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertEqual(status.json(), result.json())
        download = self.owner.get(f"/api/backups/{identity}/download")
        self.assertEqual(download.status_code, 200, download.text)
        self.assertEqual(hashlib.sha256(download.content).hexdigest(), result.json()["sha256"])
        self.assertEqual(len(download.content), result.json()["bytes"])
        with tempfile.TemporaryDirectory(dir=self.directory) as temp:
            stage = Path(temp)
            with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
                for name in ("vault.cbox", "vault.cbox.keys", "manifest.json"):
                    (stage / name).write_bytes(archive.read(name))
            manifest = json.loads((stage / "manifest.json").read_text())
            vault_transfer._validate_cipher(stage / "vault.cbox", "fixture-backup-password", manifest)
            sidecar = vault_transfer._decrypt_sidecar(stage, "fixture-backup-password", manifest)
            self.assertEqual(sidecar["key_slots"], original_slots)
            snapshot = vault_transfer._connection(stage / "vault.cbox", "fixture-backup-password")
            try:
                self.assertEqual(snapshot.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(snapshot.execute("SELECT account_id,body FROM emails WHERE id=?", (self.mid,)).fetchone(),
                                 (self.a, "synthetic fixture"))
                self.assertEqual(snapshot.execute("SELECT account_id,body FROM emails WHERE id=?", (foreign_mid,)).fetchone(),
                                 (self.b, "synthetic foreign WAL fixture"))
                self.assertIsNone(snapshot.execute("SELECT 1 FROM sqlite_master WHERE name='idx_workspace_list_metadata'").fetchone())
            finally:
                snapshot.close()
        self.assertEqual(self.vault._keyring.load()["key_slots"], original_slots)
        self.assertEqual([account["id"] for account in self.agent.get("/agent/accounts", headers=self.parent).json()["accounts"]], [self.a])
        self.assertEqual(self.agent.get(f"/agent/messages/{foreign_mid}", headers=self.parent).status_code, 403)

    def test_scoped_backup_restore_denied_and_independent_password_required(self):
        self.assertEqual(self.agent.post("/agent/backups", headers=self.parent, json={"backup_password": "fixture-backup-password"}).status_code, 403)
        result = self.agent.post("/agent/backups", headers=self.whole, json={"backup_password": "fixture-master-password"})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.agent.post("/agent/restores/validate", headers=self.parent,
              files={"file": ("fixture.zip", b"not a backup")}, data={"backup_password": "fixture-backup-password"}).status_code, 403)

    def test_backup_cipher_and_sidecar_need_backup_secret(self):
        identity, package = self.backup()
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            self.assertNotIn(b"synthetic fixture", archive.read("vault.cbox"))
            with self.assertRaises((ValueError, UnicodeDecodeError)):
                json.loads(archive.read("vault.cbox.keys"))
            copy_path = self.directory / "backup-fixture.cbox"
            copy_path.write_bytes(archive.read("vault.cbox"))
            encrypted = OgygiaStorage(copy_path)
            with self.assertRaises(InvalidPasswordError):
                encrypted.open("fixture-master-password")
            encrypted.open("fixture-backup-password")
            self.assertEqual(encrypted.get_email(self.mid)["body"], "synthetic fixture")
            encrypted.stop_search_index()
            encrypted.close()
            copy_path.unlink()
        _, unrelated = self.key("backup,restore")
        self.assertEqual(self.agent.get(f"/agent/backups/{identity}", headers=unrelated).status_code, 404)

    def test_isolated_restore_new_vault_keys_disabled_and_collision_rejected(self):
        _, package = self.backup()
        result = self.agent.post("/agent/restores/validate", headers=self.whole,
                    files={"file": ("fixture.zip", package)}, data={"backup_password": "fixture-backup-password"})
        self.assertEqual(result.status_code, 201, result.text)
        identity = result.json()["id"]
        req = {"vault_name": "first.cbox", "backup_password": "fixture-backup-password", "new_password": "fixture-restored-password"}
        self.assertEqual(self.agent.post(f"/agent/restores/{identity}/commit", headers=self.whole, json=req).status_code, 409)
        req["vault_name"] = "restored.cbox"
        committed = self.agent.post(f"/agent/restores/{identity}/commit", headers=self.whole, json=req)
        self.assertEqual(committed.status_code, 200, committed.text)
        restored = OgygiaStorage(self.directory / "restored.cbox")
        restored.open("fixture-restored-password")
        self.assertEqual(restored.get_email(self.mid)["body"], "synthetic fixture")
        self.assertEqual(restored.list_api_keys(), [])
        restored.stop_search_index()
        restored.close()
        self.assertEqual(self.vault.get_email(self.mid)["body"], "synthetic fixture")
        repeated = self.agent.post(f"/agent/restores/{identity}/commit", headers=self.whole, json=req)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json(), committed.json())
        self.assertEqual(self.agent.get(f"/agent/restores/{identity}", headers=self.whole).json(), committed.json())
        req["vault_name"] = "different-target.cbox"
        self.assertEqual(self.agent.post(f"/agent/restores/{identity}/commit", headers=self.whole, json=req).status_code, 409)
        self.assertFalse((self.directory / req["vault_name"]).exists())

    def test_invalid_wrong_password_tamper_newer_schema_and_path_traversal(self):
        _, package = self.backup()
        response = self.agent.post("/agent/restores/validate", headers=self.whole,
                files={"file": ("fixture.zip", package)}, data={"backup_password": "wrong-backup-password"})
        self.assertEqual(response.status_code, 422)
        for newer in (False, True):
            with zipfile.ZipFile(io.BytesIO(package)) as source:
                out = io.BytesIO()
                with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as target:
                    for name in source.namelist():
                        content = source.read(name)
                        if name == "manifest.json":
                            manifest = json.loads(content)
                            if newer:
                                manifest["schema_version"] = 999
                            else:
                                manifest["files"]["vault.cbox"]["sha256"] = "0" * 64
                            content = json.dumps(manifest).encode()
                        target.writestr(name, content)
            result = self.agent.post("/agent/restores/validate", headers=self.whole,
                     files={"file": ("fixture.zip", out.getvalue())}, data={"backup_password": "fixture-backup-password"})
            self.assertEqual(result.status_code, 409 if newer else 422)
        result = self.agent.post("/agent/restores/" + "a" * 32 + "/commit", headers=self.whole,
                   json={"vault_name": "../escape.cbox", "backup_password": "fixture-backup-password", "new_password": "fixture-restored-password"})
        self.assertEqual(result.status_code, 422)

    def test_restore_audit_failure_rolls_back_only_owned_destination_and_allows_retry(self):
        _, package = self.backup()
        validated = self.agent.post("/agent/restores/validate", headers=self.whole,
                    files={"file": ("fixture.zip", package)}, data={"backup_password": "fixture-backup-password"})
        self.assertEqual(validated.status_code, 201, validated.text)
        identity = validated.json()["id"]
        target = self.directory / "rollback-restored.cbox"
        protected = self.directory / "untouched.cbox"
        protected.write_bytes(b"unrelated protected fixture")
        protected.with_suffix(".cbox.keys").write_bytes(b"unrelated protected sidecar")
        original_sidecar = self.vault._keyring.sidecar_path.read_bytes()
        source_mail = self.vault.get_email(self.mid)
        req = {"vault_name": target.name, "backup_password": "fixture-backup-password", "new_password": "fixture-restored-password"}

        def fail_persist(ctx, transfer_id, kind, result):
            # Simulate a persistence failure after a transaction has already
            # changed the status, so rollback must undo SQL as well as files.
            ctx.vault._get_conn().execute("UPDATE vault_transfers SET payload=? WHERE id=?",
                                         (json.dumps({"status": "partial"}), transfer_id))
            raise RuntimeError("Synthetic transfer audit persistence failure")

        with patch("ogygia.vault_transfer._save", side_effect=fail_persist):
            with self.assertRaisesRegex(RuntimeError, "Synthetic transfer audit"):
                self.agent.post(f"/agent/restores/{identity}/commit", headers=self.whole, json=req)
        self.assertFalse(target.exists())
        self.assertFalse(target.with_suffix(".cbox.keys").exists())
        self.assertEqual(protected.read_bytes(), b"unrelated protected fixture")
        self.assertEqual(protected.with_suffix(".cbox.keys").read_bytes(), b"unrelated protected sidecar")
        self.assertEqual(self.vault._keyring.sidecar_path.read_bytes(), original_sidecar)
        self.assertEqual(self.vault.get_email(self.mid), source_mail)
        self.assertEqual((self.directory / ".ogygia-transfers" / (identity + ".zip")).read_bytes(), package)
        state = self.agent.get(f"/agent/restores/{identity}", headers=self.whole)
        self.assertEqual(state.status_code, 200)
        self.assertEqual(state.json()["status"], "validated")
        retry = self.agent.post(f"/agent/restores/{identity}/commit", headers=self.whole, json=req)
        self.assertEqual(retry.status_code, 200, retry.text)
        restored = OgygiaStorage(target)
        try:
            restored.open("fixture-restored-password")
            self.assertEqual(restored.get_email(self.mid)["body"], source_mail["body"])
            self.assertEqual(restored.list_api_keys(), [])
        finally:
            restored.stop_search_index()
            restored.close()

    def test_malformed_manifest_top_level_list_returns_typed_422(self):
        _, package = self.backup()
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(package)) as source, zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as target:
            for name in source.namelist():
                target.writestr(name, b"[]" if name == "manifest.json" else source.read(name))
        response = self.agent.post("/agent/restores/validate", headers=self.whole,
                    files={"file": ("fixture.zip", output.getvalue())}, data={"backup_password": "fixture-backup-password"})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"]["code"], "invalid_backup")
        self.assertNotIn("fixture-backup-password", response.text)
        self.assertFalse(list((self.directory / ".ogygia-transfers").glob("validate-*")))

    def test_restore_rechecks_live_grant_and_account_scope_after_request_authorization(self):
        from ogygia import vault_transfer
        _, package = self.backup()
        validated = self.agent.post("/agent/restores/validate", headers=self.whole,
                    files={"file": ("fixture.zip", package)}, data={"backup_password": "fixture-backup-password"})
        self.assertEqual(validated.status_code, 201, validated.text)
        identity = validated.json()["id"]
        original_exclusive = vault_transfer._exclusive
        initial = next(s for s in self.vault._keyring.load()["key_slots"] if s["id"] == self.whole_id)
        for narrowed in ({"permissions": "read,backup"}, {"account_ids": str(self.a)}):
            with self.subTest(narrowed=narrowed):
                @contextmanager
                def exclusive_then_narrow(vault):
                    with original_exclusive(vault):
                        data = vault._keyring.load()
                        slot = next(s for s in data["key_slots"] if s["id"] == self.whole_id)
                        slot.update(narrowed)
                        vault._keyring.save(data)
                        yield

                req = {"vault_name": "narrowed-restored.cbox", "backup_password": "fixture-backup-password", "new_password": "fixture-restored-password"}
                with patch.object(vault_transfer, "_exclusive", exclusive_then_narrow):
                    response = self.agent.post(f"/agent/restores/{identity}/commit", headers=self.whole, json=req)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json()["detail"]["code"], "whole_vault_required")
                self.assertFalse((self.directory / req["vault_name"]).exists())
                self.assertFalse((self.directory / (req["vault_name"] + ".keys")).exists())
                self.assertEqual(json.loads(self.vault._get_conn().execute("SELECT payload FROM vault_transfers WHERE id=?", (identity,)).fetchone()[0])["status"], "validated")
                self.assertEqual(self.vault.get_email(self.mid)["body"], "synthetic fixture")
                # Reset only the disposable key metadata for the next scenario.
                data = self.vault._keyring.load()
                slot = next(s for s in data["key_slots"] if s["id"] == self.whole_id)
                slot.update(permissions=initial["permissions"], account_ids=initial["account_ids"])
                self.vault._keyring.save(data)
