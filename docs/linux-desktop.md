# Linux native desktop

Ogygia's Linux desktop uses the same frontend and FastAPI loopback backend as the
Windows portable app. Local Vault opens/creates an encrypted `.cbox`; Remote
Server connects from the bundled UI without navigating to the remote website.
Owner and delegated API-key login use the existing permission model. This is a
native window through pywebview: GTK3/WebKit2 4.1 on ARM64 by default, or modern
Qt6 WebEngine/PySide6 on x86-64 by default. It does not navigate to the server UI.

Background running and persistent service access are separate, default-off
options. Qt can retain the process through a verified notification-area host;
without a working tray it must keep the window reachable. GTK retention is not
offered until an indicator backend is packaged and validated. Closing the app
normally exits its embedded server; a separate remote server is unaffected.
See [local background lifecycle and Linux/Android assessment](desktop-background.md).

## Build and compatibility

Build on Linux for the target CPU architecture. Python 3.10+, a compiler, SQLCipher
4 with FTS5/trigram, the development headers needed by pysqlcipher3, and the selected
renderer system libraries are required. Debian 13's SQLCipher packages are suitable; many older
Debian/Ubuntu repositories provide SQLCipher 3 and fail the required preflight.
The script deliberately refuses to package a plain SQLite or incompatible engine.

On Debian 13, the usual dependencies are:

```bash
sudo apt-get install python3-venv python3-dev build-essential pkg-config libsqlcipher-dev \
  libgl1 libegl1 libopengl0 libdbus-1-3 libnss3 libnspr4 libasound2t64 \
  libxkbcommon0 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
  libxcb-keysyms1 libxcb-render-util0 libxcb-xinerama0 libxcomposite1 libxdamage1 \
  libxrandr2 libxtst6 fonts-dejavu-core
python3 scripts/build_linux_portable.py
```

