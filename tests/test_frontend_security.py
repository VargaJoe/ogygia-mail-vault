from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE_HTML = ROOT / "ogygia" / "static" / "src" / "index.html"
STATIC_DIR = ROOT / "ogygia" / "static"


class FrontendRuntimeSecurityTests(unittest.TestCase):
    def test_desktop_ui_has_no_external_script_or_stylesheet(self) -> None:
        html = SOURCE_HTML.read_text(encoding="utf-8")
        external_runtime = re.findall(
            r"<(?:script|link)\b[^>]+(?:src|href)=[\"']https?://",
            html,
            flags=re.IGNORECASE,
        )
        self.assertEqual(external_runtime, [])

    def test_desktop_ui_declares_content_security_policy(self) -> None:
        html = SOURCE_HTML.read_text(encoding="utf-8")
        self.assertIn('http-equiv="Content-Security-Policy"', html)
        self.assertIn("object-src 'none'", html)
        self.assertIn("img-src 'self' data: blob:", html)
        self.assertNotIn("img-src *", html)

    def test_remote_email_images_use_authenticated_proxy_and_blob_urls(self) -> None:
        viewer = (SOURCE_HTML.parent / "js" / "viewer.js").read_text(encoding="utf-8")
        utils = (SOURCE_HTML.parent / "js" / "utils.js").read_text(encoding="utf-8")
        self.assertIn("img.dataset.ogygiaSrc", viewer)
        self.assertIn("apiRemoteImage", viewer)
        self.assertIn("'/remote-images'", utils)
        self.assertNotIn("const imgSrc = withImages ? 'img-src *;'", viewer)
        self.assertIn("data-ogygia-inline-id", viewer)
        self.assertIn("`/inline-images/${attachmentId}`", utils)
        self.assertIn("querySelectorAll('link')", viewer)
        self.assertIn("'meta,script,iframe,frame,frameset,object,embed'", viewer)
        self.assertIn("startsWith('on')", viewer)
        self.assertIn("(?:^|;)(?:width|height)", viewer)
        self.assertIn("_clearOgygiaImageState", viewer)
        self.assertIn("_decodedImageBlobUrl", viewer)

    def test_compiled_runtime_assets_are_present(self) -> None:
        required = [
            STATIC_DIR / "app.css",
            STATIC_DIR / "vendor" / "fontawesome" / "css" / "all.min.css",
            STATIC_DIR / "vendor" / "fontawesome" / "webfonts" / "fa-solid-900.woff2",
            STATIC_DIR / "vendor" / "fontawesome" / "LICENSE.txt",
        ]
        missing = [str(path.relative_to(ROOT)) for path in required if not path.is_file()]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
