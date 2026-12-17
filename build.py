#!/usr/bin/env python3
"""
build.py - Build the Ogygia single-file frontend from source parts.

The source HTML lives in  ogygia/static/src/index.html
JavaScript modules live in ogygia/static/src/js/*.js

The template HTML contains a marker:
    <!-- BUILD:JS -->
which is replaced with the concatenated JS files, wrapped in <script>...</script>.

Usage:
    python build.py                # build once (src → static/index.html)
    python build.py --watch        # rebuild on file changes
    python build.py --split        # split current index.html into src parts

Output: ogygia/static/index.html  (the single file served by FastAPI)
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC_DIR = ROOT / "ogygia" / "static" / "src"
OUT_FILE = ROOT / "ogygia" / "static" / "index.html"
JS_DIR = SRC_DIR / "js"
FRONTEND_ASSETS = [
    ROOT / "ogygia" / "static" / "app.css",
    ROOT / "ogygia" / "static" / "vendor" / "fontawesome" / "css" / "all.min.css",
    ROOT / "ogygia" / "static" / "vendor" / "fontawesome" / "LICENSE.txt",
    ROOT / "ogygia" / "static" / "brand" / "ogygia-mark.svg",
    ROOT / "ogygia" / "static" / "brand" / "ogygia-lockup.svg",
    ROOT / "ogygia" / "static" / "brand" / "ogygia.ico",
    ROOT / "ogygia" / "static" / "brand" / "icon-180.png",
]

# JS files are concatenated in this order
JS_FILES = [
    "js/state.js",       # global state variables
    "js/client-permissions.js", # delegated route authority and UI gates
    "js/utils.js",       # utility functions (api, formatDate, escapeHtml, etc.)
    "js/vault.js",       # vault lock/unlock, tab switching
    "js/accounts.js",    # account CRUD, form handling
    "js/api-keys.js",    # API key management
    "js/folders.js",     # folders, sidebar, navigation
    "js/emails.js",      # email list, search, pagination
    "js/viewer.js",      # email viewer, attachments, reader
    "js/bulk.js",        # bulk selection & actions
    "js/sync.js",        # sync, keyboard shortcuts
    "js/labels.js",      # labels, label management
    "js/export.js",      # export menu
    "js/phantom.js",     # phantom/hidden emails
    "js/actions.js",     # archive, move, spam, delete
    "js/modals.js",      # raw headers, thread, folders, filters
    "js/workspace.js",   # rich queries, saved views, jobs and undo
    "js/outbound.js",    # revisioned drafts, composer, SMTP and own outbox
    "js/outbound-navigation.js", # Drafts/Outbox in the shared sidebar and list
    "js/account-settings.js", # unified Receive (IMAP) / Send (SMTP) editor
    "js/capture.js",     # authenticated SMTP test mailbox configuration and envelope
    "js/settings.js",    # permission-aware unified configuration
    "js/archive.js",     # archive portability and two-phase recovery
    "js/native-back.js", # native Android Back priority and guarded composer close
    "js/init.js",        # init / startup
]

BUILD_MARKER = "<!-- BUILD:JS -->"

# Sequential list of (marker_substring, target_file) for splitting.
# Each marker starts a new section; everything until the next marker
# goes into target_file. Consecutive markers with the same target merge.
_FILE_SPLITS = [
    ("const API = '/api';",           "js/state.js"),
    ("// ── Utility",                 "js/utils.js"),
    ("// ── Tab switching",           "js/vault.js"),
    ("// ── Vault operations",        "js/vault.js"),
    ("// ── Accounts",                "js/accounts.js"),
    ("// ── API Key management",      "js/api-keys.js"),
    ("// ── Account drag-drop",       "js/folders.js"),
    ("// ── Folders",                 "js/folders.js"),
    ("// ── Email list",              "js/emails.js"),
    ("// ── Email viewer",            "js/viewer.js"),
    ("// ── Bulk actions",            "js/bulk.js"),
    ("// ── sync",                    "js/sync.js"),
    ("// ── Keyboard shortcuts",      "js/sync.js"),
    ("// ── Labels",                  "js/labels.js"),
    ("// ── Label management",        "js/labels.js"),
    ("// ── Search scope",            "js/export.js"),
    ("// ── Export",                   "js/export.js"),
    ("// ── Phantom",                 "js/phantom.js"),
    ("// ── Archive / Move",          "js/actions.js"),
    ("// ── Raw headers",             "js/modals.js"),
    ("// ── Thread view",             "js/modals.js"),
    ("// ── Folder creation",         "js/modals.js"),
    ("// ── Filters",                 "js/modals.js"),
    ("// ── Vault file browser",      "js/modals.js"),
    ("// ── Init",                    "js/init.js"),
]


def build() -> None:
    """Build src/ → static/index.html."""
    terms = ["LICENSE", "licenses/Ogygia-artwork.txt", "packaging/licenses/Outfit-OFL.txt",
             "packaging/licenses/TailwindCSS-LICENSE.txt", "ogygia/static/vendor/fontawesome/LICENSE.txt"]
    OUT_FILE.with_name("terms.txt").write_text(
        "\n\n".join(f"{name}\n\n{(ROOT / name).read_text(encoding='utf-8')}" for name in terms),
        encoding="utf-8", newline="\n",
    )
    missing_assets = [path for path in FRONTEND_ASSETS if not path.is_file()]
    if missing_assets:
        missing = ", ".join(str(path.relative_to(ROOT)) for path in missing_assets)
        print(f"ERROR: frontend assets are missing: {missing}")
        print("Run `npm ci` and `npm run build:assets`.")
        sys.exit(1)

    template = (SRC_DIR / "index.html").read_text(encoding="utf-8")

    external_runtime = re.search(
        r"<(?:script|link)\\b[^>]+(?:src|href)=[\"']https?://",
        template,
        flags=re.IGNORECASE,
    )
    if external_runtime:
        print("ERROR: external script or stylesheet references are not allowed in the desktop UI")
        sys.exit(1)

    if BUILD_MARKER not in template:
        print(f"ERROR: {BUILD_MARKER} marker not found in {SRC_DIR / 'index.html'}")
        sys.exit(1)

    parts: list[str] = []
    for js_name in JS_FILES:
        js_path = SRC_DIR / js_name
        if not js_path.exists():
            print(f"  WARN: {js_name} not found, skipping")
            continue
        parts.append(f"    // ═══ {js_name} ═══")
        parts.append(js_path.read_text(encoding="utf-8").rstrip())
        parts.append("")

    js_block = "    <script>\n" + "\n".join(parts) + "\n    </script>"
    output = template.replace(BUILD_MARKER, js_block)

    OUT_FILE.write_text(output, encoding="utf-8")
    lines = output.count("\n") + 1
    print(f"  Built {OUT_FILE.relative_to(ROOT)} ({lines} lines)")


def split() -> None:
    """Split current index.html into src/index.html + src/js/*.js modules."""
    if not OUT_FILE.exists():
        print(f"ERROR: {OUT_FILE} not found.")
        sys.exit(1)

    content = OUT_FILE.read_text(encoding="utf-8")
    lines = content.split("\n")

    # Find the main <script> block (the large one after all HTML)
    js_start = None
    js_end = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "<script>" and i > 100:
            js_start = i
        if stripped == "</script>" and js_start is not None and i > js_start:
            js_end = i
            break

    if js_start is None or js_end is None:
        print("ERROR: Could not find the main <script>...</script> block.")
        sys.exit(1)

    # Extract JS lines (without the <script> tags)
    js_lines = lines[js_start + 1 : js_end]

    # Build HTML template: everything before/after the script, with BUILD:JS marker
    html_before = "\n".join(lines[:js_start])
    html_after = "\n".join(lines[js_end + 1 :])
    template = html_before + "\n    " + BUILD_MARKER + "\n" + html_after

    # Create directories
    SRC_DIR.mkdir(parents=True, exist_ok=True)
    JS_DIR.mkdir(parents=True, exist_ok=True)

    # Write template
    (SRC_DIR / "index.html").write_text(template, encoding="utf-8")
    print(f"  Created {(SRC_DIR / 'index.html').relative_to(ROOT)}")

    # Find all marker positions in the JS lines
    boundaries: list[tuple[int, str]] = []  # (line_index, target_file)
    for marker, target in _FILE_SPLITS:
        for j, jl in enumerate(js_lines):
            if marker in jl:
                # Skip if a later marker already claims this line
                if not any(b[0] == j for b in boundaries):
                    boundaries.append((j, target))
                break

    # Sort by line number
    boundaries.sort(key=lambda x: x[0])

    # Handle the closeModal utility section (second "// ── Utility")
    # It appears between Filters and Vault file browser → should go to modals.js
    # The sequential matching above handles this: the first "// ── Utility" matches
    # utils.js, and "// ── Vault file browser" matches modals.js. The second
    # "// ── Utility" at line ~2282 isn't matched because we break on first match.
    # So those lines naturally fall into the modals.js range. Good.

    # Group consecutive ranges into files
    file_contents: dict[str, list[str]] = {}
    for idx, (start, target) in enumerate(boundaries):
        end = boundaries[idx + 1][0] if idx + 1 < len(boundaries) else len(js_lines)
        section_lines = js_lines[start:end]

        # Remove common leading indentation (4 spaces from <script> block)
        cleaned = []
        for sl in section_lines:
            if sl.startswith("    "):
                cleaned.append(sl[4:])
            else:
                cleaned.append(sl)

        if target not in file_contents:
            file_contents[target] = []
        else:
            file_contents[target].append("")  # blank line between merged sections
        file_contents[target].extend(cleaned)

    # Also capture any lines before the first marker as part of state.js
    if boundaries and boundaries[0][0] > 0:
        pre_lines = js_lines[: boundaries[0][0]]
        cleaned = []
        for sl in pre_lines:
            if sl.startswith("    "):
                cleaned.append(sl[4:])
            else:
                cleaned.append(sl)
        # Strip trailing blank lines
        while cleaned and not cleaned[-1].strip():
            cleaned.pop()
        if cleaned:
            first_file = boundaries[0][1]
            if first_file in file_contents:
                file_contents[first_file] = cleaned + [""] + file_contents[first_file]
            else:
                file_contents[first_file] = cleaned

    # Write JS files
    for js_name in JS_FILES:
        if js_name not in file_contents:
            print(f"  WARN: no content found for {js_name}")
            continue

        content_lines = file_contents[js_name]
        # Strip trailing blank lines
        while content_lines and not content_lines[-1].strip():
            content_lines.pop()

        js_path = SRC_DIR / js_name
        js_path.write_text("\n".join(content_lines) + "\n", encoding="utf-8")
        line_count = len(content_lines)
        print(f"  Created {js_path.relative_to(ROOT)} ({line_count} lines)")

    print(f"\n  Split complete! {len(file_contents)} JS modules created.")
    print(f"  Run `python build.py` to rebuild from source.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Ogygia frontend")
    parser.add_argument("--watch", action="store_true", help="Rebuild on changes")
    parser.add_argument("--split", action="store_true",
                        help="Split current index.html into src/ parts")
    args = parser.parse_args()

    if args.split:
        print("Splitting index.html into source modules…")
        split()
        return

    print("Building Ogygia frontend…")
    build()

    if args.watch:
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            print("Install watchdog for --watch:  pip install watchdog")
            sys.exit(1)

        class Handler(FileSystemEventHandler):
            def on_modified(self, event):
                if event.src_path.endswith((".html", ".js", ".css")):
                    print(f"\n  Changed: {event.src_path}")
                    try:
                        build()
                    except Exception as e:
                        print(f"  Build error: {e}")

        observer = Observer()
        observer.schedule(Handler(), str(SRC_DIR), recursive=True)
        observer.start()
        print(f"Watching {SRC_DIR} for changes… (Ctrl+C to stop)")
        try:
            import time
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            observer.stop()
        observer.join()


if __name__ == "__main__":
    main()
