# Background service lifecycle

Ogygia is an email client that runs as a server or as a local desktop app.
Signing in, signing out, locking the vault and opening or closing views control
interactive access. They do not stop approved background work. Browser polling
only observes work; the hosting process must remain running. Closing a local
app normally stops its embedded server. Its separate, default-off background
running option instead hides the window in a working notification area, with
Show/Quit actions. A remote client's departure does not stop its server.
See [desktop choices and platform assessment](desktop-background.md).
Optional [SMTP test capture](smtp-test-capture.md) uses the same background
authority and explicit Disable boundary; signing out does not stop reception.
The same lifecycle governs [opt-in IMAP IDLE monitoring](mail-providers.md)
independently of the autosync timer.

## Deployment authority and initial setup

In **server/API mode**, the first owner sign-in after this upgrade enrolls the
vault for background services. Subsequent server starts need no owner sign-in.
In **local desktop mode**, durable service access is **off by default**. Manual
unlock grants a separate in-memory handle only for this process: approved work
continues through logout, without creating a deployment identity or persisting
a password envelope. A fresh local process must wait for manual unlock unless
the owner explicitly enabled **Persistent service access**. Keeping the app
running in the background is an independent option and never grants this access.
No interactive session is retained or renewed in either mode.

For durable access, a separate deployment X25519 key decrypts a password envelope in the vault's
key sidecar. The encrypted database, provider credentials, job checkpoints and
staged archives remain in SQLCipher. The deployment key cannot be used as an
agent HTTP bearer and is never returned by an API.

The deployment identity defaults to
`OGYGIA_VAULT_DIR/.ogygia-service/identity.json`. Alternatively set
`OGYGIA_SERVICE_IDENTITY` to an absolute private file path before startup. The
parent directory must be writable during first setup. Windows encrypts the
private key using CurrentUser DPAPI; run subsequent starts under the same OS
identity. Headless Linux stores the private key in a mode-0600 file inside a
mode-0700 directory, protected by the service OS account. No desktop keyring or
interactive login is required on Linux. Restrict access to this directory: its
key grants background decryption authority to the enrolled vaults. Do not put
it in source control, logs, images or ordinary vault backups.
Run one server process/worker for each vault deployment; independent concurrent
servers sharing the same vault files are not supported.

Persist the identity directory and the vault directory across ordinary server
or container restarts. The standard `/data` data mount includes the default
identity directory. A missing identity does not make encrypted data readable;
it requires owner setup. An unreadable or unsupported identity is never silently
overwritten. Interactive sign-in remains available and the service status shows
unavailable until the deployment credential is repaired. A failed open is retried
every five seconds without requiring a user session.

Existing server vaults need one owner sign-in to create their deployment envelope. Once
enrolled, cold server startup opens an independent service handle before any
user signs in. Normal password changes reseal the deployment envelope and refresh
that handle. This changes no delegated-key grants or account opt-ins. Up to 32
vaults can be active per process; archive batches, indexing and outbox
workers retain their bounded limits.

Local explicit enrollment uses `local_background_service` in the key sidecar
and a separate `local_vaults` registry in the protected identity file. Server
enrollment uses `background_service` / `vaults`. Server credentials never imply local consent.
Local consent is bound to this deployment key and canonical vault path. Moving
the vault or losing the key requires a new explicit local opt-in; owner unlock
alone only grants process-memory access. Password changes reseal both durable
envelopes and invalidate old process handles through a nonsecret generation.
Run the desktop launcher to select local mode (`OGYGIA_DESKTOP_MODE=1`); ordinary
server/API startup remains server mode.

## Controls and authority

Owner **Settings → Security → Background services** shows enabled/running state
and provides explicit Enable/Disable controls. The same owner-only controls are
`GET /api/services` and `PUT /api/services` with `{"enabled":true}` or
`{"enabled":false}`. Agent grants do not imply authority over this deployment
credential. In server mode, a disabled service remains disabled after owner login and restart.
For local mode the section is **Persistent service access**. Disabling it removes
the local recoverable password and stops current service dispatch, without
changing the independent server enrollment or tray setting. A later deliberate
owner unlock may grant new process-only authority; it does not re-enable durable
access. `GET /api/services` reports `mode`, `enabled`, `running` and
`authentication` (`deployment-key`, `process-memory`, or `none`), so default-off
persistence is not confused with an inability to finish work in a running app.
Disabling stops new automatic dispatch and scheduled workers at their cooperative
stop boundaries. Already accepted SMTP DATA is handled conservatively, and an
explicitly started independent operation retains its own connection lifecycle.
Use its job cancellation control when cancellation is intended.
Each coordinator dispatch is bound to the current service handle and credential.
Disable cannot return and then have an older archive batch start a new outbox or
index worker. Re-enabling the same vault grants a new handle; an old coordinator
pass cannot dispatch through it or detach it. Long archive batches do not hold
the process-wide service-control lock.

