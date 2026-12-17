from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE_HTML = ROOT / "ogygia" / "static" / "src" / "index.html"
VAULT_JS = ROOT / "ogygia" / "static" / "src" / "js" / "vault.js"


class LoginUiTests(unittest.TestCase):
    def test_primary_access_row_matches_the_user_workflow(self) -> None:
        html = SOURCE_HTML.read_text(encoding="utf-8")
        create_position = html.index('id="tabCreate"')
        local_position = html.index('id="sourceLocal"')
        remote_position = html.index('id="sourceRemote"')

        self.assertLess(create_position, local_position)
        self.assertLess(local_position, remote_position)
        self.assertIn("Local Vault", html[local_position:remote_position])
        self.assertIn("Remote Server", html[remote_position:])
        self.assertNotIn('id="vaultActionTabs"', html)
        self.assertNotIn('id="tabUnlock"', html)

    def test_new_local_vault_control_is_icon_only_and_accessible(self) -> None:
        html = SOURCE_HTML.read_text(encoding="utf-8")
        button = re.search(
            r'<button\b(?=[^>]*\bid="tabCreate")(?P<attrs>[^>]*)>(?P<body>.*?)</button>',
            html,
            flags=re.DOTALL,
        )

        self.assertIsNotNone(button)
        attrs = button.group("attrs")
        body = button.group("body")
        self.assertIn('title="New Local Vault"', attrs)
        self.assertIn('aria-label="New Local Vault"', attrs)
        self.assertIn('class="fas fa-plus"', body)
        self.assertNotIn("New Local Vault", body)

    def test_remote_mode_disables_new_local_vault(self) -> None:
        javascript = VAULT_JS.read_text(encoding="utf-8")

        self.assertIn("createButton.disabled = remote || isAndroidClient;", javascript)
        self.assertIn("switchTab('unlock');", javascript)
        self.assertNotIn("getElementById('vaultActionTabs')", javascript)
        self.assertNotIn("getElementById('tabUnlock')", javascript)


if __name__ == "__main__":
    unittest.main()
