from __future__ import annotations

import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ogygia.desktop import (
    _smoke_hold_seconds,
    configure_portable_environment,
    find_available_port,
    requested_vault_path,
    linux_desktop_renderer,
)


class PortableEnvironmentTests(unittest.TestCase):
    def test_smoke_hold_is_opt_in_bounded_and_defaults_to_zero(self) -> None:
        for flag, value, expected in (
            ("0", "120", 0), ("1", "0", 0), ("1", "5", 5),
            ("1", "-1", 0), ("1", "121", 120), ("1", "invalid", 0),
        ):
            with self.subTest(flag=flag, value=value), patch.dict(os.environ, {
                "OGYGIA_DESKTOP_SMOKE_TEST": flag,
                "OGYGIA_DESKTOP_SMOKE_HOLD_SECONDS": value,
            }, clear=True):
                self.assertEqual(_smoke_hold_seconds(), expected)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_smoke_hold_seconds(), 0)

    def test_frontend_listens_for_pywebview_ready_on_window(self) -> None:
        init_source = (
            Path(__file__).resolve().parents[1]
            / "ogygia"
            / "static"
            / "src"
            / "js"
            / "init.js"
        ).read_text(encoding="utf-8")

        self.assertIn("window.addEventListener('pywebviewready'", init_source)
        self.assertNotIn("document.addEventListener('pywebviewready'", init_source)

    def test_default_directories_live_beside_executable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            app_dir = Path(temporary_dir)
            with patch.dict(os.environ, {}, clear=True):
                paths = configure_portable_environment(app_dir)

                self.assertEqual(paths.application_dir, app_dir.resolve())
                self.assertEqual(paths.data_dir, (app_dir / "data").resolve())
                self.assertEqual(paths.log_dir, (app_dir / "logs").resolve())
                self.assertEqual(os.environ["OGYGIA_VAULT_DIR"], str(paths.data_dir))
                self.assertEqual(os.environ["OGYGIA_HOST"], "127.0.0.1")
                self.assertEqual(os.environ["OGYGIA_NO_BROWSER"], "1")
                self.assertEqual(os.environ["OGYGIA_DESKTOP_MODE"], "1")
                self.assertTrue(paths.data_dir.is_dir())
                self.assertTrue(paths.log_dir.is_dir())

    def test_vault_directory_can_be_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            app_dir = Path(temporary_dir)
            custom_dir = app_dir / "custom-vaults"
            with patch.dict(os.environ, {"OGYGIA_VAULT_DIR": str(custom_dir)}, clear=True):
                paths = configure_portable_environment(app_dir)

                self.assertEqual(paths.data_dir, custom_dir.resolve())
                self.assertTrue(custom_dir.is_dir())

    def test_log_directory_can_be_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            app_dir = Path(temporary_dir)
            custom_log_dir = app_dir / "test-results"
            with patch.dict(os.environ, {"OGYGIA_LOG_DIR": str(custom_log_dir)}, clear=True):
                paths = configure_portable_environment(app_dir)

                self.assertEqual(paths.log_dir, custom_log_dir.resolve())
                self.assertTrue(custom_log_dir.is_dir())

    def test_initial_vault_uses_its_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            app_dir = Path(temporary_dir) / "app"
            vault_path = Path(temporary_dir) / "mail" / "personal.cbox"
            vault_path.parent.mkdir()
            vault_path.touch()
            with patch.dict(os.environ, {}, clear=True):
                paths = configure_portable_environment(app_dir, vault_path)

                self.assertEqual(paths.data_dir, vault_path.parent.resolve())
                self.assertEqual(os.environ["OGYGIA_INITIAL_VAULT"], "personal")

    def test_requested_vault_accepts_existing_cbox(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            vault_path = Path(temporary_dir) / "Personal.CBOX"
            vault_path.touch()

            self.assertEqual(requested_vault_path([str(vault_path)]), vault_path.resolve())

    def test_requested_vault_rejects_missing_or_wrong_extension(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            wrong_file = Path(temporary_dir) / "mail.sqlite"
            wrong_file.touch()

            with self.assertRaises(ValueError):
                requested_vault_path([str(wrong_file)])
            with self.assertRaises(FileNotFoundError):
                requested_vault_path([str(Path(temporary_dir) / "missing.cbox")])
            with self.assertRaises(ValueError):
                requested_vault_path(["one.cbox", "two.cbox"])

    def test_linux_renderer_defaults_by_architecture_and_accepts_explicit_choice(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch("ogygia.desktop.platform.machine", return_value="aarch64"):
            self.assertEqual(linux_desktop_renderer(), "gtk")
        with patch.dict(os.environ, {}, clear=True), patch("ogygia.desktop.platform.machine", return_value="x86_64"):
            self.assertEqual(linux_desktop_renderer(), "qt")
        with patch.dict(os.environ, {"PYWEBVIEW_GUI": "gtk"}, clear=True):
            self.assertEqual(linux_desktop_renderer(), "gtk")
        with patch.dict(os.environ, {"OGYGIA_DESKTOP_RENDERER": "invalid"}, clear=True):
            with self.assertRaises(ValueError):
                linux_desktop_renderer()

    def test_frozen_linux_renderer_uses_build_configuration(self) -> None:
        import json
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "desktop-renderer.json").write_text(json.dumps({"renderer": "gtk"}))
            with (patch.dict(os.environ, {}, clear=True),
                  patch("ogygia.desktop.sys.frozen", True, create=True),
                  patch("ogygia.desktop.sys._MEIPASS", directory, create=True)):
                self.assertEqual(linux_desktop_renderer(), "gtk")

    def test_available_port_can_be_bound(self) -> None:
        port = find_available_port()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", port))


if __name__ == "__main__":
    unittest.main()
