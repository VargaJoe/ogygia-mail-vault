"""Canonical byte inventory for an extracted portable package (stdlib only)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import zipfile


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def package_tree(directory: Path) -> dict:
    directory = directory.resolve(strict=True)
    files = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Portable package must not contain symlinks")
        if path.is_file():
            files.append({"path": path.relative_to(directory).as_posix(),
                          "bytes": path.stat().st_size, "sha256": file_hash(path)})
    if not files:
        raise ValueError("Portable package is empty")
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"sha256": hashlib.sha256(encoded).hexdigest(), "files": files}


def verify_package_zip(archive_path: Path, inventory: dict) -> None:
    expected = {item["path"]: item for item in inventory["files"]}
    with zipfile.ZipFile(archive_path) as archive:
        actual = [item for item in archive.infolist() if not item.is_dir()]
        if len(actual) != len(expected) or {item.filename for item in actual} != set(expected):
            raise ValueError("Portable ZIP file list differs from the tested package")
        for item in actual:
            record = expected[item.filename]
            with archive.open(item) as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if item.file_size != record["bytes"] or digest != record["sha256"]:
                raise ValueError("Portable ZIP bytes differ from the tested package: " + item.filename)
