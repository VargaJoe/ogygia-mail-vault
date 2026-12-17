import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import distribution_terms as terms


class DistributionTests(unittest.TestCase):
    def test_project_declarations(self):
        terms.check_project()
        for path, phrase in (
            ("LICENSE", "complete corresponding source"),
            ("LICENSE", "only free of charge"),
            ("LICENSE", "solely for noncommercial purposes"),
            ("LICENSE", "separate prior written permission"),
            ("LICENSE", "internal operations"),
            ("LICENSE", "software as a service"),
            ("LICENSE", "paid work involving the Code"),
            ("LICENSE", "another person collects it"),
            (terms.ARTWORK, "requires prior"),
            (terms.ARTWORK, "complete, unmodified official"),
        ):
            self.assertIn(phrase, (terms.ROOT / path).read_text(encoding="utf-8"))

    def test_reject_stale_first_party_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (*terms.FILES, "package.json", "package-lock.json", "pyproject.toml"):
                (root / name).parent.mkdir(exist_ok=True)
                shutil.copyfile(terms.ROOT / name, root / name)
            # The regression image excludes the Dockerfile from its build context.
            (root / "Dockerfile").write_text(
                f'LABEL org.opencontainers.image.licenses="{terms.CODE} AND {terms.ART}"\n',
                encoding="utf-8",
            )
            terms.check_project(root)  # Includes legitimate upstream references.
            text = (root / "LICENSE").read_text(encoding="utf-8")
            for name, old in (("LICENSE", text.replace("solely for noncommercial purposes", "for any purpose")),
                              ("Dockerfile", f'LABEL org.opencontainers.image.licenses="{terms.ART}"'),
                              ("LICENSE", "MIT License"), ("pyproject.toml", 'license = {text = "MIT"}'),
                              ("README.md", "## License\n\nMIT"), ("package.json", '{"license":"MIT"}'),
                              ("THIRD_PARTY_NOTICES.md", "Ogygia's own code uses the MIT license.")):
                with self.subTest(name=name):
                    target = root / name
                    saved = target.read_bytes() if target.exists() else b""
                    target.write_text(old, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        terms.check_project(root)
                    target.write_bytes(saved)

    def test_package_terms_match_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            terms.stage(root)
            path = root / "deployment.zip"
            for replacement in (None, "LICENSE", terms.ARTWORK):
                with zipfile.ZipFile(path, "w") as archive:
                    for name in terms.FILES:
                        if name == replacement:
                            archive.writestr(name, "MIT License")
                        else:
                            archive.write(root / name, name)
                if replacement:
                    with self.assertRaises(ValueError):
                        terms.verify_archive(path, "deployment")
                else:
                    terms.verify_archive(path, "deployment")
