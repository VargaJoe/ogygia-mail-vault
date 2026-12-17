"""Stage project terms and verify the bytes actually delivered to recipients."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
CODE = "LicenseRef-Ogygia-Mail-Vault-2.0"
# Hash the reviewed text with LF endings across Windows and Linux checkouts.
CODE_SHA256 = "af4e32cd68576b976a7ea4c352bbac2dd5d5710751b387899c0b361031f085cc"
ART = "LicenseRef-Ogygia-Mail-Vault-Artwork-1.0"
ARTWORK = "licenses/Ogygia-artwork.txt"
FILES = ("LICENSE", ARTWORK, "THIRD_PARTY_NOTICES.md")
NOTICES = {
    "Ogygia-LICENSE.txt": "LICENSE",
    "Ogygia-artwork.txt": ARTWORK,
    "frontend/FontAwesome-LICENSE.txt": "ogygia/static/vendor/fontawesome/LICENSE.txt",
    "frontend/TailwindCSS-LICENSE.txt": "packaging/licenses/TailwindCSS-LICENSE.txt",
    "frontend/Outfit-OFL.txt": "packaging/licenses/Outfit-OFL.txt",
}


def check_project(root=ROOT):
    for path, identifier, heading in (
        ("LICENSE", CODE, "Ogygia Mail Vault Code License 2.0"),
        (ARTWORK, ART, "Ogygia Mail Vault Artwork License 1.0"),
    ):
        text = (root / path).read_text(encoding="utf-8")
        if identifier == CODE and hashlib.sha256(text.encode("utf-8")).hexdigest() != CODE_SHA256:
            raise ValueError(f"Unexpected project terms in {path}")
        if (not text.startswith(heading + "\n") or "Copyright (c) 2026 VargaJoe" not in text
                or text.splitlines().count("SPDX-License-Identifier: " + identifier) != 1
                or "Permission is hereby granted, free of charge" in text):
            raise ValueError(f"Unexpected project terms in {path}")
    dockerfile = root / "Dockerfile"
    if dockerfile.exists():  # The production image does not include its Dockerfile.
        labels = re.findall(r"^LABEL\s+org\.opencontainers\.image\.licenses=(.*)$",
                            dockerfile.read_text(encoding="utf-8"), re.M)
        if labels != [f'"{CODE} AND {ART}"']:
            raise ValueError("Check Docker image metadata")
    project = (root / "pyproject.toml").read_text(encoding="utf-8")
    if not re.search(rf'^license\s*=\s*"{CODE}"\s*$', project, re.M):
        raise ValueError("Check Python project license")
    package = json.loads((root / "package.json").read_bytes())
    locked = json.loads((root / "package-lock.json").read_bytes())["packages"][""]
    if any(item.get("license") != "SEE LICENSE IN LICENSE" for item in (package, locked)):
        raise ValueError("Check frontend project license")
    for name in ("README.md", "THIRD_PARTY_NOTICES.md", "deployment/README.md",
                 "packaging/windows/README.txt", "packaging/linux/README.txt"):
        path = root / name
        if not path.exists():
            continue  # Some documentation is excluded from the runtime image.
        text = path.read_text(encoding="utf-8")
        if re.search(r"(?im)^(?:#+\s*licen[cs]e\s*|[^\n]*ogygia[^\n]*|licen[cs]e\s*[:=-]\s*)\bMIT\b", text):
            raise ValueError(f"Check project attribution in {name}")


def stage(destination):
    check_project()
    for name in FILES:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)


def verify(read, kind):
    check_project()
    expected = {name: name for name in FILES}
    if kind in ("portable", "notices"):
        prefix = "notices/" if kind == "portable" else ""
        expected.update({prefix + key: value for key, value in NOTICES.items()})
        expected[prefix + "README.md"] = "THIRD_PARTY_NOTICES.md"
        inventory = json.loads(read(prefix + "inventory.json"))
        if not inventory["python_distributions"] or not inventory["frontend"]:
            raise ValueError("Missing dependency inventory")
        reviewed = json.loads((ROOT / "packaging/licenses/upstream-sources.json").read_bytes())
        if inventory["upstream_licenses"] != reviewed["licenses"]:
            raise ValueError("Unexpected upstream license inventory")
        for item in reviewed["licenses"]:
            expected[prefix + "upstream/" + item["file"]] = "packaging/licenses/" + item["file"]
    for name, source in expected.items():
        actual, original = read(name), (ROOT / source).read_bytes()
        if source in FILES:
            actual = actual.replace(b"\r\n", b"\n")
            original = original.replace(b"\r\n", b"\n")
        if actual != original:
            raise ValueError(f"Incorrect packaged terms: {name}")


def verify_archive(path, kind):
    if path.name.endswith(".tar.gz"):
        # A Qt archive can be hundreds of MB. Read its notice files in one pass.
        files = {}
        with tarfile.open(path, "r|gz") as archive:
            for member in archive:
                name = member.name.removeprefix("Ogygia/")
                if member.isfile() and (name in FILES or name.startswith("notices/")):
                    if name in files:
                        raise ValueError(f"Duplicate notice: {name}")
                    files[name] = archive.extractfile(member).read()
        verify(files.__getitem__, kind)
    else:
        with zipfile.ZipFile(path) as archive:
            if len(set(archive.namelist())) != len(archive.namelist()):
                raise ValueError("Duplicate archive entries")
            verify(archive.read, kind)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", action="store_true")
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--kind", choices=("portable", "deployment", "notices", "source"), default="portable")
    args = parser.parse_args()
    check_project()
    if args.image:
        for path in ROOT.rglob("*.py"):
            if not path.is_relative_to(ROOT / "notices"):
                raise ValueError(f"Unexpected Python source in runtime: {path}")
        if not (ROOT / "ogygia/main.pyc").is_file():
            raise ValueError("Missing compiled entry point")
        verify(lambda name: (ROOT / name).read_bytes(), "portable")
    if args.stage:
        stage(args.stage)
    if args.archive:
        verify_archive(args.archive, args.kind)
