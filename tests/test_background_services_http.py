"""Real HTTP/cold-restart acceptance, using disposable SQLCipher and IMAP.

Run with `python -m unittest discover -s tests -p test_background_services_http.py`.
Two real 30-second schedule intervals are intentional. The subprocess workers,
clock, provider protocol, HTTP transport and lifecycle are real. Fixture setup
suppresses indexing only while preparing the stopped server's encrypted data.
"""
from __future__ import annotations

import io
import hashlib
import json
import os
import tempfile
import time
import unittest
import zipfile
from email import policy
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from background_service_fixtures import ServerProcess, SyncIMAPSink
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER


def message(subject):
    item = EmailMessage(policy=policy.SMTP)
    item["From"] = "fixture@example.test"
    item["To"] = "recipient@example.test"
    item["Subject"] = subject
    item.set_content("Disposable background HTTP acceptance " + subject)
    return item.as_bytes()


def archive(prefix, count=250):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as package:
        rows = []
        for n in range(count):
            filename = f"{n+1:05d}_message.eml"
            package.writestr(filename, message(f"{prefix}-{n}"))
            rows.append({"filename": filename, "provenance": "original"})
        package.writestr("ogygia-export.json", json.dumps({"version": 1, "messages": rows}))
    return output.getvalue()


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires real SQLCipher")
class BackgroundServicesHTTPTests(unittest.TestCase):
    def setUp(self):
        build = Path(__file__).resolve().parents[1] / ".build"
        build.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="background-http-", dir=build)
        self.directory = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.server = ServerProcess(self.directory)
        self.addCleanup(self.server.stop)
        self.password = "disposable-background-http-password"
        self.path = self.directory / "services.cbox"
        self.requests = []

    def request(self, method, path, *, token=None, **kwargs):
        self.requests.append((method, path))
        headers = kwargs.pop("headers", {})
        if token:
            headers["Authorization"] = "Bearer " + token
        response = self.server.client.request(method, path, headers=headers, **kwargs)
        self.assertIn(response.status_code, (200, 201, 202), f"{method} {path}: {response.status_code} {response.text[:500]}")
        return response.json()

    def wait_for(self, operation, predicate, *, timeout=20):
        deadline = time.monotonic()+timeout
        last = None
        while time.monotonic() < deadline:
            last = operation()
            if predicate(last):
                return last
            time.sleep(.2)
        self.fail("Timed out waiting for real background work: " + repr(last)[:1500])

    def unlock(self):
        return self.request("POST", "/api/client/unlock", json={"password": self.password, "vault_path": self.path.name})["access_token"]

    def seed(self, peer):
        vault = OgygiaStorage(self.path)
        try:
            with patch.object(OgygiaStorage, "start_search_index"):
                vault.open(self.password)
            accounts = [vault.add_account({"name": label, "imap_host": "127.0.0.1", "imap_port": peer.port,
                        "imap_user": "fixture@example.test", "imap_pass": "disposable-test-password", "use_ssl": False,
                        "sync_folders": "INBOX", "max_messages": 0}) for label in ("Owner schedule", "Agent schedule")]
            _, key = vault.add_api_key({"name": "HTTP acceptance agent", "permissions": "read,import,sync,manage_sync",
                                       "account_ids": ",".join(map(str, accounts))})
            for n in range(20):
                vault.store_email({"uid": f"legacy-{n}", "account_id": accounts[0], "folder": "Legacy",
                                   "subject": f"Legacy {n}", "body": "coldbackfillsentinel"}, _commit=False)
            vault._get_conn().commit()
            return accounts, key
        finally:
            vault.stop_search_index()
            vault.close()

    def prepare_import(self, prefix):
        raw = archive(prefix)
        job = self.request("POST", "/agent/archive/imports", token=self.key, json={"format": "eml-zip", "filename": prefix+".zip",
                "bytes": len(raw), "account_id": self.accounts[0], "folder": "Imported"})
        self.request("PUT", f"/agent/archive/imports/{job['id']}/chunks?offset=0", token=self.key,
                     content=raw, headers={"Content-Type": "application/octet-stream"})
        self.request("POST", f"/agent/archive/imports/{job['id']}/preview", token=self.key)
        return self.wait_for(lambda: self.request("GET", f"/agent/archive/imports/{job['id']}", token=self.key),
                             lambda value: value["status"] == "ready")

    def provider_count(self, subject):
        return self.request("POST", "/agent/query/count", token=self.key,
                            json={"filters": {"all_folders": True, "subject": subject}})["count"]

    def test_logout_expiry_and_cold_restart_keep_real_background_work_running(self):
        with SyncIMAPSink() as peer:
            try:
                self.accounts, self.key = self.seed(peer)
                peer.add(message("provider-before-restart"))
                self.server.start()
                owner = self.unlock()
                self.request("PUT", "/api/autosync", token=owner,
                             json={"enabled": True, "interval_seconds": 30, "account_ids": [self.accounts[0]], "folders": ["INBOX"]})
                schedule = self.request("POST", "/agent/sync/schedules", token=self.key,
                                        json={"enabled": True, "interval_seconds": 30, "account_ids": [self.accounts[1]], "folders": ["INBOX"]})
                self.request("POST", "/api/lock", token=owner)

                first = self.prepare_import("after-logout")
                self.assertEqual(0, self.provider_count("after-logout"), "Preview must not insert mail")
                committer = self.unlock()
                accepted = self.request("POST", f"/agent/archive/imports/{first['id']}/commit", token=self.key)
                self.assertEqual("importing", accepted["status"])
                self.request("POST", "/api/lock", token=committer)
                self.assertTrue(self.request("GET", "/api/status?include_sync=false", token=committer)["locked"])
                done = self.wait_for(lambda: self.request("GET", f"/agent/archive/imports/{first['id']}", token=self.key),
                                     lambda value: value["status"] == "completed")
                self.assertEqual(250, done["imported"])

                expiring = self.unlock()
                # Status requests would refresh an owner session. Leave it
                # entirely idle past its real two-second TTL, then inspect.
                time.sleep(2.3)
                self.assertTrue(self.request("GET", "/api/status?include_sync=false", token=expiring)["locked"])
                self.wait_for(lambda: self.provider_count("provider-before-restart"), lambda count: count == 2, timeout=40)
                jobs = self.wait_for(lambda: self.request("GET", "/agent/jobs", token=self.key)["jobs"],
                                     lambda values: all(any(job["account_ids"] == [aid] and job["status"] == "completed" for job in values) for aid in self.accounts))
                completed = [job for job in jobs if job["status"] == "completed"]
                self.assertTrue(any(job["account_ids"] == [self.accounts[0]] and job["initiator"]["type"] == "scheduler" for job in completed))
                self.assertTrue(any(job["account_ids"] == [self.accounts[1]] for job in completed))
                previous_job = self.request("GET", f"/agent/sync/schedules/{schedule['id']}", token=self.key)["last_job_id"]

                # Leave explicitly accepted import AND export unfinished at a
                # real process restart; cold startup needs no owner auth.
                cold = self.prepare_import("cold-restart")
                self.request("POST", f"/agent/archive/imports/{cold['id']}/commit", token=self.key)
                exported = self.request("POST", "/agent/archive/exports", token=self.key, json={"filters": {"all_folders": True}})
                self.assertEqual("exporting", exported["status"])
                self.server.stop()
                peer.add(message("provider-after-restart"))

                # Fixture preparation while uvicorn is stopped: invalidate the
                # durable index checkpoint to require a real cold backfill.
                vault = OgygiaStorage(self.path)
                try:
                    with patch.object(OgygiaStorage, "start_search_index"):
                        vault.open(self.password)
                    conn = vault._get_conn()
                    for identity, expected in ((cold["id"], "importing"), (exported["id"], "exporting")):
                        self.assertEqual(expected, conn.execute("SELECT state FROM archive_jobs WHERE id=?", (identity,)).fetchone()[0],
                                         "The restart fixture must retain unfinished accepted work")
                    for table in ("read_search_tokens", "read_search_trigrams", "read_search_indexed"):
                        conn.execute("DELETE FROM " + table)
                    conn.execute("UPDATE read_search_state SET phase='pending',checkpoint=0")
                    conn.commit()
                finally:
                    vault.stop_search_index()
                    vault.close()
                self.server.start()
                self.assertTrue(self.request("GET", "/api/status?include_sync=false")["locked"])
                done = self.wait_for(lambda: self.request("GET", f"/agent/archive/imports/{cold['id']}", token=self.key),
                                     lambda value: value["status"] == "completed")
                self.assertEqual(250, done["imported"])
                exported = self.wait_for(lambda: self.request("GET", f"/agent/archive/exports/{exported['id']}", token=self.key),
                                         lambda value: value["status"] == "completed")
                self.assertGreater(len(exported["parts"]), 1)
                part = exported["parts"][0]
                download = self.server.client.get("/agent" + part["download_url"], headers={"Authorization": "Bearer " + self.key})
                self.assertEqual(200, download.status_code)
                self.assertEqual(part["sha256"], hashlib.sha256(download.content).hexdigest())
                with zipfile.ZipFile(io.BytesIO(download.content)) as package:
                    manifest = json.loads(package.read("ogygia-export.json"))
                    self.assertEqual(part["messages"], len(manifest["messages"]))
                self.wait_for(lambda: self.request("GET", "/agent/search/status", token=self.key), lambda value: value["ready"])
                found = self.request("POST", "/agent/search/query", token=self.key,
                                     json={"full_text": "coldbackfillsentinel", "filters": {"all_folders": True}})
                self.assertEqual(20, found["count"])
                self.wait_for(lambda: self.provider_count("provider-after-restart"), lambda count: count == 2, timeout=40)
                current = self.request("GET", f"/agent/sync/schedules/{schedule['id']}", token=self.key)
                self.assertNotEqual(previous_job, current["last_job_id"])
                self.assertFalse(current["paused"])
                self.assertTrue(self.request("GET", "/api/status?include_sync=false")["locked"])
                self.assertFalse(any(path.endswith("/advance") for _, path in self.requests))
                self.assertFalse(peer.errors, peer.errors)
                self.assertTrue(any(command == "EXAMINE" for command, _ in peer.commands))
                identity = json.loads((self.directory / ".ogygia-service" / "identity.json").read_text())
                if os.name == "nt":
                    self.assertEqual("windows-dpapi", identity["protection"])
            finally:
                self.server.stop()
