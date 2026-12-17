# Outbound correspondence

## Permissions and routes

Drafts and outgoing mail use independent `draft` and `send` grants. Existing
keys gain neither automatically. Outbound routes are available under
`/api/outbound` and `/agent/outbound`.

| UI action / route suffix | Required authority | Target / side effect |
| --- | --- | --- |
| Identities `GET /identities?account_id=` | draft or send | Account scope, live sender ceiling, public identity/signature only |
| Reply context `POST /context` | read and (draft or send) | Same scoped account as origin; no mark-read |
| Draft list/create/get/update/delete `/drafts` | draft | Own principal, account and sender; encrypted revision CAS |
| Attachment upload/download/remove `/drafts/{id}/attachments` | draft | Authorize parent metadata before blob; revision CAS |
| SMTP settings/test `/accounts/{id}/smtp` | manage_accounts | Scoped account; encrypted secret, masked reply; test never sends |
| Submit `/submissions` | send; draft additionally for a draft reference | Immutable revision-bound snapshot and idempotency key |
| Outbox list/cancel/retry/resolve/filing `/outbox` | send | Own submissions, live account/sender scope; retry is explicit |

Owners share the vault's owner draft workspace across owner sign-in sessions. Delegated keys own drafts and submissions by stable vault-qualified slot identity; there is no shared-draft authority or implicit owner fallback. Send-only clients compose in memory and submit an inline message with bounded inline attachments. They cannot read/edit drafts or quote incoming mail without `read`. Draft and sender identity scopes are checked before content/blob access. Sender IDs are account-qualified (`account_id:identity_id`), with parent ceilings intersected live. Rotation preserves draft ownership but invalidates queued authorization from the old key fingerprint.

## Data and submission state

SQLCipher schema 18 adds per-account encrypted SMTP settings, principal/account-bound revisioned drafts, draft blobs, immutable outbox snapshots and a private outbound audit. Metadata and bytes remain inside the encrypted vault and WAL. Uploads belong directly to a draft; deletion cleans its blobs. Snapshot attachments are copied atomically so later draft changes cannot mutate submission bytes.

```mermaid
stateDiagram-v2
    [*] --> queued: authorized immutable enqueue
    queued --> cancelled: cancel or revoked target
    queued --> preparing: CAS worker claim
    preparing --> submitting: live check and durable pre-DATA marker
    preparing --> cancelled: authority or configuration withdrawn
    queued --> queued: restart or worker capacity wait
    preparing --> queued: expired pre-DATA lease
    awaiting_unlock --> queued: explicit resume after unlock
    submitting --> accepted: final SMTP success persisted
    submitting --> failed: definitive refusal
    submitting --> delivery_unknown: lost final reply or stale lease/crash
    failed --> queued: explicit bounded safe retry
    delivery_unknown --> accepted: explicit assume accepted
    delivery_unknown --> delivery_unknown: explicit new retry snapshot with duplicate warning
```

SMTP acceptance is not delivery proof. No automatic replay of ambiguous DATA. Partial recipient acceptance records accepted/refused envelope recipients; explicit retry selects refused recipients only. Sent filing is independent: failed/uncertain APPEND never resubmits SMTP; retry searches Message-ID first. Cancel is guaranteed only before DATA starts. Accepted workers own an independent handle through completion and close it afterwards. Owner lock/logout does not recall an already explicitly queued message. With service vault access configured, the coordinator resumes durable queued jobs and expired pre-DATA preparation automatically after restart or capacity release. Jobs already held in `awaiting_unlock` (including restored work) still require explicit resume; failed, accepted and delivery-unknown jobs are never selected by the queue tick. Disable/revoke/rotation/account/sender narrowing are rechecked before content, connection and DATA. A change during DATA is recorded alongside the real SMTP outcome.

The immutable approved sender address is checked as well as its identity ID.
SMTP settings/credentials are compared again before DATA; Sent enable, folder,
TLS, IMAP target and credentials are compared before APPEND. A change after DATA
has started cannot promise cancellation. Assuming acceptance preserves definitive
RCPT refusals. Local Sent creation is idempotent and independent of remote filing;
the explicit Sent retry also repairs acceptance-to-local-copy crash gaps.
After key rotation, untouched queued work retains the old authorization and
fails closed. An explicit current-key resume/safe retry/Sent retry records fresh
authorization for that same principal and immutable bytes. Sender-address
replacement requires a newly reviewed message, rather than silently rewriting
the original MIME. Internal authorization metadata is omitted from job responses.

