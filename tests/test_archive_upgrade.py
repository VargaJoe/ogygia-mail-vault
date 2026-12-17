"""Upgrade an existing pre-archive v18 SQLCipher vault, preserving its data."""
import tempfile
import unittest
from pathlib import Path

from ogygia.storage import OgygiaStorage, _SCHEMA_VERSION


class ArchiveUpgradeTests(unittest.TestCase):
    def test_existing_v18_vault_upgrades_with_mail_attachment_and_key_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing.cbox"
            vault = OgygiaStorage(path)
            vault.open("fixture-upgrade-password")
            account = vault.add_account({"name": "Existing", "imap_host": "imap.example.test", "imap_user": "fixture"})
            raw = b"From: fixture@example.test\r\nSubject: Existing mail\r\n\r\nPreserved body\r\n"
            mid = vault.store_email({"account_id": account, "uid": "INBOX/1", "subject": "Existing mail", "body": "Preserved body", "raw_mime": raw})
            aid = vault.store_attachment(mid, {"filename": "fixture.bin", "content_type": "application/octet-stream", "data": b"\x00\xfforiginal", "size": 10})
            vault.add_label(mid, "Existing label")
            key_id, key = vault.add_api_key({"name": "Existing read key", "permissions": "read"})
            vault.stop_search_index()
            conn = vault._get_conn()
            # Exactly the schema introduced by this milestone is absent in v18.
            for trigger in ("archive_job_delete", "archive_email_delete"):
                conn.execute("DROP TRIGGER " + trigger)
            for table in ("archive_export_parts", "archive_imported_messages", "archive_items", "archive_chunks", "archive_jobs"):
                conn.execute("DROP TABLE " + table)
            vault.set_meta("schema_version", "18")
            vault.close()
            try:
                vault.open("fixture-upgrade-password")
                self.assertEqual(vault.get_meta("schema_version"), str(_SCHEMA_VERSION))
                self.assertEqual(vault.get_email(mid)["body"], "Preserved body")
                self.assertEqual(vault.get_original_mime_scoped(mid), raw)
                self.assertEqual(vault.get_attachment_data(aid), b"\x00\xfforiginal")
                self.assertIn("Existing label", vault.list_labels())
                owner = {"type": "owner", "id": "new-owner-session"}
                job = vault.create_archive_import(format="eml", filename="fixture.eml", bytes=len(raw), account_id=account, initiator=owner)
                self.assertEqual(job["status"], "uploading")
                vault.close()
                slot = vault.open_with_private_key(key)
                self.assertEqual(slot["id"], key_id)
                self.assertEqual(slot["permissions"], "read")
                self.assertEqual(vault.get_email(mid)["body"], "Preserved body")
                self.assertEqual(vault.get_meta("schema_version"), str(_SCHEMA_VERSION))
            finally:
                vault.stop_search_index()
                vault.close()
            self.assertNotEqual(path.read_bytes()[:16], b"SQLite format 3\x00")
