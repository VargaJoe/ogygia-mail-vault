from __future__ import annotations

import asyncio
import hashlib
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import anyio.to_thread
import httpx

from ogygia import server
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.sync_jobs import SyncJobService


class BlockingCall:
    """Hold a real storage call without ever leaving a failed test hung."""

    def __init__(self, original):
        self.original = original
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.errors = []
        self.results = []
        self.calls = 0
        self.lock = threading.Lock()

    def invoke(self, *args, **kwargs):
        with self.lock:
            self.calls += 1
        self.entered.set()
        try:
            if not self.release.wait(6):
                raise TimeoutError("The blocked storage call was not released by the test.")
            result = self.original(*args, **kwargs)
            self.results.append(result)
            return result
        except BaseException as exc:
            self.errors.append(exc)
            raise
        finally:
            self.finished.set()


@unittest.skipUnless(_HAS_SQLCIPHER, "Responsiveness regressions require real SQLCipher storage.")
class ApiResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    """Concurrent requests share one loop; separate TestClient portals hide stalls."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.vault = OgygiaStorage(self.directory / "responsiveness.cbox")
        self.vault.open("disposable-responsiveness-password")
        self.account = self.vault.add_account({
            "name": "Temporary account", "imap_host": "imap.example.test",
            "imap_user": "temporary@example.test",
        })
        self.message = self.vault.store_email({
            "uid": "INBOX/1", "account_id": self.account, "subject": "Responsiveness probe",
            "received_date": "2026-10-01T12:00:00", "sender": "sender@example.test",
        })
        self.vault.upsert_folder("INBOX", account_id=self.account)
        self.agent_headers = []
        for name in ("First disposable agent", "Second disposable agent"):
            _, raw = self.vault.add_api_key({
                "name": name, "permissions": "read", "account_ids": str(self.account),
            })
            self.agent_headers.append({"Authorization": "Bearer " + raw})
        self.owner_session = "responsiveness-owner"
        self.owner_headers = {"Cookie": server._SESSION_COOKIE + "=" + self.owner_session}
        server._vault_sessions[self.owner_session] = self.vault
        server._session_last_seen[self.owner_session] = time.time()
        self.directory_patch = patch.object(server, "_VAULT_DIR", self.directory)
        self.directory_patch.start()
        self.jobs = SyncJobService(auto_scheduler=False)
        self.jobs_patch = patch("ogygia.sync_jobs.sync_jobs", self.jobs)
        self.jobs_patch.start()

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://example.test",
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    def tearDown(self):
        self.jobs.shutdown(stop_workers=True)
        self.jobs_patch.stop()
        self.directory_patch.stop()
        for vault, _, _ in list(server._agent_vault_cache.values()):
            vault.close()
        server._agent_vault_cache.clear()
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        self.vault.stop_search_index()
        self.vault.close()
        self.temporary.cleanup()

    async def wait_until_blocked(self, gate, task):
        entered = await asyncio.wait_for(asyncio.to_thread(gate.entered.wait, 2), 3)
        self.assertTrue(entered, "The request never reached the intended storage call.")
        self.assertFalse(task.done(), "The request completed before concurrent probes could run.")

    async def assert_public_responsive(self):
        health, info = await asyncio.wait_for(asyncio.gather(
            self.client.get("/health"), self.client.get("/api/info"),
        ), 1)
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {"status": "ok"})
        self.assertEqual(info.status_code, 200)
        self.assertIn("agent-mail-workspace", info.json()["capabilities"])

    async def complete_blocked(self, gate, tasks):
        gate.release.set()
        return await asyncio.wait_for(asyncio.gather(*tasks), 5)

    async def test_initial_status_can_skip_sync_history(self):
        with patch.object(server, "_sync_status_payload", side_effect=AssertionError("Startup must not load sync history")):
            response = await self.client.get("/api/status?include_sync=false", headers=self.owner_headers)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["locked"])
        self.assertNotIn("sync_progress", response.json())

    async def test_busy_open_is_retryable_for_owner_and_agent_and_keeps_existing_session(self):
        self.assertFalse(server._agent_vault_cache, "This regression must exercise a cold agent open.")
        with patch.object(OgygiaStorage, "open", side_effect=server.VaultMaintenanceBusy("Vault is busy; retry.")) as owner_open, \
                patch.object(OgygiaStorage, "open_with_private_key", side_effect=server.VaultMaintenanceBusy("Vault is busy; retry.")) as agent_open:
            owner = await self.client.post("/api/unlock", headers=self.owner_headers,
                json={"vault_path": self.vault.vault_path.name, "password": "disposable-responsiveness-password"})
            agent = await self.client.post("/agent/query/count", headers=self.agent_headers[0], json={"filters": {}})
        self.assertEqual(owner.status_code, 409, owner.text)
        self.assertEqual(agent.status_code, 409, agent.text)
        owner_open.assert_called_once()
        agent_open.assert_called_once()
        self.assertIs(server._vault_sessions[self.owner_session], self.vault)
        self.assertTrue(self.vault.is_open)
        existing = await self.client.post("/api/query/count", headers=self.owner_headers, json={"filters": {}})
        self.assertEqual(existing.status_code, 200, existing.text)
        self.assertEqual(existing.json()["count"], 1)

    async def test_status_fields_use_one_sync_snapshot(self):
        first = {"in_progress": True, "last_result": {"job": "first"}, "progress": {"job": "first"}}
        later = {"in_progress": False, "last_result": {"job": "later"}, "progress": {"job": "later"}}
        with patch.object(server, "_sync_status_payload", side_effect=[first, later, later]):
            response = await self.client.get("/api/status", headers=self.owner_headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["sync_in_progress"])
        self.assertEqual(response.json()["last_sync"], first["last_result"])
        self.assertEqual(response.json()["sync_progress"], first["progress"])

    async def test_cold_agent_migration_keeps_public_api_responsive_and_opens_once(self):
        # Exercise a real upgrade on a disposable encrypted DB, with migration
        # held before it writes. Never open a user vault or contact IMAP.
        conn = self.vault._get_conn()
        conn.execute("UPDATE vault_meta SET value='14' WHERE key='schema_version'")
        conn.commit()
        gate = BlockingCall(OgygiaStorage._migrate_v14_to_v15)
        original_open = OgygiaStorage.open_with_private_key
        opens = []

        def record_open(storage, key):
            opens.append(storage)
            return original_open(storage, key)

        def blocked_migration(storage, connection):
            return gate.invoke(storage, connection)

        with patch.object(OgygiaStorage, "open_with_private_key", record_open), \
                patch.object(OgygiaStorage, "_migrate_v14_to_v15", blocked_migration):
            first = asyncio.create_task(self.client.get("/agent/accounts", headers=self.agent_headers[0]))
            tasks = [first]
            try:
                await self.wait_until_blocked(gate, first)
                second = asyncio.create_task(self.client.get("/agent/accounts", headers=self.agent_headers[0]))
                tasks.append(second)
                await self.assert_public_responsive()
                self.assertEqual(len(opens), 1, "Concurrent requests opened the same key twice.")
                self.assertEqual(gate.calls, 1)
                self.assertFalse(second.done(), "The second request bypassed the pending migration.")
            finally:
                responses = await self.complete_blocked(gate, tasks)
        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["accounts"][0]["id"], self.account)
        self.assertEqual(len(opens), 1)
        self.assertEqual(gate.calls, 1)
        from ogygia.storage import _SCHEMA_VERSION
        self.assertEqual(conn.execute("SELECT value FROM vault_meta WHERE key='schema_version'").fetchone()[0], str(_SCHEMA_VERSION))

    async def test_owner_and_agent_query_count_routes_leave_other_requests_responsive(self):
        warmed = await self.client.get("/agent/accounts", headers=self.agent_headers[0])
        self.assertEqual(warmed.status_code, 200)
        cases = [
            ("POST", "/api/query", "query_messages", self.owner_headers, {"filters": {}}),
            ("POST", "/api/query/count", "count_messages", self.owner_headers, {"filters": {}}),
            ("GET", "/api/messages", "list_emails", self.owner_headers, None),
            ("GET", "/api/messages/count", "email_count", self.owner_headers, None),
            ("POST", "/agent/query", "query_messages", self.agent_headers[0], {"filters": {}}),
            ("POST", "/agent/query/count", "count_messages", self.agent_headers[0], {"filters": {}}),
            ("GET", "/agent/messages", "query_messages", self.agent_headers[0], None),
            ("GET", "/agent/messages/count", "count_messages", self.agent_headers[0], None),
        ]
        for method, path, storage_method, headers, body in cases:
            with self.subTest(path=path):
                gate = BlockingCall(getattr(OgygiaStorage, storage_method))

                def blocked(storage, *args, **kwargs):
                    return gate.invoke(storage, *args, **kwargs)

                with patch.object(OgygiaStorage, storage_method, blocked):
                    task = asyncio.create_task(self.client.request(method, path, headers=headers, json=body))
                    try:
                        await self.wait_until_blocked(gate, task)
                        await self.assert_public_responsive()
                        # Owner context must cross into the worker, while another
                        # authenticated request can still read the same vault.
                        metadata = await asyncio.wait_for(
                            self.client.get("/api/accounts", headers=self.owner_headers), 2,
                        )
                        self.assertEqual(metadata.status_code, 200)
                        self.assertEqual(metadata.json()["accounts"][0]["id"], self.account)
                        self.assertFalse(task.done())
                    finally:
                        responses = await self.complete_blocked(gate, [task])
                self.assertEqual(responses[0].status_code, 200, responses[0].text)
                payload = responses[0].json()
                if path.endswith("/count"):
                    self.assertEqual(payload.get("count", payload.get("total")), 1)
                else:
                    messages = payload if isinstance(payload, list) else payload.get("items", payload.get("messages"))
                    self.assertEqual(messages[0]["id"], self.message)

    async def test_public_health_and_info_do_not_wait_for_database_worker_capacity(self):
        limiter = anyio.to_thread.current_default_thread_limiter()
        original_capacity = limiter.total_tokens
        gate = BlockingCall(OgygiaStorage.query_messages)

        def blocked(storage, *args, **kwargs):
            return gate.invoke(storage, *args, **kwargs)

        with patch.object(OgygiaStorage, "query_messages", blocked):
            limiter.total_tokens = 1
            task = asyncio.create_task(self.client.post(
                "/api/query", headers=self.owner_headers, json={"filters": {}},
            ))
            try:
                await self.wait_until_blocked(gate, task)
                await self.assert_public_responsive()
                self.assertFalse(task.done())
            finally:
                limiter.total_tokens = original_capacity
                responses = await self.complete_blocked(gate, [task])
        self.assertEqual(responses[0].status_code, 200, responses[0].text)

    async def test_lock_defers_close_of_accepted_query_and_active_query_blocks_rekey(self):
        gate = BlockingCall(OgygiaStorage.query_messages)

        def blocked(storage, *args, **kwargs):
            return gate.invoke(storage, *args, **kwargs)

        with patch.object(OgygiaStorage, "query_messages", blocked):
            task = asyncio.create_task(self.client.post(
                "/api/query", headers=self.owner_headers, json={"filters": {}},
            ))
            try:
                await self.wait_until_blocked(gate, task)
                rekey = await asyncio.wait_for(self.client.post(
                    "/api/change-password", headers=self.owner_headers,
                    json={"current_password": "disposable-responsiveness-password",
                          "new_password": "another-disposable-password"},
                ), 1)
                self.assertEqual(rekey.status_code, 409, rekey.text)
                locked = await asyncio.wait_for(
                    self.client.post("/api/lock", headers=self.owner_headers), 1,
                )
                self.assertEqual(locked.status_code, 200)
                self.assertTrue(self.vault.is_open, "Lock closed a handle still serving an accepted query.")
                denied = await asyncio.wait_for(
                    self.client.get("/api/accounts", headers=self.owner_headers), 1,
                )
                self.assertEqual(denied.status_code, 403)
                await self.assert_public_responsive()
                self.assertFalse(task.done())
            finally:
                responses = await self.complete_blocked(gate, [task])
        self.assertEqual(responses[0].status_code, 200, responses[0].text)
        self.assertEqual(responses[0].json()["items"][0]["id"], self.message)
        self.assertFalse(self.vault.is_open, "The retired owner handle remained open after its last request.")

    async def finish_cancelled_query(self, gate, task):
        gate.release.set()
        finished = await asyncio.wait_for(asyncio.to_thread(gate.finished.wait, 3), 4)
        self.assertTrue(finished, "The cancelled request left its worker running.")
        outcomes = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
        self.assertIsInstance(outcomes[0], asyncio.CancelledError)

    async def test_async_lifespan_creates_directory_and_closes_live_handles(self):
        warmed = await self.client.get("/agent/accounts", headers=self.agent_headers[0])
        self.assertEqual(warmed.status_code, 200)
        agent_vault = next(iter(server._agent_vault_cache.values()))[0]
        startup_directory = self.directory / "lifespan-created-directory"
        self.assertFalse(startup_directory.exists())
        with patch.object(server, "_VAULT_DIR", startup_directory), \
                patch.object(self.jobs, "shutdown", wraps=self.jobs.shutdown) as shutdown:
            async with server.app.router.lifespan_context(server.app):
                self.assertTrue(startup_directory.is_dir())
                await self.assert_public_responsive()
                owner = await self.client.get("/api/accounts", headers=self.owner_headers)
                self.assertEqual(owner.status_code, 200)
                self.assertTrue(self.vault.is_open)
                self.assertTrue(agent_vault.is_open)
            shutdown.assert_called_once_with(stop_workers=True, wait=True)
        self.assertFalse(self.vault.is_open)
        self.assertFalse(agent_vault.is_open)
        self.assertEqual(server._vault_sessions, {})
        self.assertEqual(server._session_last_seen, {})
        self.assertEqual(server._agent_vault_cache, {})

    async def test_cancelled_owner_query_finishes_before_lock_closes_its_handle(self):
        gate = BlockingCall(OgygiaStorage.query_messages)
        closed = threading.Event()
        closed_while_running = []
        original_close = self.vault.close

        def blocked(storage, *args, **kwargs):
            return gate.invoke(storage, *args, **kwargs)

        def record_close():
            closed_while_running.append(not gate.finished.is_set())
            try:
                return original_close()
            finally:
                closed.set()

        with patch.object(OgygiaStorage, "query_messages", blocked), \
                patch.object(self.vault, "close", record_close):
            task = asyncio.create_task(self.client.post(
                "/api/query", headers=self.owner_headers, json={"filters": {}},
            ))
            try:
                await self.wait_until_blocked(gate, task)
                task.cancel()
                await self.assert_public_responsive()
                locked = await asyncio.wait_for(
                    self.client.post("/api/lock", headers=self.owner_headers), 1,
                )
                self.assertEqual(locked.status_code, 200)
                self.assertTrue(self.vault.is_open, "Cancellation released a still-running worker's lease.")
                self.assertFalse(closed.is_set())
                denied = await self.client.get("/api/accounts", headers=self.owner_headers)
                self.assertEqual(denied.status_code, 403)
            finally:
                await self.finish_cancelled_query(gate, task)
            self.assertTrue(await asyncio.wait_for(asyncio.to_thread(closed.wait, 2), 3))
        self.assertEqual(gate.errors, [], "The cancelled worker failed after its handle was retired.")
        self.assertEqual(gate.results[0]["items"][0]["id"], self.message)
        self.assertEqual(closed_while_running, [False])
        self.assertFalse(self.vault.is_open)

    async def test_cancelled_agent_query_finishes_before_expiry_closes_its_handle(self):
        warmed = await self.client.get("/agent/accounts", headers=self.agent_headers[0])
        self.assertEqual(warmed.status_code, 200)
        raw_key = self.agent_headers[0]["Authorization"].removeprefix("Bearer ")
        cache_key = hashlib.sha256(raw_key.encode()).hexdigest()
        cached_vault, metadata, opened_at = server._agent_vault_cache[cache_key]
        gate = BlockingCall(OgygiaStorage.query_messages)
        closed = threading.Event()
        closed_while_running = []
        original_close = cached_vault.close

        def blocked(storage, *args, **kwargs):
            return gate.invoke(storage, *args, **kwargs)

        def record_close():
            closed_while_running.append(not gate.finished.is_set())
            try:
                return original_close()
            finally:
                closed.set()

        with patch.object(OgygiaStorage, "query_messages", blocked), \
                patch.object(cached_vault, "close", record_close):
            task = asyncio.create_task(self.client.post(
                "/agent/query", headers=self.agent_headers[0], json={"filters": {}},
            ))
            try:
                await self.wait_until_blocked(gate, task)
                task.cancel()
                await self.assert_public_responsive()
                server._agent_vault_cache[cache_key] = (
                    cached_vault, metadata, opened_at - server._AGENT_CACHE_TTL - 1,
                )
                other_agent = await asyncio.wait_for(
                    self.client.get("/agent/accounts", headers=self.agent_headers[1]), 2,
                )
                self.assertEqual(other_agent.status_code, 200, other_agent.text)
                self.assertTrue(cached_vault.is_open, "Cancellation released a still-running agent worker's lease.")
                self.assertFalse(closed.is_set())
            finally:
                await self.finish_cancelled_query(gate, task)
            self.assertTrue(await asyncio.wait_for(asyncio.to_thread(closed.wait, 2), 3))
        self.assertEqual(gate.errors, [], "The cancelled agent worker failed after cache expiry.")
        self.assertEqual(gate.results[0]["items"][0]["id"], self.message)
        self.assertEqual(closed_while_running, [False])
        self.assertFalse(cached_vault.is_open)

    async def test_agent_cache_expiry_does_not_close_an_accepted_query(self):
        warmed = await self.client.get("/agent/accounts", headers=self.agent_headers[0])
        self.assertEqual(warmed.status_code, 200)
        raw_key = self.agent_headers[0]["Authorization"].removeprefix("Bearer ")
        cache_key = hashlib.sha256(raw_key.encode()).hexdigest()
        cached_vault, metadata, opened_at = server._agent_vault_cache[cache_key]
        gate = BlockingCall(OgygiaStorage.query_messages)

        def blocked(storage, *args, **kwargs):
            return gate.invoke(storage, *args, **kwargs)

        with patch.object(OgygiaStorage, "query_messages", blocked):
            task = asyncio.create_task(self.client.post(
                "/agent/query", headers=self.agent_headers[0], json={"filters": {}},
            ))
            try:
                await self.wait_until_blocked(gate, task)
                server._agent_vault_cache[cache_key] = (
                    cached_vault, metadata, opened_at - server._AGENT_CACHE_TTL - 1,
                )
                other_agent = await asyncio.wait_for(
                    self.client.get("/agent/accounts", headers=self.agent_headers[1]), 2,
                )
                self.assertEqual(other_agent.status_code, 200, other_agent.text)
                self.assertTrue(cached_vault.is_open, "Cache eviction closed an active query handle.")
                await self.assert_public_responsive()
                self.assertFalse(task.done())
            finally:
                responses = await self.complete_blocked(gate, [task])
        self.assertEqual(responses[0].status_code, 200, responses[0].text)
        self.assertEqual(responses[0].json()["items"][0]["id"], self.message)
        self.assertFalse(cached_vault.is_open, "An evicted handle remained open after its final request.")

if __name__ == "__main__":
    unittest.main()
