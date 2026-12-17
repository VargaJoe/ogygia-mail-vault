from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ogygia.desktop import shutdown_embedded_server
from ogygia.desktop_background import (
    BackgroundSettings, DesktopApplicationApi, DesktopBackground, create_tray,
    _present_winforms_window,
)


class FakeTray:
    def __init__(self):
        self.visible = False
        self.stopped = False
        self.fail = False

    def start(self):
        pass

    def set_visible(self, visible):
        if self.fail:
            raise RuntimeError("tray vanished")
        self.visible = visible

    def stop(self):
        self.stopped = True


class FakeEvent(list):
    def __iadd__(self, callback):
        self.append(callback)
        return self


class DesktopBackgroundTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "desktop-background.json"
        self.tray = FakeTray()
        self.controller = DesktopBackground(self.path, tray_factory=lambda *args: self.tray)
        self.window = Mock()
        self.window.events.closing = FakeEvent()
        self.window.native = SimpleNamespace(FormClosing=FakeEvent())
        # Unit window is not a real WinForms object; its native presenter is
        # exercised separately below and by the opt-in native lifecycle check.
        native_presenter = patch("ogygia.desktop_background._show_windows_window",
                                 side_effect=lambda _form: (self.window.show(), self.window.restore()))
        self.native_presenter = native_presenter.start()
        self.addCleanup(native_presenter.stop)
        self.controller.attach(self.window)
        self.controller.start()
        self.addCleanup(self.controller.stop)

    def test_default_disabled_and_normal_window_close_exits(self):
        self.assertFalse(self.controller.status()["enabled"])
        self.assertTrue(self.controller.status()["supported"])
        self.assertFalse(self.path.exists())
        self.assertTrue(self.controller.on_closing())
        self.window.hide.assert_not_called()
        self.assertFalse(self.tray.visible)

    def test_opt_in_hides_window_without_destroying_and_preserves_choice(self):
        result = self.controller.save({"enabled": True})
        self.assertTrue(result["enabled"])
        self.assertTrue(BackgroundSettings(self.path).load())
        self.assertTrue(self.tray.visible)
        self.assertFalse(self.controller.on_closing())
        self.window.hide.assert_called_once()
        self.window.destroy.assert_not_called()

    def test_disabling_restores_window_before_removing_icon(self):
        self.controller.save({"enabled": True})
        self.controller.on_closing()
        self.window.show.side_effect = lambda: self.assertTrue(self.tray.visible)
        result = self.controller.save({"enabled": False})
        self.assertFalse(result["enabled"])
        self.assertFalse(BackgroundSettings(self.path).load())
        self.window.restore.assert_called_once()
        self.assertFalse(self.tray.visible)
        self.assertTrue(self.controller.on_closing())

    def test_explicit_quit_bypasses_hide_even_with_enabled_setting(self):
        self.controller.save({"enabled": True})
        self.window.destroy.side_effect = lambda: self.assertTrue(self.controller.on_closing())
        self.controller.quit()
        self.window.destroy.assert_called_once()
        self.window.hide.assert_not_called()
        # Quit does not silently change the user's preference for next launch.
        self.assertTrue(BackgroundSettings(self.path).load())

    def test_windows_show_uses_native_presenter_on_the_existing_form(self):
        with patch("ogygia.desktop_background.sys.platform", "win32"):
            self.controller._native_shutdown_hook = self.window.native
            self.controller.show()
        self.native_presenter.assert_called_once_with(self.window.native)

    def test_native_presenter_reveals_browser_only_after_restored_layout(self):
        view = SimpleNamespace(Visible=True, Bounds=(0, 0, 0, 0), Refresh=Mock())
        form = SimpleNamespace(webview=view, WindowState="Minimized", ClientRectangle=None)
        form.Show = Mock(side_effect=lambda: self.assertFalse(view.Visible))
        def layout():
            self.assertEqual(form.WindowState, "Normal")
            self.assertFalse(view.Visible)
            form.ClientRectangle = (0, 0, 1440, 900)
        form.PerformLayout = Mock(side_effect=layout)
        def activate():
            self.assertTrue(view.Visible)
            self.assertEqual(view.Bounds, (0, 0, 1440, 900))
        form.Activate = Mock(side_effect=activate)
        _present_winforms_window(form, "Normal")
        form.Show.assert_called_once()
        form.PerformLayout.assert_called_once()
        view.Refresh.assert_called_once()
        form.Activate.assert_called_once()
        self.assertIs(form.webview, view)

    def test_previously_enabled_choice_is_restored_only_with_working_tray(self):
        self.controller.save({"enabled": True})
        other = DesktopBackground(self.path, tray_factory=lambda *args: FakeTray())
        self.addCleanup(other.stop)
        self.assertFalse(other.status()["enabled"])
        other.start()
        self.assertTrue(other.status()["enabled"])

    def test_tray_loss_restores_hidden_window_and_prevents_headless_close(self):
        self.controller.save({"enabled": True})
        self.controller.on_closing()
        self.controller._tray_unavailable()
        self.assertFalse(self.controller.status()["enabled"])
        self.assertFalse(self.controller.status()["supported"])
        self.window.show.assert_called_once()
        self.assertTrue(self.tray.stopped)
        self.assertTrue(self.controller.on_closing())

    def test_failed_shell_operation_does_not_hide_window(self):
        self.controller.save({"enabled": True})
        self.tray.fail = True
        self.assertTrue(self.controller.on_closing())
        self.window.hide.assert_not_called()

    def test_no_tray_rejects_enabling_and_can_save_disabled(self):
        def unavailable(*args):
            raise RuntimeError("no system tray")
        controller = DesktopBackground(self.path, tray_factory=unavailable)
        controller.start()
        self.assertEqual(controller.status()["reason"], "no system tray")
        with self.assertRaisesRegex(ValueError, "no system tray"):
            controller.save({"enabled": True})
        self.assertFalse(controller.save({"enabled": False})["enabled"])
        self.assertTrue(controller.on_closing())

    def test_existing_opt_in_does_not_override_missing_native_capability(self):
        self.controller.save({"enabled": True})
        tray = FakeTray()
        tray.fail = True
        controller = DesktopBackground(self.path, tray_factory=lambda *args: tray)
        controller.start()
        self.assertFalse(controller.status()["enabled"])
        self.assertFalse(controller.status()["supported"])
        self.assertTrue(tray.stopped)

    def test_malformed_settings_fail_disabled_and_save_requires_boolean(self):
        for content in ('broken json', 'null', '[]', '{"enabled":"true"}', '{"enabled":false}',
                        '{"version":999,"enabled":true}', '{"enabled":true}'):
            self.path.write_text(content)
            self.assertFalse(BackgroundSettings(self.path).load())
        for value in (None, [], {}, {"enabled": 1}, {"enabled": "true"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.controller.save(value)

    def test_settings_write_failure_rolls_back_icon_and_effective_enable(self):
        with patch.object(self.controller._settings, "save", side_effect=OSError("read only")):
            with self.assertRaises(OSError):
                self.controller.save({"enabled": True})
        self.assertFalse(self.tray.visible)
        self.assertFalse(self.controller.status()["enabled"])

    def test_settings_lock_does_not_deadlock_gui_close(self):
        acquired, release = threading.Event(), threading.Event()

        def bridge_change():
            with self.controller._lock:
                acquired.set()
                release.wait(3)
        worker = threading.Thread(target=bridge_change)
        worker.start()
        try:
            self.assertTrue(acquired.wait(3))
            self.assertFalse(self.controller.on_closing())
            self.window.hide.assert_not_called()
        finally:
            release.set()
            worker.join()

    def test_explicit_quit_is_not_canceled_by_concurrent_bridge_lock(self):
        self.controller.save({"enabled": True})
        acquired, release = threading.Event(), threading.Event()

        def bridge_change():
            with self.controller._lock:
                acquired.set()
                release.wait(3)
        worker = threading.Thread(target=bridge_change)
        worker.start()
        try:
            self.assertTrue(acquired.wait(3))
            self.controller._quitting = True
            self.assertTrue(self.controller.on_closing())
            self.window.hide.assert_not_called()
        finally:
            release.set()
            worker.join()

    def test_native_os_shutdown_overrides_pywebview_close_cancellation(self):
        self.controller.save({"enabled": True})
        for reason in ("WindowsShutDown", "TaskManagerClosing", "ApplicationExitCall"):
            with self.subTest(reason=reason):
                self.controller._quitting = False
                args = SimpleNamespace(CloseReason=reason, Cancel=True)
                self.controller._on_native_closing(None, args)
                self.assertFalse(args.Cancel)
                self.assertTrue(self.controller.on_closing())

    def test_native_user_close_preserves_close_to_tray(self):
        self.controller.save({"enabled": True})
        args = SimpleNamespace(CloseReason="UserClosing", Cancel=True)
        self.controller._on_native_closing(None, args)
        self.assertTrue(args.Cancel)
        self.assertFalse(self.controller.on_closing())
        self.window.hide.assert_called_once()

    def test_windows_hook_is_subscribed_once_after_existing_handler(self):
        native = SimpleNamespace(FormClosing=FakeEvent([lambda *_args: None]))
        self.controller._native_shutdown_hook = None
        self.window.native = native
        with patch("ogygia.desktop_background.sys.platform", "win32"):
            self.controller._install_native_shutdown_hook()
            self.controller._install_native_shutdown_hook()
        self.assertEqual(len(native.FormClosing), 2)
        self.assertEqual(native.FormClosing[-1], self.controller._on_native_closing)

    def test_start_waits_for_native_window_before_installing_hook(self):
        controller = DesktopBackground(self.path, tray_factory=lambda *args: FakeTray())
        window = Mock()
        window.events.closing = FakeEvent()
        window.native = None
        controller.attach(window)
        native = SimpleNamespace(FormClosing=FakeEvent())

        def shown(_timeout):
            window.native = native
            return True
        window.events.shown.wait.side_effect = shown
        with patch("ogygia.desktop_background.sys.platform", "win32"):
            controller.start()
        self.addCleanup(controller.stop)
        self.assertTrue(controller.status()["supported"])
        self.assertEqual(native.FormClosing[-1], controller._on_native_closing)

    def test_bridge_composes_native_controls_with_existing_remote_profiles(self):
        store = Mock()
        store.load.return_value = {"trusted": False}
        api = DesktopApplicationApi(store, self.controller)
        self.assertEqual(api.load_remote_profile(), {"trusted": False})
        self.assertFalse(api.load_background_settings()["enabled"])
        self.assertTrue(api.save_background_settings({"enabled": True})["enabled"])
        api.show_desktop()
        api.quit_desktop()
        store.save.assert_not_called()
        store.forget.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text()), {"version": 1, "enabled": True})

    def test_linux_gtk_explicitly_reports_unsupported_instead_of_hiding(self):
        with patch("ogygia.desktop_background.sys.platform", "linux"):
            with self.assertRaisesRegex(RuntimeError, "GTK background mode is not supported"):
                create_tray("gtk", lambda: None, lambda: None, lambda: None)

    def test_shutdown_waits_for_server_without_arbitrary_timeout(self):
        server = SimpleNamespace(should_exit=False)
        thread = Mock()
        thread.is_alive.return_value = True
        shutdown_embedded_server(server, thread)
        self.assertTrue(server.should_exit)
        thread.join.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
