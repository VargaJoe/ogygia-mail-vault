import os
from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts.prepare_alpha_release import image_digest, image_reference, zip_directory


class AlphaStagingTests(unittest.TestCase):
    digest = "sha256:" + "a" * 64

    def test_compose_tag_does_not_advertise_local_build_digest(self):
        image = {"image_ref": "example/mail:1.2.3-alpha.4", "local_digest": self.digest}
        self.assertEqual(image_reference(image, True), {"image": image["image_ref"]})
        self.assertEqual(image_reference(image, False),
                         {"image": image["image_ref"], "digest": self.digest})

    def test_local_receipt_is_not_a_registry_receipt(self):
        image = {"local_digest": self.digest, "push_requested": False}
        self.assertEqual(image_digest(image, local_candidate=True), self.digest)
        with self.assertRaises(ValueError):
            image_digest(image, local_candidate=False)
        with self.assertRaises(ValueError):
            image_digest({**image, "local_digest": "sha256:abc"}, local_candidate=True)

    def test_registry_requires_verified_matching_digest(self):
        image = {"local_digest": self.digest, "push_requested": True}
        for remote in (None, "sha256:" + "b" * 64):
            with self.assertRaises(ValueError):
                image_digest({**image, "remote_digest": remote}, local_candidate=False)
        image["remote_digest"] = self.digest
        self.assertEqual(image_digest(image, local_candidate=False), self.digest)
        with self.assertRaises(ValueError):
            image_digest(image, local_candidate=True)

    def test_repeated_staging_keeps_download_checksums_stable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "deployment"
            stage.mkdir()
            script = stage / "redeploy.sh"
            script.write_bytes(b"#!/bin/sh\n")
            (stage / ".env.example").write_bytes(b"PORT=8000\n")
            zip_directory(stage, root / "first.zip")
            os.utime(script, (1000000000, 1000000000))
            zip_directory(stage, root / "second.zip")
            self.assertEqual((root / "first.zip").read_bytes(), (root / "second.zip").read_bytes())
            with zipfile.ZipFile(root / "first.zip") as archive:
                self.assertEqual(archive.read("redeploy.sh"), script.read_bytes())
                self.assertEqual(archive.getinfo("redeploy.sh").external_attr >> 16, 0o100755)
                self.assertEqual(archive.read(".env.example"), b"PORT=8000\n")
