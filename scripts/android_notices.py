"""Stage Android notices, then compare the packaged APK directly with their sources."""

import argparse
from pathlib import Path
from zipfile import ZipFile

from distribution_terms import check_project

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "ogygia/static"
LICENSES = ROOT / "packaging/licenses"
WEB = ROOT / "mobile/www"

# Paths are relative to the Capacitor web root in both the staging tree and APK.
FILES = {
    "terms.txt": STATIC / "terms.txt",
    "notices/LICENSE": ROOT / "LICENSE",
    "notices/licenses/Ogygia-artwork.txt": ROOT / "licenses/Ogygia-artwork.txt",
    "notices/THIRD_PARTY_NOTICES.md": ROOT / "THIRD_PARTY_NOTICES.md",
    "vendor/fontawesome/LICENSE.txt": STATIC / "vendor/fontawesome/LICENSE.txt",
    "notices/Outfit-OFL.txt": LICENSES / "Outfit-OFL.txt",
    "notices/TailwindCSS-LICENSE.txt": LICENSES / "TailwindCSS-LICENSE.txt",
    "notices/AndroidX-LICENSE.txt": LICENSES / "android/AndroidX-LICENSE.txt",
    "notices/runtime-dependencies.txt": ROOT / "android/runtime-dependencies.txt",
    **{
        f"notices/capacitor-{package}-LICENSE.txt": ROOT / f"node_modules/@capacitor/{package}/LICENSE"
        for package in ("core", "android", "preferences")
    },
    **{
        f"notices/{name}": LICENSES / "android" / name
        for name in ("cordova-android-14.0.1-LICENSE.txt", "cordova-android-14.0.1-NOTICE.txt")
    },
}


def notice_bytes(source: Path) -> bytes:
    data = source.read_bytes()
    if not data.strip():
        raise ValueError(f"Empty Android notice: {source}")
    return data


def stage() -> None:
    for name, source in FILES.items():
        destination = WEB / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(notice_bytes(source))


def verify(apk: Path) -> None:
    with ZipFile(apk) as archive:
        entries = archive.namelist()
        for name, source in FILES.items():
            path = f"assets/public/{name}"
            if entries.count(path) != 1 or archive.read(path) != notice_bytes(source):
                raise ValueError(f"Missing, duplicate or changed Android notice: {path}")
    print(f"Verified {len(FILES)} Android notices in {apk.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--copy", action="store_true", help="Stage notices in mobile/www")
    mode.add_argument("--verify", type=Path, metavar="APK", help="Check packaged notices")
    args = parser.parse_args()
    check_project()
    if args.copy:
        stage()
    else:
        verify(args.verify)
