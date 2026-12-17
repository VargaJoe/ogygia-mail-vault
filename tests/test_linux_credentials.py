from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ogygia.client_settings import ClientProfileStore, ClientSettingsError


class FakeItem:
    def __init__(self, collection, attributes, secret):
        self.collection, self.attributes, self.secret = collection, attributes, secret

    def ensure_not_locked(self):
        self.collection.ensure_not_locked()

    def get_secret(self):
        return self.secret

    def delete(self):
        self.collection.items.remove(self)


class FakeCollection:
    def __init__(self):
        self.items, self.locked = [], False

    def ensure_not_locked(self):
        if self.locked:
            raise RuntimeError("provider failure containing sensitive request")

    def create_item(self, label, attributes, secret, replace=False):
        self.items.append(FakeItem(self, attributes, secret))

    def search_items(self, attributes):
        return [item for item in self.items if item.attributes == attributes]


class LinuxCredentialsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "client-profile.json"
        self.store = ClientProfileStore(self.path)
        self.collection = FakeCollection()
        self.connection = SimpleNamespace(close=lambda: None)
        module = SimpleNamespace(
            dbus_init=lambda: self.connection,
            get_collection_by_alias=self.get_collection,
        )
        self.aliases = []
        self.enterContext(patch.dict(sys.modules, {"secretstorage": module}))
        self.enterContext(patch("ogygia.client_settings.sys.platform", "linux"))

    def get_collection(self, connection, alias):
        self.assertIs(connection, self.connection)
        self.aliases.append(alias)
        return self.collection

    def save(self, **extra):
        return self.store.save(dict(server_url="https://server.example.test", vault_name="mail",
                                    remember_login=True, password="disposable-secret", **extra))

    def test_linux_profile_uses_xdg_even_if_windows_env_is_inherited(self):
        from ogygia.client_settings import default_client_profile_path
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": self.temporary.name,
                                     "LOCALAPPDATA": "/wrong/windows/path"}):
            self.assertEqual(default_client_profile_path(),
                             Path(self.temporary.name).resolve() / "Ogygia/client-profile.json")

    def test_opt_in_roundtrip_and_no_plaintext_in_metadata(self):
        self.save()
        raw = self.path.read_text()
        self.assertNotIn("disposable-secret", raw)
        self.assertIn("secret-service-v1:", raw)
        self.assertEqual(self.store.load()["password"], "disposable-secret")
        self.assertEqual(set(self.aliases), {"default"})
        self.assertEqual(len(self.collection.items), 1)

    def test_agent_key_roundtrip_is_bound_to_kind_server_and_vault(self):
        self.save(credential_kind="agent", api_key="disposable-key")
        self.assertEqual(self.store.load()["api_key"], "disposable-key")
        self.assertNotIn("password", self.store.load())
        original = json.loads(self.path.read_text())
        for field, changed in (("credential_kind", "owner"), ("server_url", "https://other.test"),
                               ("vault_name", "other")):
            payload = json.loads(json.dumps(original))
            payload["remote_profile"][field] = changed
            self.path.write_text(json.dumps(payload))
            self.assertFalse(self.store.load()["trusted"])
        self.path.write_text(json.dumps(original))
        self.store.forget()
        self.assertEqual(self.collection.items, [])

    def test_forget_removes_secret_and_metadata(self):
        self.save()
        self.store.forget()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.collection.items, [])
        self.store.forget()

    def test_remember_off_and_profile_replacement_remove_previous_items(self):
        self.save()
        self.save(credential_kind="agent", api_key="replacement-key")
        self.assertEqual(len(self.collection.items), 1)
        self.assertEqual(self.store.load()["api_key"], "replacement-key")
        self.store.save({"server_url": "https://server.example.test", "remember_login": False})
        self.assertEqual(self.collection.items, [])
        self.assertFalse(self.store.load()["trusted"])

    def test_locked_store_fails_without_plaintext_or_profile_change(self):
        self.save()
        before = self.path.read_bytes()
        self.collection.locked = True
        with self.assertRaisesRegex(ClientSettingsError, "unavailable or locked") as error:
            self.save()
        self.assertNotIn("sensitive request", str(error.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.store.load()["trusted"])
        with self.assertRaises(ClientSettingsError):
            self.store.forget()
        self.assertEqual(self.path.read_bytes(), before)
        self.collection.locked = False
        self.store.forget()
        self.assertEqual(self.collection.items, [])

    def test_missing_provider_fails_closed_without_file(self):
        with patch.dict(sys.modules, {"secretstorage": None}):
            with self.assertRaises(ClientSettingsError):
                self.save()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.collection.items, [])
        self.store.save({"server_url": "https://server.example.test"})
        self.assertFalse(self.store.load()["trusted"])

    def test_failed_disk_write_cleans_new_external_secret(self):
        with patch("ogygia.client_settings.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(self.collection.items, [])
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.with_suffix(".json.tmp").exists())

    def test_missing_item_and_invalid_reference_do_not_return_a_secret(self):
        self.save()
        self.collection.items.clear()
        self.assertFalse(self.store.load()["trusted"])
        payload = json.loads(self.path.read_text())
        payload["remote_profile"]["protected_credential"] = "secret-service-v1:invalid"
        self.path.write_text(json.dumps(payload))
        self.assertFalse(self.store.load()["trusted"])
        self.store.forget()
        self.assertFalse(self.path.exists())


@unittest.skipUnless(sys.platform.startswith("linux") and os.getenv("OGYGIA_TEST_SECRET_SERVICE") == "1",
                     "Requires explicit disposable Linux desktop Secret Service session")
class RealSecretServiceTests(unittest.TestCase):
    def test_owner_agent_roundtrip_and_forget(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "profile.json"
            store = ClientProfileStore(path)
            try:
                for kind, field in (("owner", "password"), ("agent", "api_key")):
                    store.save({"server_url": "https://fixture.example.test", "vault_name": temporary,
                                "credential_kind": kind, "remember_login": True,
                                field: "disposable-linux-credential"})
                    self.assertNotIn("disposable-linux-credential", path.read_text())
                    self.assertEqual(store.load()[field], "disposable-linux-credential")
                    store.forget()
                    self.assertIsNone(store.load())
            finally:
                store.forget()


if __name__ == "__main__":
    unittest.main()
