from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from ogygia import server
from ogygia.storage import OgygiaStorage, _SCHEMA_VERSION
from ogygia.sync import SyncEngine


class IdentityImap:
    """A mailbox whose UID namespace can change independently of its content."""

    def __init__(self, uids=("1",), validity=100, *, body="Remote body", attachments=False):
        self.uids = list(uids)
        self.validity_response = ("UIDVALIDITY", [str(validity).encode("ascii")])
        self.body = body
        self.attachments = attachments
        self.body_fetches = []
        self.searches = 0
        self.sequence_fetches = []
        self.interrupt_search = False
        self.interrupt_uid = None
        self.selections = []
        self.actions = []

    def select(self, folder, readonly=True):
        self.selections.append((folder, readonly))
        return "OK", [str(len(self.uids)).encode("ascii")]

    def response(self, code):
        assert code == "UIDVALIDITY"
        return self.validity_response

    def uid(self, command, *args):
        if command == "search":
            self.searches += 1
            if self.interrupt_search:
                raise KeyboardInterrupt("interrupted after identity binding")
            return "OK", [" ".join(self.uids).encode("ascii")]
        if command == "fetch":
            uid = str(args[0])
            self.body_fetches.append(uid)
            if uid == self.interrupt_uid:
                raise KeyboardInterrupt("interrupted during download")
            self.assert_raw_uid(uid)
            message = EmailMessage()
            message["From"] = "sender@example.test"
            message["To"] = "recipient@example.test"
            message["Subject"] = f"Remote message {uid}"
            message["Message-ID"] = "<same-message@example.test>"
            message.set_content(self.body)
            if self.attachments:
                for name in ("first.txt", "second.txt"):
                    message.add_attachment(name.encode(), maintype="text", subtype="plain", filename=name)
            return "OK", [(b"BODY[]", message.as_bytes())]
        if command.lower() in {"store", "copy", "move"}:
            self.actions.append((command, *args))
            return "OK", [b"done"]
        raise AssertionError(f"Unexpected IMAP UID command: {command}")

    @staticmethod
    def assert_raw_uid(uid):
        if not uid.isdecimal():
            raise AssertionError(f"Vault identity leaked into IMAP FETCH: {uid}")

    def fetch(self, sequence_set, query):
        self.sequence_fetches.append(sequence_set)
        first = int(sequence_set.split(":")[0])
        return "OK", [f"{index} (UID {uid})".encode() for index, uid in enumerate(self.uids[first - 1:], first)]

    def close(self):
        pass

    def logout(self):
        pass

    def expunge(self):
        self.actions.append(("expunge",))
        return "OK", []


class MailboxIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.vault = OgygiaStorage(Path(self.temporary.name) / "identity.cbox")
        self.vault.open("integration-password")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.account_id = self.add_account("Primary")

    def add_account(self, name):
        return self.vault.add_account({
            "name": name, "imap_host": "imap.example.test", "imap_user": "user@example.test",
            "imap_pass": "secret", "max_messages": 0, "sync_folders": "INBOX",
        })

    def seed(self, uid="INBOX/1", **changes):
        data = {
            "account_id": self.account_id, "uid": uid, "folder": "INBOX",
            "subject": "Original subject", "body": "Original body", "html_body": "<p>Original body</p>",
            "message_id": "<same-message@example.test>", "received_date": "2026-09-30T12:00:00",
            "labels": "keep", "is_flagged": 1,
        }
        data.update(changes)
        return self.vault.store_email(data)

    def sync(self, imap, *, account_id=None, folders=None, progress=None):
        engine = SyncEngine(self.vault, progress_callback=progress.append if progress is not None else None)
        with patch.object(engine, "_connect", side_effect=lambda _: setattr(engine, "_imap", imap)):
            return engine.sync(account_id or self.account_id, folders=folders)

    def rows(self, table="emails"):
        return self.vault._get_conn().execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()

    def reopen(self):
        self.vault.close()
        self.vault.open("integration-password")

    def test_new_vault_has_identity_schema_and_reopens_bound_state(self):
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT value FROM vault_meta WHERE key='schema_version'").fetchone()[0], str(_SCHEMA_VERSION))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM mailbox_identities").fetchone()[0], 0)
        first = self.vault.bind_mailbox_identity(self.account_id, "INBOX", 100)
        self.assertFalse(first["identity_reset"])
        self.reopen()
        same = self.vault.bind_mailbox_identity(self.account_id, "INBOX", 100)
        self.assertFalse(same["identity_reset"])
        self.assertEqual(same["legacy_uidvalidity"], 100)
        self.assertEqual(self.vault.mailbox_sync_uid("INBOX", "1", same), "INBOX/1")

    def test_v14_migration_preserves_messages_attachments_and_local_state(self):
        email_id = self.seed()
        self.vault.store_attachment(email_id, {"filename": "old.txt", "data": b"old attachment", "content_id": "old@example.test"})
        self.vault.move_email(email_id, "Local archive")
        before = {table: self.rows(table) for table in ("emails", "attachments", "folders", "accounts", "email_labels")}
        conn = self.vault._get_conn()
        conn.execute("DROP TABLE mailbox_identities")
        conn.execute("UPDATE vault_meta SET value='14' WHERE key='schema_version'")
        conn.commit()
        self.reopen()
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT value FROM vault_meta WHERE key='schema_version'").fetchone()[0], str(_SCHEMA_VERSION))
        identity = self.vault.bind_mailbox_identity(self.account_id, "INBOX", 100)
        self.vault._migrate_v14_to_v15(conn)
        self.vault._migrate_v14_to_v15(conn)
        self.reopen()
        for table, old_rows in before.items():
            self.assertEqual(self.rows(table), old_rows, table)
        self.assertFalse(self.vault.bind_mailbox_identity(self.account_id, "INBOX", 100)["identity_reset"])
        self.assertEqual(identity["legacy_uidvalidity"], 100)

    def test_first_legacy_adoption_and_repeat_skip_all_local_dispositions(self):
        ids = [self.seed(f"INBOX/{uid}") for uid in range(1, 7)]
        self.vault.add_filter({"account_id": self.account_id, "name": "Archive original", "criteria": json.dumps({"field": "subject", "op": "equals", "value": "Original subject"}), "action": "move", "action_value": "Filtered"})
        self.vault.apply_filters(ids[1], self.account_id)
        self.vault.move_email(ids[2], "Moved")
        self.vault.delete_email(ids[3])
        conn = self.vault._get_conn()
        conn.execute("UPDATE emails SET is_deleted=1 WHERE id=?", (ids[4],))
        conn.commit()
        self.vault.phantom_email(ids[5])
        before = self.rows()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                imap = IdentityImap(map(str, range(1, 7)))
                progress = []
                self.assertEqual(self.sync(imap, progress=progress), {"INBOX": 0})
                self.assertEqual(imap.body_fetches, [])
                self.assertEqual(self.rows(), before)
                self.assertFalse(any(event["phase"] == "mailbox_identity_reset" for event in progress))
                self.assertEqual(next(event for event in progress if event["phase"] == "scanning")["uidvalidity"], 100)

    def test_fresh_agent_private_key_open_migrates_v14_before_owner_login(self):
        original_id = self.seed()
        self.vault.store_attachment(original_id, {"filename": "old.txt", "data": b"old attachment"})
        original = self.vault.get_email(original_id)
        attachments = self.rows("attachments")
        slot_id, private_key = self.vault.add_api_key({
            "name": "Agent regression", "permissions": "read,sync",
            "account_ids": str(self.account_id),
        })
        conn = self.vault._get_conn()
        conn.execute("DROP TABLE mailbox_identities")
        conn.execute("UPDATE vault_meta SET value='14' WHERE key='schema_version'")
        conn.commit()
        path = self.vault.vault_path
        self.vault.close()
        self.vault = OgygiaStorage(path)
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        slot = self.vault.open_with_private_key(private_key)
        self.assertEqual(slot["id"], slot_id)
        self.assertEqual(slot["permissions"], "read,sync")
        self.assertEqual(slot["account_ids"], str(self.account_id))
        self.assertEqual(self.vault._get_conn().execute("SELECT value FROM vault_meta WHERE key='schema_version'").fetchone()[0], str(_SCHEMA_VERSION))
        first = IdentityImap()
        self.assertEqual(self.sync(first), {"INBOX": 0})
        self.assertEqual(first.body_fetches, [])
        changed = IdentityImap(validity=200)
        self.assertEqual(self.sync(changed), {"INBOX": 1})
        self.assertEqual(changed.body_fetches, ["1"])
        self.assertEqual(self.vault.get_email(original_id), original)
        self.assertEqual(self.rows("attachments"), attachments)

    def test_changed_identity_preserves_original_even_with_reused_uid_and_message_id(self):
        original_id = self.seed()
        self.vault.store_attachment(original_id, {"filename": "original.txt", "data": b"original"})
        original = self.vault.get_email(original_id)
        attachments = self.rows("attachments")
        self.sync(IdentityImap())
        for validity, text in ((200, "Second identity"), (300, "Third identity")):
            imap = IdentityImap(validity=validity, body=text)
            progress = []
            self.assertEqual(self.sync(imap, progress=progress), {"INBOX": 1})
            self.assertEqual(imap.body_fetches, ["1"])
            warning = next(event for event in progress if event["phase"] == "mailbox_identity_reset")
            self.assertEqual(warning["warning_code"], "uidvalidity_changed")
            self.assertEqual(warning["uidvalidity"], validity)
            self.assertEqual(warning["previous_uidvalidity"], validity - 100)
            self.assertTrue(warning["identity_reset"])
            complete = next(event for event in progress if event["phase"] == "folder_complete")
            self.assertEqual(complete["uidvalidity"], validity)
            repeated = IdentityImap(validity=validity)
            self.assertEqual(self.sync(repeated), {"INBOX": 0})
            self.assertEqual(repeated.body_fetches, [])
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.vault.get_email(original_id), original)
        self.assertEqual(self.rows("attachments"), attachments)
        bodies = self.vault._get_conn().execute("SELECT body FROM emails ORDER BY id").fetchall()
        self.assertEqual([row[0].strip() for row in bodies], ["Original body", "Second identity", "Third identity"])

    def test_account_and_delimiter_mailbox_names_are_independent(self):
        other_id = self.add_account("Secondary")
        mailboxes = ["INBOX", "INBOX/1", 'imap:["INBOX",200,"1"]', 'Quotes/"\\:árvíz']
        keys = set()
        for mailbox in mailboxes:
            self.vault.bind_mailbox_identity(self.account_id, mailbox, 100)
            reset = self.vault.bind_mailbox_identity(self.account_id, mailbox, 200)
            key = self.vault.mailbox_sync_uid(mailbox, "1", reset)
            self.assertNotIn(key, keys)
            keys.add(key)
            self.seed(key, folder=mailbox)
            imap = IdentityImap(validity=200)
            self.assertEqual(self.sync(imap, folders=[mailbox]), {mailbox: 0})
            self.assertEqual(imap.body_fetches, [])
            other = IdentityImap(validity=200)
            self.assertEqual(self.sync(other, account_id=other_id, folders=[mailbox]), {mailbox: 1})
            self.assertEqual(other.body_fetches, ["1"])
        self.assertEqual(len(self.rows()), 8)
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM mailbox_identities").fetchone()[0], 8)
        self.assertTrue(all(not key.endswith("/1") for key in keys))

    def test_interruption_after_binding_keeps_legacy_origin_across_reopen(self):
        self.seed()
        self.sync(IdentityImap())
        interrupted = IdentityImap(validity=200)
        interrupted.interrupt_search = True
        with self.assertRaises(KeyboardInterrupt):
            self.sync(interrupted)
        self.reopen()
        retry = IdentityImap(validity=200)
        self.assertEqual(self.sync(retry), {"INBOX": 1})
        self.assertEqual(retry.body_fetches, ["1"])
        again = IdentityImap(validity=200)
        self.assertEqual(self.sync(again), {"INBOX": 0})
        self.assertEqual(again.body_fetches, [])
        self.assertEqual(len(self.rows()), 2)
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT uidvalidity, legacy_uidvalidity, previous_uidvalidity FROM mailbox_identities").fetchone(), (200, 100, 100))

    def test_partial_download_interruption_retries_only_uncommitted_messages(self):
        self.vault.bind_mailbox_identity(self.account_id, "INBOX", 100)
        interrupted = IdentityImap(("1", "2", "3"), validity=200)
        interrupted.interrupt_uid = "2"
        with self.assertRaises(KeyboardInterrupt):
            self.sync(interrupted)
        self.assertEqual(len(self.rows()), 1)
        self.reopen()
        retry = IdentityImap(("1", "2", "3"), validity=200)
        self.assertEqual(self.sync(retry), {"INBOX": 2})
        self.assertEqual(retry.body_fetches, ["2", "3"])
        self.assertEqual(len(self.rows()), 3)

    def test_attachment_failure_rolls_back_email_and_all_attachments_then_retries(self):
        original_store = self.vault.store_attachment
        calls = 0

        def fail_second(email_id, attachment, **kwargs):
            nonlocal calls
            calls += 1
            result = original_store(email_id, attachment, **kwargs)
            if calls == 2:
                raise OSError("simulated disk failure after second attachment insert")
            return result

        progress = []
        with patch.object(self.vault, "store_attachment", side_effect=fail_second):
            self.assertEqual(self.sync(IdentityImap(attachments=True), progress=progress), {"INBOX": 0})
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.rows("attachments"), [])
        self.assertEqual(self.vault.existing_uids(["INBOX/1"], self.account_id), set())
        complete = next(event for event in progress if event["phase"] == "folder_complete")
        self.assertEqual(complete["failed"], 1)
        self.reopen()
        retry = IdentityImap(attachments=True)
        self.assertEqual(self.sync(retry), {"INBOX": 1})
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.rows("attachments")), 2)
        duplicate = IdentityImap(attachments=True)
        self.assertEqual(self.sync(duplicate), {"INBOX": 0})
        self.assertEqual(duplicate.body_fetches, [])
        self.assertEqual(len(self.rows("attachments")), 2)
        parsed = {"email": {"uid": "INBOX/1", "account_id": self.account_id, "folder": "INBOX", "body": "overwrite"}, "attachments": [{"filename": "duplicate.txt", "data": b"duplicate"}]}
        self.assertIsNone(self.vault.store_synced_message(parsed))
        self.assertEqual(len(self.rows("attachments")), 2)
        self.assertNotEqual(self.vault._get_conn().execute("SELECT body FROM emails").fetchone()[0], "overwrite")

    def test_missing_or_malformed_uidvalidity_fails_closed_before_any_uid_or_body_fetch(self):
        responses = [(None, [None]), ("UIDVALIDITY", []), ("UIDVALIDITY", [b""]),
                     ("UIDVALIDITY", [b"0"]), ("UIDVALIDITY", [b"-1"]),
                     ("UIDVALIDITY", [b"4294967296"]), ("UIDVALIDITY", [b"one"]),
                     ("UIDVALIDITY", [b"100", b"200"]), ("UIDVALIDITY", ["100"])]
        self.seed()
        before = self.rows()
        for response in responses:
            with self.subTest(response=response):
                imap = IdentityImap()
                imap.validity_response = response
                progress = []
                self.assertEqual(self.sync(imap, progress=progress), {"INBOX": 0})
                self.assertEqual(imap.searches, 0)
                self.assertEqual(imap.sequence_fetches, [])
                self.assertEqual(imap.body_fetches, [])
                self.assertEqual(self.rows(), before)
                self.assertIn("UIDVALIDITY", next(event for event in progress if event["phase"] == "folder_error")["error"])
                self.assertEqual(self.vault._get_conn().execute("SELECT COUNT(*) FROM mailbox_identities").fetchone()[0], 0)

    def test_nonzero_uint32_boundary_is_accepted_and_same_identity_skips(self):
        for validity in (1, 4294967295):
            with self.subTest(validity=validity):
                first = IdentityImap(validity=validity)
                self.assertEqual(self.sync(first), {"INBOX": 1})
                same = IdentityImap(validity=validity)
                self.assertEqual(self.sync(same), {"INBOX": 0})
                self.assertEqual(same.body_fetches, [])

    def test_post_sync_actions_use_raw_uids_in_selected_non_inbox_mailbox(self):
        mailbox = "Projects/Archive"
        self.vault.bind_mailbox_identity(self.account_id, mailbox, 100)
        self.vault.update_account(self.account_id, {"sync_mark_read": 1, "sync_archive": 1})
        self.vault.set_mailbox_role(self.account_id, "archive", "Server archive", source="user")
        imap = IdentityImap(("42",), validity=200)
        imap.capabilities = (b"MOVE",)
        progress = []
        self.assertEqual(self.sync(imap, folders=[mailbox], progress=progress), {mailbox: 1})
        self.assertEqual(imap.body_fetches, ["42"])
        self.assertEqual(imap.selections, [(mailbox, False)] * 3)
        self.assertEqual(imap.actions, [
            ("store", "42", "+FLAGS", "\\Seen"),
            ("MOVE", "42", '"Server archive"'),
        ])
        self.assertFalse(any(event.get("warning_code") == "archive_failed" for event in progress))
        stored_uid = self.vault._get_conn().execute("SELECT uid FROM emails").fetchone()[0]
        self.assertNotEqual(stored_uid, f"{mailbox}/42")


