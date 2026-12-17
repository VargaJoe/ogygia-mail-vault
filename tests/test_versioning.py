from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

from ogygia import __version__
from ogygia.server import app


ROOT = Path(__file__).resolve().parents[1]


class VersioningTests(unittest.TestCase):
    def test_python_metadata_and_runtime_version_match(self) -> None:
        with (ROOT / "pyproject.toml").open("rb") as handle:
            project_version = tomllib.load(handle)["project"]["version"]

        self.assertEqual(project_version, __version__)
        self.assertEqual(app.version, __version__)

    def test_first_alpha_uses_pep440_version(self) -> None:
        self.assertRegex(__version__, re.compile(r"^\d+\.\d+\.\d+a\d+$"))


if __name__ == "__main__":
    unittest.main()
