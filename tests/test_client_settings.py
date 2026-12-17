from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ogygia.client_settings import (
    ClientProfileStore,
    ClientSettingsError,
    DesktopClientApi,
    default_client_profile_path,
    _protect_secret,
    _unprotect_secret,
)


class ClientProfileStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temporary_directory.name) / "ogygia-client.json"
        self.store = ClientProfileStore(self.config_path)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_non_secret_profile_is_saved_without_password(self) -> None:
        saved = self.store.save(
            {
                "server_url": "https://ogygia.example.test/",
                "vault_name": "mail",
                "dns_server": "192.0.2.53",
                "trust_password": False,
                "password": "must-not-be-written",
            }
        )

        raw = self.config_path.read_text(encoding="utf-8")
        payload = json.loads(raw)
        self.assertEqual(saved["server_url"], "https://ogygia.example.test")
        self.assertFalse(saved["trusted"])
        self.assertNotIn("must-not-be-written", raw)
        self.assertNotIn("protected_password", payload["remote_profile"])
        self.assertEqual(self.store.load()["dns_server"], "192.0.2.53")

    def test_default_profile_path_is_scoped_to_local_windows_user(self) -> None:
        first_profile_root = Path(self.temporary_directory.name) / "first-user"
        second_profile_root = Path(self.temporary_directory.name) / "second-user"

        with patch("ogygia.client_settings.sys.platform", "win32"), patch.dict(os.environ, {"LOCALAPPDATA": str(first_profile_root)}):
            first_path = default_client_profile_path()
        with patch("ogygia.client_settings.sys.platform", "win32"), patch.dict(os.environ, {"LOCALAPPDATA": str(second_profile_root)}):
            second_path = default_client_profile_path()

        self.assertEqual(first_path, (first_profile_root / "Ogygia" / "client-profile.json").resolve())
        self.assertEqual(second_path, (second_profile_root / "Ogygia" / "client-profile.json").resolve())
        self.assertNotEqual(first_path, second_path)

    def test_trusted_password_is_protected_and_restored(self) -> None:
        with (
            patch("ogygia.client_settings._protect_secret", return_value="protected-value") as protect,
            patch("ogygia.client_settings._unprotect_secret", return_value="master-secret") as unprotect,
        ):
            saved = self.store.save(
                {
                    "server_url": "https://ogygia.example.test",
                    "vault_name": "mail",
                    "dns_server": "",
                    "trust_password": True,
                    "password": "master-secret",
                }
            )
            loaded = self.store.load()

        raw = self.config_path.read_text(encoding="utf-8")
        self.assertTrue(saved["trusted"])
        self.assertNotIn("master-secret", raw)
        self.assertEqual(loaded["password"], "master-secret")
        self.assertTrue(loaded["trusted"])
        self.assertEqual(protect.call_args.args[1], unprotect.call_args.args[1])

    def test_saving_untrusted_profile_removes_previous_secret(self) -> None:
        with patch("ogygia.client_settings._protect_secret", return_value="protected-value"):
            self.store.save(
                {
                    "server_url": "https://ogygia.example.test",
                    "vault_name": "mail",
                    "trust_password": True,
                    "password": "master-secret",
                }
            )
        self.store.save(
            {
                "server_url": "https://ogygia.example.test",
                "vault_name": "mail",
                "trust_password": False,
            }
        )

        self.assertNotIn("protected_password", self.config_path.read_text(encoding="utf-8"))

    def test_invalid_server_url_is_rejected(self) -> None:
        with self.assertRaises(ClientSettingsError):
            self.store.save({"server_url": "file:///tmp/vault", "trust_password": False})

    def test_windows_forgets_copied_linux_profile_without_loading_secret_service(self) -> None:
        self.config_path.write_text(json.dumps({"remote_profile": {
            "server_url": "https://example.test", "vault_name": "mail",
            "protected_credential": "secret-service-v1:" + "a" * 32,
        }}))
        with (patch("ogygia.client_settings.sys.platform", "win32"),
              patch.dict(sys.modules, {"ogygia.linux_credentials": None})):
            self.store.forget()
        self.assertFalse(self.config_path.exists())

    def test_forget_removes_profile(self) -> None:
        self.store.save({"server_url": "https://ogygia.example.test", "trust_password": False})
        DesktopClientApi(self.store).forget_remote_profile()
        self.assertFalse(self.config_path.exists())
        self.assertIsNone(self.store.load())

    def test_agent_key_is_protected_and_returned_only_as_api_key(self) -> None:
        with (
            patch("ogygia.client_settings._protect_secret", return_value="protected-agent-key") as protect,
            patch("ogygia.client_settings._unprotect_secret", return_value="temporary-agent-key") as unprotect,
        ):
            saved = self.store.save({
                "server_url": "https://ogygia.example.test", "vault_name": "mail",
                "credential_kind": "agent", "remember_login": True,
                "api_key": "temporary-agent-key", "password": "ignored-owner-password",
                "remote_access_token": "must-not-be-saved",
            })
            loaded = self.store.load()
        raw = self.config_path.read_text(encoding="utf-8")
        self.assertEqual(saved["credential_kind"], "agent")
        self.assertTrue(saved["trusted"])
        self.assertNotIn("api_key", saved)
        self.assertEqual(loaded["api_key"], "temporary-agent-key")
        self.assertNotIn("password", loaded)
        for secret in ("temporary-agent-key", "ignored-owner-password", "must-not-be-saved"):
            self.assertNotIn(secret, raw)
        self.assertEqual(protect.call_args.args[1], unprotect.call_args.args[1])

    def test_legacy_owner_profile_is_preserved_and_readable(self) -> None:
        payload = {"version": 1, "remote_profile": {
            "server_url": "https://ogygia.example.test", "vault_name": "mail",
            "protected_password": "legacy-dpapi",
        }}
        self.config_path.write_text(json.dumps(payload), encoding="utf-8")
        with patch("ogygia.client_settings._unprotect_secret", return_value="legacy-secret"):
            loaded = self.store.load()
        self.assertEqual(loaded["credential_kind"], "owner")
        self.assertEqual(loaded["password"], "legacy-secret")
        self.assertTrue(loaded["trusted"])
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8")), payload)

    def test_explicit_remember_false_overrides_legacy_trust_and_removes_agent_key(self) -> None:
        with patch("ogygia.client_settings._protect_secret", return_value="protected-agent"):
            self.store.save({
                "server_url": "https://ogygia.example.test", "credential_kind": "agent",
                "remember_login": True, "api_key": "temporary-agent-key",
            })
        self.store.save({
            "server_url": "https://ogygia.example.test", "credential_kind": "agent",
            "remember_login": False, "trust_password": True, "api_key": "temporary-agent-key",
        })
        loaded = self.store.load()
        self.assertFalse(loaded["trusted"])
        self.assertNotIn("api_key", loaded)
        self.assertNotIn("protected_credential", self.config_path.read_text(encoding="utf-8"))

    def test_agent_login_cannot_remember_owner_password_as_key(self) -> None:
        with self.assertRaises(ClientSettingsError):
            self.store.save({
                "server_url": "https://ogygia.example.test", "credential_kind": "agent",
                "remember_login": True, "password": "owner-secret",
            })
        self.assertFalse(self.config_path.exists())

    def test_invalid_credential_kinds_fail_closed(self) -> None:
        for kind in ("unknown", [], False):
            with self.subTest(kind=kind), self.assertRaises(ClientSettingsError):
                self.store.save({"server_url": "https://ogygia.example.test", "credential_kind": kind})

    def test_failed_atomic_write_preserves_previous_profile(self) -> None:
        self.store.save({"server_url": "https://old.example.test"})
        before = self.config_path.read_bytes()
        with patch("ogygia.client_settings.os.replace", side_effect=OSError("test write failure")):
            with self.assertRaises(OSError):
                self.store.save({"server_url": "https://new.example.test"})
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse(self.config_path.with_suffix(".json.tmp").exists())

    def test_forget_waits_for_inflight_protection_then_removes_saved_profile(self) -> None:
        protection_started = threading.Event()
        release_protection = threading.Event()
        forget_started = threading.Event()
        forget_finished = threading.Event()
        failures = []

        def protect(*_args):
            protection_started.set()
            if not release_protection.wait(5):
                raise RuntimeError("test protection was not released")
            return "protected-value"

        def save():
            try:
                self.store.save({
                    "server_url": "https://ogygia.example.test", "remember_login": True,
                    "password": "temporary-owner-secret",
                })
            except Exception as error:
                failures.append(error)

        def forget():
            forget_started.set()
            self.store.forget()
            forget_finished.set()

        with patch("ogygia.client_settings._protect_secret", side_effect=protect):
            writer = threading.Thread(target=save)
            remover = threading.Thread(target=forget)
            writer.start()
            try:
                self.assertTrue(protection_started.wait(5))
                remover.start()
                self.assertTrue(forget_started.wait(5))
                self.assertFalse(forget_finished.wait(0.05))
            finally:
                release_protection.set()
                writer.join(5)
                if remover.ident is not None:
                    remover.join(5)
        self.assertEqual(failures, [])
        self.assertTrue(forget_finished.is_set())
        self.assertIsNone(self.store.load())

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI is required")
    def test_windows_agent_dpapi_profile_round_trip_and_kind_binding(self) -> None:
        self.store.save({
            "server_url": "https://ogygia.example.test", "vault_name": "mail",
            "credential_kind": "agent", "remember_login": True,
            "api_key": "temporary-disposable-agent-key",
        })
        loaded = self.store.load()
        self.assertTrue(loaded["trusted"])
        self.assertEqual(loaded["api_key"], "temporary-disposable-agent-key")
        payload = json.loads(self.config_path.read_text(encoding="utf-8"))
        payload["remote_profile"]["credential_kind"] = "owner"
        self.config_path.write_text(json.dumps(payload), encoding="utf-8")
        tampered = self.store.load()
        self.assertFalse(tampered["trusted"])
        self.assertNotIn("password", tampered)
        self.assertNotIn("api_key", tampered)

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI is required")
    def test_windows_dpapi_round_trip_is_current_user_scoped(self) -> None:
        protected = _protect_secret("temporary-test-secret", "test-profile")
        self.assertNotIn("temporary-test-secret", protected)
        self.assertEqual(
            _unprotect_secret(protected, "test-profile"),
            "temporary-test-secret",
        )


if __name__ == "__main__":
    unittest.main()
