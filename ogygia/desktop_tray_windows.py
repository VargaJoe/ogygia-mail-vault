"""Windows notification icon with its own message loop and no GUI dependency."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
import queue
import threading
from pathlib import Path


class WindowsTray:
    def __init__(self, show, quit_app, unavailable):
        self._show, self._quit, self._unavailable = show, quit_app, unavailable
        self._ready = threading.Event()
        self._requests = queue.Queue()
        self._error = None
        self._visible = False
        self._stopping = False
        self._hwnd = None
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name="ogygia-tray", daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("The Windows notification area did not initialize.")
        if self._error:
            raise RuntimeError("The Windows notification area is unavailable.") from self._error

    def set_visible(self, visible):
        if not self._hwnd or not self._thread.is_alive():
            raise RuntimeError("The Windows notification area is unavailable.")
        finished, result = threading.Event(), []
        self._requests.put((bool(visible), finished, result))
        if not self._user.PostMessageW(self._hwnd, 0x8002, 0, 0):
            raise ctypes.WinError()
        if not finished.wait(5):
            raise RuntimeError("The Windows notification area did not respond.")
        if result:
            raise result[0]

    def stop(self):
        self._stopping = True
        if self._hwnd:
            self._user.PostMessageW(self._hwnd, 0x0010, 0, 0)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    @staticmethod
    def _dispatch(callback):
        # A window operation may synchronously invoke the webview's GUI thread.
        threading.Thread(target=callback, name="ogygia-tray-action", daemon=True).start()

    def _run(self):
        user = self._user = ctypes.WinDLL("user32", use_last_error=True)
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT,
                                         w.WPARAM, w.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("proc", callback_type), ("class_extra", ctypes.c_int),
                        ("window_extra", ctypes.c_int), ("instance", w.HINSTANCE),
                        ("icon", w.HICON), ("cursor", w.HANDLE), ("background", w.HBRUSH),
                        ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]

        class Guid(ctypes.Structure):
            _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", ctypes.c_byte * 8)]

        class NotifyIcon(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("window", w.HWND), ("id", w.UINT),
                        ("flags", w.UINT), ("callback", w.UINT), ("icon", w.HICON),
                        ("tip", w.WCHAR * 128), ("state", w.DWORD), ("state_mask", w.DWORD),
                        ("info", w.WCHAR * 256), ("version", w.UINT), ("title", w.WCHAR * 64),
                        ("info_flags", w.DWORD), ("guid", Guid), ("balloon", w.HICON)]

        user.RegisterClassW.argtypes = [ctypes.POINTER(WindowClass)]
        user.RegisterClassW.restype = w.ATOM
        user.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]
        user.CreateWindowExW.restype = w.HWND
        user.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        user.DefWindowProcW.restype = ctypes.c_ssize_t
        user.DestroyWindow.argtypes = [w.HWND]
        user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        user.GetMessageW.argtypes = [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
        user.GetMessageW.restype = w.BOOL
        user.DispatchMessageW.argtypes = [ctypes.POINTER(w.MSG)]
        user.DispatchMessageW.restype = ctypes.c_ssize_t
        user.TranslateMessage.argtypes = [ctypes.POINTER(w.MSG)]
        user.LoadIconW.argtypes = [w.HINSTANCE, w.LPCWSTR]
        user.LoadIconW.restype = w.HICON
        user.LoadImageW.argtypes = [w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT]
        user.LoadImageW.restype = w.HANDLE
        user.DestroyIcon.argtypes = [w.HICON]
        user.RegisterWindowMessageW.argtypes = [w.LPCWSTR]
        user.RegisterWindowMessageW.restype = w.UINT
        user.CreatePopupMenu.restype = w.HMENU
        user.AppendMenuW.argtypes = [w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR]
        user.TrackPopupMenu.argtypes = [w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, w.HWND, ctypes.c_void_p]
        user.TrackPopupMenu.restype = w.UINT
        user.DestroyMenu.argtypes = [w.HMENU]
        user.SetForegroundWindow.argtypes = [w.HWND]
        user.GetCursorPos.argtypes = [ctypes.POINTER(w.POINT)]
        user.UnregisterClassW.argtypes = [w.LPCWSTR, w.HINSTANCE]
        kernel.GetModuleHandleW.argtypes = [w.LPCWSTR]
        kernel.GetModuleHandleW.restype = w.HMODULE
        shell.Shell_NotifyIconW.argtypes = [w.DWORD, ctypes.POINTER(NotifyIcon)]
        shell.Shell_NotifyIconW.restype = w.BOOL

        instance = kernel.GetModuleHandleW(None)
        taskbar_created = user.RegisterWindowMessageW("TaskbarCreated")
        class_name = f"OgygiaNotificationArea-{id(self)}"
        icon_path = Path(__file__).parent / "static" / "brand" / "ogygia.ico"
        owned_icon = user.LoadImageW(None, str(icon_path), 1, 0, 0, 0x0010)
        icon = owned_icon or user.LoadIconW(None, ctypes.cast(ctypes.c_void_p(32512), w.LPCWSTR))
        data = NotifyIcon()
        data.size = ctypes.sizeof(data)
        data.id, data.flags, data.callback = 1, 1 | 2 | 4, 0x8001
        data.icon, data.tip = icon, "Ogygia Mail Vault"

        def notify(visible):
            if visible:
                # MODIFY detects a lost icon; ADD recovers after Explorer restarts.
                okay = shell.Shell_NotifyIconW(1 if self._visible else 0, ctypes.byref(data))
                if not okay and self._visible:
                    okay = shell.Shell_NotifyIconW(0, ctypes.byref(data))
                if not okay:
                    raise RuntimeError("Windows could not add the Ogygia notification icon.")
            elif self._visible:
                shell.Shell_NotifyIconW(2, ctypes.byref(data))
            self._visible = visible

        @callback_type
        def procedure(hwnd, message, wp, lp):
            if message == 0x8001:
                if lp == 0x0203:  # double click
                    self._dispatch(self._show)
                elif lp in {0x0205, 0x007B}:  # right button / context menu
                    menu = user.CreatePopupMenu()
                    try:
                        user.AppendMenuW(menu, 0, 1, "Show Ogygia")
                        user.AppendMenuW(menu, 0, 2, "Quit Ogygia")
                        point = w.POINT()
                        user.GetCursorPos(ctypes.byref(point))
                        user.SetForegroundWindow(hwnd)
                        selected = user.TrackPopupMenu(menu, 0x0100 | 0x0080,
                                                      point.x, point.y, 0, hwnd, None)
                        user.PostMessageW(hwnd, 0, 0, 0)
                        if selected in {1, 2}:
                            self._dispatch(self._show if selected == 1 else self._quit)
                    finally:
                        user.DestroyMenu(menu)
                return 0
            if message == 0x8002:
                while not self._requests.empty():
                    visible, finished, result = self._requests.get_nowait()
                    try:
                        notify(visible)
                    except Exception as exc:
                        result.append(exc)
                    finally:
                        finished.set()
                return 0
            if message == taskbar_created and self._visible:
                try:
                    notify(True)
                except Exception:
                    self._visible = False
                    self._dispatch(self._unavailable)
                return 0
            if message == 0x0010:  # WM_CLOSE
                notify(False)
                user.DestroyWindow(hwnd)
                return 0
            if message == 0x0002:  # WM_DESTROY
                user.PostQuitMessage(0)
                return 0
            return user.DefWindowProcW(hwnd, message, wp, lp)

        registered = False
        try:
            window_class = WindowClass()
            window_class.proc, window_class.instance, window_class.name = procedure, instance, class_name
            if not user.RegisterClassW(ctypes.byref(window_class)):
                raise ctypes.WinError()
            registered = True
            self._hwnd = user.CreateWindowExW(0, class_name, "Ogygia tray", 0,
                                              0, 0, 0, 0, None, None, instance, None)
            if not self._hwnd:
                raise ctypes.WinError()
            data.window = self._hwnd
            # Probe the real shell once, then stay icon-free while disabled.
            notify(True)
            notify(False)
            self._ready.set()
            message = w.MSG()
            while True:
                result = user.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result == -1:
                    raise ctypes.WinError()
                if result == 0:
                    break
                user.TranslateMessage(ctypes.byref(message))
                user.DispatchMessageW(ctypes.byref(message))
        except Exception as exc:
            self._error = exc
        finally:
            was_visible = self._visible
            if self._hwnd:
                notify(False)
                user.DestroyWindow(self._hwnd)
                self._hwnd = None
            if registered:
                user.UnregisterClassW(class_name, instance)
            if owned_icon:
                user.DestroyIcon(owned_icon)
            self._ready.set()
            if was_visible and not self._stopping:
                self._dispatch(self._unavailable)
