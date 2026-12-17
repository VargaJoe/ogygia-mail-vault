from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import Request, Response

from ogygia import server
from ogygia.storage import OgygiaStorage


class FakeVault:
    is_open = True
    vault_path = Path("server-data/mail.cbox")

    def list_accounts(self):
        return [{"id": 1, "name": "Mail", "imap_pass": "secret"}]

    def list_folders(self, account_id):
        return [{"name": "INBOX", "message_count": 1, "unread_count": 1}]

    def list_labels(self, account_id):
        return ["important"]

    def list_emails(self, **kwargs):
        return [{"id": 7, "subject": "Remote message"}]

    def email_count(self, folder, account_id, **kwargs):
        return 1

    def close(self):
        pass


class RemoteClientApiTests(unittest.TestCase):
    def setUp(self) -> None:
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        server._agent_vault_cache.clear()

    def tearDown(self) -> None:
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        for vault, _metadata, _opened_at in server._agent_vault_cache.values():
            vault.close()
        server._agent_vault_cache.clear()

    def test_client_unlock_returns_memory_bearer_without_blocking_on_bootstrap(self) -> None:
        fake_vault = FakeVault()

        def open_session(session_id, request):
            server._vault_sessions[session_id] = fake_vault
            return fake_vault

        response = Response()
        with (
            patch.object(server, "_new_session_id", return_value="remote-session-token"),
            patch.object(server, "_open_vault_session", side_effect=open_session),
        ):
            payload = server.unlock_remote_client(
                server.ClientUnlockRequest(password="password", vault_path="mail"),
                response,
            )

        self.assertEqual(payload["access_token"], "remote-session-token")
        self.assertEqual(payload["token_type"], "bearer")
        self.assertNotIn("bootstrap", payload)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_owner_lock_does_not_revoke_agent_api_key_access(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            vault_path = Path(temporary_dir) / "agent-lock.cbox"
            owner_vault = OgygiaStorage(vault_path)
            owner_vault.open("integration-password")
            _key_id, raw_key = owner_vault.add_api_key(
                {
                    "name": "Hermes",
                    "permissions": "read,sync",
                    "account_ids": "",
                }
            )
            server._vault_sessions["owner-session"] = owner_vault
            token = server._current_session_id.set("owner-session")
            try:
                server.lock_vault()
            finally:
                server._current_session_id.reset(token)

            request = Request(
                {
                    "type": "http",
                    "headers": [
                        (b"authorization", f"Bearer {raw_key}".encode("ascii")),
                    ],
                }
            )
            with patch.object(server, "_VAULT_DIR", Path(temporary_dir)):
                agent_vault, metadata = server._get_agent_vault(request)

            try:
                self.assertTrue(agent_vault.is_open)
                self.assertEqual(metadata["name"], "Hermes")
            finally:
                agent_vault.stop_search_index()
                agent_vault.close()
                server._agent_vault_cache.clear()

    def test_authenticated_bootstrap_returns_initial_mailbox_state(self) -> None:
        server._vault_sessions["remote-token"] = FakeVault()
        token = server._current_session_id.set("remote-token")
        response = Response()
        try:
            payload = server.remote_client_bootstrap(response)
        finally:
            server._current_session_id.reset(token)

        self.assertEqual(payload["status"]["vault_name"], "mail")
        self.assertEqual(payload["messages"][0]["id"], 7)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["accounts"][0]["imap_pass"], "••••")
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_bearer_session_addresses_remote_server_vault(self) -> None:
        server._vault_sessions["remote-token"] = FakeVault()
        token = server._current_session_id.set("remote-token")
        try:
            payload = server.vault_status()
        finally:
            server._current_session_id.reset(token)

        self.assertFalse(payload["locked"])
        self.assertTrue(payload["vault_path"].endswith("mail.cbox"))

    def test_agent_bearer_is_not_treated_as_owner_session(self) -> None:
        self.assertEqual(
            server._api_bearer_session("/api/status", "Bearer owner-token"),
            "owner-token",
        )
        self.assertIsNone(
            server._api_bearer_session("/agent/accounts", "Bearer agent-key")
        )

    def test_anonymous_remote_unlock_does_not_create_tracked_sessions(self) -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/api/client/unlock",
            "raw_path": b"/api/client/unlock",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"ogygia.example.test")],
            "client": ("192.0.2.10", 12345),
            "server": ("ogygia.example.test", 443),
        }

        async def empty_response(_request: Request) -> Response:
            return Response()

        for _ in range(20):
            asyncio.run(server.session_middleware(Request(scope), empty_response))

        self.assertEqual(server._session_last_seen, {})

    def test_authenticated_owner_session_is_refreshed(self) -> None:
        server._vault_sessions["remote-token"] = FakeVault()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/api/status",
            "raw_path": b"/api/status",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"ogygia.example.test"),
                (b"authorization", b"Bearer remote-token"),
            ],
            "client": ("192.0.2.10", 12345),
            "server": ("ogygia.example.test", 443),
        }

        async def empty_response(_request: Request) -> Response:
            return Response()

        asyncio.run(server.session_middleware(Request(scope), empty_response))

        self.assertIn("remote-token", server._session_last_seen)

    def test_public_info_describes_remote_client_contract(self) -> None:
        payload = asyncio.run(server.api_info())
        self.assertEqual(payload["product"], "ogygia-mail-vault")
        self.assertEqual(payload["api_version"], 1)
        self.assertIn("remote-client", payload["capabilities"])
        self.assertIn("split-bootstrap", payload["capabilities"])
        self.assertIn("sync-progress", payload["capabilities"])

    def test_new_server_vault_contains_remote_bootstrap_tables(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            vault = OgygiaStorage(Path(temporary_dir) / "remote.cbox")
            vault.open("integration-password")
            try:
                self.assertEqual(vault.list_labels(), [])
                self.assertEqual(vault.list_folders(), [])
            finally:
                vault.stop_search_index()
                vault.close()

    def test_local_vault_creation_starts_session_expiry_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            token = server._current_session_id.set("local-session")
            try:
                with patch.object(server, "_VAULT_DIR", Path(temporary_dir)):
                    server.create_vault(
                        server.CreateVaultRequest(
                            password="integration-password",
                            vault_path="local",
                        )
                    )
                self.assertIn("local-session", server._session_last_seen)
            finally:
                vault = server._vault_sessions.pop("local-session", None)
                if vault is not None:
                    vault.stop_search_index()
                    vault.close()
                server._current_session_id.reset(token)


if __name__ == "__main__":
    unittest.main()
