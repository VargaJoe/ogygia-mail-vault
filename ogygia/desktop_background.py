"""Opt-in desktop process lifetime, independent of vault service credentials.

The native tray is a prerequisite for hiding the last window. This module never
enrolls a vault, changes remote profiles, or registers operating-system autostart.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path

from ogygia.client_settings import DesktopClientApi

logger = logging.getLogger(__name__)


class BackgroundSettings:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> bool:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return (isinstance(value, dict) and value.get("version") == 1
                    and value.get("enabled") is True)
        except (OSError, ValueError):
            return False

    def save(self, enabled: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp",
                                                     dir=self.path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"version": 1, "enabled": enabled}, stream)
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


class DesktopBackground:
    """Window callbacks and bridge policy; native backends own only tray UI."""

    def __init__(self, path: Path, renderer: str | None = None, tray_factory=None):
        self._settings = BackgroundSettings(path)
        self._renderer = renderer
        self._tray_factory = tray_factory or create_tray
        self._tray = None
        self._window = None
        self._lock = threading.RLock()
        self._enabled = False
        self._hidden = False
        self._quitting = False
        self._native_shutdown_hook = None
        self._reason = "The native tray has not initialized."

    def attach(self, window) -> None:
        self._window = window
        window.events.closing += self.on_closing

    def start(self) -> None:
        """Called after pywebview starts its native GUI event loop."""
        # pywebview starts its callback thread *before* creating the native
        # window. Wait for shown rather than treating that race as unsupported.
        if self._window is not None and not self._window.events.shown.wait(15):
            self._reason = "The native desktop window did not initialize."
            return
        with self._lock:
            if self._quitting:
                return
            try:
                self._install_native_shutdown_hook()
                tray = self._tray_factory(
                    self._renderer, self.show, self.quit, self._tray_unavailable,
                )
                self._tray = tray
                tray.start()
                self._reason = ""
                if self._settings.load():
                    tray.set_visible(True)
                    self._enabled = True
            except Exception as exc:
                if self._tray is not None:
                    self._tray.stop()
                    self._tray = None
                self._enabled = False
                self._reason = str(exc)
                logger.warning("Desktop background mode unavailable: %s", exc)

    def _install_native_shutdown_hook(self) -> None:
        if sys.platform != "win32" or self._window is None or self._native_shutdown_hook is not None:
            return
        # pywebview's WinForms handler discards CloseReason. Subscribe after
        # that handler so OS-driven shutdown can override its canceled close.
        # The native form only exists after pywebview starts the GUI.
        native = self._window.native
        if native is None:
            raise RuntimeError("The Windows native shutdown hook is unavailable.")
        native.FormClosing += self._on_native_closing
        self._native_shutdown_hook = native

    def _on_native_closing(self, _sender, args) -> None:
        if str(args.CloseReason) in {"WindowsShutDown", "TaskManagerClosing", "ApplicationExitCall"}:
            # Do not acquire the bridge lock from the GUI shutdown callback:
            # a settings request may be waiting for that same GUI thread.
            self._quitting = True
            args.Cancel = False

    def status(self) -> dict[str, object]:
        with self._lock:
            return {"enabled": self._enabled, "supported": self._tray is not None,
                    "reason": self._reason, "platform": sys.platform}

    def save(self, values: object) -> dict[str, object]:
        if not isinstance(values, dict) or type(values.get("enabled")) is not bool:
            raise ValueError("Background settings require a boolean enabled value.")
        enabled = values["enabled"]
        with self._lock:
            if enabled and self._tray is None:
                raise ValueError(self._reason or "A working system tray is required.")
            if enabled:
                self._tray.set_visible(True)
                try:
                    self._settings.save(True)
                except Exception:
                    if not self._enabled:
                        self._tray.set_visible(False)
                    raise
                self._enabled = True
            else:
                # A hidden window must become accessible before removing its tray.
                self.show()
                self._settings.save(False)
                self._enabled = False
                if self._tray is not None:
                    self._tray.set_visible(False)
            return self.status()

    def on_closing(self, *_args) -> bool:
        # Explicit Quit must remain authoritative even when another bridge
        # request starts between quit() and the GUI's actual close callback.
        if self._quitting:
            return True
        # A bridge settings change may be waiting for the GUI thread. Never
        # block that thread on the settings lock while it dispatches close.
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._quitting or not self._enabled:
                return True
            try:
                if self._tray is None:
                    raise RuntimeError("The system tray is no longer available.")
                self._tray.set_visible(True)
                self._window.hide()
                self._hidden = True
                return False
            except Exception as exc:
                # Close normally; never leave an unreachable background process.
                self._enabled = False
                self._reason = str(exc)
                logger.warning("Could not hide desktop to tray: %s", exc)
                return True
        finally:
            self._lock.release()

    def show(self) -> dict[str, bool]:
        with self._lock:
            if self._window is not None:
                if sys.platform == "win32" and self._native_shutdown_hook is not None:
                    _show_windows_window(self._native_shutdown_hook)
                else:
                    self._window.show()
                    self._window.restore()
                self._hidden = False
            return {"ok": True}

    def quit(self) -> dict[str, bool]:
        with self._lock:
            self._quitting = True
            window = self._window
        if window is not None:
            window.destroy()
        return {"ok": True}

    def _tray_unavailable(self) -> None:
        with self._lock:
            self._enabled = False
            self._reason = "The system tray became unavailable. The window was restored."
            tray, self._tray = self._tray, None
            self.show()
        if tray is not None:
            tray.stop()

    def stop(self) -> None:
        with self._lock:
            self._quitting = True
            tray, self._tray = self._tray, None
        if tray is not None:
            tray.stop()


def _show_windows_window(form) -> None:
    from System import Action
    from System.Windows.Forms import FormWindowState

    def present():
        _present_winforms_window(form, FormWindowState.Normal)

    if form.InvokeRequired:
        form.Invoke(Action(present))
    else:
        present()


def _present_winforms_window(form, normal_state) -> None:
    """Restore the existing WebView surface after the form has its final bounds.

    A hidden minimized form has a zero-sized client. Form.Show can also restore
    its previous window state, so normalizing only before Show is insufficient.
    Keep the browser hidden through that transition, then let WebView2 observe
    a visible, fully laid-out host. This preserves the document and its state.
    The caller must run this whole operation on the WinForms GUI thread.
    """
    view = form.webview
    view.Visible = False
    form.Show()
    form.WindowState = normal_state
    form.PerformLayout()
    view.Bounds = form.ClientRectangle
    view.Visible = True
    view.Refresh()
    form.Activate()


class DesktopApplicationApi(DesktopClientApi):
    """Keep all native-only controls outside the HTTP API."""

    def __init__(self, store, background: DesktopBackground):
        super().__init__(store)
        self._background = background

    def load_background_settings(self) -> dict[str, object]:
        return self._background.status()

    def save_background_settings(self, values: object) -> dict[str, object]:
        return self._background.save(values)

    def show_desktop(self) -> dict[str, bool]:
        return self._background.show()

    def quit_desktop(self) -> dict[str, bool]:
        return self._background.quit()


def create_tray(renderer, show, quit_app, unavailable):
    if sys.platform == "win32":
        from ogygia.desktop_tray_windows import WindowsTray
        return WindowsTray(show, quit_app, unavailable)
    if sys.platform.startswith("linux") and renderer == "qt":
        from ogygia.desktop_tray_qt import QtTray
        return QtTray(show, quit_app, unavailable)
    if sys.platform.startswith("linux"):
        raise RuntimeError("Background mode requires the Qt renderer and an available "
                           "StatusNotifierItem/system tray. GTK background mode is not supported.")
    raise RuntimeError("Background desktop mode is not supported on this platform.")
