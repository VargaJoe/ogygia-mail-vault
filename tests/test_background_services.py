from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from nacl.public import SealedBox

from ogygia import server
from ogygia.services import BackgroundServices
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.sync_jobs import SyncJobService
from ogygia.vault_runtime import vault_runtime


class LocalEngine:
    """Exercise the real scheduler and vault without a provider connection."""

    def __init__(self, storage, progress_callback=None, stop_event=None):
        self.storage = storage

    def sync_all_accounts(self, folders=None, account_ids=None):
        return {account: {"INBOX": 0} for account in account_ids}


@unittest.skipUnless(_HAS_SQLCIPHER, "Background authority requires disposable SQLCipher vaults.")
class BackgroundServicesTests(unittest.TestCase):
    password = "disposable-service-password"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name).resolve()
        self.vaults = []
        self.managers = []
        self.jobs = SyncJobService(auto_scheduler=False, engine_factory=LocalEngine)
        self.outbound = Mock()
        self.archive_advance = Mock()
        self.patches = [
            patch.dict(os.environ),
            patch("ogygia.sync_jobs.sync_jobs", self.jobs),
            patch("ogygia.outbound_service.outbound_service", self.outbound),
            patch("ogygia.archive_transfer.advance_pending", self.archive_advance),
        ]
        for item in self.patches:
            item.start()
        # Use a disposable deployment identity, regardless of the host's setup.
        os.environ.pop("OGYGIA_SERVICE_IDENTITY", None)
        os.environ.pop("OGYGIA_DESKTOP_MODE", None)
        self.vault = self.open_vault(self.directory / "fixture.cbox")
        self.account = self.vault.add_account({"name": "Disposable service account", "imap_host": "imap.example.test",
                                               "imap_user": "fixture@example.test"})
        self.manager = self.new_manager()

    def tearDown(self):
        try:
            for manager in reversed(self.managers):
                manager.stop()
            controls = list(self.jobs._active.values())
            self.jobs.shutdown(stop_workers=True)
            for control in controls:
                control["thread"].join(5)
                self.assertFalse(control["thread"].is_alive())
            for vault in self.vaults:
                vault.stop_search_index()
                vault.close()
            self.temporary.cleanup()
        finally:
            for item in reversed(self.patches):
                item.stop()

    def open_vault(self, path, password=None):
        vault = OgygiaStorage(path)
        vault.open(password or self.password)
        self.vaults.append(vault)
        return vault

    def new_manager(self):
        manager = BackgroundServices()
        manager.configure(self.directory)
        self.managers.append(manager)
        return manager

    def join_jobs(self):
        for control in list(self.jobs._active.values()):
            control["thread"].join(5)
            self.assertFalse(control["thread"].is_alive())

    def test_enrollment_uses_protected_identity_and_cold_start_runs_without_owner(self):
        status = self.manager.enroll(self.vault)
        self.assertTrue(status["enabled"])
        self.assertTrue(status["running"])
        self.assertFalse(status["requires_owner_session"])
        self.assertFalse(self.manager.running, "Enrollment must also work before the coordinator loop starts.")
        service = self.jobs.service_snapshots(self.vault)[0][1]
        self.assertIsNot(service, self.vault)
        self.jobs.configure(self.vault, "disposable-owner", enabled=True, interval_seconds=30)
        data, private = self.manager._identity()
        stored = json.loads(self.manager.identity_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["protection"], "windows-dpapi" if os.name == "nt" else "file-mode-0600")
        encoded_private = base64.b64encode(bytes(private)).decode()
        if os.name == "nt":
            self.assertNotEqual(stored["private_key"], encoded_private)
        envelope = self.vault._keyring.load()["background_service"]
        self.assertNotIn(self.password, json.dumps(stored))
        self.assertNotIn(self.password, json.dumps(envelope))
        self.assertEqual(SealedBox(private).decrypt(base64.b64decode(envelope["sealed_password"])).decode(), self.password)
        self.manager.stop()
        self.assertFalse(service.is_open)
        self.assertEqual(self.jobs.service_snapshots(), [])
        self.vault.close()
        restarted = self.new_manager()
        restarted.start(self.directory)
        self.assertTrue(restarted.running)
        self.assertEqual(self.jobs.owner_snapshots(), [])
        snapshot = self.jobs.service_snapshots()[0]
        self.assertEqual(snapshot[1].list_accounts()[0]["id"], self.account)
        launched = self.jobs.scheduler_tick(time.time() + 60)
        self.assertEqual(len(launched), 1)
        self.join_jobs()
        self.assertEqual(self.jobs.get(snapshot[1], launched[0]["id"])["status"], "completed")
        restarted.tick()
        self.outbound.tick.assert_called_with(snapshot[1])
        reopened = snapshot[1]
        restarted.stop()
        self.assertFalse(reopened.is_open)
        self.assertEqual(self.jobs.service_snapshots(), [])

    def test_explicit_disable_survives_owner_enrollment_and_cold_restart(self):
        self.manager.enroll(self.vault)
        service = self.jobs.service_snapshots()[0][1]
        disabled = self.manager.enroll(self.vault, enabled=False)
        self.assertFalse(disabled["enabled"])
        self.assertFalse(disabled["running"])
        self.assertFalse(service.is_open)
        for refresh in (False, True):
            status = self.manager.enroll(self.vault, refresh=refresh)
            self.assertFalse(status["enabled"])
            self.assertFalse(status["running"])
        self.manager.stop()
        restarted = self.new_manager()
        restarted.start(self.directory)
        self.assertEqual(self.jobs.service_snapshots(), [])
        self.assertFalse(restarted.status(self.vault)["enabled"])
        self.assertTrue(restarted.enroll(self.vault, enabled=True)["running"])

    def _check_disable_during_archive(self, *, reenable):
        self.manager.enroll(self.vault)
        path = self.manager._path(self.vault)
        old = self.manager._vaults[path]
        entered, release, disabled = threading.Event(), threading.Event(), threading.Event()
        statuses = []

        def blocked_archive(vault):
            entered.set()
            if not release.wait(8):
                raise TimeoutError("Disposable archive batch was not released.")

        def disable():
            statuses.append(self.manager.enroll(self.vault, enabled=False))
            disabled.set()

        self.archive_advance.side_effect = blocked_archive
        tick = threading.Thread(target=self.manager.tick)
        revoke = threading.Thread(target=disable)
        with patch.object(old, "start_search_index") as old_index:
            tick.start()
            try:
                self.assertTrue(entered.wait(5))
                revoke.start()
                self.assertTrue(disabled.wait(5), "Disable must not wait on an accepted archive batch.")
                self.assertFalse(statuses[0]["running"])
                self.assertTrue(old.is_open, "The accepted archive batch must retain its storage lease.")
                if reenable:
                    self.assertTrue(self.manager.enroll(self.vault, enabled=True)["running"])
                    replacement = self.manager._vaults[path]
                    self.assertIsNot(replacement, old)
            finally:
                release.set()
                tick.join(8)
                if revoke.ident is not None:
                    revoke.join(8)
            self.assertFalse(tick.is_alive())
            self.assertFalse(revoke.is_alive())
            self.outbound.tick.assert_not_called()
            old_index.assert_not_called()
        self.assertFalse(old.is_open)
        if reenable:
            self.assertIs(self.manager._vaults[path], replacement)
            self.assertTrue(replacement.is_open)
            self.assertTrue(self.jobs.service_active(self.jobs.service_snapshots()[0]))
            with patch.object(replacement, "start_search_index") as replacement_index:
                self.manager.tick()
                self.outbound.tick.assert_called_once_with(replacement)
                replacement_index.assert_called_once_with()
        else:
            self.assertEqual(self.jobs.service_snapshots(), [])

    def test_disable_during_archive_prevents_later_outbound_and_index_dispatch(self):
        self._check_disable_during_archive(reenable=False)

    def test_reenable_during_archive_never_reuses_or_detaches_the_stale_handle(self):
        self._check_disable_during_archive(reenable=True)

    def test_disable_waits_for_outbound_acceptance_without_blocking_another_vault(self):
        self.manager.enroll(self.vault)
        service = self.manager._vaults[self.manager._path(self.vault)]
        other = self.open_vault(self.directory / "other-acceptance.cbox")
        entered, release = threading.Event(), threading.Event()
        disable_started, disabled, other_enabled = threading.Event(), threading.Event(), threading.Event()

        def blocked_outbound(vault):
            entered.set()
            if not release.wait(8):
                raise TimeoutError("Disposable outbound acceptance was not released.")

        def disable():
            disable_started.set()
            self.manager.enroll(self.vault, enabled=False)
            disabled.set()

        def enable_other():
            self.manager.enroll(other)
            other_enabled.set()

        self.outbound.tick.side_effect = blocked_outbound
        tick = threading.Thread(target=self.manager.tick)
        revoke = threading.Thread(target=disable)
        enroll_other = threading.Thread(target=enable_other)
        index_after_disable = []
        with patch.object(service, "start_search_index") as index:
            index.side_effect = lambda: index_after_disable.append(disabled.is_set())
            tick.start()
            try:
                self.assertTrue(entered.wait(5))
                revoke.start()
                self.assertTrue(disable_started.wait(5))
                self.assertFalse(disabled.wait(.1), "Disable cannot overtake accepted worker dispatch.")
                enroll_other.start()
                self.assertTrue(other_enabled.wait(5), "An unrelated vault must not wait on outbound acceptance.")
            finally:
                release.set()
                tick.join(8)
                if revoke.ident is not None:
                    revoke.join(8)
                if enroll_other.ident is not None:
                    enroll_other.join(8)
            self.assertFalse(tick.is_alive())
            self.assertFalse(revoke.is_alive())
            self.assertFalse(enroll_other.is_alive())
            self.assertTrue(disabled.is_set())
            self.assertNotIn(True, index_after_disable)
        self.assertFalse(service.is_open)

    def test_restored_disabled_envelope_with_missing_registry_requires_explicit_enable(self):
        self.manager.enroll(self.vault)
        sidecar = self.vault._keyring.load()
        self.manager.stop()
        # Restore preserves a sealed envelope but disables it and has no local
        # deployment enrollment. Opening the archive must not enroll it anew.
        sidecar["background_service"]["enabled"] = False
        self.vault._keyring.save(sidecar)
        data, _private = self.manager._identity()
        data["vaults"].clear()
        self.manager._save_identity(data)
        before = self.manager.identity_path.read_bytes()
        restarted = self.new_manager()
        restarted.start(self.directory)
        self.assertEqual(self.jobs.service_snapshots(), [])
        status = restarted.enroll(self.vault)
        self.assertFalse(status["enabled"])
        self.assertFalse(status["running"])
        self.assertEqual(restarted.identity_path.read_bytes(), before)
        self.assertFalse(restarted._identity()[0]["vaults"])
        self.assertTrue(restarted.enroll(self.vault, enabled=True)["running"])

    def test_bad_identity_fails_closed_without_replacement_and_owner_can_unlock(self):
        self.manager.enroll(self.vault)
        self.manager.stop()
        self.vault.close()
        valid = json.loads(self.manager.identity_path.read_text(encoding="utf-8"))
        unknown = {**valid, "protection": "unknown-protection"}
        unknown_version = {**valid, "version": 999}
        broken_key = {**valid, "private_key": "not-a-valid-protected-key"}
        broken_registry = {**valid, "vaults": []}
        for name, payload in (("unknown", json.dumps(unknown).encode()),
                              ("unknown_version", json.dumps(unknown_version).encode()),
                              ("corrupt_key", json.dumps(broken_key).encode()),
                              ("corrupt_registry", json.dumps(broken_registry).encode()),
                              ("corrupt_json", b"{incomplete")):
            with self.subTest(identity=name):
                self.manager.identity_path.write_bytes(payload)
                restarted = self.new_manager()
                with patch("ogygia.services.background_services", restarted), \
                        patch.object(server, "_VAULT_DIR", self.directory), \
                        patch.object(server, "_INITIAL_VAULT", None), \
                        patch.dict(server._vault_sessions, {}, clear=True), \
                        patch.dict(server._session_last_seen, {}, clear=True):
                    with TestClient(server.app) as client:
                        self.assertTrue(restarted.running)
                        self.assertEqual(self.jobs.service_snapshots(), [])
                        response = client.post("/api/unlock", json={"vault_path": "fixture.cbox", "password": self.password})
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertFalse(client.get("/api/status?include_sync=false").json()["locked"])
                        self.assertEqual(self.jobs.service_snapshots(), [])
                        self.assertEqual(restarted.identity_path.read_bytes(), payload)
                self.assertFalse(restarted.running)
                self.assertEqual(restarted.identity_path.read_bytes(), payload)

    @unittest.skipUnless(os.name == "nt", "Case aliases are a Windows filesystem property.")
    def test_windows_case_aliases_share_one_service_handle_and_binding(self):
        self.manager.enroll(self.vault)
        path = self.manager._path(self.vault)
        service = self.manager._vaults[path]
        binding = self.manager._bindings[path]
        alias = self.open_vault(Path(str(self.vault.vault_path).upper()))
        self.assertEqual(self.manager._path(alias), path)
        self.assertTrue(self.manager.enroll(alias)["running"])
        self.assertEqual(len(self.manager._vaults), 1)
        self.assertIs(self.manager._vaults[path], service)
        self.assertEqual(self.manager._bindings[path], binding)
        self.assertEqual(list(self.manager._identity()[0]["vaults"]), [path])
        self.assertEqual(len(self.jobs.service_snapshots()), 1)

    def test_rekey_reseals_service_password_and_refresh_survives_cold_restart(self):
        self.manager.enroll(self.vault)
        before = self.vault._keyring.load()["background_service"]
        _data, private = self.manager._identity()
        old_snapshot = self.jobs.service_snapshots()[0]
        old_service = old_snapshot[1]
        self.jobs.configure(self.vault, "disposable-owner", enabled=True, interval_seconds=30)
        self.assertTrue(self.jobs.service_active(old_snapshot))
        replacement = "disposable-new-service-password"
        self.vault.change_password(self.password, replacement)
        resealed = self.vault._keyring.load()["background_service"]
        self.assertNotEqual(resealed["sealed_password"], before["sealed_password"])
        self.assertEqual(resealed["binding"], before["binding"])
        self.assertFalse(self.jobs.service_active(old_snapshot), "Resealing must revoke the stale handle before refresh.")
        self.assertEqual(self.jobs.service_snapshots(), [])
        self.assertEqual(self.jobs.scheduler_tick(time.time() + 60), [])
        self.assertEqual(SealedBox(private).decrypt(base64.b64decode(resealed["sealed_password"])).decode(), replacement)
        self.assertTrue(self.manager.enroll(self.vault, refresh=True)["running"])
        self.assertFalse(old_service.is_open)
        self.assertIsNot(self.jobs.service_snapshots()[0][1], old_service)
        self.manager.stop()
        self.vault.close()
        restarted = self.new_manager()
        restarted.start(self.directory)
        self.assertEqual(self.jobs.owner_snapshots(), [])
        snapshots = self.jobs.service_snapshots()
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0][1].list_accounts()[0]["id"], self.account)
        self.assertEqual(snapshots[0][1]._password, replacement)

    def test_tick_reopens_rekeyed_service_when_http_refresh_is_missing(self):
        self.manager.enroll(self.vault)
        old_snapshot = self.jobs.service_snapshots()[0]
        self.jobs.configure(self.vault, "disposable-owner", enabled=True, interval_seconds=30)
        replacement = "disposable-missing-refresh-password"
        self.vault.change_password(self.password, replacement)
        self.assertFalse(self.jobs.service_active(old_snapshot))
        self.assertEqual(self.jobs.scheduler_tick(time.time() + 60), [])
        # The password endpoint has already persisted the new envelope, but its
        # final in-process refresh was lost. The coordinator must recover it.
        self.manager._retry_at = 0
        with patch.object(self.manager, "_attach", wraps=self.manager._attach) as attach:
            self.manager.tick()
        self.assertEqual(attach.call_count, 1)
        self.assertFalse(old_snapshot[1].is_open)
        snapshots = self.jobs.service_snapshots()
        self.assertEqual(len(snapshots), 1)
        service = snapshots[0][1]
        self.assertIsNot(service, old_snapshot[1])
        self.assertEqual(service._password, replacement)
        self.assertEqual(service.list_accounts()[0]["id"], self.account)
        self.assertEqual(self.jobs.owner_snapshots(), [])
        self.manager.tick()
        self.archive_advance.assert_called_with(service)
        self.outbound.tick.assert_called_with(service)
        launched = self.jobs.scheduler_tick(time.time() + 60)
        self.assertEqual(len(launched), 1)
        self.join_jobs()
        self.assertEqual(self.jobs.get(service, launched[0]["id"])["status"], "completed")

    def test_explicit_disable_does_not_require_readable_deployment_identity(self):
        self.manager.enroll(self.vault)
        snapshot = self.jobs.service_snapshots()[0]
        corrupt = b"{unreadable-deployment-identity"
        self.manager.identity_path.write_bytes(corrupt)
        with patch.object(self.manager, "_identity", side_effect=AssertionError("Revocation must not load the deployment key.")):
            status = self.manager.enroll(self.vault, enabled=False)
        self.assertFalse(status["enabled"])
        self.assertFalse(status["running"])
        self.assertFalse(snapshot[1].is_open)
        self.assertFalse(self.jobs.service_active(snapshot))
        self.assertEqual(self.jobs.service_snapshots(), [])
        self.assertFalse(self.vault._keyring.load()["background_service"]["enabled"])
        self.assertEqual(self.manager.identity_path.read_bytes(), corrupt)

    def test_missing_vault_retries_are_bounded_rotated_and_follow_healthy_work(self):
        self.manager.enroll(self.vault)
        healthy = self.jobs.service_snapshots()[0][1]
        missing = [self.open_vault(self.directory / (name + ".cbox")) for name in ("busy-a", "busy-b")]
        for vault in missing:
            self.manager.enroll(vault)
            self.manager._detach(self.manager._path(vault))
        missing_paths = {self.manager._path(vault) for vault in missing}
        healthy_path = self.manager._path(healthy)
        events = []
        self.archive_advance.side_effect = lambda vault: events.append(("archive", self.manager._path(vault)))
        self.outbound.tick.side_effect = lambda vault: events.append(("outbound", self.manager._path(vault)))
        attach = self.manager._attach

        def record_open(path, private, binding):
            events.append(("open", path))
            return attach(path, private, binding)

        self.manager._retry_at = 0
        # Both unavailable vaults hit the real lifecycle exclusion. A failed
        # decrypt/open retry must leave the healthy archive/outbound dispatch
        # intact and rotate to the other pending vault on the next interval.
        with vault_runtime.maintenance(missing[0]), vault_runtime.maintenance(missing[1]), \
                patch.object(self.manager, "_attach", side_effect=record_open) as attempts, \
                patch("ogygia.services.time.monotonic", return_value=100.0) as monotonic:
            self.manager.tick()
            self.assertEqual(attempts.call_count, 1)
            self.assertEqual([kind for kind, _path in events], ["archive", "outbound", "open"])
            self.assertEqual(events[:2], [("archive", healthy_path), ("outbound", healthy_path)])
            self.assertIn(events[-1][1], missing_paths)
            first_path = events[-1][1]
            events.clear()
            self.manager.tick()
            self.assertEqual(attempts.call_count, 1, "Retry interval must throttle costly open attempts.")
            self.assertEqual(events, [("archive", healthy_path), ("outbound", healthy_path)])
            events.clear()
            monotonic.return_value = 105.0
            self.manager.tick()
            self.assertEqual(attempts.call_count, 2, "Each eligible tick may attempt only one missing vault.")
            self.assertEqual([kind for kind, _path in events], ["archive", "outbound", "open"])
            self.assertEqual(events[:2], [("archive", healthy_path), ("outbound", healthy_path)])
            self.assertIn(events[-1][1], missing_paths - {first_path})
        self.assertEqual([snapshot[1] for snapshot in self.jobs.service_snapshots()], [healthy])
        self.assertTrue(healthy.is_open)


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires real SQLCipher")
class LocalBackgroundServicesTests(unittest.TestCase):
    password = BackgroundServicesTests.password
    open_vault = BackgroundServicesTests.open_vault
    new_manager = BackgroundServicesTests.new_manager
    join_jobs = BackgroundServicesTests.join_jobs
    tearDown = BackgroundServicesTests.tearDown
    _check_disable_during_archive = BackgroundServicesTests._check_disable_during_archive
    test_disable_during_archive_prevents_later_outbound_and_index_dispatch = BackgroundServicesTests.test_disable_during_archive_prevents_later_outbound_and_index_dispatch
    test_reenable_during_archive_never_reuses_or_detaches_the_stale_handle = BackgroundServicesTests.test_reenable_during_archive_never_reuses_or_detaches_the_stale_handle
    test_disable_waits_for_outbound_acceptance_without_blocking_another_vault = BackgroundServicesTests.test_disable_waits_for_outbound_acceptance_without_blocking_another_vault

    def setUp(self):
        BackgroundServicesTests.setUp(self)
        self.server_manager = self.manager
        os.environ["OGYGIA_DESKTOP_MODE"] = "1"
        self.manager = self.new_manager()

    def test_default_local_unlock_is_process_only_and_logout_does_not_revoke(self):
        status = self.manager.enroll(self.vault)
        self.assertEqual(status, {"mode": "local", "enabled": False, "running": True,
                                  "authentication": "process-memory", "requires_owner_session": False})
        self.assertFalse(self.manager.identity_path.exists())
        self.assertNotIn("local_background_service", self.vault._keyring.load())
        self.assertNotIn("background_service", self.vault._keyring.load())
        self.jobs.register_owner(self.vault, "owner", expires_at=time.time()+60)
        self.jobs.configure(self.vault, "owner", enabled=True, interval_seconds=30)
        self.jobs.unregister_owner("owner")
        self.vault.close()
        self.assertEqual(self.jobs.owner_snapshots(), [])
        service = self.jobs.service_snapshots()[0][1]
        self.assertTrue(service.is_open)
        self.manager.tick()
        self.outbound.tick.assert_called_with(service)
        self.assertEqual(len(self.jobs.scheduler_tick(time.time()+60)), 1)
        self.join_jobs()
        self.manager.stop()
        restarted = self.new_manager()
        restarted.start(self.directory)
        self.assertEqual(self.jobs.service_snapshots(), [])
        self.assertFalse(restarted.identity_path.exists())

    def test_server_enrollment_never_implies_local_consent_and_local_disable_preserves_server(self):
        self.server_manager.enroll(self.vault)
        original = self.vault._keyring.load()["background_service"]
        self.server_manager.stop()
        self.manager.start(self.directory)
        self.assertEqual(self.jobs.service_snapshots(), [])
        self.assertFalse(self.manager.status(self.vault)["enabled"])
        self.manager.enroll(self.vault)
        self.assertEqual(self.manager.status(self.vault)["authentication"], "process-memory")
        self.manager.enroll(self.vault, enabled=True)
        sidecar = self.vault._keyring.load()
        self.assertEqual(sidecar["background_service"], original)
        self.assertNotEqual(sidecar["local_background_service"]["binding"], original["binding"])
        disabled = self.manager.enroll(self.vault, enabled=False)
        self.assertFalse(disabled["running"])
        self.assertEqual(self.vault._keyring.load()["background_service"], original)
        self.assertNotIn("sealed_password", self.vault._keyring.load()["local_background_service"])
        self.assertFalse(self.manager.enroll(self.vault)["enabled"])
        self.assertEqual(self.manager.status(self.vault)["authentication"], "process-memory")
        self.manager.stop()
        self.server_manager.start(self.directory)
        self.assertTrue(self.server_manager.status(self.vault)["running"])

    def test_explicit_local_enable_survives_restart_and_rekey_reseals_both_modes(self):
        self.server_manager.enroll(self.vault)
        self.server_manager.stop()
        status = self.manager.enroll(self.vault, enabled=True)
        self.assertEqual(status["authentication"], "deployment-key")
        snapshot = self.jobs.service_snapshots()[0]
        old = self.vault._keyring.load()
        replacement = "local-and-server-rekey-password"
        self.vault.change_password(self.password, replacement)
        self.assertFalse(self.jobs.service_active(snapshot))
        new = self.vault._keyring.load()
        for name in ("background_service", "local_background_service"):
            self.assertNotEqual(old[name]["sealed_password"], new[name]["sealed_password"])
        self.manager.enroll(self.vault, refresh=True)
        self.manager.stop()
        self.vault.close()
        restarted = self.new_manager()
        restarted.start(self.directory)
        self.assertEqual(len(self.jobs.service_snapshots()), 1)
        self.assertEqual(self.jobs.service_snapshots()[0][1]._password, replacement)
        restarted.stop()
        self.server_manager.start(self.directory)
        self.assertEqual(self.jobs.service_snapshots()[0][1]._password, replacement)

    def test_process_only_rekey_invalidates_stale_handle_without_creating_identity(self):
        self.manager.enroll(self.vault)
        snapshot = self.jobs.service_snapshots()[0]
        self.vault.change_password(self.password, "process-only-rekey-password")
        self.assertFalse(self.jobs.service_active(snapshot))
        self.manager.enroll(self.vault, refresh=True)
        self.assertTrue(self.jobs.service_snapshots())
        self.assertFalse(snapshot[1].is_open)
        self.assertFalse(self.manager.identity_path.exists())
        self.assertNotIn("local_background_service", self.vault._keyring.load())

    def test_local_consent_cannot_be_reused_without_its_deployment_path_binding(self):
        self.manager.enroll(self.vault, enabled=True)
        self.manager.stop()
        data, _private = self.manager._identity()
        data["local_vaults"].clear()
        self.manager._save_identity(data)
        before = self.manager.identity_path.read_bytes()
        restarted = self.new_manager()
        restarted.start(self.directory)
        self.assertEqual(self.jobs.service_snapshots(), [])
        status = restarted.enroll(self.vault)
        self.assertFalse(status["enabled"])
        self.assertEqual(status["authentication"], "process-memory")
        self.assertEqual(restarted.identity_path.read_bytes(), before)
        self.assertTrue(restarted.enroll(self.vault, enabled=True)["enabled"])

    def test_restored_vault_requires_explicit_local_activation(self):
        sidecar = self.vault._keyring._ensure_sidecar()
        sidecar["restored_keys_disabled"] = True
        sidecar["background_service"] = {"enabled": False}
        self.vault._keyring.save(sidecar)
        self.assertFalse(self.manager.enroll(self.vault)["running"])
        self.assertFalse(self.manager.identity_path.exists())
        self.manager.enroll(self.vault, enabled=False)
        self.assertFalse(self.manager.enroll(self.vault)["running"], "Disabling a restored vault is not activation")
        self.assertTrue(self.manager.enroll(self.vault, enabled=True)["running"])


if __name__ == "__main__":
    unittest.main()
