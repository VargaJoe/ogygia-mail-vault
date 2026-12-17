# Ogygia Mail Vault

A self-hosted, encrypted email client inspired by [Calypso 3 Mail Client](https://en.wikipedia.org/wiki/Calypso_(email_client)) and [KeePass](https://keepass.info/).

Store mail in an encrypted `.cbox` vault for offline use. Before moving a vault, follow the [backup instructions](docs/alpha-testing.md#back-up-before-upgrading) to preserve all required files.

The **0.2.0-alpha.4** tester package covers Windows portable and self-hosted
Docker. See the [alpha installation,
backup and testing guide](docs/alpha-testing.md) for the release scope and
compatibility limits. Linux desktop and Android build instructions are for development.

## Key Features

- **Agent Mail Workspace** — Shared scoped search, smart folders, durable sync jobs,
  cooperative stop/retry, autosync, batch previews, undo and an agent change feed.

- **Encrypted local storage** — SQLCipher-backed vault file, protected by a master password (like a KeePass `.kdbx` for email)
- **Multi-account** — Store multiple IMAP accounts in a single vault; credentials are encrypted alongside your mail
- **IMAP sync** — Downloads emails from Gmail, Outlook, or any IMAP server
- **SMTP test mailboxes** — Optional authenticated, shared-port SMTP for project
  and environment tests, with encrypted storage, envelope/Bcc inspection and
  run-scoped API waits/cleanup. Unified account setup and default-off controlled
  relay preserve original MIME. See [setup](docs/smtp-test-capture.md) and
  [shared SMTP and relay](docs/unified-smtp-accounts.md).
- **Per-account sync settings** — Choose what happens on the server after sync: do nothing (default), mark as read, or archive
- **Offline-first** — Read and search your entire mailbox without internet
- **Portable web UI** — Clean two-pane Calypso-style interface, accessible from any device on your network
- **Docker-ready** — Single container deployment with persistent vault volume
- **Windows portable desktop** — Native WebView2 window in a self-contained PyInstaller folder
- **Linux native desktop** — Native GTK/WebKit or bundled Qt6 window with the same Local Vault / Remote Server choice
- **Remote client mode** — Keep the local UI while all vault and mailbox work runs through a remote Ogygia API
- **Independent background services** — Approved sync schedules, archive jobs,
  indexing and queued sends continue after sign-out or view closure while the
  hosting process runs. Server enrollment enables unattended cold starts.
  Local apps have separate, default-off [background-running and persistent-access
  choices](docs/desktop-background.md). See [setup, controls and recovery](docs/background-services.md).

## Architecture

```
┌─────────────────────────────────────────────────┐
│                  Web Browser                     │
│          (Tailwind CSS + vanilla JS)             │
└────────────────────┬────────────────────────────┘
                     │ HTTP / JSON
┌────────────────────┴────────────────────────────┐
│               FastAPI Server                     │
│         (localhost:8000 by default)               │
│                                                  │
│  /api/unlock  /api/messages  /api/sync           │
│  /api/folders /api/attachments                   │
└────────┬────────────────────┬────────────────────┘
         │                    │
    ┌────┴─────┐        ┌────┴─────┐
    │ SQLCipher │        │  IMAP    │
    │ .cbox     │        │  Server  │
    │ (local)   │        │ (remote) │
    └──────────┘        └──────────┘
```

## Quick Start

### Prerequisites

- Python 3.10+ and Node.js 22
- SQLCipher 4 with **FTS5 and its trigram tokenizer** for the encrypted search index
  - **Debian 13 (trixie)**: `sudo apt install build-essential libsqlcipher-dev pkg-config`. The production Docker image uses this supported runtime.
  - **Ubuntu**: the stock SQLCipher 3 library is insufficient. Use Docker or a custom SQLCipher 4 build with `--enable-fts5` and trigram support.
  - **macOS**: `brew install sqlcipher`; verify the installed Python binding with the preflight below.
  - **Windows**: use a SQLCipher 4 Python binding with FTS5/trigram support, or use Docker.

Custom builds must include FTS5 (`--enable-fts5`) and the trigram tokenizer. Check
the loaded Python binding after installing dependencies; an installed library or
package name alone does not establish these capabilities.

### Install & Run

```bash
# Clone the repository
git clone https://github.com/VargaJoe/ogygia-mail-vault.git
cd ogygia-mail-vault

# Create a virtual environment
python -m venv venv
source venv/bin/activate  # or venv\Scripts\activate on Windows

# Install dependencies
pip install -r requirements.txt

# Verify SQLCipher 4, FTS5 and trigram support before opening a vault
python scripts/check_sqlcipher_runtime.py

# Build the web UI with Node.js 22 and Python
npm ci
npm run build:assets
python build.py

# Optional server configuration
cp .env.example .env

# Launch
python -m ogygia.main
```

Open http://127.0.0.1:8000 in your browser, create or unlock a vault, then add your email accounts in **Settings → Accounts**.

### Docker

#### Local development (build from source)

```bash
docker compose up --build
# Access at http://localhost:8000
```

#### Production deployment (from Docker Hub)

For reproducible deployments, use a versioned image from
[Docker Hub](https://hub.docker.com/r/vargajoe/ogygia-mail-vault).

```bash
docker pull vargajoe/ogygia-mail-vault:0.2.0-alpha.4
```

Use the matching deployment bundle for the chosen image version.

To run on a remote host **without** the source code:

```bash
# Copy the deployment folder to your server
scp -r deployment/ user@host:~/ogygia/

# On the server
cd ~/ogygia
cp .env.example .env   # set OGYGIA_IMAGE_TAG=0.2.0-alpha.4 and review other settings
docker compose up -d
```

See [deployment/README.md](deployment/README.md) for full details.

### Windows Portable Desktop

Build on Windows with Python 3.10 or newer:

```powershell
.\scripts\build_windows_portable.ps1
```

The script creates an isolated build environment, rebuilds the frontend, runs
the unit tests, verifies that SQLCipher encryption is available, and produces:

```text
artifacts/Ogygia-portable-win-x64.zip
```

After extracting the archive, double-click `Ogygia.exe`. The FastAPI backend
runs only on a random loopback port and the existing web UI opens in a native
WebView2 desktop window. Encrypted vaults live in the `data/` directory beside
the executable; logs are created in `logs/` on first start.

The desktop executable also accepts one existing vault as a positional argument:

```powershell
.\Ogygia.exe ".\data\sample.cbox"
```

The selected vault's directory becomes the active vault directory, the vault is
preselected on the unlock screen, and the password is still required. This makes
the executable ready for a future Windows `.cbox` file association using
`"Ogygia.exe" "%1"`; the application does not modify the registry or install the
association itself.

The unlock screen defaults to **Local Vault** for opening an existing vault.
Its adjacent **+** action creates a new local vault and is disabled when
**Remote Server** is selected. In remote mode the local
desktop or web app continues rendering its bundled UI and talks directly to the
chosen Ogygia server API. It does not navigate to or embed the remote website,
and it does not open or create a local vault file. The password is sent only to
the selected server, while the returned session token stays in process memory.
Use HTTPS outside loopback. See [delegated client mode](docs/delegated-client-mode.md) for access requirements.

Remote mode requires the remote Ogygia server to run the same Remote Client API
generation as the client. Verify `GET <server>/api/info` after updating and
restarting the server; it must advertise `remote-client`, `client-bootstrap`,
`split-bootstrap`, and `bearer-session`. A newly built portable client cannot connect to an older
deployed server that lacks `/api/client/unlock`. If the client reports a
transport error instead, verify that the HTTPS certificate is trusted by the
client machine and that the reverse proxy passes CORS `OPTIONS` requests.

If only the local DNS resolver cannot find the server, the portable desktop
client has a hidden **Remote server → Advanced → Custom DNS server** field.
Enter the resolver's IPv4 or IPv6 address there. The desktop process uses that
resolver only for the selected Ogygia host and keeps the original hostname for
HTTPS certificate verification. The field is blank by default and is not
available to a browser-only web client, because browser `fetch` cannot select a
DNS server per request.

Remote sign-in supports either an owner master password or an API key created
in Ogygia's key-management UI with selected permissions and account scope. The
packaged UI stays local and API-key requests use `/agent`; read-only opening
does not mark mail read. See [the action/route/permission matrix](docs/delegated-client-mode.md).

After a successful remote sign-in, the client remembers the server URL, vault
name, and optional custom DNS server. The Windows desktop build stores this
connection profile separately for each Windows user in
`%LOCALAPPDATA%\Ogygia\client-profile.json`. Browser-only
clients use browser storage for the same non-secret fields. Owner passwords and
API keys are saved only after explicit **Belépés megjegyzése ezen a készüléken**
opt-in, using Windows DPAPI CurrentUser protection, Linux Secret Service or Android Keystore. A saved
native sign-in automatically restores the connection and mail view on startup
and normal foreground return. Offline errors retain it; invalid credentials
stop automatic retries. Lock/sign out suppresses immediate reconnect. Use
**Forget saved sign-in** to remove connection metadata and the protected secret.
Remote bearer sessions are never persisted. The Windows secret is bound to the user profile;
another Windows user gets a separate profile and cannot decrypt this credential.

Build output, executables, archives, and test result logs are ignored by Git.
PyInstaller packages are operating-system-specific. Linux builds have their own
script below; a future macOS distribution still needs a native build and test.

### Linux native desktop

Linux runs the same bundled UI and embedded loopback backend as Windows, with
**Local Vault** and **Remote Server**, owner-password/API-key sign-in, and optional
saved login through the desktop's Secret Service. Raspberry Pi/ARM64 defaults to
GTK3 with the distribution's maintained WebKit2 4.1; x86-64 defaults to bundled
Qt6 WebEngine/PySide6. Both run the same app; archives match their CPU and glibc.
Windows WebView2 is not used on Linux.

Build on a Linux desktop/build host for the desired architecture:

```bash
python3 scripts/build_linux_portable.py
```

The builder requires SQLCipher **4 with FTS5/trigram**, Python build tooling and
the selected renderer's system libraries (`--renderer gtk|qt`). It creates a private venv, validates SQLCipher, runs the
Python regression suite, bundles the application and performs a frozen HTTP/file
argument smoke test. It writes the `.tar.gz`, SHA-256 and build receipt under
`.build/linux-portable/artifacts/`. Extract the entire archive and run
`./Ogygia/Ogygia`. The directory must be writable for `data/` and `logs/`, or set
`OGYGIA_VAULT_DIR` / `OGYGIA_LOG_DIR` to writable locations. The optional
`python3 Ogygia/install-desktop.py` registers it in the current user's menu.

Linux archives are specific to architecture and glibc baseline, both recorded in
the archive name and build receipt. A package built on Debian 13/glibc 2.41 cannot
be claimed compatible with Ubuntu 24.04/Mint 22 or Debian 12. Build on a suitable
older baseline and validate there for those distributions. Raspberry Pi running
64-bit Debian 12/Bookworm needs an **aarch64, glibc 2.36, GTK** build; a typical
Manjaro PC needs a separate **x86_64** build. See
[Linux dependencies, secure login and smoke checks](docs/linux-desktop.md).

### Alpha releases and versioning

The Python package and runtime currently use the PEP 440 prerelease version
`0.2.0a4`. Its corresponding Git tag is `v0.2.0-alpha.4`. Application versions
and the independently versioned remote API contract (`api_version`) are kept
separate so compatible clients and servers do not need identical build numbers.

The portable executable is unsigned. Windows SmartScreen may warn alpha testers.

### Android client development

The Android client is a Capacitor application that packages the Ogygia UI
locally and connects only to a remote Ogygia API. It never navigates the WebView
to the remote server. Android 7 (API 24) or newer, Android SDK 36, Node.js 22,
and JDK 21 or newer are required.

Build the current debug APK on Windows:

```powershell
npm ci
.\scripts\build_android_debug.ps1 -JavaHome $env:JAVA_HOME
```

The canonical test package is written to:

```text
artifacts/Ogygia-android-debug.apk
```

Install it on a USB-debugging-enabled phone with:

```powershell
adb install -r .\artifacts\Ogygia-android-debug.apk
```

This output is a development-only debug APK, signed with the local Android debug
keystore (normally stored in the current Windows profile). APKs built with a
different debug key cannot update an existing installation; uninstalling first
also removes that app's saved settings. There is no signed Android release/AAB
pipeline yet.

The server URL and vault name use Android app preferences. Saving the master
password is explicit and uses an AES-GCM key generated inside Android Keystore;
the bearer session is never persisted. Cleartext HTTP, Android backup, screenshots,
and recent-app previews are disabled. Moving the app to the background locks the
local client and discards its bearer token.

The first Android alpha uses the phone's system or Private DNS configuration.
Per-server custom DNS requires a later native HTTP transport and is deliberately
not routed through the desktop loopback proxy.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `OGYGIA_HOST` | `127.0.0.1` | Server bind address |
| `OGYGIA_PORT` | `8000` | Server port |
| `OGYGIA_VAULT_DIR` | `.` (server) / `./data` (desktop) | Directory containing vault files |
| `OGYGIA_LOG_DIR` | `./logs` (desktop) | Desktop log directory |
| `OGYGIA_NO_BROWSER` | `0` | Set to `1` to prevent auto-opening browser |
| `OGYGIA_DESKTOP_DEBUG` | `0` | Enable pywebview debug mode |

## Local verification

Run the complete workspace gate directly on Windows with Node.js 22 and Docker
Desktop in Linux-container mode; host Python is not required:

```powershell
pwsh -NoProfile -File scripts/check_local_ci.ps1
```

The script runs Node regressions, frontend syntax/assets, Compose validation, a
production Docker build, SQLCipher 4/FTS5/trigram checks, all Python unit tests,
compileall, and whitespace/source-stability checks. It retains logs and a JSON
receipt under a new `.build/local-ci-*` directory.

See [local CI and Docker checks](docs/local-ci-and-docker.md) for prerequisites and output files.

## Archive and recovery

Archive import and recovery are available under the single **Settings** entry.
Import EML, mboxrd or Ogygia EML-ZIP into an existing account's local folder,
inspect the preview, then explicitly commit. Delegated clients need the new
`import` grant; existing keys gain no new authority. Large EML-ZIP exports use
resumable bounded parts. Encrypted whole-vault restore validates first and
requires a separate **Restore as new vault** action; restored send/sync work
stays paused. See the [Settings and recovery authority matrix](docs/archive-recovery.md)
and [archive formats, limits and resume protocol](docs/archive-portability.md).

IMAP account credentials are stored **inside the encrypted vault** (per-account). Configure them through the web UI after unlocking.

## Agent Mail Workspace

Use **Settings → Mail operations** for advanced multi-account/folder searches,
read/star/date/recipient/Cc/body/label/attachment filters, saved smart folders,
and sync history. Configure autosync under **Settings → Accounts**. Saved views
appear in the sidebar and do not copy mail.
The list uses deterministic cursor pages; new imports do not shift an existing
page sequence. Refresh to include newly imported messages.

Select messages for read/unread, star/unstar, move or label add/remove. Every batch
shows a preview before application and displays item outcomes. **Preview all
matches** captures up to 1,000 IDs; larger results must be narrowed, or an API
client can explicitly raise the bound to 5,000. Application uses the captured
IDs and current local fields. **Batch results** includes encrypted operation
history, so undo remains available after restarting. Undo keeps later edits and
reports those messages as conflicts. Local batches do not change IMAP mail.

Sync jobs keep encrypted scope, initiator, timestamps, progress, warnings and
results. One job runs per vault; different vaults run independently. **Stop** is
cooperative: the current message and its attachments finish their transaction.
Network operations have a 30-second socket timeout. Interrupted jobs are marked
when that vault is reopened after a restart; **Retry** rescans source identities
and skips already committed messages.

Autosync uses a separately authenticated deployment service. Owner logout,
session expiry and closed views do not pause enabled schedules. Enrolled vaults
start their services after a server restart without owner sign-in. Accepted
owner and agent jobs retain independent connections. A protected deployment key
unseals the service password envelope; it is not an owner session. See
[background setup and explicit disable/restore controls](docs/background-services.md).

New imports retain server Seen/Flagged flags. Existing local read/star choices
are preserved. Remote mark-read/archive remain explicit per-account opt-ins.
Archive uses the server's SPECIAL-USE role or the **Archive mailbox fallback**
setting, with safe UID MOVE or verified COPY + targeted UID EXPUNGE. Unsupported
or failed remote actions produce warnings and preserve the downloaded copy;
the client never issues an unqualified EXPUNGE. A failed copy/cleanup can leave
an additional server archive copy, which is reported instead of risking other
mail. See [Agent API contracts](docs/agent-api.md) and the runnable
[external agent example](scripts/agent_workspace.py).
The [Windows and Raspberry Pi smoke checklist](docs/workspace-smoke.md) separates
fixture coverage from provider, installed-client and device checks.

Search remains inside SQLCipher. Schema 17 stores FTS5 token and trigram indexes
in the encrypted vault and builds indexes for existing mail in resumable batches.
Body substring filters retain literal LIKE verification, with trigram candidates
accelerating indexed matches; short terms and mail awaiting indexing still use
LIKE. SQLCipher builds without FTS5/trigram cannot open or migrate schema 17 vaults.
Run a disposable large-vault measurement with
`python scripts/benchmark_workspace.py --rows 50000`.

Install `requirements-test.txt` in a virtual environment. The local SMTP and IMAP tests
generate temporary localhost certificates with OpenSSL 1.1.1 or later. Make
`openssl` available on PATH or install Git for Windows with its bundled OpenSSL.

```powershell
python -m unittest discover -s tests -v
node --test tests/*.mjs
Get-ChildItem ogygia/static/src/js/*.js | ForEach-Object { node --check $_.FullName }
npm run build:assets
python build.py
docker compose config --quiet
python -m compileall -q ogygia scripts tests
git diff --check
```

## Recovering Older Missing Messages

Sync has no date cutoff, but each account defaults to inspecting only the latest
200 remote IMAP UIDs in every configured mailbox. A positive limit reads UID
metadata only for that newest window; it does not enumerate the whole mailbox.
To run a complete catch-up:

1. Open **Accounts**, edit the account, and set **Max emails to fetch** to `0`
   (`0 = all emails`).
2. Confirm that **Folders to sync** contains every remote mailbox that should be
   recovered. An empty value syncs `INBOX` only; **Detect** can populate the list.
3. Save the account and start **Sync**. The progress panel shows the current
   account, mailbox, missing-message position, elapsed time, and an ETA for the
   current mailbox.
4. After the catch-up completes, restore a positive maximum such as `200` if
   regular syncs should remain lightweight.

The complete catch-up still performs UID-based deduplication: it searches all
remote UIDs but downloads message bodies only for UIDs absent from the vault.
Active owner and agent syncs are protected from normal session/cache expiry, so
large catch-ups are not cut off by those housekeeping time limits.
Locking the owner UI does not cancel a sync that is already running; the
background task retains its vault handle until completion. API-key access and
agent-started syncs remain independent from owner UI lock/unlock state.
Sync is serialized per vault: a second owner or agent request receives HTTP 409
while that vault is busy, and an unlocked owner UI can observe an agent-started
sync for the same vault.
Soft-deleted and phantom messages retain their UID intentionally and are not
downloaded again. The same applies after a local filter or manual move: sync
matches the retained source mailbox/UID independently of the message's current
local folder. Hard-delete/reset that retained state first only when those specific
messages must be fetched again.

### Mailbox identity changes (UIDVALIDITY)

Sync binds each account and source mailbox to the UIDVALIDITY returned by IMAP
SELECT. Vault schema v15 adds an idempotently migrated `mailbox_identities` table;
existing email rows, attachments and local folders remain intact. The first sync
adopts legacy `mailbox/UID` keys under the currently observed UIDVALIDITY without
fetching their bodies again. Legacy data cannot establish whether a server reset
already happened before this first observation.

If UIDVALIDITY changes later, new messages use a separate identity namespace.
An old numeric UID cannot hide a new message, and existing vault emails are
preserved, including moved, Trash, soft-deleted and phantom records. A rebuilt
mailbox may therefore produce additional copies of messages already archived;
Message-ID alone is not a unique deduplication key. The usual newest-N limit
still applies after a reset; use `max_messages=0` for a complete catch-up.

The UI keeps a mailbox identity warning visible after the affected sync finishes.
Both `/api/sync/status` and `/agent/sync/status` expose a
`mailbox_identity_reset` progress event with `identity_reset`, `uidvalidity`,
`previous_uidvalidity`, `warning_code: "uidvalidity_changed"` and a readable
`warning`. Subsequent progress includes the accumulated `warnings`; completed
syncs report `complete_with_warnings` and `last_result._warnings`. The identity
table retains the previous validity and reset timestamp. If SELECT supplies no
valid UIDVALIDITY, that mailbox fails with a warning before UID comparison or
BODY download; other configured mailboxes can continue.

Identity binding is committed before downloads. Each downloaded email and all
its attachments commit together, so an interrupted sync can be rerun without
overwriting archived messages or leaving a partially stored message permanently
deduplicated. Optional server actions use raw UIDs in the selected source
mailbox. Owner lock, independent agent access and per-vault serialization retain
their existing behavior.

## API Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/info` | Public client compatibility and capability document |
| `GET` | `/api/vaults` | List available vault files |
| `GET` | `/api/status` | Vault lock status |
| `POST` | `/api/unlock` | Unlock vault with password |
| `POST` | `/api/client/unlock` | Unlock for a remote first-party client and return a bearer session |
| `GET` | `/api/client/bootstrap` | Return the authenticated remote client's initial mailbox state |
| `POST` | `/api/create` | Create a new vault |
| `POST` | `/api/lock` | Lock the vault |
| `POST` | `/api/change-password` | Change master password |
| `GET` | `/api/accounts` | List email accounts |
| `POST` | `/api/accounts` | Add an email account |
| `GET` | `/api/accounts/{id}` | Get account details |
| `PUT` | `/api/accounts/{id}` | Update account settings |
| `DELETE` | `/api/accounts/{id}` | Delete account + its emails |
| `GET` | `/api/accounts/{id}/remote-folders` | List remote IMAP folders for an account |
| `POST` | `/api/accounts/reorder` | Reorder accounts in UI |
| `GET` | `/api/messages` | List emails (with search/pagination/account filter) |
| `GET` | `/api/messages/count` | Count messages for current filters |
| `GET` | `/api/messages/{id}` | Get full email detail |
| `GET` | `/api/messages/{id}/content` | Get plain text and/or HTML body content |
| `POST` | `/api/remote-images` | Fetch a manually approved email image through the privacy/SSRF filter |
| `GET` | `/api/inline-images/{attachment_id}` | Render a stored CID attachment as a validated raster image |
| `GET` | `/api/messages/{id}/raw` | Get stored raw header metadata |
| `GET` | `/api/messages/{id}/thread` | Get local thread view |
| `PATCH` | `/api/messages/{id}/read` | Mark as read/unread |
| `PATCH` | `/api/messages/{id}/flag` | Toggle flagged |
| `PATCH` | `/api/messages/{id}/move` | Move message to another folder |
| `PATCH` | `/api/messages/{id}/spam` | Move message to Spam |
| `PATCH` | `/api/messages/{id}/labels` | Add one label |
| `DELETE` | `/api/messages/{id}/labels/{label}` | Remove one label |
| `DELETE` | `/api/messages/{id}` | Delete email |
| `DELETE` | `/api/messages/{id}/purge` | Hard-delete one email |
| `PATCH` | `/api/messages/{id}/phantom` | Remove content but keep sync state |
| `PATCH` | `/api/messages/{id}/restore` | Restore a removed/deleted email |
| `GET` | `/api/folders` | List folders |
| `POST` | `/api/folders` | Create local folder |
| `GET` | `/api/labels` | List labels |
| `GET` | `/api/attachments/{id}` | Download attachment |
| `GET` | `/api/export` | Export folder emails (mbox/eml/txt) |
| `GET` | `/api/filters` | List sync filters/rules |
| `POST` | `/api/filters` | Create filter/rule |
| `PUT` | `/api/filters/{id}` | Update filter/rule |
| `DELETE` | `/api/filters/{id}` | Delete filter/rule |
| `POST` | `/api/purge-folder` | Hard-delete folder contents |
| `POST` | `/api/phantom-folder` | Phantom-delete folder contents |
| `GET` | `/api/phantom-emails` | List phantom emails |
| `DELETE` | `/api/phantom-emails/{id}` | Hard-delete phantom email |
| `POST` | `/api/reset-deleted` | Purge soft-deleted emails (all accounts) |
| `POST` | `/api/accounts/{id}/reset-deleted` | Purge soft-deleted emails for one account |
| `POST` | `/api/sync` | Start IMAP sync (all accounts or specific) |
| `GET` | `/api/sync/status` | Check account/mailbox/message progress, elapsed time, and current-mailbox ETA |
| `GET` | `/api/api-keys` | List API keys |
| `POST` | `/api/api-keys` | Create API key |
| `POST` | `/api/api-keys/{id}/revoke` | Revoke API key |
| `DELETE` | `/api/api-keys/{id}` | Delete API key |

Notes:

1. `/api/messages` supports `include_total=false` to skip inline counting for faster first paint.
2. `/api/messages/{id}` supports `include_content` and `include_attachments` query flags for progressive loading.

## Performance Profiling

The app now includes lightweight profiling for both backend and frontend.

### Backend endpoint timings

When message-related endpoints run, the server writes dedicated `[perf]` log lines with timings in milliseconds:

- `list_messages` (list query time, optional count time)
- `count_messages`
- `get_message` (metadata and attachments fetch time)
- `get_message_content`

Use this to monitor real usage on the running app (for example while opening emails in the UI).

### Frontend UX timings (optional)

You can enable browser-side timing logs in DevTools console:

```js
localStorage.setItem('ogygiaPerf', '1');
location.reload();
```

This logs:

- `unlock_to_first_list_render`
- `open_to_header_render`
- `open_to_body_render`

Disable with:

```js
localStorage.removeItem('ogygiaPerf');
```

### Repeatable benchmark script

Use a disposable local instance. Command-line arguments may appear in shell history and process listings. Never supply a real vault password here.

```bash
python scripts/benchmark.py --password "disposable-fixture-only" --runs 20 --warmup 3
```

Useful options:

- `--base-url` (default: `http://127.0.0.1:8000`)
- `--vault` (optional vault name/path for unlock)
- `--folder` (default: `INBOX`)
- `--limit` (default: `50`)
- `--email-id` (pin message-open benchmarks to one message)

The script prints avg/p95/max values for:

- `messages_list_no_total`
- `messages_count`
- `open_message_meta`
- `open_message_content`

## Agent API

Ogygia also exposes a separate `/agent/*` API for external automation such as
AI assistants and scripts. It uses Bearer-token authentication with API keys
created in the UI.

See [docs/agent-api.md](docs/agent-api.md) for the full endpoint list and the
current permission model:

- `read` for listing and inspecting messages
- `sync` for triggering background syncs
- `write` for marking read/unread, flagging, moving, labeling, and spam actions

Agent endpoints also expose attachment metadata and download links for stored
messages.
For content-only processing, use `GET /agent/messages/{id}/content` to retrieve
just the stored `html_body` and/or `body` fields.

## Project Structure

```
ogygia-mail-vault/
├── ogygia/
│   ├── __init__.py          # Package metadata
│   ├── storage.py           # SQLCipher encrypted vault (OgygiaStorage)
│   ├── sync.py              # IMAP sync engine
│   ├── remote_images.py     # Privacy-filtered raster image proxy
│   ├── server.py            # FastAPI backend
│   ├── main.py              # Entry point (uvicorn launcher)
│   └── static/
│       └── index.html       # Single-page web UI
├── docs/
│   └── alpha-testing.md     # Installation, backups and smoke tests
├── Dockerfile               # Multi-stage Docker build
├── docker-compose.yml       # Compose deployment
├── ogygia.spec              # PyInstaller bundle config
├── pyproject.toml            # Python project metadata
├── requirements.txt          # Pinned dependencies
├── .env.example              # Environment template
├── .gitignore
└── README.md
```

## Security Notes

- The `.cbox` vault file is encrypted at rest using SQLCipher (AES-256)
- Native clients can save credentials after explicit opt-in. Server background services use a separate deployment identity. See [service access](docs/background-services.md).
- IMAP credentials are stored **inside** the encrypted vault — they are protected by the same AES-256 encryption
- The server binds to `127.0.0.1` by default (not exposed to the network)
- Remote images in HTML email are blocked by default. **Load images** fetches
  them through the authenticated Ogygia API, without browser cookies or a
  referrer, and renders only validated raster data from public network
  destinations. Private/loopback targets, redirects to them, unsupported or
  oversized content, declared hidden/tiny images, and downloaded 1–2 px
  tracking pixels are blocked. Tracker filtering is heuristic; any allowed
  remote image request can still disclose the Ogygia server's IP address and
  request time to the image host.
- Stored `cid:` MIME images are loaded automatically from the encrypted vault;
  they never contact the sender. Newly synced messages retain MIME Content-ID
  metadata. Older messages can use a filename/CID fallback when available;
  otherwise verify that the provider still holds the original before attempting
  recovery. Keep an encrypted backup. External stylesheets and web fonts
  remain blocked and are removed from the rendered document.
- For remote access / phone usage, deploy behind a reverse proxy with HTTPS

## Distribution terms

[Ogygia Mail Vault Code License 2.0](LICENSE) covers original code, including
the website and build tools. You may use, study and modify it for
noncommercial purposes. VargaJoe reserves commercial rights in VargaJoe's
code. Internal business use, paid work, hosted commercial services and
other direct or indirect commercial uses require separate prior written
permission, even if access is free or you never distribute the code.

You may keep noncommercial modifications private. If you distribute the
code, do so free of charge, keep the notices, identify changes and give
each recipient the exact editable source under the same terms or a working
free link to it. This applies to binaries and browser code too.

[Artwork terms](licenses/Ogygia-artwork.txt) cover original branding, graphics
and demo media. Only complete, unchanged official releases may be shared
free of charge with those materials intact without separate permission.
Replace them or obtain permission before sharing modified builds.
No trademark rights or rights to user mail are granted.

Keep [third-party notices](THIRD_PARTY_NOTICES.md) and applicable upstream
terms with each package. See [packaging checks](docs/distribution.md).
