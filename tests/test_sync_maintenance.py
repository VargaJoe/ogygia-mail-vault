from __future__ import annotations

import asyncio
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from ogygia import local_sync_api, server
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.sync_jobs import SyncBusyError, SyncJobService, SyncScheduleUnavailable
from ogygia.vault_runtime import VaultMaintenanceBusy


class FixtureEngine:
    def __init__(self, storage, progress_callback=None, stop_event=None):
        self.progress = progress_callback

    def sync(self, account_id, folders=None):
        if self.progress:
            self.progress({"phase": "committing", "committed": 1})
        return {folder: 1 for folder in folders or ["INBOX"]}

    def sync_all_accounts(self, folders=None, account_ids=None):
        return {account: self.sync(account, folders) for account in account_ids}


@unittest.skipUnless(_HAS_SQLCIPHER, "Maintenance regressions require disposable SQLCipher vaults.")
class SyncMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.vaults = []
        self.service_vaults = []
        self.jobs = SyncJobService(auto_scheduler=False, engine_factory=FixtureEngine)
        self.jobs_patch = patch("ogygia.sync_jobs.sync_jobs", self.jobs)
        self.jobs_patch.start()
        self.directory_patch = patch.object(server, "_VAULT_DIR", self.directory)
        self.directory_patch.start()
        for name in ("maintenance-a", "maintenance-b"):
            vault = OgygiaStorage(self.directory / (name + ".cbox"))
            vault.open("disposable-maintenance-password")
            vault.add_account({"name": name, "imap_host": "imap.example.test", "imap_user": "fixture@example.test"})
            self.vaults.append(vault)
            server._vault_sessions[name] = vault
            server._session_last_seen[name] = time.time()
            self.jobs.register_owner(vault, name, time.time() + 3600)
            service_vault = OgygiaStorage(vault.vault_path)
            service_vault.open("disposable-maintenance-password")
            self.vaults.append(service_vault)
            self.service_vaults.append(service_vault)
            self.jobs.register_service(service_vault)
        self.a, self.b = (server._vault_sessions[name] for name in ("maintenance-a", "maintenance-b"))
        self.service_a, self.service_b = self.service_vaults
        self.a_headers = {"Cookie": server._SESSION_COOKIE + "=maintenance-a"}
        self.b_headers = {"Cookie": server._SESSION_COOKIE + "=maintenance-b"}

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://example.test")

    async def asyncTearDown(self):
        await self.client.aclose()

    def tearDown(self):
        controls = list(self.jobs._active.values())
        self.jobs.shutdown(stop_workers=True)
        for control in controls:
            control["thread"].join(5)
        self.jobs_patch.stop()
        self.directory_patch.stop()
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        for vault in self.vaults:
            vault.stop_search_index()
            vault.close()
        self.temporary.cleanup()

    async def test_blocked_backup_preserves_other_vault_owner_requests_and_jobs(self):
        existing = self.jobs.start(self.b, {"type": "owner", "id": "fixture"}, run_async=False)
        entered, release = threading.Event(), threading.Event()
        copyfile = shutil.copyfile

        def blocked_copy(source, target, *args, **kwargs):
            if Path(source) == self.a.vault_path:
                entered.set()
                if not release.wait(8):
                    raise TimeoutError("Disposable backup gate was not released.")
            return copyfile(source, target, *args, **kwargs)

        with patch("ogygia.vault_transfer.shutil.copyfile", blocked_copy):
            backup = asyncio.create_task(self.client.post("/api/backups", headers=self.a_headers,
                                                         json={"backup_password": "independent-disposable-backup-password"}))
            try:
                self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
                # All requests share one ASGI loop. Ordinary owner requests touch
                # the scheduler, and job polling/start also acquire its lock.
                accounts, status, launched = await asyncio.wait_for(asyncio.gather(
                    self.client.get("/api/accounts", headers=self.b_headers),
                    self.client.get("/api/jobs/" + existing["id"], headers=self.b_headers),
                    self.client.post("/api/jobs", headers=self.b_headers, json={}),
                ), 2)
                self.assertEqual(accounts.status_code, 200)
                self.assertEqual(status.status_code, 200)
                self.assertEqual(status.json()["status"], "completed")
                self.assertEqual(launched.status_code, 200)
                self.assertFalse(backup.done())
                same_sync, same_rekey = await asyncio.wait_for(asyncio.gather(
                    self.client.post("/api/jobs", headers=self.a_headers, json={}),
                    self.client.post("/api/change-password", headers=self.a_headers,
                                     json={"current_password": "disposable-maintenance-password", "new_password": "changed-disposable-password"}),
                ), 2)
                self.assertEqual(same_sync.status_code, 409)
                self.assertEqual(same_rekey.status_code, 409)
                # Maintenance also excludes the background scheduler's SQL reads
                # for A while allowing it to inspect B's pending schedules.
                with patch.object(self.jobs, "_schedule", wraps=self.jobs._schedule) as schedules:
                    self.assertEqual(await asyncio.wait_for(asyncio.to_thread(self.jobs.scheduler_tick), 2), [])
                    self.assertEqual([call.args[0] for call in schedules.call_args_list], [self.service_b])

                for operation in ("sync", "provider", "rekey", "open"):
                    with self.subTest(operation=operation):
                        if operation == "sync":
                            with self.assertRaises(SyncBusyError):
                                self.jobs.start(self.a, {"type": "owner", "id": "fixture"}, run_async=False)
                        elif operation == "provider":
                            with self.assertRaises(SyncBusyError), self.jobs.provider_maintenance(self.a):
                                self.fail("Provider lease entered during backup.")
                        elif operation == "rekey":
                            with self.assertRaises(SyncBusyError), self.jobs.maintenance(self.a):
                                self.fail("A second maintenance operation entered during backup.")
                        else:
                            unopened = OgygiaStorage(self.a.vault_path)
                            with self.assertRaises(VaultMaintenanceBusy):
                                unopened.open("disposable-maintenance-password")
                            unopened.close()
            finally:
                release.set()
                response = await asyncio.wait_for(backup, 5)
            self.assertEqual(response.status_code, 201, response.text)
        # Reservation release is observable: the same vault can launch again.
        self.assertEqual(self.jobs.start(self.a, {"type": "owner", "id": "fixture"}, run_async=False)["status"], "completed")

    async def test_provider_lease_and_queued_sync_reject_rekey_and_release_on_error(self):
        with self.jobs.provider_maintenance(self.a):
            with self.jobs.provider_maintenance(self.a):
                with self.assertRaises(SyncBusyError), self.jobs.maintenance(self.a):
                    self.fail("Rekey entered a nested provider lease.")
        with self.assertRaisesRegex(RuntimeError, "fixture abort"):
            with self.jobs.maintenance(self.a):
                raise RuntimeError("fixture abort")
        self.assertEqual(self.jobs.start(self.a, {"type": "owner", "id": "fixture"}, run_async=False)["status"], "completed")
        entered, release = threading.Event(), threading.Event()

        class BlockingEngine(FixtureEngine):
            def sync(self, account_id, folders=None):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("Disposable worker gate was not released.")
                return super().sync(account_id, folders)

        self.jobs._engine_factory = BlockingEngine
        active = self.jobs.start(self.a, {"type": "owner", "id": "fixture"})
        try:
            self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
            with self.assertRaises(SyncBusyError) as busy:
                with self.jobs.maintenance(self.a):
                    self.fail("Rekey entered while an independent worker was queued.")
            self.assertEqual(busy.exception.job_id, active["id"])
        finally:
            release.set()
            for control in list(self.jobs._active.values()):
                control["thread"].join(5)

    def block_sql(self, vault, fragment):
        """Gate one real SQL operation without holding the connection registry."""
        entered, release = threading.Event(), threading.Event()
        original = vault._get_conn

        class Connection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, *args):
                if fragment in sql:
                    entered.set()
                    if not release.wait(8):
                        raise TimeoutError("Disposable SQL gate was not released.")
                return self.connection.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.connection, name)

        return patch.object(vault, "_get_conn", side_effect=lambda: Connection(original())), entered, release

    async def test_owner_query_and_lock_remain_responsive_during_history_sql(self):
        message = self.a.store_email({"account_id": 1, "uid": "INBOX/1", "subject": "Disposable owner query fixture"})
        sql_patch, entered, release = self.block_sql(self.a, "SELECT payload FROM sync_jobs")
        with sql_patch:
            # The history request retains its accepted handle while the owner
            # lock retires that session, matching an actual concurrent request.
            history = asyncio.create_task(self.client.get("/api/jobs", headers=self.a_headers))
            try:
                self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
                query = await asyncio.wait_for(self.client.post("/api/query", headers=self.a_headers,
                                                               json={"filters": {}, "limit": 10}), 2)
                self.assertEqual(query.status_code, 200, query.text)
                self.assertEqual([item["id"] for item in query.json()["items"]], [message])
                self.assertFalse(history.done())
                locked = await asyncio.wait_for(self.client.post("/api/lock", headers=self.a_headers), 2)
                self.assertEqual(locked.status_code, 200)
                self.assertEqual(self.jobs.owner_snapshots(self.a), [])
                self.assertFalse(history.done())
            finally:
                release.set()
                result = await asyncio.wait_for(history, 5)
            self.assertEqual(result.status_code, 200, result.text)

    async def test_owner_lock_during_service_scheduler_sql_preserves_launch(self):
        self.jobs.configure(self.a, "maintenance-a", enabled=True, interval_seconds=30)
        sql_patch, entered, release = self.block_sql(self.service_a, "SELECT value FROM vault_meta WHERE key='sync_schedule'")
        with sql_patch:
            tick = asyncio.create_task(asyncio.to_thread(self.jobs.scheduler_tick, time.time() + 60))
            try:
                self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
                query = await asyncio.wait_for(self.client.post("/api/query", headers=self.a_headers,
                                                               json={"filters": {}, "limit": 10}), 2)
                self.assertEqual(query.status_code, 200, query.text)
                locked = await asyncio.wait_for(self.client.post("/api/lock", headers=self.a_headers), 2)
                self.assertEqual(locked.status_code, 200)
                self.assertEqual(self.jobs.owner_snapshots(self.a), [])
                self.assertFalse(self.a.is_open, "Owner logout retires only the interactive handle.")
                self.assertTrue(self.service_a.is_open)
                self.assertFalse(tick.done())
            finally:
                release.set()
                started = await asyncio.wait_for(tick, 5)
            self.assertEqual(len(started), 1)
        for control in list(self.jobs._active.values()):
            await asyncio.to_thread(control["thread"].join, 5)
        self.assertEqual(self.jobs.get(self.service_a, started[0]["id"])["status"], "completed")
        self.assertFalse(self.jobs.scheduler_status(self.service_a)["paused"])

    async def test_scheduled_launch_rechecks_service_token_after_persistence_sql(self):
        service = self.jobs.service_snapshots(self.service_a)[0]
        sql_patch, entered, release = self.block_sql(self.service_a, "INSERT OR REPLACE INTO sync_jobs")
        with sql_patch:
            launch = asyncio.create_task(asyncio.to_thread(self.jobs.start, self.service_a,
                {"type": "scheduler", "id": "maintenance-service"}, schedule_service=service, run_async=False))
            try:
                self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
                await asyncio.wait_for(asyncio.to_thread(self.jobs.unregister_service, self.service_a), 2)
                # Registering the same handle cannot revive a stale launch token.
                self.jobs.register_service(self.service_a)
                self.assertFalse(self.jobs.service_active(service))
            finally:
                release.set()
                with self.assertRaises(SyncScheduleUnavailable):
                    await asyncio.wait_for(launch, 5)
        history = self.jobs.list_jobs(self.service_a)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["status"], "cancelled")
        self.assertIsNone(history[0]["started_at"])
        self.assertFalse(self.jobs._active)

    async def test_unregister_during_configuration_cannot_restore_service_registry(self):
        sql_patch, entered, release = self.block_sql(self.a, "SELECT value FROM vault_meta WHERE key='sync_schedule'")
        with sql_patch:
            configure = asyncio.create_task(asyncio.to_thread(self.jobs.configure, self.a, "maintenance-a",
                                                               enabled=True, interval_seconds=30))
            try:
                self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
                await asyncio.wait_for(asyncio.to_thread(self.jobs.unregister_service, self.service_a), 2)
                self.assertFalse(configure.done())
            finally:
                release.set()
                status = await asyncio.wait_for(configure, 5)
            self.assertTrue(status["paused"])
            self.assertEqual(status["pause_reason"], "service_unavailable")
        self.assertEqual(self.jobs.service_snapshots(self.a), [])
        self.assertEqual(self.jobs.scheduler_tick(time.time() + 60), [])

    async def test_service_disable_or_schedule_change_during_audit_cancels_acceptance(self):
        for change in ("unregister", "validator", "schedule_disabled"):
            with self.subTest(change=change):
                valid = {"value": True}
                self.jobs.register_service(self.service_a, validator=lambda: valid["value"])
                self.jobs.configure(self.a, "maintenance-a", enabled=True, interval_seconds=30)
                entered, release = threading.Event(), threading.Event()
                audit = self.jobs._audit

                def blocked_audit(vault, kind, job):
                    if kind == "sync_started":
                        entered.set()
                        if not release.wait(8):
                            raise TimeoutError("Disposable service acceptance gate was not released.")
                    return audit(vault, kind, job)

                with patch.object(self.jobs, "_audit", side_effect=blocked_audit):
                    launch = asyncio.create_task(asyncio.to_thread(self.jobs.scheduler_tick, time.time() + 60))
                    try:
                        self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
                        if change == "unregister":
                            self.jobs.unregister_service(self.service_a)
                        elif change == "validator":
                            valid["value"] = False
                        else:
                            # Write the actual persisted schedule from a separate
                            # connection while preparation owns the job-service lock.
                            settings = self.jobs._schedule(self.a)
                            settings["enabled"] = False
                            self.jobs._save_schedule(self.a, settings)
                        self.assertFalse(launch.done())
                    finally:
                        release.set()
                        self.assertEqual(await asyncio.wait_for(launch, 5), [])
                latest = self.jobs.list_jobs(self.a)[0]
                self.assertEqual(latest["status"], "cancelled")
                self.assertIsNone(latest["started_at"])
                self.assertFalse(self.jobs._active)
                self.assertEqual(self.jobs.scheduler_tick(time.time() + 120), [])

    async def test_delegated_launch_revalidates_issuer_and_accounts_after_persistence(self):
        account_id = self.a.list_accounts()[0]["id"]
        valid = {"permissions": {"manage_sync", "sync", "remote_write"}, "account_ids": {account_id}}
        live = {"value": valid}
        self.jobs.principal_validator = lambda vault, issuer: live["value"]
        engine_calls = []

        class RecordingEngine(FixtureEngine):
            def sync(self, account, folders=None):
                engine_calls.append((account, self._allow_remote_write))
                return super().sync(account, folders)

        self.jobs._engine_factory = RecordingEngine
        cases = (
            ("revoked", None, False, False),
            ("sync_removed", {"permissions": {"manage_sync"}, "account_ids": {account_id}}, False, False),
            ("manage_sync_removed", {"permissions": {"sync"}, "account_ids": {account_id}}, False, False),
            ("scope_narrowed", {"permissions": valid["permissions"], "account_ids": set()}, False, False),
            ("account_disabled", valid, True, False),
            ("schedule_disabled", valid, False, False),
            ("remote_write_removed", {"permissions": {"manage_sync", "sync"}, "account_ids": {account_id}}, False, True),
        )
        for label, narrowed, disable_account, accepted in cases:
            with self.subTest(change=label):
                self.a.update_account(account_id, {"enabled": True})
                live["value"] = valid
                engine_calls.clear()
                local_sync_api._save_schedule(self.a, {
                    "id": "disposable-acceptance-schedule", "enabled": True,
                    "issuer": {"type": "agent", "id": "fixture-issuer"},
                    "account_ids": [account_id], "folders": ["INBOX"], "interval_seconds": 30,
                    "next_run_at": None,
                })
                entered, release = threading.Event(), threading.Event()
                audit = self.jobs._audit

                def blocked_audit(vault, kind, job):
                    if kind == "sync_started":
                        entered.set()
                        if not release.wait(8):
                            raise TimeoutError("Disposable issuer acceptance gate was not released.")
                    return audit(vault, kind, job)

                with patch.object(self.jobs, "_audit", side_effect=blocked_audit):
                    launch = asyncio.create_task(asyncio.to_thread(local_sync_api.delegated_schedule_tick,
                                                                   self.jobs, self.a, time.time()))
                    try:
                        self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3))
                        live["value"] = narrowed
                        if disable_account:
                            self.a.update_account(account_id, {"enabled": False})
                        if label == "schedule_disabled":
                            changed = local_sync_api._schedules(self.a)[0]
                            changed["enabled"] = False
                            local_sync_api._save_schedule(self.a, changed)
                        self.assertFalse(launch.done())
                    finally:
                        release.set()
                        launched = await asyncio.wait_for(launch, 5)
                if accepted:
                    self.assertEqual(len(launched), 1)
                    for control in list(self.jobs._active.values()):
                        await asyncio.to_thread(control["thread"].join, 5)
                    self.assertEqual(engine_calls, [(account_id, False)])
                    durable = self.jobs.get(self.a, launched[0]["id"])
                    self.assertEqual(durable["status"], "completed")
                    self.assertFalse(durable["allow_remote_write"])
                else:
                    self.assertEqual(launched, [])
                    self.assertEqual(engine_calls, [])
                    latest = self.jobs.list_jobs(self.a)[0]
                    self.assertEqual(latest["status"], "cancelled")
                    self.assertIsNone(latest["started_at"])
                self.assertFalse(self.jobs._active)


if __name__ == "__main__":
    unittest.main()
