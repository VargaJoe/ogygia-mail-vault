from __future__ import annotations

import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class AndroidClientScaffoldTests(unittest.TestCase):
    def test_capacitor_uses_local_generated_web_bundle(self) -> None:
        config = json.loads((ROOT / "capacitor.config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["appId"], "com.vargajoe.ogygia")
        self.assertEqual(config["webDir"], "mobile/www")
        self.assertFalse(config["server"]["cleartext"])
        self.assertNotIn("url", config["server"])
        self.assertEqual(config["android"]["loggingBehavior"], "none")

    def test_android_client_is_remote_only_and_uses_native_profile_bridge(self) -> None:
        state = (ROOT / "ogygia" / "static" / "src" / "js" / "state.js").read_text(encoding="utf-8")
        init = (ROOT / "ogygia" / "static" / "src" / "js" / "init.js").read_text(encoding="utf-8")
        bridge = (ROOT / "mobile" / "src" / "native-bridge.js").read_text(encoding="utf-8")
        self.assertIn("isAndroidClient", state)
        self.assertRegex(init, r"switchSource\('remote'(?:,\s*false)?\)")
        self.assertIn("@capacitor/preferences", bridge)
        self.assertIn("registerPlugin('SecureProfile')", bridge)
        self.assertNotIn("remoteAccessToken", bridge)
        vault = (ROOT / "ogygia" / "static" / "src" / "js" / "vault.js").read_text(encoding="utf-8")
        self.assertIn("window.ogygiaHandleNativeBackground", vault)
        self.assertIn("document.body.classList.add('android-client')", vault)

    def test_android_client_forces_compact_list_reader_navigation(self) -> None:
        template = (ROOT / "ogygia" / "static" / "src" / "index.html").read_text(encoding="utf-8")
        utils = (ROOT / "ogygia" / "static" / "src" / "js" / "utils.js").read_text(encoding="utf-8")
        viewer = (ROOT / "ogygia" / "static" / "src" / "js" / "viewer.js").read_text(encoding="utf-8")
        self.assertIn("body.android-client #readingPane.mobile-reader-open", template)
        self.assertIn("return isAndroidClient || window.matchMedia", utils)
        self.assertIn("function showReaderPane()", viewer)
        self.assertIn("renderEmailViewer(data);\n        showReaderPane();", viewer)

    def test_android_manifest_disables_backup_and_cleartext(self) -> None:
        manifest = (ROOT / "android" / "app" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertIn('android:allowBackup="false"', manifest)
        self.assertIn('android:usesCleartextTraffic="false"', manifest)
        self.assertIn('android:dataExtractionRules="@xml/data_extraction_rules"', manifest)
        activity = (ROOT / "android" / "app" / "src" / "main" / "java" / "com" / "vargajoe" / "ogygia" / "MainActivity.java").read_text(encoding="utf-8")
        self.assertIn("WindowManager.LayoutParams.FLAG_SECURE", activity)
        self.assertIn("ogygiaHandleNativeBackground", activity)
        self.assertIn("ogygiaHandleNativeForeground", activity)
        self.assertIn("public void onPause()", activity)
        self.assertIn("public void onResume()", activity)
        self.assertNotIn("getWebView().post", activity)

    def test_android_profile_is_atomic_bound_to_target_and_supports_both_credentials(self) -> None:
        bridge = (ROOT / "mobile" / "src" / "native-bridge.js").read_text(encoding="utf-8")
        store = (ROOT / "android" / "app" / "src" / "main" / "java" / "com" / "vargajoe" / "ogygia" / "SecureProfileStore.java").read_text(encoding="utf-8")
        self.assertIn("serialiseProfileOperation", bridge)
        self.assertIn("remember_login", bridge)
        self.assertIn("credential_kind", bridge)
        self.assertIn("'password' : 'api_key'", bridge)
        self.assertIn("SecureProfile.setProfile", bridge)
        self.assertIn("SecureProfile.getSecret", bridge)
        self.assertIn("cipher.updateAAD(associatedData(profile))", store)
        self.assertIn("synchronized (PROFILE_LOCK)", store)
        self.assertIn("getKey(false)", store)
        self.assertNotIn("setUserAuthenticationRequired(true)", store)

    def test_android_background_invalidates_unlock_and_clears_reader(self) -> None:
        state = (ROOT / "ogygia" / "static" / "src" / "js" / "state.js").read_text(encoding="utf-8")
        vault = (ROOT / "ogygia" / "static" / "src" / "js" / "vault.js").read_text(encoding="utf-8")
        viewer = (ROOT / "ogygia" / "static" / "src" / "js" / "viewer.js").read_text(encoding="utf-8")
        self.assertIn("clientLifecycleGeneration", state)
        self.assertIn("assertClientLifecycle(lifecycleGeneration)", vault)
        self.assertIn("clientLifecycleGeneration++;", vault)
        self.assertIn("emailLoadAbortController.abort()", vault)
        self.assertIn("closeReader();", vault)
        self.assertIn("doc.write('<!DOCTYPE html><html><body></body></html>')", viewer)

    def test_android_keystores_are_ignored(self) -> None:
        ignore = (ROOT / "android" / ".gitignore").read_text(encoding="utf-8")
        self.assertRegex(ignore, r"(?m)^\*\.jks$")
        self.assertRegex(ignore, r"(?m)^\*\.keystore$")

    def test_android_file_provider_and_transfer_rules_are_narrow(self) -> None:
        file_paths = (ROOT / "android" / "app" / "src" / "main" / "res" / "xml" / "file_paths.xml").read_text(encoding="utf-8")
        extraction = (ROOT / "android" / "app" / "src" / "main" / "res" / "xml" / "data_extraction_rules.xml").read_text(encoding="utf-8")
        self.assertNotIn("external-path", file_paths)
        self.assertNotIn('path="."', file_paths)
        self.assertIn('<device-transfer>', extraction)
        self.assertIn('<exclude domain="sharedpref" path="." />', extraction)

    def test_android_version_matches_current_alpha_tag(self) -> None:
        gradle = (ROOT / "android" / "app" / "build.gradle").read_text(encoding="utf-8")
        version = re.search(r'versionName "([^"]+)"', gradle)
        self.assertIsNotNone(version)
        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        python_version = re.search(r'^version = "([^"]+)"', project, re.MULTILINE)
        self.assertIsNotNone(python_version)
        self.assertEqual(version.group(1), re.sub(r'a(\d+)$', r'-alpha.\1', python_version.group(1)))


if __name__ == "__main__":
    unittest.main()
