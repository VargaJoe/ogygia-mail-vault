Ogygia Mail Vault - Windows Portable
====================================

Alpha 0.2.0-alpha.4: intended for testers, not a stable release.
Requires 64-bit Windows 10/11, Microsoft Edge WebView2 Runtime and .NET
Framework 4.8. Python and SQLCipher are bundled; no Python installation is needed.
The executable is not Authenticode-signed.

Before opening an existing vault, use Archive & Recovery to make an encrypted
whole-vault backup with the old app, and preserve its password. This app uses
schema 21; older apps cannot safely open a migrated vault. To roll back, use
the old app with a separate copy of the pre-upgrade backup.
If the old build has no backup screen, stop it and preserve a complete cold
copy of its encrypted data directory, including vault/key sidecars and service
identity, before opening the new app.

ALPHA-TESTING.md contains installation and synthetic SMTP test instructions.
LICENSE, THIRD_PARTY_NOTICES.md and notices/ contain redistribution notices.

Start the application by double-clicking Ogygia.exe.

The application opens in its own desktop window. Vault files are stored in
the data folder next to Ogygia.exe. Runtime logs are written to the logs
folder, which is created automatically on first start.

Keep the whole Ogygia folder together when moving it to another computer.
Do not run the application directly from inside the ZIP archive.

Remote connection profile
-------------------------

After a successful remote sign-in, Ogygia remembers the server URL, vault name,
and optional custom DNS server separately for each Windows user in:

%LOCALAPPDATA%\Ogygia\client-profile.json

Choose Owner (master password) or API key (delegated access). Create the API key
in Ogygia's key-management UI, with the intended permissions and email accounts.
The app renders its packaged local UI; delegated requests use the /agent API.

The owner password or API key is saved only if you explicitly select
"Remember sign-in on this device". Windows DPAPI protects it for the
current Windows user. A remembered sign-in automatically reconnects and shows
mail on app startup and normal foreground return. Another Windows user gets a
separate profile and cannot decrypt this credential. Remote session tokens are
never saved. Offline errors retain the saved sign-in; invalid credentials stop
automatic retries. Lock/sign out suppresses immediate reconnect. Use "Forget
saved sign-in" in the app to remove the profile and protected credential.

Opening a vault from the command line
-------------------------------------

Ogygia.exe "D:\Mail\personal.cbox"

This selects the given vault and opens its password screen. Ogygia does not
change Windows file associations itself. A future installer or a manual file
association can use the command above with "%1" as the selected file path.

Keep LICENSE, licenses/Ogygia-artwork.txt, THIRD_PARTY_NOTICES.md and the notices directory with this package. See LICENSE before sharing copies.
