"""Disposable encrypted vault and in-process IMAP peer. No external traffic."""
from __future__ import annotations

import imaplib
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ogygia.imap_idle import idle_configuration
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.sync_jobs import SyncJobService
from ogygia.vault_runtime import vault_runtime
from ogygia.workspace_api import SyncJob


class Peer(threading.Thread):
    """Run the real imaplib parser on the other end of a socket pair."""

    def __init__(self, sock, supported, acknowledge):
        super().__init__(daemon=True)
        self.sock = sock
        self.supported = supported
        self.acknowledge = acknowledge
        self.commands = []

    def run(self):
        try:
            with self.sock, self.sock.makefile("rb") as stream:
                self.sock.sendall(b"* OK fixture ready\r\n")
                for line in stream:
                    if line == b"DONE\r\n":
                        self.commands.append(b"DONE")
                        return
                    tag, command, *_ = line.split()
                    self.commands.append(command)
                    if command == b"CAPABILITY":
                        idle = b" IDLE" if self.supported and b"LOGIN" in self.commands else b""
                        self.sock.sendall(b"* CAPABILITY IMAP4rev1" + idle + b"\r\n")
                    elif command == b"EXAMINE":
                        self.sock.sendall(b"* 1 EXISTS\r\n")
                    elif command == b"IDLE":
                        if self.acknowledge:
                            self.sock.sendall(b"* 2 EXISTS\r\n+ idling\r\n")
                        continue
                    elif command != b"LOGIN":
                        return
                    self.sock.sendall(tag + b" OK completed\r\n")
        except OSError:
            pass  # The client may interrupt any blocked read during shutdown.


