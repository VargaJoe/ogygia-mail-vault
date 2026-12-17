# Unified accounts, shared SMTP reception and controlled relay

Accounts provides one create/edit dialog for ordinary IMAP mailboxes and SMTP
test accounts. Choose the account type before saving. A test account has Receive
(SMTP test), Send (SMTP), and Relay tabs and needs no IMAP credentials. The
incoming project login and the outgoing provider login are separate credentials.
IMAP authentication reuse and remote IMAP Sent filing are unavailable for test
accounts; successful sends still have a local Sent copy.

## Shared endpoint and existing installations

Several test accounts can use the same bind host and port (new-account default:
`127.0.0.1:1025`). The SMTP username/password selects the project. For example,
Project A and Project B can both receive mail addressed to `inbox@example.test`
on the same port, without changing the application's original recipients.
Every authenticated SMTP submission remains a separate capture event, including
identical MIME and Message-ID values. A relay allowlist never rejects capture.

Schema v21 adds relay policies and capture-to-outbox decision records. Migration
preserves accounts, message/event IDs, grants, ports, usernames, passwords,
retention limits and captured original bytes. Existing separate ports continue
to work. Moving one to the shared endpoint is an explicit Receive-tab host/port
edit; update that application's connection settings at the same time. New login
names have a random suffix to reduce cross-vault name collisions. Identical full
credentials on one endpoint fail closed with `credential_conflict`; rotate one
affected project's password to resolve it. Migration never rotates existing
credentials or silently moves a listener. Older binaries reject a v21 vault.

AUTH pins one mailbox's authority and revision. MAIL and DATA revalidate that
same service registration and mailbox revision. Rotating or disabling Project A
does not revoke Project B's authenticated connection. Quotas and DATA-size
limits apply to the selected project; concurrent connection limits apply across
the process. Loopback is the default. Network binds still require explicit
opt-in and deployment STARTTLS. The protocol logger remains suppressed at INFO
and DEBUG so SMTP envelope/Bcc and DATA do not enter plaintext application logs.

## Relay destinations and headers

Relay starts disabled. Configure the account's outgoing SMTP and sender identity,
then enable a relay policy for manual release. The preview shows actual SMTP
sender, actual delivery targets, skipped recipients, visible headers and policy
revision before Send. The same destination policy applies to each relay path.

The separate **Automatically forward new messages** switch is off by default.
After enabling it, each newly captured event gets its own durable relay decision
and, when permitted, an outbox job. Previously captured messages are never sent
retroactively. Turning it off prevents pending automatic jobs from starting;
an SMTP DATA already in flight retains its actual delivery outcome. Manual
release remains available with the same destination policy. Receive-tab SMTP
self-tests are new captured messages too, so enabled automatic relay applies.

| Destination mode | Actual SMTP recipients | Visible To/Cc |
| --- | --- | --- |
| Fixed testers | Only the configured concrete QA addresses | Original To/Cc remain unchanged |
| Original recipients | Allowed original envelope recipients, including envelope-only Bcc | Original To/Cc remain unchanged, including addresses skipped for delivery |

In original-recipient mode, an exact address, `*@domain.example`, or `*` can be
allowed. Matching normalizes case and domain spelling using the existing SMTP
address validation. Domain wildcards match the exact domain only:
`*@example.test` does not include `person@sub.example.test`. Rules are literal
address/domain rules, not regular expressions. `*` enables real delivery to
arbitrary original recipients and has a visible warning beside the setting.
There is no additional approval procedure for this mode.

If Anna is allowed and Bela is not, only Anna is an SMTP RCPT target. Both remain
in the captured original and in an original-mode visible To/Cc list. The preview
and relay result identify Bela as skipped. A Bcc recipient is eligible only when
it was in the original SMTP envelope; outgoing Bcc/Resent-Bcc headers are removed.

The original visible From, To/Cc, Reply-To, Message-ID and Subject remain intact
in both destination modes. A missing
Message-ID is generated on release. The configured sender identity supplies the
actual SMTP MAIL FROM; the receiving mail server stamps its delivery Return-Path.
The old Return-Path is removed from the outgoing wire copy. A
provider can reject an original From it does not permit; this appears as an
outbound delivery failure and never removes the capture. Fixed QA mode changes
only the actual SMTP recipients. Optional visible sender/recipient overrides are
a future feature. The relay removes stale
delivery/authentication headers that no longer describe the outgoing copy.

