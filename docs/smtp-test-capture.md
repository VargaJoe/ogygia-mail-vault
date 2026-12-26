# SMTP test capture

Ogygia can receive application test email alongside real IMAP accounts. Enable
the optional receiver under **Settings → Accounts** by choosing **SMTP test
account**. Each project or environment gets its own test source and SMTP submit
credential. Projects can share a host/port; the login selects the mailbox.
It uses the existing encrypted vault, message list, search, safe HTML viewer,
raw MIME downloads, attachment downloads and inline-image handling.

This is incoming SMTP. The existing Send SMTP account settings are for outgoing
correspondence and do not enable reception. Capture itself contacts no recipient;
an explicit, default-off [relay policy](unified-smtp-accounts.md) can separately
send through the account's outgoing SMTP settings. Internet-looking recipients
are captured regardless of relay permission. Use synthetic `.test` addresses in fixtures.

Do not automatically open links from captured messages. URLs may contain
single-use tokens or trigger actions such as account activation and unsubscribe.

For SMTP settings and handler behavior see the upstream documentation.

- [aiosmtpd SMTP settings](https://aiosmtpd.aio-libs.org/en/stable/smtp.html), [handler acceptance](https://aiosmtpd.aio-libs.org/en/latest/handlers.html).

## Storage, authority and limits

Schema v20 introduced `capture_mailboxes`, `capture_events` and ordered envelope
recipients. A test mailbox projects to an `accounts` row with
`source_kind=smtp_capture`, disabled IMAP and no provider credentials. Each
accepted DATA gets a random `capture:` UID and independent event ID. This avoids
IMAP/Message-ID deduplication. Existing account scopes apply to the source.
Schema v21 adds relay policies and delivery decisions while preserving the
existing capture data and credentials. Opening an older vault migrates it to
v22 in the alpha.6 development build. Older Ogygia binaries reject that newer schema. Keep a backup before
switching versions and use disposable vaults
for the smoke steps below.

The raw MIME, parsed bodies, attachments and envelope commit together in
SQLCipher before `250`. A failed commit returns `451`; size rejection uses
`552`, and quota/configuration rejection uses `452`. SMTP clients may retry a
temporary error. A lost connection after commit remains ambiguous to the client:
retry can create a second event, intentionally visible as evidence.

The SMTP library's protocol logging is suppressed, including at DEBUG level:
envelope addresses, Bcc and DATA must not reach plaintext application logs.
Ogygia's authored listener health messages remain available.

Defaults: disabled, `127.0.0.1:1025`, 10 MiB per message, 500 retained messages,
100 MiB retained raw MIME, seven-day retention. Byte quota measures original MIME
bytes; parsed copies, indexes, SQLite/WAL overhead and backups require additional
physical disk space. Quotas are per mailbox. Maximum 32 mailboxes per vault,
32 active listeners and 32 simultaneous SMTP connections per process. SMTP idle
timeout is 30 seconds and at most 100 recipients are accepted per transaction.
The message bound can be configured from 1 KiB to 100 MiB, retention from one
hour to 365 days. Cleanup processes expired mail in bounded batches; it does not
promise secure erasure of old encrypted database pages or shrink the vault file.

## Account integration and controlled relay

The capture mailbox's `accounts` row supplies the existing viewer, search and
account permissions. Empty IMAP credentials and disabled IMAP sync remain
intentional. The unified account dialog can attach outgoing SMTP without IMAP
authentication reuse or remote Sent filing. Capture-submit credentials remain
separate from the provider credential and grant no sending permission.

See [unified SMTP accounts and relay](unified-smtp-accounts.md) for fixed QA or
allowed-original destination policies, preserved visible headers and MIME body,
preview/release, outbox authorization, migration and manual smoke steps.

## Background reception

Administration and the built-in connection test are owner-only. A generated
submit password is revealed once; rotate it if lost. Rotation changes the
mailbox revision. SMTP login grants no HTTP access, key administration, provider
access or read/purge grant. Use existing API keys with `read` and optionally
`purge`, restricted to selected capture account IDs, for test harnesses.

Every SMTP MAIL/DATA rechecks current background service authority and mailbox
revision. The encrypted commit is serialized with explicit background Disable;
Disable waits for an already-entered transaction, then prevents new commits.
Mailbox Disable/rotation uses the same storage transaction gate as acceptance.
An existing authenticated connection cannot bypass either boundary. Listener
status is observed independently from interactive sign-in.

See [background lifecycle](background-services.md): server enrollment allows
cold starts without owner login. Local process-memory access lasts only while
that process runs; persistent local service access and tray retention remain
independent opt-ins. A stopped host process cannot receive mail. Restoring a
vault disables copied listeners and requires separate owner review, even after
the background service is enabled.

## Host, Docker and LAN setup

The listener runs on the actual backend host. A remote desktop/Android client
configures reception on the remote server. Local desktop uses its embedded
backend. Native local Android reception is not implemented or claimed.

Use the same host/port for shared reception, or retain existing separate ports.
Existing Mailpit/MailHog installations commonly occupy 1025; choose another free
unprivileged port if needed. A bind conflict is
reported in listener status, and no alternative port is silently selected.

For Docker, container loopback cannot be reached through a published host port.
Explicitly bind the capture mailbox to `0.0.0.0`, set `allow_network=true`, mount
TLS files privately, set `OGYGIA_CAPTURE_TLS_CERT` and `OGYGIA_CAPTURE_TLS_KEY`,
and publish only the intended interface, for example
`-p 127.0.0.1:11025:11025`. The same explicit opt-in/TLS requirement applies to
LAN bindings. Authenticate with the mailbox's submit credential. Configure the
client to require STARTTLS and trust the certificate; its SAN must match the
hostname used by the client. A firewall alone is not SMTP authentication.
Do not commit certificates, private keys, vaults or credentials. Public Internet
hosting, reverse SMTP proxy headers and multiple server workers sharing a vault
are outside this supported local/self-hosted slice.

## Automation API

Owner routes use `/api/capture`; scoped private-key routes use `/agent/capture`.

| Route suffix | Access / behavior |
| --- | --- |
| `GET /mailboxes` | `read`; only allowed capture sources; no submit password |
| `POST /mailboxes` | Owner create; returns one-time password |
| `PUT /mailboxes/{id}` | Owner full settings and current `revision` |
| `POST /mailboxes/{id}/rotate` | Owner rotate; returns one-time password |
| `POST /mailboxes/{id}/self-test` | Owner; real SMTP submission; returns `{event}` |
| `GET /mailboxes/{id}/messages` | `read` + account scope; `run_id`, exact envelope `recipient`, `after_id`, `limit`, `timeout` |
| `DELETE /mailboxes/{id}/messages?run_id=RUN` | `purge` + account scope; exact test-run cleanup |
| `DELETE /mailboxes/{id}/messages?clear_all=true` | Explicit selected-mailbox clear; cannot delete ordinary mail or another mailbox |

Set one `X-Ogygia-Test-Run` header (1–128 printable characters) on each test
message. Use a new random run ID for each parallel test. `timeout` is 0–30
seconds; waiting requires a run or recipient filter. Successful query returns
`{items:[...],timed_out:false}`, an expired empty wait returns
`{items:[],timed_out:true}`. `after_id` is an exclusive event cursor; do not
substitute a global latest message. Live key grants are checked again during a
wait. Include a finite HTTP timeout slightly longer than the requested wait.

## Reproduce and manual smoke

From the project checkout, use a disposable vault and a synthetic source.

```powershell
$env:TEMP = (Resolve-Path .build).Path
$env:TMP = $env:TEMP
& python -m unittest discover -s tests -p 'test_capture*.py' -v
& python scripts/check_unified_smtp_browser.py --automatic
pwsh -NoProfile -File scripts/check_local_ci.ps1 -OutputDirectory .build/smtp-capture-review
```

1. Open Settings → Accounts; create an SMTP test account on a free/shared port.
   Copy its one-time password and settings, then enable it. Check status.
2. Run **Send actual SMTP self-test**. Open the test source and inspect text/HTML, SMTP
   envelope (including the hidden Bcc), headers and original MIME.
3. Send twice through the application's SMTP configuration with the same bytes
   and Message-ID and a unique run header; both receptions must appear.
4. Sign out and close the entire browser. Send another message while the backend
   stays running; reopen and verify it. Repeat after server restart with the
   previously enrolled service identity and no owner login.
5. Rotate or disable the source; an old authenticated client must fail. Disable
   background services; another submission must not be accepted. Restore these
   deliberately before continuing.
6. Query one run through a scoped API key, clear just that run and confirm another
   run, mailbox and ordinary account remain intact. Never test with real users.

The optional browser acceptance uses an isolated server and two owned Edge
processes. It configures capture through the UI, signs out, verifies that the
first entire browser process exited, submits actual SMTP afterward and opens a
new browser to inspect the captured mail. It records UI envelope/Bcc, safe HTML,
exact downloaded EML/attachment hashes and targeted cleanup results. Its private
fixture and sanitized receipts/screenshots stay under a unique ignored
`.build/capture-browser-*` directory. This is browser evidence, not a packaged
native desktop or physical Android device test.
