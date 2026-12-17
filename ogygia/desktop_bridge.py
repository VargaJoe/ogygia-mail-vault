"""Keep pywebview 6.2.1's Linux bridge compatible with the app's strict CSP.

The pinned upstream API generator uses new Function, and Python bridge results
are delivered using eval via Window.evaluate_js. Replace only API generation
and that result-delivery path; leave public evaluate_js semantics unchanged.
No server response, email-viewer policy or frontend CSP is relaxed.
"""
from __future__ import annotations

from importlib.metadata import version
from pathlib import Path

_SUPPORTED_VERSION = "6.2.1"
_CALLBACK_PREFIX = "window.pywebview._returnValuesCallbacks["


class _CallbackWindow:
    def __init__(self, window):
        self._window = window

    def __getattr__(self, name):
        return getattr(self._window, name)

    def evaluate_js(self, script):
        # The pinned js_bridge_call uses this only to deliver a result/error to
        # an existing callback. Never change arbitrary evaluate_js behavior.
        if not script.startswith(_CALLBACK_PREFIX):
            raise RuntimeError("Unsupported pywebview bridge callback delivery.")
        return self._window.run_js(script)


def _configure_bridge(util, installed_version: str) -> None:
    if installed_version != _SUPPORTED_VERSION:
        raise RuntimeError(
            "The Linux desktop bridge requires pywebview 6.2.1; "
            "review CSP compatibility before upgrading it."
        )
    if getattr(util, "_ogygia_csp_bridge", False):
        return
    injection = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
    original_load = util.load_js_files
    original_call = util.js_bridge_call

    def load_js_files(window, platform):
        source, finish = original_load(window, platform)
        if platform in {"qtwebengine", "gtkwebkit2"}:
            source += "\n" + injection
        return source, finish

    def js_bridge_call(window, func_name, param, value_id):
        return original_call(_CallbackWindow(window), func_name, param, value_id)

    util.load_js_files = load_js_files
    util.js_bridge_call = js_bridge_call
    util._ogygia_csp_bridge = True


def configure_linux_bridge() -> None:
    import webview.util

    _configure_bridge(webview.util, version("pywebview"))
