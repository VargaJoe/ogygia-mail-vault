# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir build for native Windows and Linux desktop apps."""

import sys
import os
import platform
import sysconfig
from importlib.util import find_spec

from pathlib import Path

from PyInstaller.utils.hooks import collect_all


ROOT = Path(SPECPATH)
STATIC_DIR = ROOT / "ogygia" / "static"

webview_datas, webview_binaries, webview_hiddenimports = collect_all("webview")
sqlcipher_package = "pysqlcipher3" if sys.platform.startswith("linux") and find_spec("pysqlcipher3") else "sqlcipher3"
sqlcipher_datas, sqlcipher_binaries, sqlcipher_hiddenimports = collect_all(sqlcipher_package)
is_linux = sys.platform.startswith("linux")
renderer = os.getenv("OGYGIA_DESKTOP_RENDERER", "gtk" if platform.machine().lower() in {"aarch64", "arm64"} else "qt")
linux_imports = []
linux_datas = []
linux_excludes = []
gi_hooksconfig = {}
if is_linux:
    config = os.environ.get("OGYGIA_DESKTOP_RENDERER_FILE")
    if not config:
        raise RuntimeError("Use scripts/build_linux_portable.py to select and record the Linux renderer.")
    linux_datas = [(config, "."), (str(ROOT / "ogygia/desktop_bridge.js"), "ogygia")]
    linux_imports = ["secretstorage", "webview.platforms." + renderer]
    if renderer == "gtk":
        linux_imports += ["gi", "gi.repository.Gtk", "gi.repository.Gdk",
                          "gi.repository.WebKit2", "gi.repository.Soup", "gi._gi_cairo", "cairo"]
        linux_excludes = ["qtpy", "PySide6", "PySide2", "PyQt5", "PyQt6", "webview.platforms.qt"]
        # WebKit has no built-in PyInstaller hook. Preserve distro-provided
        # introspection data, including transitive namespaces, as data only.
        multiarch = sysconfig.get_config_var("MULTIARCH")
        for directory in {Path("/usr/lib/girepository-1.0"),
                          Path("/usr/lib") / str(multiarch) / "girepository-1.0"}:
            linux_datas += [(str(path), "gi_typelibs") for path in directory.glob("*.typelib")]
        gi_hooksconfig = {"gi": {"module-versions": {"Gtk": "3.0", "Gdk": "3.0", "WebKit2": "4.1", "Soup": "3.0"}}}
    else:
        linux_imports += ["qtpy", "PySide6.QtWebEngineWidgets", "PySide6.QtWebChannel"]
        linux_excludes = ["PyQt5", "PyQt6", "PySide2", "gi", "webview.platforms.gtk"]

a = Analysis(
    [str(ROOT / "ogygia" / "desktop.py")],
    pathex=[str(ROOT)],
    binaries=webview_binaries + sqlcipher_binaries,
    datas=[(str(STATIC_DIR), "ogygia/static")] + webview_datas + sqlcipher_datas + linux_datas,
    hiddenimports=[
        "ogygia",
        "ogygia.desktop",
        "ogygia.storage",
        "ogygia.sync",
        "ogygia.server",
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
        "fastapi",
        "pydantic",
        "dotenv",
        "email",
        "imaplib",
    ] + webview_hiddenimports + sqlcipher_hiddenimports + linux_imports,
    hookspath=[],
    hooksconfig=gi_hooksconfig,
    runtime_hooks=[],
    excludes=linux_excludes,
    noarchive=False,
)

if is_linux and renderer == "gtk":
    # GTK/WebKit and helper executables belong to the maintained target OS.
    # Typelibs are compatible introspection data, bundled for minimal desktops. Keep Python extension modules and encrypted-storage libraries,
    # but do not freeze a second GTK/GLib/WebKit stack ahead of system updates.
    def keep_binary(entry):
        destination, source, kind = entry
        source = Path(source).as_posix()
        name = Path(destination).name
        if kind == "EXTENSION" or "/python3" in source:
            return True
        if name.startswith(("libpython", "libsqlcipher", "libsodium")):
            return True
        return not source.startswith(("/usr/lib/", "/usr/local/lib/", "/lib/", "/lib64/"))

    a.binaries = [entry for entry in a.binaries if keep_binary(entry)]
    a.datas = [entry for entry in a.datas
               if not Path(entry[1]).as_posix().startswith("/usr/share/")]
    # These hooks otherwise redirect GI/Gio to a bundled runtime we omit.
    system_gi_hooks = {"pyi_rth_glib", "pyi_rth_gio", "pyi_rth_gtk", "pyi_rth_gdkpixbuf"}
    a.scripts = [entry for entry in a.scripts if entry[0] not in system_gi_hooks]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Ogygia",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=sys.platform.startswith("linux"),
    contents_directory="_internal",
    icon=str(STATIC_DIR / "brand" / "ogygia.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Ogygia",
)
