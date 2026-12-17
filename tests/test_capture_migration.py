"""Schema v20 upgrade preserves existing capture credentials and scoped data."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER, _SCHEMA_VERSION


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires actual SQLCipher")
class UnifiedCaptureMigrationTests(unittest.TestCase):
    def test_v20_keeps_ids_credentials_ports_events_real_mail_and_grants(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="capture-migration-", dir=build) as directory:
            vault = OgygiaStorage(Path(directory) / "migration.cbox")
            password = "public-disposable-migration-password"
            vault.open(password)
            try:
                normal = vault.add_account({"name": "Preserved IMAP", "imap_host": "imap.example.test",
                                            "imap_user": "user@example.test", "enabled": False})
                email_id = vault.store_email({"account_id": normal, "uid": "legacy-1",
                                              "body": "Synthetic ordinary mail must survive"})
                box = vault.capture_create({"name": "Existing separate endpoint", "enabled": True,
                                            "port": 31025})
                raw = b"From: sender@example.test\r\nTo: recipient@example.test\r\nSubject: Kept\r\n\r\nOriginal body\r\n"
                event = vault.capture_accept(box["id"], raw, "sender@example.test",
                                             ["recipient@example.test", "blind@example.test"],
                                             expected_revision=box["revision"])
                vault.add_api_key({"name": "Preserved scoped reader", "permissions": "read,purge",
                                   "account_ids": str(box["id"])})
                grants = vault._keyring.load()
                vault.stop_search_index()
                conn = vault._get_conn()
                # Emulate an actual v20 login, without replacing an application credential.
                conn.execute("UPDATE capture_mailboxes SET username=? WHERE account_id=?",
                             (f"capture-{box['id']}", box["id"]))
                old_box = vault.capture_get(box["id"], private=True)
                for trigger in ("relay_event_delete", "relay_account_delete"):
                    conn.execute("DROP TRIGGER " + trigger)
                for table in ("capture_relay", "relay_policies"):
                    conn.execute("DROP TABLE " + table)
                conn.execute("UPDATE vault_meta SET value='20' WHERE key='schema_version'")
                conn.commit()
                vault.close()
                vault.open(password)
                self.assertEqual(vault.get_meta("schema_version"), str(_SCHEMA_VERSION))
                self.assertEqual(vault.capture_get(box["id"], private=True), old_box)
                self.assertEqual(vault.capture_query(box["id"]), [event])
                self.assertEqual(vault.get_original_mime_scoped(event["email_id"]), raw)
                self.assertEqual(vault.get_email(email_id)["body"], "Synthetic ordinary mail must survive")
                self.assertEqual(vault.get_account(normal)["source_kind"], "imap")
                self.assertEqual(vault._keyring.load(), grants)
                policy = vault.relay_policy(box["id"])
                self.assertFalse(policy["enabled"])
                self.assertFalse(policy["automatic"])
                self.assertEqual(vault._get_conn().execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0], 0)
            finally:
                vault.stop_search_index()
                vault.close()
