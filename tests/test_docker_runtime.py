import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.build_docker_runtime import build


class DockerRuntimeTests(unittest.TestCase):
    def test_imports_nested_modules_without_source_or_build_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / "runtime"
            for name in ("ogygia/__init__", "ogygia/main", "ogygia/mail/__init__",
                         "ogygia/mail/reader", "scripts/check_sqlcipher_runtime",
                         "scripts/distribution_terms", "scripts/build_only"):
                path = root / (name + ".py")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("value = 42\n", encoding="utf-8")
            build(root, output)
            self.assertFalse(list(output.rglob("*.py")))
            self.assertEqual({p.name for p in (output / "scripts").iterdir()},
                             {"check_sqlcipher_runtime.pyc", "distribution_terms.pyc"})
            subprocess.run(
                [sys.executable, "-I", "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); "
                 "from ogygia.mail import reader; assert reader.value == 42",
                 str(output)], cwd=output, check=True,
            )