Qt's [Linux requirements](https://doc.qt.io/qt-6/linux-requirements.html) and
[pywebview installation guidance](https://pywebview.flowrl.com/guide/installation)
explain the host dependencies. GNOME Keyring or another Secret Service provider
is needed only for optional remembered login. D-Bus and a logged-in graphical
session must be available for that feature.

### Raspberry Pi: Debian 12 Bookworm, ARM64

Use the **aarch64/ARM64** package built on Bookworm/glibc 2.36 for a Raspberry Pi running this baseline.
It uses the distribution's security-maintained WebKit runtime. Qt's current ARM64
wheels require glibc 2.39; pinning an old Chromium just to lower that requirement
is intentionally avoided. This is the same app and Local/Remote functionality.
The Pi needs a graphical desktop; a console-only installation cannot display it.

```bash
sudo apt-get install python3-venv python3-dev python3-gi python3-gi-cairo \
  gir1.2-gtk-3.0 gir1.2-webkit2-4.1 libwebkit2gtk-4.1-0 \
  gnome-keyring dbus-user-session
```

Provision a SQLCipher 4 FTS5/trigram binding first: Bookworm's system SQLCipher 3
is insufficient. An isolated pre-provisioned Python environment can use a verified
`sqlcipher3` binary binding; the build preflight checks the actual engine. GTK
uses a `--system-site-packages` venv to access the apt-provided GI/cairo modules.
It does not attempt to compile a newer PyGObject against Bookworm's older GI API.

```bash
python3 scripts/build_linux_portable.py --renderer gtk \
  --python /path/to/provisioned/python --skip-dependency-install
```

A typical Manjaro desktop PC uses a separate **x86_64** package; verify its actual
`uname -m` and `getconf GNU_LIBC_VERSION`. It can also use `--renderer gtk` with its
distribution's GTK3/GObject introspection/WebKit2 4.1 packages, or the default Qt
package. No distro-specific product or different vault format is introduced.

The script creates `.build/linux-portable/venv`, runs the complete Python suite,
rebuilds the frontend, invokes the shared `ogygia.spec`, then checks frozen HTTP
startup and `.cbox` argument handling. Python, SQLCipher and app assets are
included in an onedir archive. Qt builds also include Qt WebEngine and its
helper/resources. GTK builds use the distribution's WebKit2 4.1 runtime; install
its package on the target and keep it updated through the OS package manager.
Compatible GI typelibs (introspection data), GI/cairo Python extension modules
and Python itself are bundled. GTK/WebKit/GLib shared libraries and WebKit helper
executables remain external so OS security updates reach the actual renderer.
Thus a minimal target with GTK3 and libwebkit2gtk-4.1-0 does not need the separate
WebKit GIR development package or a matching system Python installation. The CPU,
build-host glibc baseline, test status and SHA-256 are recorded in a JSON receipt.
The noninteractive package smoke test does not prove GUI rendering or keyring use;
those require the graphical checks below.

An already provisioned environment can be used without creating an empty venv:

```bash
python3 scripts/build_linux_portable.py --python /usr/local/bin/python \
  --skip-dependency-install --output-root /out
```

That environment must contain the app dependencies, PyInstaller, pywebview and
SecretStorage, plus PySide6/QtPy/WebEngine for Qt or GI/cairo/GTK3/WebKit2 4.1 for GTK.
Use `--renderer gtk` for Pi; without an explicit option, ARM64 selects GTK and
x86-64 selects Qt. The frozen distribution reads its bundled renderer selection;
`OGYGIA_DESKTOP_RENDERER=gtk|qt` or `PYWEBVIEW_GUI` is an explicit override that
still requires the corresponding installed/bundled runtime. Either `pysqlcipher3` or `sqlcipher3` is accepted,
as long as `scripts/check_sqlcipher_runtime.py` confirms SQLCipher 4 and FTS5/trigram.
The spec collects the binding actually selected by storage. The optional
`--skip-tests` flag is for a source tree verified separately and is recorded as a
skip in the receipt; it does not bypass SQLCipher or packaged-startup checks.

Packages require the target architecture and a glibc at least as new as the build
baseline, plus compatible host display/OpenGL libraries. A Debian 13/glibc 2.41
build is **not** an Ubuntu 24.04/Mint 22/Debian 12 compatibility claim. Alpine/musl,
32-bit Raspberry Pi/ARMv7, real Wayland sessions and other distributions need
their own build/validation. ARM64 and x86-64 archives are not interchangeable. An Xvfb container proves a Linux X11 runtime, not a physical
machine's graphics stack. Run as a regular user; do not disable Chromium's sandbox
for normal usage.

## Extract, launch and keep data

Extract the complete `Ogygia` folder and launch `./Ogygia`. Keep `_internal` beside
it. Local encrypted vaults live under `data/`, logs under `logs/`, as on Windows.
Set `OGYGIA_VAULT_DIR` / `OGYGIA_LOG_DIR` if the extraction location is read-only.
One existing `.cbox` can be passed as a quoted positional argument. The companion
`.cbox.keys` file is also needed when moving an existing vault.

Optional application-menu registration uses the system's Python 3:

```bash
python3 /permanent/location/Ogygia/install-desktop.py
```

The installer writes only the current user's
`$XDG_DATA_HOME/applications/ogygia.desktop` (default `~/.local/share/applications`).
It references the extracted executable and icon; move the package first and rerun
the installer if its path changes. Remove that desktop file to unregister. It does
not register a system-wide MIME/file association or require sudo.

## Native bridge and content security policy

The Linux build pins pywebview 6.2.1. Its upstream API generator uses dynamic
Function construction and delivers Python results through eval; Qt/WebKit reject
those operations under Ogygia's existing strict CSP. `ogygia/desktop_bridge.py`
appends an ordinary-closure API generator before upstream finish.js and passes
only the internal Python result callback through `run_js`. The public
`Window.evaluate_js` behavior, app/email CSP and server responses remain unchanged.
The shim checks the exact pywebview version and fails explicitly on an unreviewed
upgrade. Its JavaScript asset is bundled beside the Python module. Node regression
tests disable dynamic string compilation and exercise JSON/varargs, nested API
methods, success/error promises and callback cleanup. Python tests exercise the
original pinned upstream callback implementation with direct result delivery.

## Optional protected saved login

Non-secret metadata lives at `$XDG_CONFIG_HOME/Ogygia/client-profile.json`, normally
`~/.config/Ogygia/client-profile.json`. Explicit Remember login stores the owner
password or API key in the **existing unlocked default Secret Service collection**.
The JSON contains an opaque random reference and no password/key. Attributes bind
the item to the server, vault and credential kind. Ogygia calls SecretStorage
directly; it never selects arbitrary keyring plugins or writes a plaintext fallback.
See the [SecretStorage API](https://secretstorage.readthedocs.io/en/latest/collection.html).
The provider controls protection at rest. Applications running as the same logged-in
user may access an unlocked desktop keyring.

If the provider, session bus or unlocked default collection is unavailable, saved
login fails clearly; ordinary sign-in without remembering still works. Ogygia does
not create collections or block its startup worker on a keyring unlock prompt.
Unlock the keyring through your desktop and retry. Loading an unavailable/missing
secret retains the connection metadata and asks for credentials. Bearer tokens
remain in memory. Sign out/Lock suppresses immediate reconnect.

Forget saved sign-in, replacing a profile, and turning Remember off remove the
old Secret Service item before losing its reference. If deletion fails, Ogygia
retains the old profile and reports failure, so unlock/retry Forget is possible.
If disk replacement subsequently fails after deletion, metadata survives but its
old secret may already be gone: sign in again. A newly created item is removed
when saving its profile fails. Do not manually delete a profile before Forget;
otherwise remove its orphaned Ogygia item in the desktop keyring manager.

## Manual smoke checklist

Use the exact archive named in the build receipt and disposable vault/server data.

1. Extract to a path containing spaces; launch as a regular desktop user. Check
   the native window, icon/menu entry and Local Vault / Remote Server choices.
2. Local: create an encrypted vault, unlock, relaunch and reopen it; open one
   existing `.cbox` by argument. Verify its password and `.cbox.keys` still apply.
3. Remote: connect to a compatible server with owner credentials, then a scoped
   API key; check read-only restrictions and that no local vault was created.
4. With a disposable unlocked Secret Service session, opt into Remember for owner
   and key separately; cold restart restores each login. Confirm JSON contains no
   password/key. Lock/sign out must suppress immediate reconnect.
5. Forget must remove both the profile and Secret Service item. Repeat with a
   locked/unavailable keyring: ordinary login works without remembering, saving
   fails, and Forget reports failure while retaining metadata for an unlock/retry.
6. In both Local and Remote modes, open the single Settings gear. Check Archive &
   Recovery and Mail operations, then import a disposable EML with preview and
   explicit commit. Export it, compare the MIME bytes, and validate a backup before
   separately confirming restoration into a new vault. Never use a real mail vault
   for this smoke test.

A focused real-provider test is available only when explicitly enabled in a
**disposable** graphical/session-bus environment:

```bash
OGYGIA_TEST_SECRET_SERVICE=1 python3 -m unittest \
  tests.test_linux_credentials.RealSecretServiceTests -v
```

Mock tests cover profile binding, secure fail-closed behavior, replacement,
forget/remember-off cleanup, missing items and failed disk writes. They do not
replace the real Qt/Secret Service checks above.

## Headless GTK rendering

If WebKit shows a blank view while JavaScript and HTTP still work, try the
software renderer for a single launch. The normal launcher leaves this
setting unchanged.

```bash
WEBKIT_DISABLE_DMABUF_RENDERER=1 ./Ogygia
```

WebKit tracks [blank views in its DMA-buf rendering path](https://bugs.webkit.org/show_bug.cgi?id=291332).
Keep this driver/rendering check distinct from authentication, archive or vault
storage failures. Linux native form controls use the app's dark color scheme.
