"""Opt-in real Windows tray lifecycle check, using an isolated disposable profile.

Run with the portable build's Python and a --profile-dir beneath .build. This
opens the actual desktop application; --hold-seconds leaves its final restored
window available for visual acceptance. Native state checks cannot prove that
the GPU surface painted correctly, so visual acceptance remains separate.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def bounded_integer(lower: int, upper: int):
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("Expected an integer.") from exc
        if not lower <= number <= upper:
            raise argparse.ArgumentTypeError(f"Expected {lower} through {upper}.")
        return number
    return parse


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def native_state(form) -> dict:
    """Read every WinForms/WebView2 property on its owning GUI thread."""
    from System import Action

    result = {}

    def read():
        view = form.webview
        client, bounds = form.ClientRectangle, view.Bounds
        result.update(
            visible=bool(form.Visible), webview_visible=bool(view.Visible),
            window_state=str(form.WindowState), disposed=bool(view.IsDisposed),
            client=[client.X, client.Y, client.Width, client.Height],
            bounds=[bounds.X, bounds.Y, bounds.Width, bounds.Height],
            control_id=int(view.GetHashCode()),
            browser_pid=int(view.CoreWebView2.BrowserProcessId),
        )

    form.Invoke(Action(read))
    return result


def locked_status() -> bool:
    url = f"http://127.0.0.1:{os.environ['OGYGIA_PORT']}/api/status?include_sync=false"
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status == 200 and json.load(response).get("locked") is True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-dir", type=Path, required=True,
                        help="Parent under this checkout's ignored .build; a unique run is created.")
    parser.add_argument("--cycles", type=bounded_integer(1, 50), default=10)
    parser.add_argument("--hold-seconds", type=bounded_integer(0, 60), default=0,
                        help="Keep the final restored window open for visual acceptance.")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This native regression check requires Windows.")
    parent = args.profile_dir.expanduser().resolve()
    build_root = (ROOT / ".build").resolve()
    if not parent.is_relative_to(build_root):
        parser.error("--profile-dir must be inside this checkout's ignored .build directory.")
    parent.mkdir(parents=True, exist_ok=True)
    profile = Path(tempfile.mkdtemp(prefix="tray-lifecycle-", dir=parent))
    temporary = profile / "temp"
    temporary.mkdir()
    os.environ.update({
        "LOCALAPPDATA": str(profile / "local"),
        "APPDATA": str(profile / "roaming"),
        "OGYGIA_VAULT_DIR": str(profile / "vaults"),
        "OGYGIA_LOG_DIR": str(profile / "logs"),
        "OGYGIA_DESKTOP_DEBUG": "0",
        "OGYGIA_DESKTOP_SMOKE_TEST": "0",
        "TEMP": str(temporary), "TMP": str(temporary),
    })
    tempfile.tempdir = str(temporary)
    # The desktop launcher accepts only a vault association argument. Do not
    # forward this check's flags or inherit an initial vault selection.
    sys.argv = [sys.argv[0]]
    os.environ.pop("OGYGIA_INITIAL_VAULT", None)

    from ogygia import desktop_background
    from ogygia.desktop import run_desktop

    receipt = {
        "passed": False, "requested_cycles": args.cycles, "cycles": [],
        "profile_dir": str(profile), "graceful_shutdown": False,
        "visual_acceptance": "manual; native properties and DOM do not prove painted pixels",
    }
    completed = threading.Event()

    class LifecycleBackground(desktop_background.DesktopBackground):
        def start(self):
            try:
                super().start()
                require(self.status()["supported"], "The real Windows tray did not initialize.")
                window = self._window
                require(window.events.loaded.wait(20), "The real frontend did not load.")
                require(locked_status(), "The isolated vault must start locked.")
                self.save({"enabled": True})
                sentinel = "ogygia-tray-lifecycle-sentinel"
                window.evaluate_js("""(() => {
                    window.__ogygiaTrayLifecycle = 'ogygia-tray-lifecycle-sentinel';
                    const input = document.createElement('input');
                    input.id = 'ogygia-tray-lifecycle-input';
                    input.value = window.__ogygiaTrayLifecycle;
                    input.setAttribute('aria-label', 'Tray lifecycle test sentinel');
                    input.style.cssText = 'position:fixed;bottom:8px;right:8px;z-index:2147483647';
                    document.body.appendChild(input);
                })()""")
                initial = native_state(window.native)
                for index in range(args.cycles):
                    state = ("normal", "maximized", "minimized")[index % 3]
                    if state == "maximized":
                        window.maximize()
                    elif state == "minimized":
                        window.minimize()
                    # destroy uses Form.Close: retention must cancel the real
                    # FormClosing event and preserve the existing document.
                    window.destroy()
                    deadline = time.monotonic() + 5
                    while native_state(window.native)["visible"] and time.monotonic() < deadline:
                        time.sleep(0.05)
                    require(self._hidden, "Close did not enter retained background mode.")
                    require(not native_state(window.native)["visible"], "Close did not hide the form.")
                    require(locked_status(), "The hidden application's HTTP service is not locked/alive.")
                    self.show()
                    restored = native_state(window.native)
                    require(restored["visible"] and restored["webview_visible"],
                            "The form or WebView2 remained hidden after Show.")
                    require(restored["window_state"] == "Normal", "Show did not normalize the form.")
                    require(not restored["disposed"], "Show disposed the original WebView2.")
                    require(restored["client"][2] > 0 and restored["client"][3] > 0,
                            "The restored client area is empty.")
                    require(restored["bounds"] == restored["client"],
                            "WebView2 bounds do not match the restored client area.")
                    require(restored["control_id"] == initial["control_id"]
                            and restored["browser_pid"] == initial["browser_pid"],
                            "The WebView2 control/browser process was replaced.")
                    document = window.evaluate_js("""(() => ({
                        marker: window.__ogygiaTrayLifecycle,
                        input: document.getElementById('ogygia-tray-lifecycle-input')?.value
                    }))()""")
                    require(document == {"marker": sentinel, "input": sentinel},
                            "The existing document or unsaved input state was lost.")
                    require(locked_status(), "The restored application's HTTP service is not locked/alive.")
                    receipt["cycles"].append({"cycle": index + 1, "before_close": state,
                                               "restored": restored, "document_preserved": True})
                    print(f"Cycle {index + 1}/{args.cycles}: {state} -> hidden -> restored", flush=True)
                if args.hold_seconds:
                    print(f"Holding restored window for {args.hold_seconds}s visual acceptance.", flush=True)
                    time.sleep(args.hold_seconds)
                receipt["passed"] = True
            except Exception as exc:
                receipt["error"] = f"{type(exc).__name__}: {exc}"
                logging.getLogger(__name__).exception("Native tray lifecycle check failed")
            finally:
                try:
                    self.quit()
                except Exception as exc:
                    receipt["passed"] = False
                    receipt["quit_error"] = f"{type(exc).__name__}: {exc}"
                    # A failed assertion must never strand the opt-in test
                    # application in retained background mode. Bypass the
                    # public wrapper only if its normal quit path failed.
                    try:
                        from System import Action
                        self._quitting = True
                        form = self._window.native
                        if not form.IsDisposed:
                            form.BeginInvoke(Action(form.Close))
                    except Exception as fallback:
                        receipt["quit_fallback_error"] = f"{type(fallback).__name__}: {fallback}"
                completed.set()

    desktop_background.DesktopBackground = LifecycleBackground
    try:
        run_desktop()
        require(completed.wait(5), "The desktop closed before the lifecycle check completed.")
        require(not any(t.name == "ogygia-server" and t.is_alive() for t in threading.enumerate()),
                "The embedded server remained alive after desktop shutdown.")
        receipt["graceful_shutdown"] = True
    except Exception as exc:
        receipt["passed"] = False
        receipt["launcher_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        output = profile / "receipt.json"
        output.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        print(f"{'PASS' if receipt['passed'] else 'FAIL'}: {output}", flush=True)
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