Limits: 1 MiB combined text and HTML body, 100 envelope recipients, 5 MiB per attachment,
10 MiB total/10 attachments, 100 drafts per principal/account and 1,000 per vault,
50 active jobs per principal/account and 1,000 retained jobs per vault. All retry
entry points enforce capacity. Four workers retain at most 80 independent handles;
excess jobs remain in the encrypted durable queue for the next coordinator tick,
without retaining additional in-memory credentials or requiring manual resume. Each provider
operation has a 90-second total deadline, at most 30 seconds per command and a
1 MiB reply budget per socket reader. Worker leases expire after 180 seconds.
Outbound JSON ingress is memory-only: 18 MiB/request, 30-second read deadline,
eight active buffered requests per ASGI process. Excess ingress returns 503;
health/info routes bypass this capacity. No message persistence is added to
localStorage, native Preferences or temporary multipart files.

## API shape

`Message` carries `account_id`, `sender_id`, `to`, `cc`, `bcc` (address lists),
`subject`, `body`, optional `html_body`, `mode` and scoped `origin_email_id`.
The plain-text composer opens API-created HTML drafts as visible readable text
and displays a conversion notice. Opening does not overwrite the saved revision.
Closing an untouched conversion also preserves the saved HTML; editing or an
explicit Save/Send is required to persist the plain-text conversion. A reload
waits for existing draft writes and preserves edits typed while its read is pending.
Reviewing and saving or sending removes rich formatting and embedded content;
HTML without readable text requires a typed message before save or send.
Context derives reply headers from the authorized origin; caller-supplied new
message reply headers are cleared. Draft updates include the acknowledged
`revision`; stale mutations return 409 with the current revision. Uploads are
JSON `{revision, filename, content_type, data_base64}`, with parent checks before
decode/byte access. Secrets and invalid inputs are never echoed by outbound
validation responses, and outbound responses are `Cache-Control: no-store`.

Draft submit: `{idempotency_key, draft_id, revision}`. Send-only submit:
`{idempotency_key, message: {..., attachments: [...]}}`. Mixing the forms is
rejected. Repeating the same key and exact request returns the original own job;
reusing it with different content returns 409. HTTP202 acknowledges enqueue,
not delivery. `/outbox/{id}/{cancel,resume,retry,resolve}` controls own jobs;
resolve requires `decision` (`assume_accepted` or `retry`) and
`acknowledge_duplicate_risk: true`. Accepted partial retry optionally selects
`recipients` from the recorded refusal set. `/outbox/{id}/filing/retry` never
performs SMTP. SMTP config uses approved identities `{id,address,name,signature}`,
verified SSL or required STARTTLS, auth `none`, separate `password` or explicitly
authorized `imap` reuse. Unencrypted `loopback` is restricted to literal loopback
test targets and cannot authenticate SMTP. Public config omits the password;
empty password on update preserves the encrypted saved secret.

## Verification

Tests use disposable vaults and socket SMTP/IMAP fixtures; no human recipient or
source mailbox is modified. Run the tests from the project root.

```powershell
$OutboundPython = '.build/windows-portable/venv/Scripts/python.exe'
$env:TEMP = "$PWD/.build/outbound-temp"
$env:TMP = $env:TEMP
$env:PYTHONPYCACHEPREFIX = "$PWD/.build/outbound-pycache"
New-Item -ItemType Directory -Force $env:TEMP | Out-Null
& $OutboundPython scripts/check_sqlcipher_runtime.py
& $OutboundPython -m unittest discover -s tests -v
node --test tests/*.mjs
npm.cmd ci
npm.cmd run build:assets
& $OutboundPython build.py
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/check_outbound_browser.ps1 -Python $OutboundPython
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/check_delegated_client_browser.ps1 -Python $OutboundPython
docker build -t ogygia-outbound-review:local .
docker run --rm --user root --entrypoint /bin/sh ogygia-outbound-review:local -c 'python -m pip install -r requirements-test.txt && python scripts/check_sqlcipher_runtime.py && python -m unittest discover -s tests -v'
```

The browser harness serves assembled local UI and a distinct-origin remote UI,
using actual SQLCipher and socket SMTP/IMAP. It adapts the existing native bridge
contract for browser automation; this is not a physical WebView rendering claim.
It writes ignored screenshots, timing/envelope/MIME assertions and JSON receipts
under `.build/outbound-browser-*` and shuts down only its own helper processes.

## Manual fixture smoke

### Navigation and first-time setup

New message opens visible loading feedback. An account without a sender identity
shows an explicit setup action to account managers; delegated clients are directed
to the owner for configuration and sender grants. Setup is saved only by an explicit
Save settings action. Open new message then returns to the composer.

Accounts has one Account settings action per account. The shared editor opens
Receive (IMAP) first, followed by Send (SMTP); composer sender setup deep-links
to that same Send tab. The IMAP form is no longer inline below the account list.
New accounts must be saved on Receive before Send becomes available. Each tab
retains its edited values and scroll position, saves independently and keeps its
original manage_accounts/manage_sync permission gates. Both tabs remain visible
above scrollable form content on mobile with at least 48px touch targets. Closing
asks before discarding edits and waits for active saves; sign-out clears both forms.