class IdentityWarningStatusTests(unittest.TestCase):
    def setUp(self):
        self.state_names = ("_vault_sessions", "_session_last_seen", "_agent_vault_cache", "_sync_in_progress", "_last_sync_result", "_sync_progress", "_active_vault_sync", "_last_vault_sync", "_detached_sync_sessions", "_sync_generation")
        for name in self.state_names:
            getattr(server, name).clear()

    def tearDown(self):
        for name in self.state_names:
            getattr(server, name).clear()

    def test_warning_visible_during_and_after_sync_to_owner_and_agent(self):
        vault = type("Vault", (), {"vault_path": Path("identity-warning.cbox")})()
        key_record = {"id": 7, "permissions": "sync"}
        agent_sid = server._agent_identity(vault, key_record)
        snapshots = []
        test = self

        class WarningEngine:
            def __init__(self, storage, progress_callback, **kwargs):
                self.report = progress_callback

            def sync(self, account_id, folders=None):
                self.report({"phase": "mailbox_identity_reset", "account_id": account_id, "account_name": "Primary", "folder": "INBOX", "uidvalidity": 200, "previous_uidvalidity": 100, "identity_reset": True, "warning_code": "uidvalidity_changed", "warning": "Mailbox identity changed; previous messages preserved."})
                self.report({"phase": "downloading", "account_id": account_id, "folder": "INBOX", "message_index": 1, "message_total": 2})
                for sid in ("owner", agent_sid):
                    snapshots.append(server._sync_status_payload(sid, vault, include_vault_activity=sid == "owner"))
                with test.assertRaises(Exception) as raised:
                    server._prepare_sync_state("second-owner", vault)
                test.assertEqual(raised.exception.status_code, 409)
                return {"INBOX": 2}

        server._prepare_sync_state(agent_sid, vault)
        with patch.object(server, "SyncEngine", WarningEngine):
            server._run_sync(agent_sid, vault, 1, None, 0)
        for status in snapshots:
            self.assertTrue(status["in_progress"])
            self.assertEqual(status["progress"]["phase"], "downloading")
            self.assertEqual(status["progress"]["warnings"][0]["warning_code"], "uidvalidity_changed")
        with patch.object(server, "_get_session_id", return_value="owner"), patch.object(server, "_get_vault", return_value=vault):
            owner = server.sync_status()
        with patch.object(server, "_get_agent_vault", return_value=(vault, key_record)):
            agent = server.agent_sync_status(None)
        self.assertEqual(owner, agent)
        self.assertFalse(owner["in_progress"])
        self.assertEqual(owner["progress"]["phase"], "complete_with_warnings")
        warning = owner["last_result"]["_warnings"][0]
        self.assertEqual(warning["folder"], "INBOX")
        self.assertEqual(warning["previous_uidvalidity"], 100)
        self.assertEqual(warning["uidvalidity"], 200)
        self.assertEqual(owner["progress"]["warnings"], owner["last_result"]["_warnings"])
        server._prepare_sync_state("owner", vault)
        self.assertTrue(server._sync_status_payload("owner")["in_progress"])

    def test_owner_lock_preserves_identity_warning_until_detached_sync_completes(self):
        class Vault:
            vault_path = Path("detached-identity-warning.cbox")
            closed = False

            def close(self):
                self.closed = True

        vault = Vault()
        test = self

        class LockingEngine:
            def __init__(self, storage, progress_callback, **kwargs):
                self.report = progress_callback

            def sync(self, account_id, folders=None):
                self.report({"phase": "mailbox_identity_reset", "account_id": account_id, "folder": "INBOX", "uidvalidity": 200, "previous_uidvalidity": 100, "identity_reset": True, "warning_code": "uidvalidity_changed", "warning": "Mailbox identity changed; previous messages preserved."})
                token = server._current_session_id.set("owner")
                try:
                    server.lock_vault()
                finally:
                    server._current_session_id.reset(token)
                test.assertFalse(vault.closed)
                test.assertTrue(server._sync_in_progress["owner"])
                test.assertEqual(server._sync_progress["owner"]["warnings"][0]["uidvalidity"], 200)
                return {"INBOX": 1}

        server._vault_sessions["owner"] = vault
        server._sync_generation["owner"] = 0
        server._prepare_sync_state("owner", vault)
        with patch.object(server, "SyncEngine", LockingEngine):
            server._run_sync("owner", vault, 1, None, 0)
        self.assertTrue(vault.closed)
        self.assertNotIn("owner", server._vault_sessions)
        self.assertNotIn("owner", server._detached_sync_sessions)
        self.assertFalse(server._sync_in_progress["owner"])
        self.assertEqual(server._sync_progress["owner"]["phase"], "complete_with_warnings")
        self.assertEqual(server._last_sync_result["owner"]["_warnings"][0]["warning_code"], "uidvalidity_changed")
        self.assertIsNone(server._active_vault_sync_owner(vault))


if __name__ == "__main__":
    unittest.main()
