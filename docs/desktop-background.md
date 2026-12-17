# Local app background operation

Ogygia has separate server and local-app lifetimes. A server/API deployment
continues approved work without interactive sign-in. A local app normally exits
when its window closes. Neither signing out nor changing views is a process exit.

## Two independent local choices

Both choices are **off by default** in Settings → Security:

| Choice | What it permits | What it does not permit |
| --- | --- | --- |
| Keep this app running | Closing the window hides it in a working notification area; its embedded server keeps running | Persistent vault decryption or automatic OS startup |
| Persistent service access | A separately enrolled vault can run services before interactive sign-in on subsequent app starts | Keeping the process alive after Quit, or automatic OS startup |

With neither enabled, unlocking a vault grants in-memory execution authority for
this process only. Approved work can continue after logout while the app runs.
No deployment identity or persisted password envelope is created for this default
local access. Once the process exits, another manual unlock is necessary.

With background running alone enabled, the window can be closed and reopened
through the tray while process-authorized work continues. With persistent access
alone enabled, services can start before sign-in next time, but closing the window
still exits. With both enabled, services start when the user launches Ogygia and
continue while its window is hidden. OS shutdown, process termination and explicit
**Quit** still end execution; durable eligible jobs recover at the next authorized
start. SMTP delivery with an uncertain outcome always retains its review hold.

The process setting lives in `desktop-background.json` beside the per-user
`client-profile.json`, independently of remembered remote credentials. The vault
setting uses a separate local service envelope; an existing server enrollment is
not local consent. See [service setup and restore boundaries](background-services.md).
Changing either switch never changes the other.

## Windows

The native desktop app uses the Windows notification area with **Show Ogygia** and
**Quit Ogygia** actions. A window close is intercepted only when background running
is enabled and the tray is usable. Quit requests ordinary shutdown and waits for
the embedded server to finish; it does not forcibly terminate it after a fixed
five-second wait. Disabling background running surfaces a hidden window.

Restoring from the tray also restores the existing WebView2 control's visibility
and client bounds on the GUI thread, after the outer form leaves its minimized
state. Restoring only the form could leave a white client after repeated
hide/show cycles. This does not reload the page, replace the WebView, or discard
an in-progress form or draft.

No Windows service, scheduled task, startup registry entry or automatic sign-in
is installed by enabling either option. An unavailable tray must leave the
window accessible and report why background running cannot be enabled.

## Linux

The Qt desktop uses `QSystemTrayIcon` with a runtime availability check and a
Show/Quit menu. This works with desktops providing StatusNotifierItem or the
X11 system tray protocol. Desktop/session support matters: GNOME Shell may need
an indicator extension, and a Wayland session cannot be assumed to provide a tray.
The application must detect this, not hide a window on the strength of an OS name.
See [Qt's supported platforms and availability API](https://doc.qt.io/qt-6/qsystemtrayicon.html).

The GTK build needs an AppIndicator/Ayatana implementation and a working desktop
indicator host before close-to-tray can be offered. Until that backend is packaged
and validated, this optional switch is unavailable with an explanation; ordinary
GTK Local/Remote use and graceful window-close exit remain supported. Installing
a desktop extension or enabling a user/system daemon is never automatic.

Linux user-service/autostart integration would be a separate explicit feature,
not a fallback when a tray is missing. A server that must survive desktop logout
belongs in server/API deployment mode with its own service-account lifecycle.

## Android remote access

The current Capacitor app is a **remote client**, not a local SQLCipher server.
Its pause handler locks the interactive client; the remote server keeps processing.

## Manual acceptance

Use only a disposable vault and synthetic provider fixtures.

1. Start the native app with a fresh test profile. Both switches must be off.
   Unlock, start approved work and sign out; it may continue while the app runs.
2. Close the window. The process must exit gracefully. Start again without
   unlocking; local services must not possess durable decryption authority.
3. Enable only background running. Close the window; confirm the process and
   loopback HTTP endpoint remain alive. Use the tray's Show action to reopen.
   Persistent service access must still be off. Quit must stop the process.
4. Enable only persistent access. Restart without signing in; approved eligible
   services may run. Closing the window must still exit because retention is off.
5. Enable both, close/reopen through the tray, then Quit. Also test disabling
   retention while hidden and loss of tray support: the window must remain reachable.
   On Windows, repeat at least ten close/Show cycles, including maximized and
   minimized windows. Confirm the page is painted and controls still respond;
   a surviving HTTP endpoint or accessible DOM alone does not prove this.
6. Check a real Qt Linux desktop with and without its tray host. GTK must explain
   unavailable background retention rather than silently hide. The existing Android
   remote client must leave remote work running after client pause/closure.

After a forced shutdown, preserve WAL files and the encrypted database together.
Do not weaken encryption or change the journal mode to recover a vault.

For a repeatable Windows native runtime check, run with the portable desktop's
Python (including pywebview):

```powershell
.build/windows-portable/venv/Scripts/python.exe scripts/check_windows_tray_lifecycle.py --profile-dir .build/windows-tray-lifecycle --cycles 10 --hold-seconds 60
```

This creates a unique disposable profile, exercises the actual FormClosing and
production Show handlers, checks locked HTTP access, WebView identity, bounds and
preserved document/input state, then quits and waits for server shutdown. During
the final hold, verify painted content and click a control. The JSON receipt and
logs stay inside the run directory. Actual notification-menu selection and
painted pixels remain separate manual/native UI acceptance checks.

Shared SMTP reception and relay use the local background-service
authority; closing the browser or desktop window does not itself revoke opted-in
reception. Explicit service Disable, source Disable and relay-policy controls
retain their documented boundaries. Restore disables copied listeners/policies.
See [unified SMTP accounts and relay](unified-smtp-accounts.md) for setup,
preserved MIME headers and isolated tests.
