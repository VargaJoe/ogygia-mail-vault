"""Deterministic ordering checks complement real SMTP/socket acceptance."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from unittest.mock import Mock, patch

from ogygia.capture_service import CaptureHandler, CaptureService


class CaptureReconcileOrderingTests(unittest.TestCase):
    def fixture(self):
        manager = CaptureService()
        entered, release = threading.Event(), threading.Event()
        vault = Mock(vault_path=Path(".build/disposable-ordering.cbox"))
        vault.capture_list.return_value = [{"id": 1}]
        current = {"id": 1, "enabled": True, "revision": 1,
                   "host": "127.0.0.1", "port": 1025}
        first = True

        def config(*args, **kwargs):
            nonlocal first
            snapshot = dict(current)
            if first:
                first = False
                entered.set()
                if not release.wait(5):
                    raise AssertionError("Ordering fixture was not released")
            return snapshot

        vault.capture_get.side_effect = config
        services = Mock()
        services.capture_registrations.return_value = [(vault, lambda op: op(vault))]
        controllers = []

        def start(endpoint, routes, transport):
            controller = Mock()
            controllers.append(controller)
            manager._listeners[endpoint] = {"handler": CaptureHandler(routes),
                                            "transport": transport, "controller": controller}

        return manager, services, vault, current, entered, release, start, controllers

    def test_older_snapshot_cannot_replace_newer_reconciliation(self):
        manager, services, vault, current, entered, release, start, controllers = self.fixture()
        second_started = threading.Event()
        def second():
            second_started.set()
            manager.tick(services)
        with patch.object(manager, "_start", side_effect=start), ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(manager.tick, services)
            try:
                self.assertTrue(entered.wait(3))
                current["revision"] = 2
                two = pool.submit(second)
                self.assertTrue(second_started.wait(3))
                with self.assertRaises(TimeoutError):
                    two.result(.1)
            finally:
                release.set()
            one.result(3)
            two.result(3)
        entry = manager._listeners[manager.endpoint(current)]
        self.assertEqual(entry["handler"].routes[0].config["revision"], 2)
        self.assertEqual(len(controllers), 1)
        controllers[0].stop.assert_not_called()
        manager.shutdown()

    def test_shutdown_cannot_be_overtaken_by_previously_collected_snapshot(self):
        manager, services, vault, current, entered, release, start, controllers = self.fixture()
        shutting_down = threading.Event()
        def shutdown():
            shutting_down.set()
            manager.shutdown()
        with patch.object(manager, "_start", side_effect=start), ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(manager.tick, services)
            try:
                self.assertTrue(entered.wait(3))
                stop = pool.submit(shutdown)
                self.assertTrue(shutting_down.wait(3))
                with self.assertRaises(TimeoutError):
                    stop.result(.1)
            finally:
                release.set()
            one.result(3)
            stop.result(3)
        self.assertEqual(manager._listeners, {})
        controllers[0].stop.assert_called_once()
