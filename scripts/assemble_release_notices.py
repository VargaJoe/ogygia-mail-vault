"""Assemble an offline, versioned license bundle for the current build runtime.

Run with the same Python environment used for PyInstaller or the Docker image.
This deliberately includes installed build/test licenses as a conservative
superset; it is not a PyInstaller module manifest or a source-compliance claim.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
import platform
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import sysconfig
from urllib.parse import quote

import distribution_terms as terms


ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = ROOT / "packaging" / "licenses"
LICENSE_NAME = re.compile(r"^(licen[cs]e|copying|notice|third[-_]?party|authors)", re.I)
BUILD_TOOLS = {
    "altgraph", "packaging", "pefile", "pip", "pyinstaller",
    "pyinstaller-hooks-contrib", "pywin32-ctypes", "setuptools", "wheel",
}
TEST_TOOLS = {"httpx", "httpcore", "certifi"}
REQUIRED_RUNTIME = {
    "fastapi", "uvicorn", "python-dotenv", "python-multipart", "pydantic",
    "pynacl", "aiosmtpd", "sqlcipher3",
}


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_file(source: Path, destination: Path, output: Path) -> dict[str, str]:
    if not source.is_file() or source.stat().st_size == 0:
        raise RuntimeError(f"Required license/source file is absent or empty: {source.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    return {"file": destination.relative_to(output).as_posix(), "sha256": digest(destination)}


def installed_licenses(dist: metadata.Distribution) -> list[tuple[Path, Path]]:
    """Use RECORD entries, including vendored licenses, without copying metadata."""
    base = Path(dist.locate_file("")).resolve()
    found: dict[Path, Path] = {}
    for entry in dist.files or ():
        relative = Path(str(entry))
        if not LICENSE_NAME.match(relative.name):
            continue
        source = Path(dist.locate_file(entry)).resolve()
        if source.is_file() and source.is_relative_to(base):
            found[source] = relative
    # Older sdists do not always advertise a License-File field, but commonly
    # include a LICENSE directly in their installed metadata directory.
    for entry in dist.files or ():
        if str(entry).endswith(".dist-info/METADATA"):
            info = Path(dist.locate_file(entry)).parent
            for source in info.rglob("*"):
                if source.is_file() and LICENSE_NAME.match(source.name):
                    resolved = source.resolve()
                    if resolved.is_relative_to(base):
                        found[resolved] = resolved.relative_to(base)
    return sorted(found.items(), key=lambda pair: pair[1].as_posix())


def package_licenses(output: Path, desktop: bool = False) -> tuple[list[dict], dict[str, metadata.Distribution]]:
    packages = sorted(metadata.distributions(), key=lambda dist: normalize(dist.metadata["Name"]))
    installed = {normalize(dist.metadata["Name"]): dist for dist in packages}
    missing = REQUIRED_RUNTIME - installed.keys()
    if sys.platform == "win32":
        missing |= {"pywebview", "pythonnet", "clr-loader", "proxy-tools"} - installed.keys()
    if missing:
        raise RuntimeError("Required build/runtime packages missing: " + ", ".join(sorted(missing)))

    result = []
    for dist in packages:
        name = normalize(dist.metadata["Name"])
        target = output / "python" / f"{name}-{dist.version}"
        files = [copy_file(source, target / relative, output)
                 for source, relative in installed_licenses(dist)]
        if name == "proxy-tools" and dist.version == "0.1.0" and not files:
            files.append(copy_file(UPSTREAM / "proxy_tools-0.1.0-LICENSE.txt",
                                   target / "LICENSE.txt", output))
        if desktop and sys.platform.startswith("linux") and not files and (
                name.startswith("pyside6") or name == "shiboken6") and dist.version in {"6.12.0", "6.12.0.140"}:
            # These binary wheels omit license files. Include the LGPL texts
            # and flag the native source and credits review in the receipt.
            for license_name in ("LGPL-3", "GPL-3"):
                files.append(copy_file(Path("/usr/share/common-licenses") / license_name,
                                       target / license_name, output))
        if not files:
            raise RuntimeError(f"No license text found for installed package {name} {dist.version}")
        category = ("build-tool (may contribute runtime hooks)" if name in BUILD_TOOLS else
                    "test/additional dependency (may also be bundled)" if name in TEST_TOOLS else
                    "runtime/desktop dependency or installed transitive dependency")
        entry = {
            "name": name, "version": dist.version, "classification": category,
            "metadata_license": dist.metadata.get("License-Expression") or dist.metadata.get("License"),
            "project_urls": dist.metadata.get_all("Project-URL", []),
            "home_page": dist.metadata.get("Home-page"), "license_files": files,
        }
        if name == "proxy-tools":
            entry["license_note"] = (
                "Metadata label differs from upstream license text; preserve the actual text."
            )
        result.append(entry)
    return result, installed


def python_license(output: Path) -> dict:
    candidates = [
        Path(sys.base_prefix) / "LICENSE.txt", Path(sys.base_prefix) / "LICENSE",
        Path(sysconfig.get_path("stdlib")) / "LICENSE.txt",
    ]
    license_file = next((candidate for candidate in candidates if candidate.is_file()), None)
    if license_file is None:
        raise RuntimeError("Python runtime LICENSE not found in base prefix or standard library")
    return {
        "version": platform.python_version(), "implementation": platform.python_implementation(),
        "license_file": copy_file(license_file, output / "runtime" / "Python-LICENSE.txt", output),
        "tls_openssl": ssl.OPENSSL_VERSION,
        "source": f"https://www.python.org/ftp/python/{platform.python_version()}/",
        "modifications": "Python unmodified; Ogygia modules/dependencies are added by freezing.",
    }


def sqlcipher_runtime() -> dict:
    from sqlcipher3 import dbapi2 as sqlcipher
    connection = sqlcipher.connect(":memory:")
    try:
        row = connection.execute("PRAGMA cipher_version").fetchone()
        if not row or not row[0]:
            raise RuntimeError("SQLCipher runtime did not identify its encrypted engine")
        return {"version": row[0], "sqlite_version": sqlcipher.sqlite_version}
    finally:
        connection.close()


def windows_native(installed: dict, provenance: dict, output: Path) -> dict:
    """Reject changed native packages until their upstream license basis is reviewed."""
    expected = {"pythonnet": "3.1.0", "pywebview": "6.2.1"}
    for name, version in expected.items():
        if installed[name].version != version:
            raise RuntimeError(f"Review native licenses for {name} {installed[name].version}; audited {version}")
    if platform.python_version() != "3.12.1" or not ssl.OPENSSL_VERSION.startswith("OpenSSL 3.0.11 "):
        raise RuntimeError("Review Python/OpenSSL Windows native notices for this runtime version")

    coverage = provenance["windows_binary_coverage"]
    result = {}
    for component, data in coverage.items():
        dist = installed["pywebview" if component == "WebView2" else "pythonnet"]
        base = Path(dist.locate_file(""))
        actual_root = base / ("webview/lib" if component == "WebView2" else "pythonnet/runtime")
        actual = {
            p.relative_to(base).as_posix() for p in actual_root.rglob("*.dll")
            if p.name not in {"Python.Runtime.dll", "WebBrowserInterop.x64.dll", "WebBrowserInterop.x86.dll"}
        }
        if actual != set(data["files"]):
            raise RuntimeError(f"Review changed {component} native DLL inventory")
        for relative, item in data["files"].items():
            if digest(base / relative) != item["sha256"]:
                raise RuntimeError(f"Review changed {component} native DLL: {relative}")
        result[component] = {"version": data["version"], "source": data["source"],
                             "verified_files": data["files"]}

    return result


def sqlcipher_native(sql_dist: metadata.Distribution) -> dict:
    if sql_dist.version != "0.7.0":
        raise RuntimeError(f"Review sqlcipher3 native dependency version {sql_dist.version}")
    suffix = "pyd" if sys.platform == "win32" else "so"
    modules = list(Path(sql_dist.locate_file("sqlcipher3")).glob(f"_sqlite3*.{suffix}"))
    if len(modules) != 1:
        raise RuntimeError("Cannot identify SQLCipher native extension")
    data = modules[0].read_bytes()
    versions = sorted(set(match.decode("ascii") for match in
                          re.findall(rb"OpenSSL [0-9]+\.[0-9]+\.[0-9]+[^\x00\r\n]{0,40}", data)))
    if not any(version.startswith("OpenSSL 3.5.10 ") for version in versions):
        raise RuntimeError("Review SQLCipher wheel's statically linked OpenSSL license version")
    return {"native_sha256": digest(modules[0]), "embedded_openssl": versions}


def debian_licenses(output: Path) -> dict:
    """Preserve distro notices/source coordinates; actual source delivery is separate."""
    query = subprocess.run(
        ["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n"],
        check=True, capture_output=True, text=True,
    )
    packages, files = [], []
    for line in query.stdout.splitlines():
        binary, version, source, source_version = line.split("\t")
        packages.append({
            "binary_package": binary, "version": version,
            "source_package": source, "source_version": source_version,
            "source_url": f"https://sources.debian.org/src/{quote(source, safe='')}/{quote(source_version, safe='')}/",
        })
        copyright_file = Path("/usr/share/doc") / binary.split(":")[0] / "copyright"
        if copyright_file.is_file():
            files.append(copy_file(copyright_file, output / "debian" / binary / "copyright", output))
    for license_file in sorted(Path("/usr/share/common-licenses").glob("*")):
        if license_file.is_file():
            files.append(copy_file(license_file, output / "debian" / "common-licenses" / license_file.name, output))
    names = {item["binary_package"].split(":")[0] for item in packages}
    if not any(name.startswith("libssl") and (Path("/usr/share/doc") / name / "copyright").is_file()
               for name in names):
        raise RuntimeError("Required Debian native license absent: libssl")
    return {"packages": packages, "license_files": files,
            "source_delivery": "Exact corresponding-source artifact must accompany published image; pointers alone are not a compliance claim."}


def frontend(output: Path) -> list[dict]:
    package = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    expected = {"@fortawesome/fontawesome-free": "6.5.1", "tailwindcss": "4.3.3"}
    for name, version in expected.items():
        if package[f"node_modules/{name}"]["version"] != version:
            raise RuntimeError(f"Review frontend notices for changed {name}")
    headers = [
        (ROOT / "ogygia/static/vendor/fontawesome/css/all.min.css", "Font Awesome Free 6.5.1"),
        (ROOT / "ogygia/static/app.css", "tailwindcss v4.3.3"),
    ]
    for path, expected_header in headers:
        with path.open(encoding="utf-8") as stream:
            if expected_header not in stream.read(512):
                raise RuntimeError(f"Frontend asset version/license header differs from lockfile: {path.name}")
    fontawesome = ROOT / "ogygia/static/vendor/fontawesome/LICENSE.txt"
    return [
        {"name": "Font Awesome Free", "version": expected["@fortawesome/fontawesome-free"],
         "license_file": copy_file(fontawesome, output / "frontend/FontAwesome-LICENSE.txt", output)},
        {"name": "Tailwind CSS", "version": expected["tailwindcss"],
         "license_file": copy_file(UPSTREAM / "TailwindCSS-LICENSE.txt", output / "frontend/TailwindCSS-LICENSE.txt", output)},
        {"name": "Outfit", "use": "source font and outlined wordmark; no font runtime binary",
         "license_file": copy_file(UPSTREAM / "Outfit-OFL.txt", output / "frontend/Outfit-OFL.txt", output)},
    ]


def certifi_source(installed: dict, output: Path) -> dict | None:
    dist = installed.get("certifi")
    if dist is None:
        return None
    base = Path(dist.locate_file("certifi"))
    files = [copy_file(source, output / "sources" / f"certifi-{dist.version}" / source.name, output)
             for source in sorted(base.glob("*.py"))]
    files.append(copy_file(base / "cacert.pem", output / "sources" / f"certifi-{dist.version}" / "cacert.pem", output))
    if len(files) < 2:
        raise RuntimeError("certifi MPL source files missing")
    return {"name": "certifi", "version": dist.version, "license": "MPL-2.0",
            "upstream_source": f"https://pypi.org/project/certifi/{dist.version}/#files", "files": files}


def assemble(output: Path, desktop: bool = False) -> dict:
    terms.check_project()
    output = output.resolve()
    if output == ROOT or ROOT.is_relative_to(output):
        raise RuntimeError("Output must be a dedicated child directory, not the source root or a parent")
    if output.exists() and any(output.iterdir()):
        raise RuntimeError("Output directory must be absent or empty to prevent stale license files")
    provenance = json.loads((UPSTREAM / "upstream-sources.json").read_text(encoding="utf-8"))
    for item in provenance["licenses"]:
        if digest(UPSTREAM / item["file"]) != item["sha256"]:
            raise RuntimeError(f"Upstream notice integrity check failed: {item['file']}")
    packages, installed = package_licenses(output, desktop)
    inventory = {
        "format_version": 1,
        "scope": "Conservative installed build environment license superset, not a shipped-module manifest",
        "platform": sys.platform, "architecture": platform.machine(),
        "python_runtime": python_license(output), "sqlcipher_runtime": sqlcipher_runtime(),
        "python_distributions": packages, "frontend": frontend(output),
        "upstream_licenses": provenance["licenses"],
    }
    if inventory["sqlcipher_runtime"] != {"version": "4.22.0 community", "sqlite_version": "3.55.0"}:
        raise RuntimeError("Review the SQLCipher and SQLite versions bundled in the wheel")
    inventory["sqlcipher_native"] = sqlcipher_native(installed["sqlcipher3"])
    if sys.platform == "win32":
        inventory["windows_native"] = windows_native(installed, provenance, output)
        inventory["windows_native"]["sqlcipher3"] = inventory["sqlcipher_native"]
    elif sys.platform.startswith("linux"):
        inventory["debian"] = debian_licenses(output)
    else:
        raise RuntimeError("Only audited Windows portable and Debian Linux builds are supported")
    for item in provenance["licenses"]:
        copy_file(UPSTREAM / item["file"], output / "upstream" / item["file"], output)
    copy_file(UPSTREAM / "upstream-sources.json", output / "upstream/upstream-sources.json", output)
    inventory["project"] = [copy_file(ROOT / source, output / name, output)
                            for name, source in terms.NOTICES.items() if source in terms.FILES]
    if desktop:
        inventory["release_status"] = "Local test only. Verify native credits, sources and relinking before distribution."
    copy_file(ROOT / "THIRD_PARTY_NOTICES.md", output / "README.md", output)
    inventory["certifi_source"] = certifi_source(installed, output)
    (output / "inventory.json").write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return inventory


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Fresh directory for the generated notice bundle")
    parser.add_argument("--linux-desktop", action="store_true", help="Local Linux desktop test bundle")
    args = parser.parse_args()
    try:
        inventory = assemble(args.output, args.linux_desktop)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Release notice assembly failed: {exc}\n")
    print(f"Assembled notices for {len(inventory['python_distributions'])} Python distributions "
          f"and {inventory['sqlcipher_runtime']['version']}")


if __name__ == "__main__":
    main()