def eventually(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("Expected background state was not reached")
        time.sleep(0.01)


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires disposable SQLCipher storage.")
class IdleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.vault = OgygiaStorage(Path(directory.name) / "idle.cbox")
        self.vault.open("disposable-idle-fixture")
        self.addCleanup(self.vault.close)
        self.addCleanup(self.vault.stop_search_index)
        self.account = self.vault.add_account({
            "name": "Fixture", "imap_host": "imap.example.test", "imap_user": "fixture@example.test",
            "imap_pass": "fixture", "use_ssl": False, "idle_enabled": True, "sync_mark_read": True,
        })
        self.supported = self.authorized = self.acknowledge = True
        self.peers = []
        self.launches = []
        self.release = threading.Event()
        self.release.set()
        self.addCleanup(self.close_peers)
        local = patch.object(imaplib.IMAP4, "_create_socket", side_effect=self.connect)
        local.start()
        self.addCleanup(local.stop)
        launches, release = self.launches, self.release

        class FixtureEngine:
            def __init__(self, *args, **kwargs):
                pass

            def sync_all_accounts(self, *, folders, account_ids):
                launches.append((folders, account_ids, self._allow_remote_write))
                release.wait(5)
                self._authority_check()
                return {}

        self.jobs = SyncJobService(auto_scheduler=False, engine_factory=FixtureEngine)
        self.addCleanup(self.jobs.shutdown, stop_workers=True, wait=True)
        self.addCleanup(self.release.set)

    def connect(self, timeout=None):
        client, server = socket.socketpair()
        client.settimeout(timeout)
        peer = Peer(server, self.supported, self.acknowledge)
        self.peers.append(peer)
        peer.start()
        return client

    def close_peers(self):
        for peer in self.peers:
            peer.join(2)
            self.assertFalse(peer.is_alive())
        self.assertNotIn(id(self.vault), vault_runtime._leases)

    def start_listener(self, state="listening"):
        self.jobs.register_service(self.vault, validator=lambda: self.authorized)
        self.jobs.scheduler_tick()
        eventually(lambda: self.jobs.idle_status(self.vault) == {str(self.account): state})
        return next(iter(self.jobs._idle.values()))[self.account]

    def test_owner_never_starts_listener_and_disabled_accounts_are_excluded(self):
        self.jobs.register_owner(self.vault, "owner")
        self.jobs.scheduler_tick()
        self.assertEqual(self.jobs.idle_status(self.vault), {})
        self.assertIsNone(idle_configuration({"source_kind": "smtp_capture", "idle_enabled": True}))
        self.assertIsNone(idle_configuration({"enabled": True}))
        self.vault.update_account(self.account, {"enabled": False})
        self.jobs.register_service(self.vault)
        self.jobs.scheduler_tick()
        self.assertEqual(self.jobs.idle_status(self.vault), {})
        self.assertFalse(self.peers)

    def test_automatic_service_runs_without_interactive_owner(self):
        self.jobs._auto_scheduler = True
        self.jobs.register_service(self.vault)
        eventually(lambda: self.launches and not self.jobs._active)
        self.jobs.shutdown(stop_workers=True, wait=True)
        self.assertEqual(self.launches, [(["INBOX"], {self.account}, False)])
        self.assertFalse(self.jobs._scheduler_thread.is_alive())
        self.assertFalse(self.jobs._retiring_idle)

    def test_catch_up_and_burst_during_sync_launch_read_only_jobs(self):
        self.release.clear()
        watcher = self.start_listener()
        self.assertEqual(self.peers[0].commands[-2:], [b"EXAMINE", b"IDLE"])
        self.assertNotIn(id(self.vault), vault_runtime._leases)
        self.assertEqual(len(self.vault._connections), 1)
        self.jobs.scheduler_tick()
        eventually(lambda: len(self.launches) == 1)
        self.peers[0].sock.sendall(b"* 3 EXISTS\r\n* 4 EXISTS\r\n* 5 EXISTS\r\n")
        eventually(watcher.pending.is_set)
        self.assertEqual(self.jobs.scheduler_tick(), [])
        self.release.set()
        eventually(lambda: not self.jobs._active)
        watcher.next_dispatch = 0
        self.jobs.scheduler_tick()
        eventually(lambda: len(self.launches) == 2 and not self.jobs._active)
        self.assertEqual(self.launches, [(["INBOX"], {self.account}, False)] * 2)
        self.assertEqual(self.jobs.scheduler_tick(), [])
        jobs = self.jobs.list_jobs(self.vault)
        self.assertEqual([SyncJob.model_validate(job).initiator.type for job in jobs], ["idle"] * 2)
        self.assertTrue(all(job["status"] == "completed" for job in jobs))

    def test_no_idle_capability_does_not_poll_or_launch(self):
        self.supported = False
        listener = self.start_listener("unsupported")
        listener.join(2)
        self.assertFalse(listener.is_alive())
        self.assertNotIn(b"IDLE", self.peers[0].commands)
        self.assertEqual(self.jobs.scheduler_tick(), [])
        self.assertEqual(len(self.peers), 1)

    def test_unregister_interrupts_pending_continuation_without_launch(self):
        self.acknowledge = False
        listener = self.start_listener("connecting")
        eventually(lambda: self.peers and b"IDLE" in self.peers[0].commands)
        self.jobs.unregister_service(self.vault)
        listener.join(2)
        self.assertFalse(listener.is_alive())
        self.assertFalse(listener.pending.is_set())
        self.assertFalse(self.launches)

    def test_validation_exception_retires_listener_and_allows_recovery(self):
        listener = self.start_listener()
        with patch.object(self, "authorized") as validation:
            validation.__bool__.side_effect = OSError("fixture validation failure")
            self.assertEqual(self.jobs.scheduler_tick(), [])
            listener.join(2)
            self.assertFalse(listener.is_alive())
            self.assertFalse(self.launches)
        self.jobs.scheduler_tick()
        eventually(lambda: len(self.peers) == 2 and
                   self.jobs.idle_status(self.vault) == {str(self.account): "listening"})

    def test_worker_launch_failure_releases_vault_and_preserves_pending(self):
        listener = self.start_listener()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("worker unavailable")):
            self.assertEqual(self.jobs.scheduler_tick(), [])
        self.assertFalse(self.jobs._active)
        self.assertTrue(listener.pending.is_set())
        self.assertEqual(self.jobs.list_jobs(self.vault)[0]["status"], "interrupted")
        self.jobs.scheduler_tick()
        eventually(lambda: self.launches and not self.jobs._active)

    def test_repeated_manual_retries_keep_idle_scan_read_only(self):
        self.start_listener()
        job, = self.jobs.scheduler_tick()
        eventually(lambda: self.launches and not self.jobs._active)
        for _ in range(2):
            job = self.jobs.retry(self.vault, job["id"], "owner", allow_remote_write=True, run_async=False)
            self.assertEqual(job["status"], "completed")
        self.assertEqual(self.launches, [(["INBOX"], {self.account}, False)] * 3)

    def test_stop_during_worker_close_preserves_completed_status(self):
        self.start_listener()
        closing = threading.Event()
        release = threading.Event()

        class ClosingEngine(self.jobs._engine_factory):
            def __init__(self, worker, **kwargs):
                super().__init__(worker, **kwargs)
                close = worker.close

                def delayed_close():
                    closing.set()
                    release.wait(5)
                    close()

                worker.close = delayed_close

        self.jobs._engine_factory = ClosingEngine
        job, = self.jobs.scheduler_tick()
        try:
            self.assertTrue(closing.wait(5))
            self.assertEqual(self.jobs.stop(self.vault, job["id"])["status"], "completed")
        finally:
            release.set()
        eventually(lambda: not self.jobs._active)
        self.assertEqual(self.jobs.get(self.vault, job["id"])["status"], "completed")

    def test_timeout_after_stop_does_not_restart_the_scan(self):
        listener = self.start_listener()
        entered = threading.Event()

        def timeout(**kwargs):
            entered.set()
            self.release.wait(5)
            raise TimeoutError("fixture timeout")

        with patch.object(self.jobs._engine_factory, "sync_all_accounts", side_effect=timeout):
            job, = self.jobs.scheduler_tick()
            eventually(lambda: not self.jobs._active)
            self.assertEqual(self.jobs.get(self.vault, job["id"])["status"], "failed")
            self.assertTrue(listener.pending.is_set())
            listener.next_dispatch = 0
            entered.clear()
            self.release.clear()
            job, = self.jobs.scheduler_tick()
            self.assertTrue(entered.wait(5))
            self.jobs.stop(self.vault, job["id"])
            self.release.set()
            eventually(lambda: not self.jobs._active)
        self.assertEqual(self.jobs.get(self.vault, job["id"])["status"], "cancelled")
        self.assertFalse(listener.pending.is_set())

    def test_only_transiently_failed_account_is_requeued_with_backoff(self):
        other = self.vault.add_account({
            "name": "Second", "imap_host": "imap.example.test", "imap_user": "other@example.test",
            "imap_pass": "fixture", "use_ssl": False, "idle_enabled": True,
        })
        first = self.account

        class MixedResults:
            def __init__(self, vault, progress_callback, **kwargs):
                self.progress = progress_callback

            def sync_all_accounts(self, *, folders, account_ids):
                for account in account_ids:
                    self.progress({"phase": "account_error", "account_id": account, "retryable": account == first})
                return {}

        self.jobs.register_service(self.vault)
        self.jobs.scheduler_tick()
        listeners = next(iter(self.jobs._idle.values()))
        eventually(lambda: all(watcher.pending.is_set() for watcher in listeners.values()))
        with patch.object(self.jobs, "_engine_factory", MixedResults):
            for delay in (5, 10):
                started = time.monotonic()
                job, = self.jobs.scheduler_tick()
                eventually(lambda: not self.jobs._active)
                self.assertEqual(self.jobs.get(self.vault, job["id"])["status"], "failed")
                self.assertTrue(listeners[first].pending.is_set())
                self.assertFalse(listeners[other].pending.is_set())
                self.assertGreaterEqual(listeners[first].next_dispatch, started + delay)
                self.assertEqual(self.jobs.scheduler_tick(), [])
                listeners[first].next_dispatch = 0
        self.jobs.scheduler_tick()
        eventually(lambda: self.launches and not self.jobs._active)
        self.assertEqual(self.launches, [(["INBOX"], {first}, False)])
        self.assertFalse(listeners[first].pending.is_set())

    def test_idle_revocation_during_job_preparation_prevents_worker_acceptance(self):
        self.start_listener()
        original = self.jobs._audit

        def revoke(vault, kind, job):
            original(vault, kind, job)
            if kind == "sync_started":
                vault.update_account(self.account, {"idle_enabled": False})

        with patch.object(self.jobs, "_audit", side_effect=revoke):
            self.assertEqual(self.jobs.scheduler_tick(), [])
        self.assertEqual(self.jobs.list_jobs(self.vault)[0]["status"], "cancelled")
        self.assertFalse(self.launches)

    def test_idle_revocation_during_sync_stops_worker(self):
        self.release.clear()
        self.start_listener()
        self.jobs.scheduler_tick()
        eventually(lambda: len(self.launches) == 1)
        self.vault.update_account(self.account, {"idle_enabled": False})
        self.release.set()
        eventually(lambda: not self.jobs._active)
        self.assertEqual(self.jobs.list_jobs(self.vault)[0]["status"], "cancelled")

    def test_change_disable_and_unregister_interrupt_blocked_socket(self):
        listener = self.start_listener()
        self.vault.update_account(self.account, {"imap_pass": "replacement-fixture"})
        self.jobs.scheduler_tick()
        listener.join(2)
        self.assertFalse(listener.is_alive())
        eventually(lambda: len(self.peers) == 2 and self.jobs.idle_status(self.vault) == {str(self.account): "listening"})
        self.vault.update_account(self.account, {"idle_enabled": False})
        self.assertEqual(self.jobs.scheduler_tick(), [])
        self.assertEqual(self.jobs.idle_status(self.vault), {})
        self.vault.update_account(self.account, {"idle_enabled": True})
        listener = self.start_listener()
        self.jobs.unregister_service(self.vault)
        listener.join(2)
        self.assertFalse(listener.is_alive())
        self.assertEqual(self.jobs.scheduler_tick(), [])
        self.assertFalse(self.launches)

    def test_revoke_and_maintenance_interrupt_without_owner_access(self):
        for guard in (self.jobs.maintenance, self.jobs.provider_maintenance):
            listener = self.start_listener()
            with guard(self.vault):
                self.assertEqual(self.jobs.scheduler_tick(), [])
                listener.join(2)
                self.assertFalse(listener.is_alive())
        listener = self.start_listener()
        self.authorized = False
        self.assertEqual(self.jobs.scheduler_tick(), [])
        listener.join(2)
        self.assertFalse(listener.is_alive())
        self.assertFalse(self.launches)

    def test_reconnect_after_bye_and_shutdown_while_listening(self):
        with patch("ogygia.imap_idle._RETRY_SECONDS", 0.1):
            listener = self.start_listener()
            listener.pending.clear()
            self.peers[0].sock.sendall(b"* BYE disconnect fixture\r\n")
            eventually(lambda: listener.state == "retrying")
            eventually(lambda: len(self.peers) == 2 and listener.pending.is_set())
            self.assertEqual(listener.state, "listening")
            self.jobs.shutdown(wait=True)
            self.assertFalse(listener.is_alive())
            self.assertEqual(self.jobs.idle_status(self.vault), {})

    def test_closed_vault_stops_reconnect_backoff(self):
        listener = self.start_listener()
        self.peers[0].sock.sendall(b"* BYE fixture closing\r\n")
        eventually(lambda: listener.state == "retrying")
        self.vault.close()
        self.assertEqual(self.jobs.scheduler_tick(), [])
        listener.join(2)
        self.assertFalse(listener.is_alive())
        self.assertFalse(self.launches)

    def test_renewal_ends_idle_and_reauthenticates(self):
        with patch("ogygia.imap_idle._RENEW_SECONDS", 0.25):
            self.start_listener()
            eventually(lambda: len(self.peers) >= 2 and b"LOGIN" in self.peers[1].commands)
            self.assertIn(b"DONE", self.peers[0].commands)
