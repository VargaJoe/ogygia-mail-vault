"""Qt tray integration; availability depends on the running Linux desktop."""
from __future__ import annotations

import threading
from pathlib import Path


class QtTray:
    def __init__(self, show, quit_app, unavailable):
        self._show, self._quit, self._unavailable = show, quit_app, unavailable
        self._dispatcher = None
        self._icon = None
        self._timer = None

    @staticmethod
    def _dispatch(callback):
        threading.Thread(target=callback, name="ogygia-tray-action", daemon=True).start()

    def start(self):
        from PySide6.QtCore import QObject, QThread, Signal, Slot
        from PySide6.QtWidgets import QApplication

        self._app = QApplication.instance()
        if self._app is None:
            raise RuntimeError("The Qt desktop event loop is unavailable.")

        class Dispatcher(QObject):
            request = Signal(object)

            def __init__(self):
                super().__init__()
                self.request.connect(self.run)

            @Slot(object)
            def run(self, request):
                operation, finished, result = request
                try:
                    result.append((True, operation()))
                except Exception as exc:
                    result.append((False, exc))
                finally:
                    finished.set()

        self._dispatcher = Dispatcher()
        self._dispatcher.moveToThread(self._app.thread())
        self._invoke(self._create)

    def _invoke(self, operation):
        from PySide6.QtCore import QThread
        if QThread.currentThread() == self._app.thread():
            return operation()
        finished, result = threading.Event(), []
        self._dispatcher.request.emit((operation, finished, result))
        if not finished.wait(5):
            raise RuntimeError("The Qt desktop event loop did not respond.")
        okay, value = result[0]
        if not okay:
            raise value
        return value

    def _create(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QMenu, QSystemTrayIcon

        if not QSystemTrayIcon.isSystemTrayAvailable():
            raise RuntimeError("This Linux desktop has no available system tray/StatusNotifierItem host.")
        self._icon = QSystemTrayIcon(QIcon(str(Path(__file__).parent / "static/brand/ogygia.ico")))
        self._menu = QMenu()
        self._menu.addAction("Show Ogygia", lambda: self._dispatch(self._show))
        self._menu.addAction("Quit Ogygia", lambda: self._dispatch(self._quit))
        self._icon.setContextMenu(self._menu)
        self._icon.setToolTip("Ogygia Mail Vault")
        self._icon.activated.connect(
            lambda reason: self._dispatch(self._show)
            if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None,
        )
        # A vanished tray must not strand a hidden application.
        self._timer = QTimer(self._icon)
        self._timer.timeout.connect(self._check_available)
        self._timer.start(2000)

    def _check_available(self):
        from PySide6.QtWidgets import QSystemTrayIcon
        if self._icon and not QSystemTrayIcon.isSystemTrayAvailable():
            self._timer.stop()
            self._icon.hide()
            self._dispatch(self._unavailable)

    def set_visible(self, visible):
        from PySide6.QtWidgets import QSystemTrayIcon

        def change():
            if visible and not QSystemTrayIcon.isSystemTrayAvailable():
                raise RuntimeError("The Linux system tray is no longer available.")
            self._icon.setVisible(visible)
        self._invoke(change)

    def stop(self):
        if self._dispatcher is None or self._app.closingDown():
            return

        def close():
            if self._timer:
                self._timer.stop()
            if self._icon:
                self._icon.hide()
                self._icon.deleteLater()
                self._icon = None
            if getattr(self, "_menu", None):
                self._menu.deleteLater()
            self._dispatcher.deleteLater()
        # pywebview may already have returned from exec(). A queued request
        # would then wait forever, so cleanup on the GUI thread is direct.
        self._invoke(close)