Drafts and Outbox live in the main sidebar and the shared list pane. The header's
All accounts/account selector filters these views as it filters incoming mail;
there are no duplicate toolbar or popup selectors. Outbox shows the current
principal's submissions and their SMTP/Sent-filing states. Sent remains the stored
sent-message folder. Read-only clients retain an imported Drafts mail folder;
clients with draft access see imported mail separately as Imported Drafts.

On Account settings → Receive, Test saved connection tests saved IMAP settings and displays pending,
success or failure feedback inside the form. SMTP settings have their own saved
connection test, which sends no message. Android system Back dismisses the top
popup first, preserves the composer's save/discard protections, then closes the
sidebar/reader before backgrounding the root screen. Physical Back behavior still
requires a device smoke after installing the updated APK.

Use a disposable server, with no production address or mailbox configured:

```powershell
& .build/windows-portable/venv/Scripts/python.exe build.py
& .build/windows-portable/venv/Scripts/python.exe scripts/outbound_fixture.py --directory .build/outbound-manual --port 8782
```

Keep that terminal running and open `http://127.0.0.1:8782`. The disposable vault
is `outbound.cbox`, owner password `fixture-owner-password`. Public fixture keys
and socket ports are in `.build/outbound-manual/fixture.json`. All fixture
recipients end in `.test` and are captured by the local sink. Inspect
`GET /fixture/receipt` for counts/MIME; `POST /fixture/mode` accepts
`{mode: normal|reject_rcpt|drop_after_data|block_data|filing_fail|filing_unknown}`.
These helper routes exist only in the fixture process.

1. Owner: open the fixture vault; Accounts → Account settings → Send (SMTP).
   Choose Test saved connection.
   Expect successful no-message test and masked credentials. SMTP host is
   127.0.0.1, port from fixture.json, loopback/no auth; Sent uses its exact
   configured fixture mailbox. Save an approved sender/signature; reopen settings
   and confirm no saved password is exposed.
2. New message: choose Fixture A/primary, fill To/Cc/Bcc/Subject/Message, attach
   a small file, then Save draft. Expect a server-acknowledged revision. Close →
   Drafts → reopen: same text/attachments; sign-out preserves this saved draft.
   An offline edit stays visibly unsaved in memory, and closing requests discard
   confirmation. Compare two open clients editing the same revision: second
   mutation conflicts and offers Reload server draft and review.
3. Open the unread origin and Reply all. Expect Reply-To, deduplicated recipients
   without own identities, empty Bcc and no source mark-read. Edit the body of a
   quoted-comma display-name recipient and save. Forward the origin; expect the
   original attachment bytes and quoted text, without reply threading headers.
4. API key sign-in: read-only has no compose/draft/send actions; draft-only can
   save/reopen and cannot send; send-only can compose inline but cannot read
   drafts/incoming context; full key can do all scoped operations. Foreign
   account/sender/origin/draft/blob requests return403 before content or network.
   A non-admin key cannot open/configure/test SMTP. Owner-created sender-restricted
   key retains its selected ceiling when reopened in key management.
5. Full key: Send the acknowledged draft. Outbox progresses to Accepted; inspect
   one SMTP transaction, correct envelope including Bcc but no MIME Bcc header,
   attachment bytes and one local/remote Sent copy. Edit the draft afterward:
   accepted MIME stays unchanged. Retry a lost enqueue acknowledgement with the
   same idempotency key: still one submission and one SMTP transaction.
6. Set reject_rcpt and send to accepted@example.test/refused@example.test.
   Expect separate accepted/refused outcomes. Explicit refused retry addresses
   only the refused recipient. Set drop_after_data: Delivery unknown with a
   duplicate-risk decision; Refresh/restart alone never sends again. Explicit
   Assume accepted retains known refusals. Cancel is offered only before DATA.
7. Set filing_unknown or filing_fail, send, then return normal and choose
   Retry Sent filing only. Expect accepted state preserved, Message-ID deduplication and no new
   SMTP transaction. With block_data, health/navigation stay responsive; owner
   lock signs out while an explicitly queued worker finishes. Rekey is blocked
   by that live worker lease. With service vault access configured, cold restart
   and capacity release drain queued work automatically. Restored held work still
   requires explicit Resume. Revoke/rotate/narrow a queued key or disable/change its
   sender/account before DATA: no unauthorized send.
8. Native lifecycle: Windows local and remote / Android remote owner and key
   sign-in use the existing remembered secure profile. Explicit Lock suppresses
   reconnect in the running WebView; a retained trusted profile reconnects on a
   later cold start. Forget removes that profile and suppresses cold reconnect.
   Switching sign-in cancels late automatic connections. Use separate checks for
   native WebView rendering and provider behavior.
