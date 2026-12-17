"""SMTP submissions remain isolated, encrypted, atomic and bounded."""
from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from ogygia.capture_store import CaptureConflict
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER, _SCHEMA_VERSION


@unittest.skipUnless(_HAS_SQLCIPHER, "Capture integration requires actual SQLCipher.")
class CaptureStorageTests(unittest.TestCase):
    PASSWORD = "public-disposable-capture-vault-password"

    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="capture-store-", dir=build)
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "capture.cbox"
        self.vault = OgygiaStorage(self.path)
        self.vault.open(self.PASSWORD)
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.box = self.vault.capture_create({"name": "Disposable integration", "enabled": True})
        self.mid = self.box["id"]

    @staticmethod
    def raw(run_id="run-one", *, attachment=True):
        msg = EmailMessage()
        msg["From"] = "sender@example.test"
        msg["To"] = "visible@example.test"
        msg["Message-ID"] = "<same-for-every-submission@example.test>"
        msg["Subject"] = "Capture integration body"
        # An old sender Date must not make fresh captures age-expired.
        msg["Date"] = "Mon, 01 Jan 2001 12:00:00 +0000"
        if run_id is not None:
            msg["X-Ogygia-Test-Run"] = run_id
        msg.set_content("Searchable captured content")
        if attachment:
            msg.add_attachment(b"\x00\xffcapture-attachment", maintype="application", subtype="octet-stream", filename="fixture.bin")
        return msg.as_bytes()

    def accept(self, raw=None, *, mailbox=None, **overrides):
        box = self.box if mailbox is None else mailbox
        return self.vault.capture_accept(box["id"], raw or self.raw(),
            overrides.pop("mail_from", "bounce@example.test"),
            overrides.pop("rcpt_to", ["visible@example.test", "blind@example.test"]),
            expected_revision=overrides.pop("expected_revision", box["revision"]), **overrides)

    def test_credentials_projection_and_revision_rotation_persist_encrypted(self):
        self.assertGreaterEqual(len(self.box["password"]), 43)
        self.assertRegex(self.box["username"], rf"^capture-{self.mid}-[0-9a-f]{{12}}$")
        for record in (self.vault.capture_get(self.mid), *self.vault.capture_list()):
            self.assertNotIn("password", record)
        account = self.vault.get_account(self.mid)
        self.assertEqual(account["source_kind"], "smtp_capture")
        self.assertEqual(account["name"], "SMTP test: Disposable integration")
        self.assertEqual((account["enabled"], account["imap_host"], account["imap_user"], account["imap_pass"]), (0, "", "", ""))
        changed = self.vault.capture_update(self.mid, {"name": "Renamed"})
        self.assertEqual(changed["revision"], 2)
        self.assertNotIn("password", changed)
        with self.assertRaises(CaptureConflict) as stale:
            self.vault.capture_update(self.mid, {"revision": 1, "name": "Stale"})
        self.assertEqual(stale.exception.revision, 2)
        self.assertEqual(self.vault.capture_get(self.mid)["name"], "Renamed")
        rotated = self.vault.capture_update(self.mid, {}, rotate=True)
        self.assertNotEqual(rotated["password"], self.box["password"])
        self.assertEqual(rotated["revision"], 3)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.accept()
        self.vault.stop_search_index()
        self.vault.close()
        content = self.path.read_bytes()
        self.assertNotEqual(content[:16], b"SQLite format 3\x00")
        self.assertNotIn(rotated["password"].encode(), content)
        self.vault.open(self.PASSWORD)
        self.assertEqual(self.vault.capture_get(self.mid, private=True)["password"], rotated["password"])
        self.assertEqual(self.vault.get_account(self.mid)["name"], "SMTP test: Renamed")

    def test_identical_submissions_keep_raw_attachments_bcc_and_search(self):
        raw = self.raw()
        first, second = self.accept(raw), self.accept(raw)
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(first["email_id"], second["email_id"])
        self.assertEqual(first["rcpt_to"], ["visible@example.test", "blind@example.test"])
        self.assertEqual(first["mail_from"], "bounce@example.test")
        self.assertEqual(first["run_id"], "run-one")
        self.assertEqual(first["size"], len(raw))
        email = self.vault.get_email(first["email_id"])
        self.assertTrue(email["uid"].startswith("capture:"))
        self.assertIn("Searchable captured content", email["body"])
        self.assertNotIn("blind@example.test", email["recipients"])
        self.assertEqual(self.vault.get_original_mime_scoped(first["email_id"]), raw)
        attachment = self.vault.get_attachments(first["email_id"])[0]
        self.assertEqual(self.vault.get_attachment_data(attachment["id"]), b"\x00\xffcapture-attachment")
        self.assertEqual(len(self.vault.list_emails(account_id=self.mid, search_body="Searchable captured")), 2)
        self.assertEqual(self.vault.capture_envelope(first["email_id"]), first)
        self.assertEqual(self.vault.capture_prune(self.mid), 0)
        conn = self.vault._get_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM archive_imported_messages").fetchone()[0], 0)

    def test_folded_encoded_run_header_preserves_full_correlation_value(self):
        from email import policy

        run = "a" * 128
        message = EmailMessage(policy=policy.SMTP)
        message["X-Ogygia-Test-Run"] = run
        message.set_content("Long test run correlation")
        raw = message.as_bytes()
        self.assertIn(b"=?utf-8?", raw)
        event = self.accept(raw)
        self.assertEqual(event["run_id"], run)
        self.assertEqual(self.vault.capture_query(self.mid, run_id=run), [event])
        self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), raw)

    def test_query_exact_run_recipient_and_incremental_cursor_is_mailbox_scoped(self):
        first = self.accept()
        second = self.accept(self.raw("run-two"))
        other = self.vault.capture_create({"name": "Other", "enabled": True})
        self.accept(mailbox=other)
        self.assertEqual(self.vault.capture_query(self.mid, run_id="run-one"), [first])
        self.assertEqual(self.vault.capture_query(self.mid, run_id="run"), [])
        self.assertEqual(self.vault.capture_query(self.mid, after_id=first["id"], limit=1), [second])
        self.assertEqual(self.vault.capture_query(self.mid, recipient="BLIND@example.test"), [first, second])
        self.assertEqual(self.vault.capture_query(self.mid, recipient="blind@"), [])
        with self.assertRaises(ValueError):
            self.vault.capture_query(self.mid, limit=1001)
        with self.assertRaises(KeyError):
            self.vault.capture_query(99999)

    def test_cleanup_preserves_other_mailboxes_real_mail_and_maintains_indexes(self):
        first = self.accept()
        second = self.accept(self.raw("run-two"))
        other = self.vault.capture_create({"name": "Other", "enabled": True})
        foreign = self.accept(mailbox=other)
        real = self.vault.add_account({"name": "Real account", "imap_host": "imap.example.test", "imap_user": "real@example.test"})
        real_id = self.vault.store_email({"account_id": real, "uid": "INBOX/1", "body": "Real preserved email"})
        self.vault.add_label(first["email_id"], "test-capture")
        self.assertEqual(self.vault.capture_cleanup(self.mid, run_id="run-one"), 1)
        self.assertIsNone(self.vault.get_email(first["email_id"]))
        self.assertIsNone(self.vault.capture_envelope(first["email_id"]))
        self.assertEqual(self.vault.capture_query(self.mid), [second])
        conn = self.vault._get_conn()
        for table, column in (("attachments", "email_id"), ("email_original_mime", "email_id"),
                              ("email_thread_tokens", "email_id"), ("email_labels", "email_id"),
                              ("read_search_indexed", "email_id"), ("read_search_tokens", "rowid"),
                              ("read_search_trigrams", "rowid")):
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column}=?", (first["email_id"],)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT message_count,unread_count FROM folders WHERE account_id=? AND name='INBOX'", (self.mid,)).fetchone(), (1, 1))
        self.assertEqual(self.vault.capture_cleanup(self.mid), 1)
        self.assertEqual(self.vault.capture_query(other["id"]), [foreign])
        self.assertIsNotNone(self.vault.get_email(real_id))
        self.assertIsNone(self.vault.capture_envelope(real_id))
        self.assertEqual(self.vault.capture_cleanup(self.mid), 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM capture_recipients").fetchone()[0], 2)

    def test_quota_rejects_without_evicting_retained_mail_and_counts_raw_bytes(self):
        self.box = self.vault.capture_update(self.mid, {"max_messages": 1})
        event = self.accept()
        with self.assertRaisesRegex(ValueError, "quota"):
            self.accept()
        self.assertEqual(self.vault.capture_query(self.mid), [event])
        raw = self.raw(attachment=False) + b"x" * 1500
        self.box = self.vault.capture_update(self.mid, {"max_messages": 10, "max_bytes": len(raw)})
        with self.assertRaisesRegex(ValueError, "quota"):
            self.accept(raw)
        self.vault.capture_cleanup(self.mid)
        self.assertEqual(self.accept(raw)["size"], len(raw))
        with self.assertRaisesRegex(ValueError, "quota"):
            self.accept(raw)

    def test_age_pruning_uses_received_time_is_bounded_and_capture_only(self):
        old = self.accept()
        recent = self.accept(self.raw("recent"))
        conn = self.vault._get_conn()
        expired = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        conn.execute("UPDATE capture_events SET received_at=? WHERE id=?", (expired, old["id"]))
        conn.commit()
        with patch("ogygia.capture_store._PRUNE_BATCH", 1):
            self.assertEqual(self.vault.capture_prune(self.mid), 1)
        self.assertEqual(self.vault.capture_query(self.mid), [recent])
        self.assertIsNone(self.vault.get_email(old["email_id"]))
        self.assertEqual(self.vault.capture_prune(self.mid), 0)

    def test_invalid_inputs_and_disabled_revision_and_size_fail_before_write(self):
        for raw in (b"From: a@example.test\r\nX-Ogygia-Test-Run: " + b"a" * 129 + b"\r\n\r\nx",
                    b"X-Ogygia-Test-Run: a\x01b\r\n\r\nx",
                    b"X-Ogygia-Test-Run: one\r\nX-Ogygia-Test-Run: two\r\n\r\nx"):
            with self.assertRaises(ValueError):
                self.accept(raw)
        with self.assertRaises(ValueError):
            self.accept(rcpt_to=["recipient@example.test"] * 101)
        with self.assertRaises(ValueError):
            self.accept(mail_from="bad\r\nsender")
        self.box = self.vault.capture_update(self.mid, {"max_message_bytes": 1024})
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.accept(b"x" * 1025)
        self.box = self.vault.capture_update(self.mid, {"enabled": False})
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.accept()
        self.assertEqual(self.vault.capture_query(self.mid), [])

    def test_failed_attachment_or_envelope_rolls_back_every_copy_and_change_event(self):
        conn = self.vault._get_conn()
        before = conn.execute("SELECT COUNT(*) FROM workspace_events").fetchone()[0]
        original = self.vault.store_attachment

        def store_then_fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("injected attachment failure")

        with patch.object(self.vault, "store_attachment", side_effect=store_then_fail):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.accept()
        with patch.object(self.vault, "_capture_event", side_effect=RuntimeError("injected envelope failure")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.accept()
        for table in ("emails", "attachments", "email_original_mime", "capture_events", "capture_recipients", "email_thread_tokens", "read_search_indexed"):
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0, table)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM workspace_events").fetchone()[0], before)
        self.assertEqual(conn.execute("SELECT message_count,unread_count FROM folders WHERE account_id=? AND name='INBOX'", (self.mid,)).fetchone(), (0, 0))

    def test_two_handles_serialize_the_last_quota_slot(self):
        self.box = self.vault.capture_update(self.mid, {"max_messages": 1})
        peer = OgygiaStorage(self.path)
        peer.open(self.PASSWORD)
        self.addCleanup(peer.close)
        self.addCleanup(peer.stop_search_index)
        raw = self.raw()

        def write(vault):
            try:
                return vault.capture_accept(self.mid, raw, "sender@example.test", ["recipient@example.test"], expected_revision=self.box["revision"])
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(write, (self.vault, peer)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(len(self.vault.capture_query(self.mid)), 1)

    def test_expired_pruning_and_partial_cleanup_roll_back_with_failed_submission(self):
        first = self.accept()
        second = self.accept(self.raw("run-two"))
        conn = self.vault._get_conn()
        conn.execute("UPDATE capture_events SET received_at=? WHERE id=?",
                     ((datetime.now(timezone.utc) - timedelta(days=8)).isoformat(), first["id"]))
        conn.commit()
        before = self.vault.capture_query(self.mid)
        with patch.object(self.vault, "store_attachment", side_effect=RuntimeError("injected after age prune")):
            with self.assertRaisesRegex(RuntimeError, "after age prune"):
                self.accept()
        self.assertEqual(self.vault.capture_query(self.mid), before)
        self.assertIsNotNone(self.vault.get_original_mime_scoped(first["email_id"]))
        adjust = self.vault._adjust_folder_counts
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            adjust(*args, **kwargs)
            if calls == 2:
                raise RuntimeError("injected partial cleanup")

        with patch.object(self.vault, "_adjust_folder_counts", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "partial cleanup"):
                self.vault.capture_cleanup(self.mid)
        self.assertEqual(self.vault.capture_query(self.mid), before)
        self.assertIsNotNone(self.vault.get_email(second["email_id"]))
        self.assertEqual(conn.execute("SELECT message_count,unread_count FROM folders WHERE account_id=? AND name='INBOX'", (self.mid,)).fetchone(), (2, 2))
        # A successful submission may remove the expired event, and must keep
        # the still-retained message while committing its own fresh contents.
        fresh = self.accept()
        self.assertEqual(self.vault.capture_query(self.mid), [second, fresh])

    def test_mailbox_creation_failure_does_not_leave_account_or_credentials(self):
        conn = self.vault._get_conn()
        conn.execute("""CREATE TRIGGER capture_fixture_reject_folder BEFORE INSERT ON folders
            WHEN NEW.account_id<>%d BEGIN SELECT RAISE(ABORT,'injected folder failure'); END""" % self.mid)
        conn.commit()
        with self.assertRaisesRegex(Exception, "folder failure"):
            self.vault.capture_create({"name": "Must roll back"})
        self.assertEqual(len(self.vault.capture_list()), 1)
        self.assertEqual(len(self.vault.list_accounts()), 1)
        conn.execute("DROP TRIGGER capture_fixture_reject_folder")
        conn.commit()

    def test_v19_migration_preserves_real_mail_and_initializes_capture(self):
        self.vault.capture_cleanup(self.mid)
        self.vault.stop_search_index()
        conn = self.vault._get_conn()
        conn.execute("DELETE FROM accounts WHERE id=?", (self.mid,))
        account = self.vault.add_account({"name": "Legacy", "imap_host": "imap.example.test", "imap_user": "legacy@example.test"})
        email_id = self.vault.store_email({"account_id": account, "uid": "legacy/1", "body": "Preserved legacy body"})
        for trigger in ("capture_email_delete", "capture_account_delete"):
            conn.execute("DROP TRIGGER " + trigger)
        for table in ("capture_recipients", "capture_events", "capture_mailboxes"):
            conn.execute("DROP TABLE " + table)
        conn.execute("ALTER TABLE accounts DROP COLUMN source_kind")
        conn.execute("UPDATE vault_meta SET value='19' WHERE key='schema_version'")
        conn.commit()
        self.vault.close()
        self.vault.open(self.PASSWORD)
        self.assertEqual(self.vault.get_meta("schema_version"), str(_SCHEMA_VERSION))
        self.assertEqual(self.vault.get_email(email_id)["body"], "Preserved legacy body")
        self.assertEqual(self.vault.get_account(account)["source_kind"], "imap")
        self.assertEqual(self.vault.capture_list(), [])
        self.assertEqual(self.vault.capture_create({"name": "Migrated"})["revision"], 1)

    def test_restored_capture_is_disabled_and_revision_changes_without_losing_mail(self):
        from ogygia.vault_transfer import _pause_restored_work

        raw = self.raw()
        event = self.accept(raw)
        password = self.vault.capture_get(self.mid, private=True)["password"]
        _pause_restored_work(self.vault)
        restored = self.vault.capture_get(self.mid, private=True)
        self.assertFalse(restored["enabled"])
        self.assertEqual(restored["revision"], self.box["revision"] + 1)
        self.assertEqual(restored["password"], password)
        self.assertEqual(self.vault.capture_query(self.mid), [event])
        self.assertEqual(self.vault.get_original_mime_scoped(event["email_id"]), raw)

    def test_network_requires_explicit_opt_in_and_settings_limits_are_validated(self):
        for data in ({"host": "0.0.0.0"}, {"host": "localhost"}, {"port": 25},
                     {"enabled": "false"}, {"max_message_bytes": 1023},
                     {"retention_hours": 0}, {"max_messages": 10001}, {"password": "injected"}):
            with self.assertRaises(ValueError, msg=repr(data)):
                self.vault.capture_create(data)
        box = self.vault.capture_create({"name": "Explicit network", "host": "0.0.0.0", "allow_network": True})
        self.assertEqual(box["host"], "0.0.0.0")
        self.assertFalse(box["enabled"])
        for index in range(30):
            self.vault.capture_create({"name": f"Limit fixture {index}"})
        with self.assertRaisesRegex(ValueError, "32"):
            self.vault.capture_create({"name": "Over limit"})