`relay_mime.py` edits only top-level headers and preserves every byte after the
original header/body separator. It never sends the message through the composer
HTML normalizer or MIME builder. Plain text, HTML tables, multipart structure,
CID references, encodings and attachments therefore retain their original body
bytes. The SQLCipher-stored original MIME and envelope are never rewritten.

## Durable delivery and authorization

Capture and its relay decision are stored together before successful SMTP
reception acknowledgement. External SMTP submission runs separately through the
existing immutable outbox and SMTP transport. Outbox pressure, a blocked target,
or an external delivery error cannot erase an accepted capture. Relay status and
outbound status are distinct from reception success.

Manual release requires source read permission, send permission, the source
account scope and the selected sender scope. Policy administration is owner-only.
The SMTP-submit password grants none of these API permissions. A preview is not
permanent authority: release and the worker revalidate grants, sender identity,
source existence, source enabled state and policy revision, including immediately
before SMTP DATA. Editing the policy invalidates queued snapshots; preview and
release again to use the new policy. Disabling a source also prevents queued
relay from sending.

A release request carries a stable idempotency key. Repeating that request returns
the same outbox job; a different inbound submission is a new event. Retries,
partial SMTP refusal, leases, restart recovery and uncertain delivery use the
existing outbox controls. Known safe failures can be retried explicitly. A
`delivery_unknown` job is not replayed automatically; its explicit resolution
path and current policy/grants still apply. A relay marker prevents a forwarded
copy from being relayed again, while allowing its original bytes to be captured.

Background-service authority still controls reception after owner logout or
browser closure and on an enrolled server's cold start. Restore disables copied
listeners and relay policies and pauses copied submissions for review; restoring
mail never enables reception or sending on its own.

## API and verification

The following routes exist under both `/api` and `/agent`:

| Method and suffix | Purpose |
| --- | --- |
| GET `/capture/mailboxes/{account}/relay` | Read policy and revision within account scope |
| PUT `/capture/mailboxes/{account}/relay` | Owner saves policy with expected revision |
| POST `/capture/mailboxes/{account}/messages/{event}/relay-preview` | Preview actual sender, targets, skipped recipients and visible headers |
| POST `/capture/mailboxes/{account}/messages/{event}/relay` | Release with `policy_revision` and `idempotency_key` |
| GET `/outbound/outbox` | Existing scoped outbox and retry/uncertain-delivery controls |

Use `python -m unittest discover -s tests -p 'test_capture*.py' -v` and the
`test_relay*.py` tests with actual SQLCipher. The prescribed final source gate is
`pwsh -NoProfile -File scripts/check_local_ci.ps1 -OutputDirectory .build/<unique>`.
The optional `scripts/check_unified_smtp_browser.py` acceptance uses only an
isolated vault, random loopback ports, an owned browser and a disposable SMTP
sink. Its receipt and screenshots stay under ignored `.build/`; real email,
provider credentials and deployment state are not needed.

Capture uses scoped explicit transaction control on both SQLCipher DB-API
drivers: older Linux pysqlcipher3 otherwise commits around savepoint controls.
The compatibility regressions verify complete source/job/audit rollback,
preservation of a caller's pending transaction and SMTP `451` on final commit
failure. Other vault operations keep their original transaction mode.

Manual smoke:

1. Open Accounts, create two SMTP test accounts, and set the same host/port. Copy
   each account's own submit credential; enable reception/background services.
2. Send to the same synthetic recipient using each login. Each account should
   contain only its own event. Download EML and inspect envelope/Bcc separately.
3. Configure an outgoing disposable SMTP sink and sender in Send (SMTP). Enable
   an original-recipient policy that allows one envelope target and excludes
   another. Open the captured message, preview relay, and send. Verify only the
   allowed target at the sink while the complete original list remains visible.
4. Switch to fixed QA destinations and preview/send another event. Verify QA-only
   SMTP delivery, original To/Cc/From/Message-ID, CID image and attachment.
5. Rotate or disable one project and verify the other still receives. Logout and
   close the browser; verify enabled background capture, then reopen and inspect.
   Clean up only the synthetic test run, leaving ordinary mail untouched.

References: [Mailpit relay](https://mailpit.axllent.org/docs/configuration/smtp-relay/)
and [fixed forwarding](https://mailpit.axllent.org/docs/configuration/smtp-forward/).
Mailpit uses separate manual allowed-recipient and automatic matching options;
Ogygia uses one destination policy rather than copying that distinction as two
different sending permissions.
