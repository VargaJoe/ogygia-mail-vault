#!/usr/bin/env python3
"""Build a native Linux GTK or Qt6 onedir archive; never cross-build a Windows binary."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile

import distribution_terms as terms

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--renderer", choices=("gtk", "qt"),
                        default="gtk" if platform.machine().lower() in {"aarch64", "arm64"} else "qt")
    parser.add_argument("--output-root", type=Path, default=ROOT / ".build/linux-portable")
    parser.add_argument("--skip-dependency-install", action="store_true",
                        help="Use --python's existing environment, without creating a venv.")
    parser.add_argument("--skip-tests", action="store_true",
                        help="Only for a separately verified source tree; recorded in receipt.")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("Build on Linux with the target CPU architecture and glibc baseline.")
    output = args.output_root.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    python = args.python
    if not args.skip_dependency_install:
        venv = output / "venv"
        subprocess.run([python, "-m", "venv", *(["--system-site-packages"] if args.renderer == "gtk" else []),
                        str(venv)], check=True)
        python = str(venv / "bin/python")
        subprocess.run([python, "-m", "pip", "install", "--only-binary=sqlcipher3", "-r",
                        str(ROOT / ("requirements-linux-gtk.txt" if args.renderer == "gtk" else "requirements-linux-desktop.txt")), "-r",
                        str(ROOT / "requirements-test.txt")], check=True)

    def run(*command: str, **options) -> None:
        subprocess.run([str(part) for part in command], cwd=ROOT, check=True, **options)

    run(python, "scripts/check_sqlcipher_runtime.py")
    if args.renderer == "qt":
        run(python, "-c", "from PySide6 import QtWebEngineWidgets; import qtpy, secretstorage, webview")
    else:
        run(python, "-c", "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('WebKit2', '4.1'); "
            "from gi.repository import Gtk, WebKit2; import cairo, secretstorage, webview")
    run(python, "build.py")
    results = output / "test-results"
    results.mkdir(exist_ok=True)
    if not args.skip_tests:
        with (results / "unittest.txt").open("w", encoding="utf-8") as log:
            run(python, "-m", "unittest", "discover", "-s", "tests", "-v",
                stdout=log, stderr=subprocess.STDOUT)
    dist = output / "dist"
    renderer_config = output / "desktop-renderer.json"
    renderer_config.write_text(json.dumps({"renderer": args.renderer}), encoding="utf-8")
    build_env = dict(os.environ, OGYGIA_DESKTOP_RENDERER=args.renderer,
                     OGYGIA_DESKTOP_RENDERER_FILE=str(renderer_config))
    run(python, "-m", "PyInstaller", "--noconfirm", "--clean", "--workpath",
        str(output / "pyinstaller"), "--distpath", str(dist), "ogygia.spec", env=build_env)
    package = dist / "Ogygia"
    for name in ("README.txt", "install-desktop.py"):
        shutil.copy2(ROOT / "packaging/linux" / name, package / name)
    shutil.copy2(ROOT / "ogygia/static/brand/icon-512.png", package / "ogygia.png")
    terms.stage(package)
    run(python, "scripts/assemble_release_notices.py", "--linux-desktop", "--output", package / "notices")
    (package / "data").mkdir(exist_ok=True)
    smoke_data = results / "smoke-data"
    smoke_data.mkdir(exist_ok=True)
    smoke_vault = smoke_data / "file argument test.cbox"
    smoke_vault.touch()
    env = dict(os.environ, OGYGIA_DESKTOP_SMOKE_TEST="1", OGYGIA_LOG_DIR=str(results),
               OGYGIA_VAULT_DIR=str(smoke_data))
    run(str(package / "Ogygia"), str(smoke_vault), env=env, timeout=60)
    artifacts = output / "artifacts"
    artifacts.mkdir(exist_ok=True)
    libc_name, libc_version = platform.libc_ver()
    archive = artifacts / f"Ogygia-portable-linux-{platform.machine()}-{libc_name}{libc_version}.tar.gz"
    temporary = archive.with_suffix(".tmp")
    try:
        with tarfile.open(temporary, "w:gz") as tar:
            tar.add(package, arcname="Ogygia")
        temporary.replace(archive)
    finally:
        temporary.unlink(missing_ok=True)
    terms.verify_archive(archive, "portable")
    hasher = hashlib.sha256()
    with archive.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    (archive.with_suffix(archive.suffix + ".sha256")).write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8")
    (artifacts / "build-receipt.json").write_text(json.dumps({
        "platform": platform.platform(), "architecture": platform.machine(), "renderer": args.renderer,
        "libc": {"name": libc_name, "version": libc_version},
        "minimum_glibc": libc_version if libc_name == "glibc" else None,
        "python": subprocess.check_output([python, "-V"], text=True).strip(),
        "unit_tests": "skipped explicitly" if args.skip_tests else "passed",
        "sqlcipher_fts5": "passed", "frozen_http_and_file_argument": "passed",
        "distribution": "Local test only. Native license, credits and corresponding source review required.",
        "native_gui": "requires separate graphical validation",
        "artifact": archive.name, "sha256": digest,
    }, indent=2) + "\n", encoding="utf-8")
    print(f"Linux package: {archive}")
    print(f"Validation receipt: {artifacts / 'build-receipt.json'}")


if __name__ == "__main__":
    main()
