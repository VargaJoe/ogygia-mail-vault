from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ogygia.storage import InvalidPasswordError, VaultKeyring


class KeyringConcurrencyTests(unittest.TestCase):
    """Independent handles must serialize complete sidecar mutations."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "temporary.cbox"
        self.first = VaultKeyring(self.path)
        self.second = VaultKeyring(self.path)
        self.key_id, self.raw_key = self.first.add_key_slot(
            "temporary-password", "Original", "read", "",
        )

    def tearDown(self):
        self.temporary.cleanup()

    def interleave_after_load(self, first_operation, second_operation):
        loaded = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        second_finished = threading.Event()
        original_load = VaultKeyring.load
        errors = []

        def held_load(keyring):
            data = original_load(keyring)
            if threading.current_thread().name == "held-keyring-mutation":
                loaded.set()
                if not release.wait(4):
                    raise TimeoutError("The sidecar mutation was not released.")
            return data

        def run(operation, started=None, finished=None):
            if started:
                started.set()
            try:
                operation()
            except BaseException as exc:
                errors.append(exc)
            finally:
                if finished:
                    finished.set()

        with patch.object(VaultKeyring, "load", held_load):
            held = threading.Thread(target=run, args=(first_operation,), name="held-keyring-mutation")
            concurrent = threading.Thread(
                target=run, args=(second_operation, second_started, second_finished),
            )
            held.start()
            try:
                self.assertTrue(loaded.wait(2), "The first mutation never read its snapshot.")
                concurrent.start()
                self.assertTrue(second_started.wait(2))
                self.assertFalse(
                    second_finished.wait(0.15),
                    "A second handle changed the sidecar before the first mutation completed.",
                )
            finally:
                release.set()
                held.join(3)
                if concurrent.ident is not None:
                    concurrent.join(3)
            self.assertFalse(held.is_alive())
            self.assertFalse(concurrent.is_alive())
            self.assertEqual(errors, [])

    def test_create_cannot_restore_a_concurrently_revoked_key(self):
        self.interleave_after_load(
            lambda: self.first.add_key_slot("temporary-password", "Parallel", "read", ""),
            lambda: self.second.revoke_key_slot(self.key_id),
        )
        slots = self.second.list_key_slots()
        self.assertEqual(len(slots), 2)
        self.assertTrue(next(slot for slot in slots if slot["id"] == self.key_id)["revoked"])
        with self.assertRaises(InvalidPasswordError):
            self.second.unseal_password_with_private_key(self.raw_key)

    def test_create_cannot_restore_a_concurrently_deleted_key(self):
        self.interleave_after_load(
            lambda: self.first.add_key_slot("temporary-password", "Parallel", "read", ""),
            lambda: self.second.delete_key_slot(self.key_id),
        )
        slots = self.second.list_key_slots()
        self.assertEqual([slot["name"] for slot in slots], ["Parallel"])
        with self.assertRaises(InvalidPasswordError):
            self.second.unseal_password_with_private_key(self.raw_key)

    def test_reseal_cannot_restore_a_concurrently_revoked_key(self):
        _, surviving_key = self.first.add_key_slot("temporary-password", "Surviving", "read", "")
        self.interleave_after_load(
            lambda: self.first.re_seal_all_slots("replacement-temporary-password"),
            lambda: self.second.revoke_key_slot(self.key_id),
        )
        with self.assertRaises(InvalidPasswordError):
            self.second.unseal_password_with_private_key(self.raw_key)
        password, _ = self.second.unseal_password_with_private_key(surviving_key)
        self.assertEqual(password, "replacement-temporary-password")

    def test_parallel_creates_preserve_unique_slots_and_complete_sidecar_writes(self):
        barrier = threading.Barrier(8)

        def create(index):
            keyring = VaultKeyring(self.path)
            barrier.wait(timeout=3)
            return keyring.add_key_slot("temporary-password", f"Parallel {index}", "read", "")

        with ThreadPoolExecutor(max_workers=8) as workers:
            created = list(workers.map(create, range(8)))
        slots = self.first.list_key_slots()
        self.assertEqual(len(slots), 9)
        self.assertEqual(len({slot_id for slot_id, _ in created}), 8)
        for slot_id, raw_key in created:
            password, metadata = self.second.unseal_password_with_private_key(raw_key)
            self.assertEqual(metadata["id"], slot_id)
            self.assertEqual(password, "temporary-password")
        self.assertFalse(self.first.sidecar_path.with_suffix(".tmp").exists())


if __name__ == "__main__":
    unittest.main()
