"""Fresh post-import write authority over SQLCipher and a loopback IMAP peer."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from ogygia.key_admin import GrantRequest, change_managed, validate_principal
from ogygia.permissions import PERMISSIONS
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.sync import remote_write_enabled
from ogygia.sync_jobs import SyncJobService
from ogygia.workspace_api import WorkspaceContext
from tests.outbound_fixtures import SocketSink


class PausedSyncPeer(SocketSink):
    """Pause a real body FETCH before the import's optional STORE/MOVE."""

    def __init__(self):
        super().__init__(tls="loopback")
        self.fetch_reached = threading.Event()
        self.release_fetch = threading.Event()

    def __exit__(self, *args):
        self.release_fetch.set()
        super().__exit__(*args)

    def handle(self, connection):
        with connection.makefile("rb") as stream:
            self.send(connection, "* OK disposable write-withdrawal IMAP peer\r\n")
            while line := stream.readline(65536):
                tag, command, *rest = line.decode("ascii").rstrip("\r\n").split(" ", 2)
                command = command.upper()
                argument = rest[0] if rest else ""
                self.commands.append((command, "" if command == "LOGIN" else argument))
                if command == "CAPABILITY":
                    self.send(connection, f"* CAPABILITY IMAP4rev1 MOVE\r\n{tag} OK capabilities\r\n")
                elif command == "LOGIN":
                    self.send(connection, f"{tag} OK logged in\r\n")
                elif command == "LIST":
                    self.send(connection, f'* LIST () "/" "INBOX"\r\n* LIST (\\Archive) "/" "Archive"\r\n{tag} OK listed\r\n')
                elif command in {"SELECT", "EXAMINE"}:
                    self.send(connection, f"* 1 EXISTS\r\n* OK [UIDVALIDITY 700] stable\r\n{tag} OK selected\r\n")
                elif command == "UID" and argument.upper().startswith("SEARCH "):
                    self.send(connection, f"* SEARCH 1\r\n{tag} OK searched\r\n")
                elif command == "UID" and argument.upper().startswith("FETCH "):
                    self.fetch_reached.set()
                    if not self.release_fetch.wait(8):
                        raise TimeoutError("Test did not release the paused body FETCH")
                    raw = b"From: fixture@example.test\r\nSubject: Withdrawal fixture\r\n\r\nDisposable body\r\n"
                    self.send(connection, f"* 1 FETCH (UID 1 FLAGS () BODY[] {{{len(raw)}}}\r\n")
                    self.send(connection, raw)
                    self.send(connection, f")\r\n{tag} OK fetched\r\n")
                elif command == "UID" and argument.upper().startswith(("STORE ", "MOVE ")):
                    self.send(connection, f"{tag} OK mutated\r\n")
                elif command == "LOGOUT":
                    self.send(connection, f"* BYE bye\r\n{tag} OK logged out\r\n")
                    return
                else:
                    raise AssertionError(f"Unexpected IMAP fixture command: {command}")


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires actual SQLCipher")
class SyncWriteWithdrawalTests(unittest.TestCase):
    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="sync-write-withdrawal-", dir=build)
        self.vault = OgygiaStorage(Path(self.temporary.name) / "fixture.cbox")
        self.vault.open("public-disposable-write-withdrawal-password")
        self.jobs = SyncJobService(auto_scheduler=False)
        self.jobs.principal_validator = validate_principal
        self.owner = WorkspaceContext(self.vault, None, {"type": "owner", "id": "fixture-owner"}, set(PERMISSIONS))

    def tearDown(self):
        controls = list(self.jobs._active.values())
        self.jobs.shutdown(stop_workers=True)
        for control in controls:
            control["thread"].join(10)
            self.assertFalse(control["thread"].is_alive())
        self.vault.stop_search_index()
        self.vault.close()
        self.temporary.cleanup()

    def run_withdrawal(self, action):
        with PausedSyncPeer() as peer:
            account = self.vault.add_account({"name": "Disposable write scope", "imap_host": "127.0.0.1",
                "imap_port": peer.port, "imap_user": "fixture@example.test", "imap_pass": "public-test-password",
                "use_ssl": False, "max_messages": 0, "sync_mark_read": True, "sync_archive": True})
            key_id, _ = self.vault.add_api_key({"name": "Disposable sync worker", "permissions": "sync,remote_write",
                                               "account_ids": str(account)})
            remote_write_enabled(self.vault, account)
            conn = self.vault._get_conn()
            conn.execute("INSERT OR REPLACE INTO account_remote_policy VALUES (?,1)", (account,))
            conn.commit()
            job = self.jobs.start(self.vault, {"type": "agent", "id": f"key_{key_id}"},
                                  account_id=account, allow_remote_write=True)
            control = self.jobs._active[str(self.vault.vault_path.resolve()).casefold()]
            try:
                self.assertTrue(peer.fetch_reached.wait(8), "Worker never reached the real IMAP FETCH")
                if action == "grant":
                    change_managed(self.owner, key_id, GrantRequest(name="Withdrawn provider writes", permissions=["sync"], account_ids=[account]))
                elif action == "opt_in":
                    conn.execute("UPDATE account_remote_policy SET enabled=0 WHERE account_id=?", (account,))
                    conn.commit()
                elif action == "flags":
                    self.vault.update_account(account, {"sync_mark_read": False, "sync_archive": False})
            finally:
                peer.release_fetch.set()
                control["thread"].join(10)
            self.assertFalse(control["thread"].is_alive())
            self.assertEqual(peer.errors, [])
            result = self.jobs.get(self.vault, job["id"])
            self.assertEqual(result["status"], "cancelled" if action == "grant" else "completed", result)
            mutations = [argument.split()[0].upper() for command, argument in peer.commands
                         if command == "UID" and argument.split()[0].upper() in {"STORE", "MOVE", "COPY", "EXPUNGE"}]
            self.assertEqual(mutations, ["STORE", "MOVE"] if action == "unchanged" else [])
            count = self.vault._get_conn().execute("SELECT COUNT(*) FROM emails WHERE account_id=?", (account,)).fetchone()[0]
            self.assertEqual(count, 0 if action == "grant" else 1)

    def test_live_remote_write_revocation_cancels_before_provider_mutations(self):
        self.run_withdrawal("grant")

    def test_owner_remote_write_opt_in_withdrawal_preserves_import_without_mutations(self):
        self.run_withdrawal("opt_in")

    def test_owner_post_import_flags_withdrawal_preserves_import_without_mutations(self):
        self.run_withdrawal("flags")

    def test_unchanged_authority_reaches_real_provider_store_and_move(self):
        self.run_withdrawal("unchanged")
