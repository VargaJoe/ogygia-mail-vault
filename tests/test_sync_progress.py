from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ogygia import server
from ogygia.storage import OgygiaStorage
from ogygia.sync import SyncEngine


ROOT = Path(__file__).resolve().parents[1]


class FakeImap:
    def __init__(self, uids: list[str]) -> None:
        self.uids = uids
        self.uid_search_calls = 0
        self.sequence_fetches: list[str] = []
        self.body_fetches: list[str] = []

    def select(self, folder: str, readonly: bool = True):
        return "OK", [str(len(self.uids)).encode()]

    def response(self, code: str):
        if code != "UIDVALIDITY":
            raise AssertionError(f"Unexpected response code: {code}")
        return code, [b"123"]

    def uid(self, command: str, *args):
        if command == "search":
            self.uid_search_calls += 1
            return "OK", [" ".join(self.uids).encode()]
        if command == "fetch":
            uid = str(args[0])
            self.body_fetches.append(uid)
            raw = (
                b"From: sender@example.test\r\n"
                b"To: recipient@example.test\r\n"
                + f"Subject: Message {uid}\r\n".encode()
                + b"Date: Thu, 11 Sep 2026 12:00:00 +0000\r\n"
                + b"\r\nBody"
            )
            return "OK", [(b"BODY[]", raw)]
        raise AssertionError(f"Unexpected IMAP command: {command}")

    def fetch(self, sequence_set: str, query: str):
        self.sequence_fetches.append(sequence_set)
        if query != "(UID)":
            raise AssertionError(f"Unexpected sequence FETCH query: {query}")
        first_sequence = int(sequence_set.split(":", 1)[0])
        return "OK", [
            f"{sequence} (UID {uid})".encode()
            for sequence, uid in enumerate(
                self.uids[first_sequence - 1 :],
                start=first_sequence,
            )
        ]

    def close(self) -> None:
        pass

    def logout(self) -> None:
        pass


class FakeStorage:
    def __init__(self, max_messages: int = 0) -> None:
        self.max_messages = max_messages
        self.stored: list[str] = []

    def get_account(self, account_id: int):
        return {
            "id": account_id,
            "name": "Primary",
            "imap_host": "imap.example.test",
            "imap_port": 993,
            "imap_user": "user@example.test",
            "imap_pass": "secret",
            "use_ssl": 1,
            "max_messages": self.max_messages,
            "sync_folders": "INBOX",
        }

    def list_accounts(self):
        return [self.get_account(1)]

    def existing_uids(self, uids: list[str], account_id: int):
        return {uid for uid in uids if uid == "INBOX/1"}

    def bind_mailbox_identity(self, account_id, mailbox, uidvalidity):
        return {"uidvalidity": uidvalidity, "legacy_uidvalidity": uidvalidity,
                "previous_uidvalidity": None, "identity_reset": False}

    mailbox_sync_uid = staticmethod(OgygiaStorage.mailbox_sync_uid)

    def store_synced_message(self, parsed):
        return self.store_email(parsed["email"])

    def store_email(self, email_data):
        self.stored.append(email_data["uid"])
        return len(self.stored)

    def store_attachment(self, email_id: int, attachment) -> None:
        pass

    def apply_filters(self, email_id: int, account_id: int) -> None:
        pass

    def upsert_folder(self, name: str, imap_name: str, account_id: int) -> None:
        pass

    def update_folder_sync(self, name: str, account_id: int) -> None:
        pass


class SyncProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        server._agent_vault_cache.clear()
        server._sync_in_progress.clear()
        server._last_sync_result.clear()
        server._sync_progress.clear()
        server._active_vault_sync.clear()
        server._last_vault_sync.clear()
        server._detached_sync_sessions.clear()
        server._sync_generation.clear()

    def tearDown(self) -> None:
        server._vault_sessions.clear()
        server._session_last_seen.clear()
        server._agent_vault_cache.clear()
        server._sync_in_progress.clear()
        server._last_sync_result.clear()
        server._sync_progress.clear()
        server._active_vault_sync.clear()
        server._last_vault_sync.clear()
        server._detached_sync_sessions.clear()
        server._sync_generation.clear()

    def test_zero_limit_scans_every_remote_uid_and_fetches_only_missing(self) -> None:
        storage = FakeStorage(max_messages=0)
        progress: list[dict] = []
        engine = SyncEngine(storage, progress_callback=progress.append)

        def connect(_account) -> None:
            engine._imap = FakeImap(["1", "2", "3"])

        with patch.object(engine, "_connect", side_effect=connect):
            result = engine.sync(1)

        self.assertEqual(result, {"INBOX": 2})
        self.assertEqual(storage.stored, ["INBOX/2", "INBOX/3"])
        downloads = [event for event in progress if event["phase"] == "downloading"]
        self.assertEqual(downloads[0]["message_index"], 0)
        self.assertEqual(downloads[-1]["message_index"], 2)
        self.assertEqual(downloads[-1]["message_total"], 2)
        self.assertEqual(downloads[-1]["downloaded"], 2)

    def test_positive_limit_keeps_only_latest_remote_uids(self) -> None:
        engine = SyncEngine(FakeStorage(max_messages=2))
        imap = FakeImap(["1", "2", "3", "4"])
        engine._imap = imap

        self.assertEqual(
            engine._select_uids_for_sync(2, mailbox_message_count=4),
            ["3", "4"],
        )
        self.assertEqual(imap.sequence_fetches, ["3:*"])
        self.assertEqual(imap.uid_search_calls, 0)
        self.assertEqual(engine._select_uids_for_sync(0), ["1", "2", "3", "4"])
        self.assertEqual(imap.uid_search_calls, 1)

    def test_positive_limit_uses_mailbox_window_during_sync(self) -> None:
        storage = FakeStorage(max_messages=2)
        progress: list[dict] = []
        engine = SyncEngine(storage, progress_callback=progress.append)
        imap = FakeImap(["1", "2", "3", "4"])

        def connect(_account) -> None:
            engine._imap = imap

        with patch.object(engine, "_connect", side_effect=connect):
            result = engine.sync(1)

        self.assertEqual(result, {"INBOX": 2})
        self.assertEqual(storage.stored, ["INBOX/3", "INBOX/4"])
        self.assertEqual(imap.sequence_fetches, ["3:*"])
        self.assertEqual(imap.uid_search_calls, 0)
        scanning = next(event for event in progress if event["phase"] == "scanning")
        self.assertEqual(scanning["mailbox_messages"], 4)
        self.assertEqual(scanning["scan_limit"], 2)

    def test_locally_moved_email_is_not_downloaded_again(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            vault = OgygiaStorage(Path(temporary_dir) / "moved-email.cbox")
            vault.open("integration-password")
            try:
                account_id = vault.add_account(
                    {
                        "name": "Moved messages",
                        "imap_host": "imap.example.test",
                        "imap_user": "user@example.test",
                        "imap_pass": "secret",
                        "max_messages": 0,
                    }
                )
                email_id = vault.store_email(
                    {
                        "account_id": account_id,
                        "uid": "INBOX/1",
                        "folder": "INBOX",
                        "received_date": "2026-09-11T12:00:00",
                    }
                )
                vault.move_email(email_id, "Archive")

                engine = SyncEngine(vault)
                imap = FakeImap(["1"])

                def connect(_account) -> None:
                    engine._imap = imap

                with patch.object(engine, "_connect", side_effect=connect):
                    result = engine.sync(account_id)

                self.assertEqual(result, {"INBOX": 0})
                self.assertEqual(imap.body_fetches, [])
                self.assertEqual(
                    vault.existing_uids(["INBOX/1"], account_id),
                    {"INBOX/1"},
                )
            finally:
                vault.stop_search_index()
                vault.close()

    def test_uid_search_failure_is_not_reported_as_an_empty_mailbox(self) -> None:
        class FailedSearchImap(FakeImap):
            def uid(self, command: str, *args):
                if command == "search":
                    return "NO", [b"temporary server failure"]
                return super().uid(command, *args)

        engine = SyncEngine(FakeStorage())
        engine._imap = FailedSearchImap([])

        with self.assertRaisesRegex(RuntimeError, "UID search returned NO"):
            engine._select_uids_for_sync(0)

    def test_server_enriches_progress_with_elapsed_time_eta_and_completion(self) -> None:
        class FakeEngine:
            def __init__(self, vault, progress_callback, **_kwargs):
                self.progress_callback = progress_callback

            def sync(self, account_id, folders=None):
                self.progress_callback(
                    {
                        "phase": "downloading",
                        "account_id": account_id,
                        "account_name": "Primary",
                        "account_index": 1,
                        "account_total": 1,
                        "folder": "INBOX",
                        "folder_index": 1,
                        "folder_total": 1,
                        "message_index": 0,
                        "message_total": 4,
                        "downloaded": 0,
                        "failed": 0,
                    }
                )
                self.progress_callback(
                    {
                        "phase": "downloading",
                        "account_id": account_id,
                        "account_name": "Primary",
                        "account_index": 1,
                        "account_total": 1,
                        "folder": "INBOX",
                        "folder_index": 1,
                        "folder_total": 1,
                        "message_index": 2,
                        "message_total": 4,
                        "downloaded": 2,
                        "failed": 0,
                    }
                )
                return {"INBOX": 2}

        with patch.object(server, "SyncEngine", FakeEngine):
            vault = type("Vault", (), {"vault_path": Path("progress.cbox")})()
            server._run_sync("session", vault, 1, None, 0)

        self.assertFalse(server._sync_in_progress["session"])
        self.assertEqual(server._last_sync_result["session"], {"account_id": 1, "INBOX": 2})
        self.assertEqual(server._sync_progress["session"]["phase"], "complete")
        self.assertEqual(server._sync_progress["session"]["percent"], 100.0)
        self.assertEqual(server._sync_progress["session"]["eta_seconds"], 0)
        self.assertIn("elapsed_seconds", server._sync_progress["session"])

    def test_server_preserves_mailbox_failures_as_completion_warnings(self) -> None:
        class WarningEngine:
            def __init__(self, vault, progress_callback, **_kwargs):
                self.progress_callback = progress_callback

            def sync(self, account_id, folders=None):
                self.progress_callback(
                    {
                        "phase": "folder_error",
                        "account_id": account_id,
                        "account_name": "Primary",
                        "account_index": 1,
                        "account_total": 1,
                        "folder": "Archive",
                        "folder_index": 1,
                        "folder_total": 1,
                        "error": "IMAP UID search returned NO.",
                    }
                )
                return {"Archive": 0}

        with patch.object(server, "SyncEngine", WarningEngine):
            vault = type("Vault", (), {"vault_path": Path("warnings.cbox")})()
            server._run_sync("session", vault, 1, None, 0)

        warnings = server._last_sync_result["session"]["_warnings"]
        self.assertEqual(warnings[0]["folder"], "Archive")
        self.assertEqual(server._sync_progress["session"]["phase"], "complete_with_warnings")

    def test_session_cleanup_does_not_close_a_vault_during_sync(self) -> None:
        class OpenVault:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        vault = OpenVault()
        server._vault_sessions["session"] = vault
        server._session_last_seen["session"] = 0
        server._sync_in_progress["session"] = True

        with patch.object(server.time, "time", return_value=server._SESSION_TTL + 1):
            server._cleanup_expired_sessions()

        self.assertIn("session", server._vault_sessions)
        self.assertFalse(vault.closed)

    def test_owner_lock_detaches_but_does_not_cancel_active_sync(self) -> None:
        class OpenVault:
            vault_path = Path("detached.cbox")

            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class CompletingEngine:
            def __init__(self, vault, progress_callback):
                self.progress_callback = progress_callback

            def sync(self, account_id, folders=None):
                return {"INBOX": 1}

        sid = "owner-session"
        vault = OpenVault()
        server._vault_sessions[sid] = vault
        server._sync_generation[sid] = 0
        server._prepare_sync_state(sid, vault)
        token = server._current_session_id.set(sid)
        try:
            server.lock_vault()
        finally:
            server._current_session_id.reset(token)

        self.assertNotIn(sid, server._vault_sessions)
        self.assertFalse(vault.closed)
        self.assertTrue(server._sync_in_progress[sid])
        self.assertIn(sid, server._detached_sync_sessions)

        with patch.object(server, "SyncEngine", CompletingEngine):
            server._run_sync(sid, vault, 1, None, 0)

        self.assertTrue(vault.closed)
        self.assertFalse(server._sync_in_progress[sid])
        self.assertNotIn(sid, server._detached_sync_sessions)
        self.assertEqual(server._last_sync_result[sid]["INBOX"], 1)

    def test_agent_cache_cleanup_does_not_close_a_vault_during_sync(self) -> None:
        class OpenVault:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        vault = OpenVault()
        server._agent_vault_cache["cache-key"] = (vault, {"id": 7}, 0)
        server._sync_in_progress["agent_7"] = True

        server._cleanup_agent_cache(server._AGENT_CACHE_TTL + 1)

        self.assertIn("cache-key", server._agent_vault_cache)
        self.assertFalse(vault.closed)

    def test_owner_lock_does_not_close_or_evict_agent_vault(self) -> None:
        class OpenVault:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        owner_vault = OpenVault()
        agent_vault = OpenVault()
        server._vault_sessions["owner-session"] = owner_vault
        server._agent_vault_cache["agent-cache"] = (
            agent_vault,
            {"id": 7},
            0,
        )
        token = server._current_session_id.set("owner-session")
        try:
            server.lock_vault()
        finally:
            server._current_session_id.reset(token)

        self.assertTrue(owner_vault.closed)
        self.assertFalse(agent_vault.closed)
        self.assertIn("agent-cache", server._agent_vault_cache)

    def test_sync_is_serialized_per_vault_and_owner_can_observe_agent_progress(self) -> None:
        first = type("Vault", (), {"vault_path": Path("shared.cbox")})()
        second = type("Vault", (), {"vault_path": Path("shared.cbox")})()
        server._prepare_sync_state("agent_7", first)
        server._sync_progress["agent_7"]["phase"] = "scanning"

        with self.assertRaisesRegex(Exception, "already syncing") as raised:
            server._prepare_sync_state("owner", second)

        self.assertEqual(getattr(raised.exception, "status_code", None), 409)
        status = server._sync_status_payload(
            "owner",
            second,
            include_vault_activity=True,
        )
        self.assertTrue(status["in_progress"])
        self.assertEqual(status["progress"]["phase"], "scanning")

    def test_restricted_agent_all_account_sync_keeps_its_allow_list(self) -> None:
        self.assertEqual(
            server._allowed_agent_account_ids({"account_ids": "2, 4"}),
            {2, 4},
        )
        self.assertIsNone(server._allowed_agent_account_ids({"account_ids": ""}))

    def test_sync_all_accounts_filters_ids_and_reports_account_failures(self) -> None:
        storage = FakeStorage()
        second = dict(storage.get_account(1), id=2, name="Secondary")
        storage.list_accounts = lambda: [storage.get_account(1), second]
        progress: list[dict] = []
        engine = SyncEngine(storage, progress_callback=progress.append)
        attempted: list[int] = []

        def fail_sync(account_id, folders=None, **_kwargs):
            attempted.append(account_id)
            raise RuntimeError("login failed")

        engine.sync = fail_sync
        result = engine.sync_all_accounts(account_ids={2})

        self.assertEqual(attempted, [2])
        self.assertEqual(result, {2: {}})
        errors = [event for event in progress if event["phase"] == "account_error"]
        self.assertEqual(errors[0]["account_id"], 2)
        self.assertEqual(errors[0]["error_code"], "provider_operation")
        self.assertFalse(errors[0]["retryable"])
        self.assertEqual(errors[0]["error"], "The provider operation could not be completed.")

    def test_frontend_renders_and_resumes_detailed_sync_progress(self) -> None:
        html = (ROOT / "ogygia" / "static" / "src" / "index.html").read_text(
            encoding="utf-8"
        )
        javascript = (ROOT / "ogygia" / "static" / "src" / "js" / "sync.js").read_text(
            encoding="utf-8"
        )
        vault_javascript = (
            ROOT / "ogygia" / "static" / "src" / "js" / "vault.js"
        ).read_text(encoding="utf-8")

        self.assertIn('id="syncProgressPanel"', html)
        self.assertIn('id="syncProgressBar"', html)
        self.assertIn("Email ${messageIndex}/${messageTotal}", javascript)
        self.assertIn("newest of ${mailboxMessages}", javascript)
        self.assertIn("left in mailbox", javascript)
        self.assertIn("scheduleSyncPoll(15000)", javascript)
        self.assertIn("resumeSyncIfActive(bootstrap.status)", vault_javascript)


if __name__ == "__main__":
    unittest.main()