Owner and delegated schedules read the service registry rather than the owner
session registry. Account enablement, schedule enablement, issuer grants and
account scopes are rechecked before worker acceptance. Agent sync checks live
authority between bounded provider operations. Provider write permission, fresh
account opt-ins and provider identity are checked before post-import writes.
Schedule status uses `service_unavailable` when no authorized service exists;
logout is never a pause reason.

The server advances accepted archive preview/import/export transactions in
batches of at most 100 messages, up to four active archive jobs per tick. Preview
only reaches `ready`: importing still requires the separate explicit Commit
action. Missing upload bytes cannot be processed after a client closes. Once
bytes and the necessary approval have been accepted, the server continues
without the view. Every batch rechecks the original principal and current scope;
revocation/narrowing cannot fall back to owner access. Cancel/retry checkpoints
and the existing staging TTL/quotas remain in force.

The search indexer owns its own storage handle and connection. Closing its creator
does not close the worker. Maintenance/rekey uses explicit path-wide index stop,
and temporary restore handles are stopped before publication or removal.

The outbox periodically drains durable `queued` work through its bounded pool.
Capacity saturation leaves work queued. Expired pre-DATA `preparing` leases
return to that queue; expired `submitting` becomes `delivery_unknown` and is
never automatically replayed. An interrupted worker's lease may need to expire
before recovery. Failed submissions and `awaiting_unlock` review holds retain
their explicit controls. Authorization is checked again before SMTP DATA.

## Restore is a separate activation boundary

New-vault restore removes both server/local deployment envelopes, writes a disabled service
marker, disables restored schedules/provider writes and holds copied sends and
active archive work for review. Merely opening the restored vault does not
enroll it. Explicitly enable its background service and separately review and
activate individual restored tasks; enabling the service alone does not release
their holds. The original deployment identity is not part of the backup.

## Verification and manual smoke

Use synthetic accounts and recipients, never personal mail. From the repository:

```powershell
$env:TEMP = (Resolve-Path .build).Path
$env:TMP = $env:TEMP
& python -m unittest discover -s tests -p test_background_services.py
& python -m unittest discover -s tests -p test_background_services_http.py
```

The HTTP acceptance uses real SQLCipher, loopback IMAP and a new uvicorn process.
It waits through real schedule intervals, logout and session expiry; restarts
with unfinished accepted archive jobs and pending index work; then verifies mail,
download checksums, index results and subsequent schedule executions while the
owner remains logged out. The separate outbound suite uses loopback SMTP/IMAP
to verify queue capacity/restart recovery and uncertain DATA exclusion.

Browser acceptance:

The automated browser acceptance uses a disposable SQLCipher vault and Edge:

```powershell
pwsh -NoProfile -File scripts/check_outbound_browser.ps1 -Scenario archive
```

It uploads and previews a synthetic 1,005-message MBOX, verifies preview has no
mail effect, commits through the UI, changes the Settings tab and closes the
entire browser. A separate HTTP observer uses GET status requests until the
server completes the import. A UI-created segmented export also finishes after
the browser closes, and every downloaded part's SHA256 is verified. Neither the
UI nor the observer sends `/advance` requests. Results and screenshots are kept
in the new ignored `.build/archive-browser-*/archive-browser-evidence.json` run
directory. The wrapper uses run-local temporary files and stops only its own
fixture/browser process trees. Closing the browser is proved by terminating its
owned process and checking its exit and disconnection, including abrupt departure.
The fixture briefly delays archive dispatch, automatically releasing it after
ten seconds. Immediately after browser exit the test requires unfinished import
and export checkpoints, then observes real server batches finish. No client
request releases the barrier; it cannot pass simply because work finished before
the browser closed.

For a manual check:

1. Start an isolated server/vault, sign in once and verify Background services
   says enabled and running. Configure owner and scoped-agent schedules.
2. Upload a synthetic MBOX; run preview. Verify no imported mail before Commit.
   Commit, switch to Security, then close the browser tab. Reopen later and verify
   all mail was imported. Create an export and repeat the close/reopen check.
3. Sign out, wait for both schedules, and restart the server. Before signing in,
   use the scoped agent to verify new scheduled jobs and indexed mail.
4. Explicitly disable a schedule/service, narrow/revoke an agent grant or cancel
   a job. Verify this control takes effect; signing out alone must not do so.
5. Restore a backup into a new name. Verify services, schedules and copied sends
   remain held until explicitly reviewed and activated.

After an unexpected shutdown, preserve all vault and WAL files. Follow the
[recovery guide](archive-recovery.md) before resuming work.

Shared SMTP endpoints and capture relay use this same service authority. Project
AUTH selects a mailbox; capture plus its relay decision commit in SQLCipher,
then the existing outbox drains independently of browser logout. Relay is
default-off; the optional per-project automatic switch covers only new events.
Restore disables copied listeners and relay policies and holds pending outbound
work. See [unified SMTP accounts and relay](unified-smtp-accounts.md).
