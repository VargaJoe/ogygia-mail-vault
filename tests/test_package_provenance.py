"""A portable EXE's proof must cover its loaded DLLs and complete ZIP payload."""
import tempfile
from pathlib import Path
import unittest
import zipfile

from scripts.package_provenance import package_tree, verify_package_zip


class PackageProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.package = self.root / "package"
        self.package.mkdir()
        (self.package / "_internal").mkdir()
        (self.package / "Ogygia.exe").write_bytes(b"synthetic executable")
        (self.package / "_internal/runtime.dll").write_bytes(b"synthetic dependency")

    def archive(self, *, override=None, extra=False):
        destination = self.root / "package.zip"
        with zipfile.ZipFile(destination, "w") as archive:
            for path in sorted(self.package.rglob("*")):
                if path.is_file():
                    name = path.relative_to(self.package).as_posix()
                    data = override if override is not None and name.endswith("runtime.dll") else path.read_bytes()
                    archive.writestr(name, data)
            if extra:
                archive.writestr("unreviewed.json", b"unexpected payload")
        return destination

    def test_full_zip_matches_tested_tree(self):
        inventory = package_tree(self.package)
        verify_package_zip(self.archive(), inventory)
        self.assertEqual(package_tree(self.package), inventory)

    def test_changed_dependency_invalidates_proof_with_unchanged_exe(self):
        inventory = package_tree(self.package)
        (self.package / "_internal/runtime.dll").write_bytes(b"different dependency")
        self.assertNotEqual(package_tree(self.package)["sha256"], inventory["sha256"])
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            verify_package_zip(self.archive(), inventory)

    def test_zip_only_dependency_change_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            verify_package_zip(self.archive(override=b"injected dependency"), package_tree(self.package))

    def test_unlisted_zip_payload_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "file list differs"):
            verify_package_zip(self.archive(extra=True), package_tree(self.package))

    def test_missing_dependency_is_rejected(self):
        inventory = package_tree(self.package)
        (self.package / "_internal/runtime.dll").unlink()
        with self.assertRaisesRegex(ValueError, "file list differs"):
            verify_package_zip(self.archive(), inventory)


if __name__ == "__main__":
    unittest.main()
