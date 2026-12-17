"""Real local-mode HTTP lifecycle, SQLCipher, IMAP and fresh processes."""
from __future__ import annotations

import time
import unittest

from background_service_fixtures import ServerProcess, SyncIMAPSink
import test_background_services_http as http_helpers
from ogygia.storage import _HAS_SQLCIPHER


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires real SQLCipher")
class LocalBackgroundServicesHTTPTests(unittest.TestCase):
    request = http_helpers.BackgroundServicesHTTPTests.request
    wait_for = http_helpers.BackgroundServicesHTTPTests.wait_for
    unlock = http_helpers.BackgroundServicesHTTPTests.unlock
    seed = http_helpers.BackgroundServicesHTTPTests.seed
    prepare_import = http_helpers.BackgroundServicesHTTPTests.prepare_import
    provider_count = http_helpers.BackgroundServicesHTTPTests.provider_count

    def setUp(self):
        http_helpers.BackgroundServicesHTTPTests.setUp(self)
        self.server = ServerProcess(self.directory, desktop_mode=True)
        self.addCleanup(self.server.stop)

    def test_local_default_process_authority_and_explicit_persistent_opt_in(self):
        identity = self.directory / ".ogygia-service" / "identity.json"
        with SyncIMAPSink() as peer:
            self.accounts, self.key = self.seed(peer)
            peer.add(http_helpers.message("local-process-only-provider"))
            self.server.start()
            owner = self.unlock()
            status = self.request("GET", "/api/services", token=owner)
            self.assertEqual(status["mode"], "local")
            self.assertFalse(status["enabled"])
            self.assertTrue(status["running"])
            self.assertEqual(status["authentication"], "process-memory")
            self.assertFalse(identity.exists())
            self.request("PUT", "/api/autosync", token=owner,
                         json={"enabled": True, "interval_seconds": 30,
                               "account_ids": [self.accounts[0]], "folders": ["INBOX"]})
            self.request("POST", "/api/lock", token=owner)
            imported = self.prepare_import("local-logout")
            self.request("POST", f"/agent/archive/imports/{imported['id']}/commit", token=self.key)
            self.wait_for(lambda: self.request("GET", f"/agent/archive/imports/{imported['id']}", token=self.key),
                          lambda value: value["status"] == "completed")
            self.wait_for(lambda: self.provider_count("local-process-only-provider"), lambda value: value == 1, timeout=40)
            self.assertFalse(identity.exists(), "Logout work must not persist an owner password or deployment identity")
            self.server.stop()

            # A fresh local process has no service authority until manual
            # unlock. Agent authentication remains independently available.
            self.server.start()
            waiting = self.request("POST", "/agent/archive/exports", token=self.key,
                                   json={"filters": {"all_folders": True}})
            time.sleep(.8)
            self.assertEqual(self.request("GET", f"/agent/archive/exports/{waiting['id']}", token=self.key)["status"], "exporting")
            self.assertFalse(identity.exists())
            owner = self.unlock()
            self.request("POST", "/api/lock", token=owner)
            self.wait_for(lambda: self.request("GET", f"/agent/archive/exports/{waiting['id']}", token=self.key),
                          lambda value: value["status"] == "completed")
            # The two-second test session may expire while background work
            # completes. Explicit enrollment requires a new interactive login.
            owner = self.unlock()
            status = self.request("PUT", "/api/services", token=owner, json={"enabled": True})
            self.assertTrue(status["enabled"])
            self.assertEqual(status["authentication"], "deployment-key")
            self.assertTrue(identity.exists())
            self.request("POST", "/api/lock", token=owner)
            self.server.stop()

            # Explicit local consent now permits a new process to open its
            # vault and execute accepted work without any owner login.
            self.server.start()
            cold = self.request("POST", "/agent/archive/exports", token=self.key,
                                json={"filters": {"all_folders": True}})
            self.wait_for(lambda: self.request("GET", f"/agent/archive/exports/{cold['id']}", token=self.key),
                          lambda value: value["status"] == "completed")
            owner = self.unlock()
            disabled = self.request("PUT", "/api/services", token=owner, json={"enabled": False})
            self.assertFalse(disabled["running"])
            self.assertFalse(disabled["enabled"])
            self.assertEqual(disabled["authentication"], "none")
            self.request("POST", "/api/lock", token=owner)
            self.server.stop()
            self.server.start()
            held = self.request("POST", "/agent/archive/exports", token=self.key,
                                json={"filters": {"all_folders": True}})
            time.sleep(.8)
            self.assertEqual(self.request("GET", f"/agent/archive/exports/{held['id']}", token=self.key)["status"], "exporting")
            owner = self.unlock()
            status = self.request("GET", "/api/services", token=owner)
            self.assertFalse(status["enabled"])
            self.assertEqual(status["authentication"], "process-memory")
            self.wait_for(lambda: self.request("GET", f"/agent/archive/exports/{held['id']}", token=self.key),
                          lambda value: value["status"] == "completed")
            self.assertEqual(peer.errors, [])


if __name__ == "__main__":
    unittest.main()
