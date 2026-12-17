"""Actual application authentication, bootstrap and live-key archive boundaries."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from ogygia import server
from ogygia.storage import OgygiaStorage


class ArchiveServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.vault = OgygiaStorage(self.directory / "archive-auth.cbox")
        self.vault.open("fixture-archive-owner-password")
        self.a = self.vault.add_account({"name": "A", "imap_host": "imap.example.test", "imap_user": "a"})
        self.b = self.vault.add_account({"name": "B", "imap_host": "imap.example.test", "imap_user": "b"})
        self.patch = patch.object(server, "_VAULT_DIR", self.directory)
        self.patch.start()
        self.client = TestClient(server.app)
        self.raw = b"From: a@example.test\r\nSubject: Actual authorization fixture\r\n\r\nBody\r\n"

    def tearDown(self):
        self.client.close()
        for vault, _, _ in server._agent_vault_cache.values():
            vault.stop_search_index()
            vault.close()
        server._agent_vault_cache.clear()
        self.vault.stop_search_index()
        self.vault.close()
        self.patch.stop()
        self.temp.cleanup()

    def key(self, grants="import", scope=None):
        identity, secret = self.vault.add_api_key({"name": "fixture", "permissions": grants,
            "account_ids": str(self.a) if scope is None else scope})
        return identity, {"Authorization": "Bearer " + secret}

    def create(self, headers, account=None):
        return self.client.post("/agent/archive/imports", headers=headers,
            json={"format": "eml", "filename": "fixture.eml", "bytes": len(self.raw), "account_id": account or self.a})

    def test_legacy_grants_do_not_gain_import_and_bootstrap_is_metadata_only(self):
        _, legacy = self.key("read,write,sync")
        self.assertEqual(self.create(legacy).status_code, 403)
        _, importer = self.key()
        bootstrap = self.client.get("/agent/client/bootstrap", headers=importer).json()
        self.assertEqual(bootstrap["capabilities"]["permissions"], ["import"])
        self.assertEqual(bootstrap["accounts"], [{"id": self.a, "name": "A"}])
        self.assertEqual(bootstrap["messages"], [])
        self.assertEqual(self.create(importer, self.b).status_code, 403)
        self.assertEqual(self.client.get("/agent/messages", headers=importer).status_code, 403)

    def test_revoke_and_narrow_before_commit_and_foreign_job_status(self):
        identity, importer = self.key(scope=f"{self.a},{self.b}")
        job = self.create(importer).json()["id"]
        base = f"/agent/archive/imports/{job}"
        response = self.client.put(base + "/chunks?offset=0", content=self.raw,
            headers={**importer, "Content-Type": "application/octet-stream"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.post(base + "/preview", headers=importer).status_code, 200)
        self.assertEqual(self.client.post(base + "/advance", headers=importer, json={}).json()["status"], "ready")
        _, foreign = self.key(scope=f"{self.a},{self.b}")
        self.assertEqual(self.client.get(base, headers=foreign).status_code, 404)
        ring = self.vault._keyring
        slots = ring.load()
        next(slot for slot in slots["key_slots"] if slot["id"] == identity)["account_ids"] = str(self.b)
        ring.save(slots)
        self.assertEqual(self.client.post(base + "/commit", headers=importer).status_code, 403)
        self.vault.revoke_api_key(identity)
        self.assertEqual(self.client.get(base, headers=importer).status_code, 401)
        self.assertEqual(self.vault._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0], 0)

    def test_openapi_declares_archive_bearer_and_binary_chunks(self):
        schema = server.app.openapi()
        operations = schema["paths"]["/agent/archive/imports"]
        self.assertIn({"AgentBearer": []}, operations["post"]["security"])
        binary = schema["paths"]["/agent/archive/imports/{job_id}/chunks"]["put"]["requestBody"]
        self.assertTrue(binary["required"])
        self.assertEqual(binary["content"]["application/octet-stream"]["schema"]["format"], "binary")
        self.assertIn("/agent/archive/exports/{job_id}/parts/{ordinal}/download", schema["paths"])
