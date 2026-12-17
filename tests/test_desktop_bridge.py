from __future__ import annotations

from types import SimpleNamespace
from threading import Event
import unittest
from unittest.mock import Mock

from ogygia.desktop_bridge import _CallbackWindow, _configure_bridge


class DesktopBridgeTests(unittest.TestCase):
    def test_unknown_upstream_version_fails_before_mutating_bridge(self):
        util = SimpleNamespace(load_js_files=Mock(), js_bridge_call=Mock())
        original = util.load_js_files
        with self.assertRaisesRegex(RuntimeError, "requires pywebview 6.2.1"):
            _configure_bridge(util, "7.0.0")
        self.assertIs(util.load_js_files, original)

    def test_injection_precedes_finish_and_preserves_other_platforms(self):
        util = SimpleNamespace(load_js_files=lambda *_: ("base", "finish"), js_bridge_call=Mock())
        _configure_bridge(util, "6.2.1")
        for platform in ("qtwebengine", "gtkwebkit2"):
            source, finish = util.load_js_files(None, platform)
            self.assertTrue(source.startswith("base"))
            self.assertIn("window.pywebview._createApi = function", source)
            self.assertEqual(finish, "finish")
        self.assertEqual(util.load_js_files(None, "edgechromium"), ("base", "finish"))
        previous = util.load_js_files
        _configure_bridge(util, "6.2.1")
        self.assertIs(util.load_js_files, previous)

    def test_facade_changes_only_result_delivery_and_keeps_public_evaluation(self):
        window = SimpleNamespace(run_js=Mock(), evaluate_js=Mock(), sentinel=object())
        facade = _CallbackWindow(window)
        script = 'window.pywebview._returnValuesCallbacks["load_remote_profile"]["123"]({value: "null"})'
        facade.evaluate_js(script)
        window.run_js.assert_called_once_with(script)
        window.evaluate_js.assert_not_called()
        self.assertIs(facade.sentinel, window.sentinel)
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            facade.evaluate_js("some_unrelated_code()")

    def test_original_bridge_receives_facade_with_unchanged_parameters(self):
        calls = []
        util = SimpleNamespace(load_js_files=lambda *_: ("", ""),
                               js_bridge_call=lambda *args: calls.append(args))
        _configure_bridge(util, "6.2.1")
        window = SimpleNamespace(run_js=Mock())
        parameters = [{"nested": [1, "quote's", None]}]
        util.js_bridge_call(window, "save_remote_profile", parameters, "123")
        self.assertIs(calls[0][0]._window, window)
        self.assertEqual(calls[0][1:], ("save_remote_profile", parameters, "123"))

    def test_actual_pinned_upstream_delivers_success_and_error_without_eval(self):
        try:
            import webview.util as util
        except ImportError:
            self.skipTest("Optional pywebview desktop runtime is not installed")
        from importlib.metadata import version
        if version("pywebview") != "6.2.1":
            self.skipTest("Actual pinned desktop runtime is required")
        original = util.js_bridge_call
        received = []
        done = Event()

        def run_js(script):
            received.append(script)
            done.set()

        def fail():
            raise ValueError("disposable fixture error")

        api = SimpleNamespace(load_remote_profile=lambda: {"server_url": "https://example.test"},
                              failing_method=fail)
        window = SimpleNamespace(_functions={}, _js_api=api, run_js=run_js,
                                 evaluate_js=Mock(side_effect=AssertionError("eval must not run")))
        for name in ("load_remote_profile", "failing_method"):
            done.clear()
            original(_CallbackWindow(window), name, [], "123")
            self.assertTrue(done.wait(5), "Original Python result callback did not finish")
        self.assertIn('window.pywebview._returnValuesCallbacks["load_remote_profile"]["123"]', received[0])
        self.assertIn("https://example.test", received[0])
        self.assertIn("isError: true", received[1])
        self.assertIn("disposable fixture error", received[1])
        window.evaluate_js.assert_not_called()


if __name__ == "__main__":
    unittest.main()
