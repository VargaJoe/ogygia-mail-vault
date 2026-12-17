Ogygia Mail Vault - Linux native desktop alpha

Extract the complete Ogygia folder and run ./Ogygia as your normal desktop user.
Keep _internal next to Ogygia. No separate Python installation is needed.
The local frontend offers Local Vault and Remote Server, owner and API-key login.
Vaults: ./data; logs: ./logs. Keep this folder writable, or set OGYGIA_VAULT_DIR
and OGYGIA_LOG_DIR to writable directories. An existing .cbox may be passed as
one quoted argument. Moving an existing vault also requires its .cbox.keys file.

Optional application-menu registration: python3 install-desktop.py
Run this only after moving the extracted folder to its permanent location.
To unregister, remove ~/.local/share/applications/ogygia.desktop (or the
corresponding XDG_DATA_HOME path). No system-wide installer or sudo is used.

Use a graphical Linux desktop with glibc compatible with the build host.
The Python runtime and application are bundled. Qt packages bundle Qt6/PySide6
WebEngine; GTK packages require the maintained system GTK3/WebKit2 4.1 runtime.
System display/OpenGL/font libraries must be available. See repository
docs/linux-desktop.md for dependencies and validation scope. The aarch64 GTK
build supports Debian 12 Bookworm/glibc 2.36 on a 64-bit graphical Raspberry Pi;
the x86_64 package is a separate architecture build for desktop PCs/Manjaro.
Check the actual archive name and build receipt for the delivered glibc baseline.
Do not run as root or disable the Chromium sandbox for everyday use.

Remember sign-in is optional. On Linux it requires an existing unlocked default
Secret Service collection in your desktop session (e.g. GNOME Keyring).
Connection metadata lives at $XDG_CONFIG_HOME/Ogygia/client-profile.json,
defaulting to ~/.config/Ogygia/client-profile.json. Passwords/API keys are stored
only in Secret Service, never plaintext in that file. If the keyring is locked
or unavailable, sign in without remembering; unlock it before Forget saved
sign-in so Ogygia can delete both the secret and profile. OS-user protection
comes from your configured Secret Service provider; other apps running as the
same desktop user may access its unlocked keyring. Bearer tokens stay in memory.

Keep LICENSE, licenses/Ogygia-artwork.txt, THIRD_PARTY_NOTICES.md and notices with the extracted application. The menu installer uses this directory in place. Review native library and source requirements before redistribution.
