from __future__ import annotations

import imaplib
import json
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ogygia import local_sync_api as api
from ogygia.storage import OgygiaStorage
from ogygia.sync import ProviderError, SyncEngine, provider_error
from ogygia.sync_jobs import SyncBusyError, SyncJobService
from ogygia.workspace_api import WorkspaceContext


class Provider:
    def __init__(self):
        self.capabilities = (b"MOVE", b"UIDPLUS")
        self.validity = 100
        self.mailboxes = {"INBOX": {"1": set(), "2": set(), "99": {"\\deleted"}}, "Archive": {}}
        self.selected = "INBOX"
        self.commands = []
        self.fail = None
        self.reject = None
        self.fetch_fail = None

    def select(self, folder, readonly=True):
        self.selected = folder.strip('"')
        self.commands.append(("SELECT", self.selected, readonly))
        return ("OK", [str(len(self.mailboxes[self.selected])).encode()]) if self.selected in self.mailboxes else ("NO", [])

    def response(self, code):
        return code, [str(self.validity).encode()] if code == "UIDVALIDITY" else [None]

    def list(self):
        return "OK", [b'() "/" "INBOX"', b'(\\Archive) "/" "Archive"']

    def logout(self):
        self.commands.append(("LOGOUT",))

    def uid(self, command, *args):
        command = command.upper()
        self.commands.append((command, *args))
        box = self.mailboxes[self.selected]
        if command == "SEARCH":
            return "OK", [" ".join(box).encode()]
        uid = str(args[0])
        if command == "FETCH":
            if self.fetch_fail == uid:
                self.fetch_fail = None
                raise ConnectionError("fixture-secret BODY-PRIVATE")
            if uid not in box:
                return "OK", [None]
            header = f'1 (UID {uid} FLAGS ({" ".join(box[uid])}))'.encode()
            if "BODY" in args[-1].upper():
                return "OK", [(header, b"From: test@example.test\r\nSubject: Fixture\r\n\r\nBODY-PRIVATE")]
            return "OK", [header]
        if self.reject == (command, uid):
            return "NO", [b"fixture-secret"]
        if command == "STORE":
            flag = str(args[-1]).strip("()").lower()
            if str(args[1]).startswith("+"):
                box[uid].add(flag)
            else:
                box[uid].discard(flag)
        elif command == "MOVE":
            self.mailboxes[args[-1].strip('"')][uid] = box.pop(uid)
        elif command == "EXPUNGE":
            box.pop(uid, None)
        else:
            raise AssertionError(command)
        if self.fail == (command, uid):
            self.fail = None
            raise ConnectionError("fixture-secret BODY-PRIVATE")
        return "OK", []

    def fetch(self, sequence, query):
        return "OK", [f'{i} (UID {uid})'.encode() for i, uid in enumerate(self.mailboxes[self.selected], 1)]

    def expunge(self):
        raise AssertionError("Broad EXPUNGE is forbidden")

    def close(self):
        raise AssertionError("CLOSE can broadly expunge")


class LocalSyncApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = OgygiaStorage(Path(self.tmp.name) / "fixture.cbox")
        self.vault.open("fixture-password")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.account = self.vault.add_account({"name": "Fixture", "imap_host": "imap.example.test", "imap_user": "user@example.test", "imap_pass": "fixture-secret", "max_messages": 0})
        self.foreign = self.vault.add_account({"name": "Foreign", "imap_host": "imap.example.test", "imap_user": "foreign@example.test", "imap_pass": "foreign-secret"})
        self.vault.bind_mailbox_identity(self.account, "INBOX", 100)
        self.ids = [self.vault.store_email({"account_id": self.account, "uid": f"INBOX/{uid}", "subject": "Private", "body": "BODY-PRIVATE"}) for uid in (1, 2)]
        self.foreign_id = self.vault.store_email({"account_id": self.foreign, "uid": "INBOX/1", "body": "FOREIGN-BODY"})
        self.remote = Provider()

        def factory(vault, **kwargs):
            engine = SyncEngine(vault, **kwargs)
            engine._connect = lambda _account: setattr(engine, "_imap", self.remote)
            return engine

        self.factory = factory
        factory._message_flags = SyncEngine._message_flags
        self.service = SyncJobService(engine_factory=factory, auto_scheduler=False)
        self.addCleanup(lambda: self.service.shutdown(stop_workers=True))
        self.service_vault = OgygiaStorage(self.vault.vault_path)
        self.service_vault.open("fixture-password")
        self.addCleanup(self.service_vault.close)
        self.service.register_service(self.service_vault)
        self.actions = api.RemoteActionService(factory)
        self.permissions = {"sync", "remote_write", "manage_accounts", "manage_sync"}
        self.allowed = {self.account}
        self.principal = {"type": "agent", "id": "stable-agent-id"}
        self.live = {"permissions": self.permissions, "account_ids": self.allowed}
        self.app = FastAPI()

        def context(request, permission):
            bearer = request.headers.get("authorization", "")
            if bearer == "Bearer owner":
                return WorkspaceContext(self.vault, None, {"type": "owner", "id": "owner-session-secret"}, self.permissions | {permission})
            if bearer != "Bearer key":
                raise HTTPException(401, "Invalid bearer")
            if permission not in self.permissions:
                raise HTTPException(403, "Grant required")
            return WorkspaceContext(self.vault, self.allowed, self.principal, self.permissions)

        self.context = context
        self.patches = [patch.object(api, "sync_jobs", self.service), patch.object(api, "remote_actions", self.actions), patch.object(api, "SyncEngine", factory)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        api.install_routes(self.app, context, lambda vault, issuer: self.live if issuer["id"] == "stable-agent-id" else None)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def request(self, method, route, data=None, owner=False):
        return self.client.request(method, "/api" + route if owner else "/agent" + route,
                                   json=data, headers={"Authorization": "Bearer owner" if owner else "Bearer key"})

    def opt_in(self, enabled=True):
        response = self.request("PUT", f"/accounts/{self.account}/remote-write", {"enabled": enabled}, owner=True)
        self.assertEqual(response.status_code, 200, response.text)

    def preview(self, operation="seen", ids=None, **options):
        self.opt_in()
        data = {"message_ids": ids or [self.ids[0]], "operation": operation, **options}
        if operation in {"seen", "flagged"}:
            data.setdefault("value", True)
        response = self.request("POST", "/remote-actions/preview", data)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def apply(self, value):
        response = self.request("POST", "/remote-actions/apply", {"preview_id": value["id"]})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_connection_discovery_permissions_scope_and_sanitized_errors(self):
        for route, permission in (("remote-folders", "sync"), ("test-connection", "manage_accounts")):
            method = "GET" if route == "remote-folders" else "POST"
            self.permissions.discard(permission)
            self.assertEqual(self.request(method, f"/accounts/{self.account}/{route}").status_code, 403)
            self.permissions.add(permission)
            self.assertEqual(self.request(method, f"/accounts/{self.foreign}/{route}").status_code, 403)
            self.assertEqual(self.request(method, f"/accounts/{self.account}/{route}").status_code, 200)
        with patch.object(SyncEngine, "list_remote_folders", side_effect=ConnectionError("fixture-secret BODY-PRIVATE")):
            result = self.request("GET", f"/accounts/{self.account}/remote-folders")
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["detail"]["code"], "provider_network")
        self.assertNotIn("fixture-secret", result.text)
        self.assertNotIn("BODY-PRIVATE", result.text)

    def test_provider_error_classification_and_login_no_secret_leak(self):
        for exc, code, retryable in ((ssl.SSLError("secret"), "provider_tls", False), (ConnectionError("secret"), "provider_network", True), (imaplib.IMAP4.abort("secret"), "provider_network", True)):
            error = provider_error(exc)
            self.assertEqual((error.code, error.retryable), (code, retryable))
            self.assertNotIn("secret", json.dumps(error.as_dict()))
        mock_imap = type("LoginFailure", (), {"login": lambda *args: (_ for _ in ()).throw(imaplib.IMAP4.error("fixture-secret"))})()
        with patch("ogygia.sync.imaplib.IMAP4_SSL", return_value=mock_imap):
            with self.assertRaises(ProviderError) as caught:
                SyncEngine(self.vault)._connect(self.vault.get_account(self.account))
        self.assertEqual(caught.exception.code, "provider_auth")

    def test_account_settings_write_only_secrets_and_endpoint_rebinding(self):
        route = f"/accounts/{self.account}/settings"
        read = self.request("GET", route)
        self.assertEqual(read.status_code, 200)
        self.assertTrue(read.json()["credential_configured"])
        self.assertEqual(self.request("PUT", route, {"idle_enabled": True}).status_code, 403)
        owner = self.request("PUT", route, {"idle_enabled": True}, owner=True)
        self.assertEqual(owner.json()["idle_status"], "paused")
        self.assertTrue(owner.json()["idle_enabled"])
        self.assertNotIn("imap_pass", read.text)
        self.assertNotIn("fixture-secret", read.text)
        changed = self.request("PUT", route, {"imap_host": "new.example.test"})
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(self.vault.get_account(self.account)["imap_host"], "imap.example.test")
        self.assertEqual(self.request("PUT", route, {"imap_host": "new.example.test", "owner_rebind_credentials": True}).status_code, 403)
        result = self.request("PUT", route, {"imap_host": "new.example.test", "imap_pass": "replacement-secret"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("replacement-secret", result.text)
        self.assertEqual(self.vault.get_account(self.account)["imap_pass"], "replacement-secret")
        owner = self.request("PUT", route, {"imap_host": "owner.example.test", "owner_rebind_credentials": True}, owner=True)
        self.assertEqual(owner.status_code, 200)
        for forbidden in ("sort_order", "sync_mark_read", "remote_write_enabled"):
            self.assertEqual(self.request("PUT", route, {forbidden: True}).status_code, 422)
        self.assertEqual(self.request("GET", f"/accounts/{self.foreign}/settings").status_code, 403)

    def test_remote_write_default_off_delegate_cannot_enable(self):
        data = {"message_ids": [self.ids[0]], "operation": "seen", "value": True}
        self.assertEqual(self.request("POST", "/remote-actions/preview", data).status_code, 403)
        self.assertEqual(self.request("PUT", f"/accounts/{self.account}/remote-write", {"enabled": True}).status_code, 403)
        self.assertFalse(api.remote_write_enabled(self.vault, self.account))
        self.opt_in()
        self.permissions.discard("remote_write")
        self.assertEqual(self.request("POST", "/remote-actions/preview", data).status_code, 403)

    def test_flags_preview_bound_source_durable_idempotency_and_no_bodies(self):
        value = self.preview()
        self.assertEqual(value["items"][0]["uidvalidity"], 100)
        self.assertFalse(any(command[0] in {"STORE", "MOVE", "EXPUNGE"} for command in self.remote.commands))
        done = self.apply(value)
        self.assertEqual(done["status"], "applied")
        self.assertIn("\\seen", self.remote.mailboxes["INBOX"]["1"])
        before = len([cmd for cmd in self.remote.commands if cmd[0] == "STORE"])
        self.assertEqual(self.apply(value), done)
        self.assertEqual(len([cmd for cmd in self.remote.commands if cmd[0] == "STORE"]), before)
        self.vault.close()
        self.vault.open("fixture-password")
        result = self.request("GET", "/remote-actions/" + value["id"])
        self.assertEqual(result.json()["status"], "applied")
        stored = " ".join(row[0] for row in self.vault._get_conn().execute("SELECT payload FROM remote_actions"))
        for private in ("fixture-secret", "fixture-password", "BODY-PRIVATE", "owner-session-secret"):
            self.assertNotIn(private, stored)

    def test_scope_principal_expiry_uidvalidity_and_optin_rechecked(self):
        self.opt_in()
        self.assertEqual(self.request("POST", "/remote-actions/preview", {"message_ids": [self.foreign_id], "operation": "seen", "value": True}).status_code, 404)
        value = self.preview()
        self.principal["id"] = "different-agent"
        self.assertEqual(self.request("GET", "/remote-actions/" + value["id"]).status_code, 404)
        self.principal["id"] = "stable-agent-id"
        self.allowed = {self.foreign}
        self.assertEqual(self.request("POST", "/remote-actions/apply", {"preview_id": value["id"]}).status_code, 404)
        self.allowed = {self.account}
        self.opt_in(False)
        self.assertEqual(self.request("POST", "/remote-actions/apply", {"preview_id": value["id"]}).status_code, 403)
        self.opt_in()
        self.remote.validity = 200
        done = self.apply(value)
        self.assertEqual(done["items"][0]["error"]["code"], "provider_identity")
        self.assertFalse(any(cmd[0] == "STORE" for cmd in self.remote.commands))
        self.remote.validity = 100
        value = self.preview()
        ctx = WorkspaceContext(self.vault, self.allowed, self.principal, self.permissions)
        saved = self.actions.get(ctx, value["id"])
        saved["expires_at"] = "2000-01-01T00:00:00+00:00"
        self.actions._save(self.vault, saved)
        self.assertEqual(self.request("POST", "/remote-actions/apply", {"preview_id": value["id"]}).status_code, 409)

    def test_partial_failures_retry_only_failed_items(self):
        value = self.preview(ids=self.ids)
        self.remote.reject = ("STORE", "2")
        done = self.apply(value)
        self.assertEqual(done["status"], "partial")
        self.assertEqual([item["outcome"] for item in done["items"]], ["applied", "failed"])
        self.assertNotIn("fixture-secret", json.dumps(done))
        self.remote.reject = None
        retried = self.request("POST", f'/remote-actions/{value["id"]}/retry').json()
        self.assertEqual(retried["status"], "applied")
        self.assertEqual([item["attempts"] for item in retried["items"]], [1, 2])

    def test_unknown_flag_reconciles_without_repeat_store(self):
        value = self.preview("flagged")
        self.remote.fail = ("STORE", "1")
        unknown = self.apply(value)
        self.assertEqual(unknown["status"], "unknown")
        self.assertNotIn("fixture-secret", json.dumps(unknown))
        result = self.request("POST", f'/remote-actions/{value["id"]}/retry')
        self.assertEqual(result.json()["status"], "applied")
        self.assertEqual(len([cmd for cmd in self.remote.commands if cmd[0] == "STORE"]), 1)

    def test_unknown_move_persists_and_never_replays(self):
        value = self.preview("move", destination="Archive")
        self.remote.fail = ("MOVE", "1")
        unknown = self.apply(value)
        self.assertEqual(unknown["status"], "unknown")
        self.assertIn("1", self.remote.mailboxes["Archive"])
        for _ in range(2):
            result = self.request("POST", f'/remote-actions/{value["id"]}/retry')
            self.assertEqual(result.json()["status"], "unknown")
        self.assertEqual(len([cmd for cmd in self.remote.commands if cmd[0] == "MOVE"]), 1)

    def test_unknown_move_cannot_be_replayed_via_another_preview(self):
        value = self.preview("move", destination="Archive")
        self.remote.reject = ("MOVE", "1")
        unknown = self.apply(value)
        self.assertEqual(unknown["status"], "unknown")
        # A non-OK MOVE response can still have partial provider effects.
        self.remote.reject = None
        again = self.request("POST", "/remote-actions/preview", {"message_ids": [self.ids[0]], "operation": "move", "destination": "Archive"})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["detail"]["code"], "provider_outcome_unresolved")
        self.assertEqual(len([cmd for cmd in self.remote.commands if cmd[0] == "MOVE"]), 1)

    def test_move_preview_rejects_missing_destination_without_source_claim(self):
        self.opt_in()
        result = self.request("POST", "/remote-actions/preview", {"message_ids": [self.ids[0]], "operation": "move", "destination": "Missing mailbox"})
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["detail"]["code"], "provider_folder")
        self.assertFalse(any(cmd[0] == "MOVE" for cmd in self.remote.commands))
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM remote_move_claims").fetchone()[0], 0)

    def test_provider_endpoint_change_invalidates_preview_and_deleted_local_item_is_partial(self):
        value = self.preview(ids=self.ids)
        self.vault._get_conn().execute("DELETE FROM emails WHERE id=?", (self.ids[0],))
        self.vault._get_conn().commit()
        done = self.apply(value)
        self.assertEqual(done["status"], "partial")
        self.assertEqual([item["outcome"] for item in done["items"]], ["failed", "applied"])
        value = self.preview(ids=[self.ids[1]])
        self.request("PUT", f"/accounts/{self.account}/settings", {"imap_host": "new.example.test", "imap_pass": "replacement"})
        changed = self.request("POST", "/remote-actions/apply", {"preview_id": value["id"]})
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()["detail"]["code"], "provider_configuration_changed")

    def test_targeted_delete_preserves_unrelated_deleted_and_reconciles(self):
        value = self.preview("delete")
        self.remote.fail = ("EXPUNGE", "1")
        self.assertEqual(self.apply(value)["status"], "unknown")
        result = self.request("POST", f'/remote-actions/{value["id"]}/reconcile')
        self.assertEqual(result.json()["status"], "applied")
        self.assertIn("99", self.remote.mailboxes["INBOX"])
        self.assertIn(("EXPUNGE", "1"), self.remote.commands)
        self.remote.capabilities = ()
        unsafe = self.request("POST", "/remote-actions/preview", {"message_ids": [self.ids[1]], "operation": "delete"})
        self.assertEqual(unsafe.status_code, 502)

    def test_interrupted_inflight_state_recovers_unknown_before_retry(self):
        value = self.preview("move", destination="Archive")
        ctx = WorkspaceContext(self.vault, self.allowed, self.principal, self.permissions)
        saved = self.actions.get(ctx, value["id"])
        saved.update(status="applying")
        saved["items"][0].update(outcome="inflight", attempts=1)
        self.actions._save(self.vault, saved)
        self.vault.close()
        self.vault.open("fixture-password")
        result = self.request("POST", f'/remote-actions/{value["id"]}/retry')
        self.assertEqual(result.json()["status"], "unknown")
        self.assertFalse(any(cmd[0] == "MOVE" for cmd in self.remote.commands))

    def test_owner_remote_outcome_remains_bound_to_owner_after_new_unlock_session(self):
        self.opt_in()
        first = WorkspaceContext(self.vault, None, {"type": "owner", "id": "old-owner-session"}, self.permissions)
        second = WorkspaceContext(self.vault, None, {"type": "owner", "id": "new-owner-session"}, self.permissions)
        value = self.actions.preview(first, api.RemotePreviewRequest(message_ids=[self.ids[0]], operation="move", destination="Archive"))
        self.remote.fail = ("MOVE", "1")
        self.actions.apply(first, value["id"])
        self.assertEqual(self.actions.get(second, value["id"])["status"], "unknown")
        self.assertEqual(len(self.actions.list(second)), 1)
        self.assertEqual(self.request("GET", "/remote-actions").json()["actions"], [])
        schedule = self.request("POST", "/sync/schedules", {"account_ids": [self.account], "enabled": True}, owner=True)
        self.assertEqual(schedule.status_code, 200, schedule.text)
        self.assertEqual(schedule.json()["issuer"], {"type": "owner", "id": "owner"})

    def test_agent_legacy_sync_import_only_and_owner_opted_in_behavior(self):
        self.vault.update_account(self.account, {"sync_mark_read": True})
        agent = self.service.start(self.vault, self.principal, account_id=self.account, run_async=False)
        self.assertEqual(agent["status"], "completed")
        self.assertEqual(agent["warnings"][0]["warning_code"], "remote_write_required")
        self.assertFalse(any(cmd[0] == "STORE" for cmd in self.remote.commands))
        # New validity forces a new imported row while preserving originals.
        self.remote.validity = 200
        owner = self.service.start(self.vault, {"type": "owner", "id": "owner"}, account_id=self.account, run_async=False)
        self.assertEqual(owner["status"], "completed")
        self.assertTrue(any(cmd[0] == "STORE" for cmd in self.remote.commands))

    def test_sync_reconnect_rescans_and_counts_commits_without_duplicates(self):
        self.remote.fetch_fail = "99"
        # Stored 1+2 already exist; only 99 is initially uncommitted.
        with patch("ogygia.sync.time.sleep"):
            job = self.service.start(self.vault, self.principal, account_id=self.account, run_async=False)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["result"][str(self.account)]["INBOX"], 1)
        self.assertEqual(job["progress"]["committed"], 1)
        self.assertGreaterEqual(job["progress"]["scanned"], 6)
        self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM emails WHERE account_id=?", (self.account,)).fetchone()[0], 3)

    def test_schedule_requires_sync_revalidates_issuer_and_survives_owner_logout(self):
        payload = {"account_ids": [self.account], "enabled": True, "interval_seconds": 30}
        self.permissions.discard("sync")
        self.assertEqual(self.request("POST", "/sync/schedules", payload).status_code, 403)
        self.permissions.add("sync")
        self.assertEqual(self.request("POST", "/sync/schedules", {**payload, "account_ids": [self.foreign]}).status_code, 403)
        self.service.register_owner(self.vault, "owner")
        response = self.request("POST", "/sync/schedules", payload)
        self.assertEqual(response.status_code, 200, response.text)
        value = response.json()
        self.live = None
        self.assertEqual(self.service.scheduler_tick(time.time() + 60), [])
        self.assertEqual(self.request("GET", "/sync/schedules/" + value["id"]).json()["pause_reason"], "issuer_invalid")
        self.live = {"permissions": self.permissions, "account_ids": {self.foreign}}
        self.assertEqual(self.service.scheduler_tick(time.time() + 60), [])
        self.live = {"permissions": self.permissions, "account_ids": {self.account}}
        jobs = self.service.scheduler_tick(time.time() + 60)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["initiator"], self.principal)
        self.service.unregister_owner("owner")
        for control in list(self.service._active.values()):
            control["thread"].join(8)
        continued = self.service.scheduler_tick(time.time() + 120)
        self.assertEqual(len(continued), 1)
        for control in list(self.service._active.values()):
            control["thread"].join(8)
        self.service.unregister_service(self.service_vault)
        self.assertEqual(self.service.scheduler_tick(time.time() + 180), [])
        status = self.request("GET", "/sync/schedules/" + value["id"]).json()
        self.assertEqual(status["pause_reason"], "service_unavailable")
        self.permissions.discard("manage_sync")
        self.assertEqual(self.request("GET", "/sync/schedules").status_code, 403)

    def test_schedule_second_live_check_cannot_launch_narrowed_issuer(self):
        self.service.register_owner(self.vault, "owner")
        response = self.request("POST", "/sync/schedules", {"account_ids": [self.account], "enabled": True, "interval_seconds": 30})
        self.assertEqual(response.status_code, 200)
        for narrowed in (None, {"permissions": {"read"}, "account_ids": {self.account}}, {"permissions": {"sync", "manage_sync"}, "account_ids": {self.foreign}}):
            valid = {"permissions": self.permissions, "account_ids": {self.account}}
            with patch.object(self.service, "principal_validator", side_effect=[valid, narrowed]):
                self.assertEqual(self.service.scheduler_tick(time.time() + 60), [])
        self.assertFalse(self.service._active)

    def test_sync_policy_does_not_enable_remote_optin_and_limits(self):
        route = f"/accounts/{self.account}/sync-policy"
        response = self.request("PUT", route, {"max_messages": 5, "sync_folders": "INBOX,Archive"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["remote_write_enabled"])
        for field in ("sync_mark_read", "sync_archive"):
            denied = self.request("PUT", route, {field: True})
            self.assertEqual(denied.status_code, 403)
            self.assertFalse(self.vault.get_account(self.account)[field])
        owner = self.request("PUT", route, {"sync_mark_read": True}, owner=True)
        self.assertEqual(owner.status_code, 200)
        self.assertEqual(self.request("PUT", route, {"remote_write_enabled": True}).status_code, 422)
        self.assertEqual(self.request("GET", f"/accounts/{self.foreign}/sync-policy").status_code, 403)
        self.assertEqual(self.request("POST", "/remote-actions/preview", {"message_ids": self.ids * 100, "operation": "delete"}).status_code, 422)
        schema = self.app.openapi()
        self.assertIn("/agent/remote-actions/preview", schema["paths"])
        self.assertIn("/api/accounts/{account_id}/settings", schema["paths"])

    def test_provider_lease_blocks_target_vault_without_blocking_other_vaults(self):
        other = OgygiaStorage(Path(self.tmp.name) / "other.cbox")
        other.open("other-password")
        self.addCleanup(other.close)
        self.addCleanup(other.stop_search_index)
        registered = threading.Event()
        with self.service.provider_maintenance(self.vault):
            with self.assertRaises(SyncBusyError):
                self.service.start(self.vault, self.principal, account_id=self.account)
            with self.assertRaises(SyncBusyError):
                with self.service.maintenance(self.vault):
                    self.fail("Key/backup maintenance must not race a provider mutation")
            thread = threading.Thread(target=lambda: (self.service.register_owner(other, "other"), registered.set()))
            thread.start()
            self.assertTrue(registered.wait(1), "An unrelated vault must remain available")
            thread.join(1)
            busy = self.request("PUT", f"/accounts/{self.account}/settings", {"name": "Busy"})
            self.assertEqual(busy.status_code, 409)
        changed = self.request("PUT", f"/accounts/{self.account}/settings", {"name": "Available"})
        self.assertEqual(changed.status_code, 200)

    def test_network_reconnect_is_bounded_and_auth_failure_does_not_retry(self):
        for error, expected_attempts in ((ConnectionError("fixture-secret"), 3), (ProviderError("provider_auth", "The provider rejected the account credentials."), 1)):
            engine = SyncEngine(self.vault)
            with patch.object(engine, "_connect", side_effect=error) as connect, patch("ogygia.sync.time.sleep"):
                with self.assertRaises(ProviderError):
                    engine.sync(self.account)
            self.assertEqual(connect.call_count, expected_attempts)

    def test_agent_remote_write_grant_also_requires_owner_account_optin(self):
        self.vault.update_account(self.account, {"sync_mark_read": True})
        blocked = self.service.start(self.vault, self.principal, account_id=self.account, allow_remote_write=True, run_async=False)
        self.assertEqual(blocked["warnings"][0]["warning_code"], "remote_write_required")
        self.assertFalse(any(cmd[0] == "STORE" for cmd in self.remote.commands))
        self.opt_in()
        self.remote.validity = 200
        permitted = self.service.start(self.vault, self.principal, account_id=self.account, allow_remote_write=True, run_async=False)
        self.assertEqual(permitted["status"], "completed")
        self.assertTrue(any(cmd[0] == "STORE" for cmd in self.remote.commands))


if __name__ == "__main__":
    unittest.main()
