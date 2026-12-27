# Local client and delegated permissions

The workspace API supports encrypted search, MIME export and optimistic
local edits. Outbound correspondence adds independent `draft` and `send`
grants, encrypted drafts, reply/forward and SMTP/outbox. See
[outbound-correspondence.md](outbound-correspondence.md) for its route, sender,
crash and validation contracts. The owner controls [OAuth sign-in and IMAP IDLE](mail-providers.md).
Account administrators can check the authentication mode and watch status.
Tokens, sign-in actions and IDLE configuration are unavailable to API keys.

## Permission and compatibility contract

| Grant | Implemented authority | Additional boundary |
| --- | --- | --- |
| read | Scoped query/full-text search, MIME, attachment download/preview, EML/MBOX exports and index status | Account filtering precedes paging and content reads; export ownership and expiry apply |
| sync | Remote folder discovery, selected-folder import, job start/stop/retry | Account scope; one active job per vault; bounded provider retry |
| write | Local folders, labels, read/flag/move, Trash/restore, existing bulk/rules/views | Individual edits require If-Match; rename/merge and bulk retain explicit contracts |
| draft | Own encrypted draft list/create/update/delete and revision-bound attachments | Account and sender scope; no send or incoming read authority |
| send | Own immutable inline or revision-bound submission and explicit outbox controls | Live account/sender/ancestor/fingerprint checks; stored draft also needs draft; quoting also needs read |
| purge | Permanent local purge, Trash emptying and retention selection | Bound preview, account/issuer/revision checks, expiry, 1,000 items and byte cap |
| remote_write | Explicit provider flag, MOVE and targeted delete | Owner opt-in per account; bound preview and identity checks; safe outcome recovery |
| manage_accounts | Connection/settings read/update and connection test | Existing allowed accounts only; no stored password returned; creation/deletion remains owner-only |
| manage_keys | Child issuance, narrowing, revocation and rotation | Live ancestor grant/account intersection; no self/parent/sibling administration |
| manage_sync | Durable schedule and import policy administration | Enabling requires sync; launch revalidates issuer; provider mutation opt-ins remain owner-only |
| backup | Verified encrypted whole-vault snapshot/download | Unrestricted whole-vault scope and separate backup password |
| restore | Isolated validation/migration and new-vault commit | Unrestricted whole-vault scope; fresh grants; no existing target overwrite |

New grants are off by default. Existing keys retain their exact permissions.
An old agent `sync` key without `remote_write` now imports only, even if the
account previously enabled `sync_mark_read` or `sync_archive`. An agent needs
both `remote_write` and the new owner-controlled account opt-in for those
post-import effects. Owner jobs retain their existing explicit Seen/archive
opt-ins. Delegated account/policy administration cannot enable either legacy
post-import opt-in or the new provider-write switch.

Owner `/api` uses the interactive session/control-plane credential. Private
agent keys authenticate `/agent`; a control-plane bearer cannot impersonate an
agent. Owner lock does not revoke agent keys or interrupt an accepted agent job;
it pauses future scheduled launches. Every warm request resolves current sidecar
ancestry, so parent revoke/delete/narrowing and key rotation apply immediately.

Sender ceilings use account-qualified `account_id:identity_id` values on typed
`/api/keys` and `/agent/keys` requests. Absent sender scope means unrestricted
within the account ceiling; a nonempty list cannot be expanded past any ancestor.
The compatibility `/api/api-keys` accepts its original fields and rejects extra
grant fields rather than silently issuing a broader key. All old keys retain
their exact grants and gain no outbound authority.

### Delegated first-party client transport

API-key clients keep the app shell local and call `/agent` with the private key
as a Bearer credential. `/agent/client/bootstrap` returns the initial mailbox
shape plus the same live `capabilities` document as `/agent/capabilities`.
`features` describes implemented functions; only `permissions` authorizes them.
Keys with `read` receive scoped accounts, folders, labels, a 50-message INBOX
page and its scoped count. Scope is applied before account projections and
before message retrieval or pagination. Stored account passwords are never
selected by the delegated account-list path.

Every valid key can bootstrap or call `/agent/status/metadata` to discover its
live grants and allowed account picker entries (`id` and `name` only). A key
without `read` receives empty messages/folders/labels and `total: null`; discovery
does not read mailbox tables, counters, connection settings or credentials.
Status metadata includes the vault's display name, never its physical path.
Sync-only clients use the existing principal-scoped `/agent/sync/status`;
metadata discovery does not expose another principal's jobs.

Delegated remote image loading requires `read` and uses the existing SSRF,
tracking, raster and network privacy filters. `/agent/inline-images/{id}` checks
the attachment's parent account before reading image bytes. Responses use
no-store and nosniff. Disconnecting a key client clears its local authentication
state; it neither locks an owner session nor revokes the reusable key.

The loopback desktop relay returns separate `api_base` and `agent_base` values.
Requests under `agent_base` target only the upstream `/agent` namespace; the
existing `api_base` continues to serve public `/api/info` compatibility checks
and owner-session clients. Namespace traversal is rejected before network I/O.
TLS hostname verification, explicitly selected DNS, stripped browser cookies
and origin headers, stripped upstream cookies, and no retry after transmission
remain unchanged.

## Encrypted read path

Schema 17 stores original MIME, FTS5 token/trigram indexes, resume checkpoints
and bounded export spools in the SQLCipher database. There is no plaintext
external search index. Background backfill uses transactions of
at most 200 messages and 4 MiB of body/HTML, except a single oversized message;
concurrent imports update indexes atomically. `/search/status` reports scoped
total/indexed/remaining/phase. Backfill resumes after reopen. Secondary handle
closure leaves the primary builder running; snapshot/rekey maintenance stops
all builders for the affected vault before touching its encrypted pages.

The compact message-list metadata index builds in the background, including
existing schema-17 vaults whose body index is ready. Status reports independent
`metadata_ready`, `metadata_phase` and sanitized `metadata_error_code`. Until
commit, summary queries use their previous path. Encrypted WAL keeps readers
available through index spill; new connections perform no optimizer maintenance
or redundant current-schema writes. Busy WAL transitions return retryable 409.
Metadata failure leaves body backfill and ordinary mail reads available.

`POST /search/full-text` accepts an FTS5 expression. Existing body filters keep
literal substring semantics: trigram MATCH narrows candidates, LIKE verifies
them, and unindexed legacy rows stay searchable during migration. Short and
unsupported literal forms use the fallback predicate.

New sync imports retain the original RFC822 bytes. `/messages/{id}/raw/download`
returns exact EML with `X-Ogygia-MIME-Provenance: original`; older messages are
reconstructed and explicitly marked `reconstructed`. Raw JSON is capped at
256 KiB and directs larger downloads to the binary route. MBOX uses valid
envelope separators and escaped body From-lines; multi-EML exports include
provenance metadata. Forgotten original bytes cannot be recovered from old rows.

Exports are limited to 1,000 messages and 64 MiB each, three active exports and
128 MiB per principal, 256 MiB per vault, with 15-minute expiry. Scoped keys
cannot download another principal's spool or an export outside their current
account boundary. Purge expires exports containing removed messages.

Attachments are authorized against their parent message before reading blobs.
Single byte ranges return 206 or typed 416. Preview is limited to verified
passive raster content and 5 MiB; unsupported active content is rejected.
Content responses use private/no-store and nosniff headers.

## Local edits and purge

Read/flag/move/labels/Trash/restore carry `If-Match: <workspace_revision>`.
Missing revisions return 428, stale revisions 412, and structural conflicts
409. Accepted edits and their audit metadata commit atomically. The UI submits
the displayed revision, refreshes conflicts, and requires another user action.
Bulk undo compares the applied state/revision and preserves later edits. Its
snapshot includes the previous Trash folder; old operation records remain
readable. Restore returns to that folder or reports an INBOX fallback.

Folder rename and bounded label rename/merge expose explicit reference policy
for rules/saved views. Shared references cannot be rewritten partially across
accounts. Label preview binds selected IDs, revisions, principal and account.

Purge preview binds the same boundaries plus count/bytes/expiry. Apply rechecks
every boundary before deleting rows, attachments, originals and indexes in one
transaction. Tombstones retain account/source UID identity, preventing the same
source generation from reimporting a locally purged message. A new UIDVALIDITY
generation remains a distinct identity. Legacy direct destructive owner routes
return 409 and direct callers to preview/apply. Local write alone grants neither
permanent deletion nor provider mutation. SQLCipher secure_delete is enabled;
this is logical encrypted-vault removal, not a promise to erase old backups.

## Provider operations and schedules

Provider errors contain safe `code`, `message` and `retryable` fields. Retry is
bounded and authentication/identity errors are not blindly retried. Job progress
distinguishes scanned messages, downloaded_messages and committed imports.
UIDVALIDITY, source-folder identity, deduplication and configured limits survive
reconnects; raw MIME/body/attachments/indexes commit together.

Remote preview captures account, UIDVALIDITY, UID, endpoint/user/TLS identity,
issuer, operation and expiry. Apply rechecks opt-in/grants/account and source
identity. MOVE requires provider MOVE support. Delete requires UIDPLUS and uses
UID EXPUNGE for selected UIDs; it never performs broad EXPUNGE/CLOSE. Partial
results are durable. An operation is recorded inflight before a provider command;
an uncertain MOVE retains a durable source claim and is never repeated through
retry or a fresh preview. Inspect/reconcile outcomes before another mutation;
unknown MOVE requires manual provider verification. History is bounded and
principal/scoped; unlocked owner sessions share the vault's owner principal.

Schedules persist issuer identity and explicit account selection, never bearer
credentials. Each launch freshly checks manage_sync, sync, account scope and
remote authority. Owner logout and session expiry preserve the independent
background service. Disabling a service or schedule prevents future launches
and is rechecked at worker acceptance. Provider maintenance is a
per-vault lease; network waits do not hold the global job-service lock or block
unrelated vaults.

## Key administration and encrypted transfers

A delegated issuer can create only descendants within its current permissions
and account boundary, then narrow/revoke/rotate them. Rotation changes the
credential while preserving logical principal ID and child boundaries. Old
credentials fail immediately. IDs are monotonic; missing/revoked/cyclic ancestors
deny access. Audit records live inside the encrypted vault and omit credentials.

Backup holds exclusive vault maintenance, pauses indexing, checkpoints WAL,
copies encrypted pages, rekeys the copy with a distinct password and verifies
reopening/integrity. The package contains an independently encrypted sidecar
(scrypt + SecretBox), encrypted DB and checksummed manifest. Existing scoped API
keys cannot decrypt the snapshot using their live-vault access. The 20 GiB
transfer cap applies to creation and upload. Passwords are not persisted or
reflected in validation errors.

Restore accepts only the three expected uncompressed archive members, verifies
size/hash/schema/cipher integrity and sidecar authentication, and migrates an
isolated encrypted stage. Commit revalidates live whole-vault permission, reserves
a new simple `.cbox` filename, changes its password and discards copied agent
slots. Existing targets and newer schemas return 409. Exclusive target maintenance
prevents concurrent owner open/create; failure rolls back only the operation's
owned destination pair. The source vault and validated encrypted package remain
available. Unlock the new vault to issue fresh keys.

## Validation and review

Regression commands:

```powershell
python -m unittest discover -s tests -v
node --test tests/*.mjs
npm run build:assets
python build.py
python -X pycache_prefix=.build/pycache -m compileall -q ogygia scripts tests
docker compose config --quiet
git diff --check
```

Tests include no/invalid/revoked bearer, unchanged legacy combinations, new
grants, two-account boundaries, owner access, warm revoke/rotation/narrowing,
provider partial/retry/identity failure, CAS/undo, purge, encryption and isolated
restore failures. See [API responsiveness](api-responsiveness.md) for indexing
and concurrency checks.

## Current agent route matrix

These routes cover core workspace operations. The account restrictions above
apply to each grant. Equivalent `/api` routes use owner sessions. See also
[archive transfers](archive-portability.md), [outbound mail](outbound-correspondence.md)
and [SMTP capture](smtp-test-capture.md).

| Method and route | Required grant | Source |
| --- | --- | --- |
| GET /agent/accounts | read | ogygia/server.py |
| GET /agent/accounts/{account_id}/remote-folders | sync | ogygia/local_sync_api.py |
| PUT /agent/accounts/{account_id}/remote-write | owner only (remote_write) | ogygia/local_sync_api.py |
| GET /agent/accounts/{account_id}/settings | manage_accounts | ogygia/local_sync_api.py |
| PUT /agent/accounts/{account_id}/settings | manage_accounts | ogygia/local_sync_api.py |
| GET /agent/accounts/{account_id}/sync-policy | manage_sync | ogygia/local_sync_api.py |
| PUT /agent/accounts/{account_id}/sync-policy | manage_sync | ogygia/local_sync_api.py |
| POST /agent/accounts/{account_id}/test-connection | manage_accounts | ogygia/local_sync_api.py |
| POST /agent/backups | backup | ogygia/vault_transfer.py |
| GET /agent/backups/{identity} | backup | ogygia/vault_transfer.py |
| GET /agent/backups/{identity}/download | backup | ogygia/vault_transfer.py |
| POST /agent/bulk | read for dry_run; write for apply | ogygia/workspace_api.py |
| POST /agent/bulk/{operation_id}/undo | write | ogygia/workspace_api.py |
| GET /agent/capabilities | authenticated key | ogygia/workspace_api.py |
| GET /agent/events | read | ogygia/workspace_api.py |
| GET /agent/export | read | ogygia/local_read.py |
| POST /agent/exports | read | ogygia/local_read.py |
| GET /agent/exports/{export_id} | read | ogygia/local_read.py |
| GET /agent/exports/{export_id}/download | read | ogygia/local_read.py |
| GET /agent/filters | read | ogygia/server.py |
| POST /agent/filters | write | ogygia/server.py |
| DELETE /agent/filters/{filter_id} | write | ogygia/server.py |
| PUT /agent/filters/{filter_id} | write | ogygia/server.py |
| GET /agent/folders | read | ogygia/server.py |
| GET /agent/jobs | read | ogygia/workspace_api.py |
| POST /agent/jobs | sync | ogygia/workspace_api.py |
| GET /agent/jobs/{job_id} | read | ogygia/workspace_api.py |
| POST /agent/jobs/{job_id}/retry | sync | ogygia/workspace_api.py |
| POST /agent/jobs/{job_id}/stop | sync | ogygia/workspace_api.py |
| GET /agent/keys | manage_keys | ogygia/key_admin.py |
| POST /agent/keys | manage_keys | ogygia/key_admin.py |
| PUT /agent/keys/{key_id} | manage_keys | ogygia/key_admin.py |
| POST /agent/keys/{key_id}/revoke | manage_keys | ogygia/key_admin.py |
| POST /agent/keys/{key_id}/rotate | manage_keys | ogygia/key_admin.py |
| GET /agent/labels | read | ogygia/server.py |
| POST /agent/labels/merge | write | ogygia/local_write.py |
| POST /agent/labels/preview | write | ogygia/local_write.py |
| POST /agent/labels/rename | write | ogygia/local_write.py |
| GET /agent/local-audit | read | ogygia/local_write.py |
| POST /agent/local-folders | write | ogygia/local_write.py |
| POST /agent/local-folders/rename | write | ogygia/local_write.py |
| GET /agent/messages | read | ogygia/server.py |
| GET /agent/messages/count | read | ogygia/server.py |
| GET /agent/messages/{email_id} | read | ogygia/server.py |
| GET /agent/messages/{email_id}/attachments | read | ogygia/server.py |
| GET /agent/messages/{email_id}/attachments/{attachment_id} | read | ogygia/local_read.py |
| GET /agent/messages/{email_id}/attachments/{attachment_id}/preview | read | ogygia/local_read.py |
| GET /agent/messages/{email_id}/content | read | ogygia/server.py |
| PATCH /agent/messages/{email_id}/flag | write | ogygia/server.py |
| PATCH /agent/messages/{email_id}/labels | write | ogygia/server.py |
| PATCH /agent/messages/{email_id}/move | write | ogygia/server.py |
| GET /agent/messages/{email_id}/raw | read | ogygia/local_read.py |
| GET /agent/messages/{email_id}/raw/download | read | ogygia/local_read.py |
| PATCH /agent/messages/{email_id}/read | write | ogygia/server.py |
| POST /agent/messages/{email_id}/restore | write | ogygia/local_write.py |
| POST /agent/messages/{email_id}/spam | write | ogygia/server.py |
| GET /agent/messages/{email_id}/thread | read | ogygia/server.py |
| PATCH /agent/messages/{email_id}/trash | write | ogygia/local_write.py |
| GET /agent/operations | read | ogygia/workspace_api.py |
| POST /agent/purge/apply | purge | ogygia/local_write.py |
| POST /agent/purge/preview | purge | ogygia/local_write.py |
| POST /agent/query | read | ogygia/workspace_api.py |
| POST /agent/query/count | read | ogygia/workspace_api.py |
| GET /agent/remote-actions | remote_write | ogygia/local_sync_api.py |
| POST /agent/remote-actions/apply | remote_write | ogygia/local_sync_api.py |
| POST /agent/remote-actions/preview | remote_write | ogygia/local_sync_api.py |
| GET /agent/remote-actions/{action_id} | remote_write | ogygia/local_sync_api.py |
| POST /agent/remote-actions/{action_id}/reconcile | remote_write | ogygia/local_sync_api.py |
| POST /agent/remote-actions/{action_id}/retry | remote_write | ogygia/local_sync_api.py |
| POST /agent/restores/validate | restore | ogygia/vault_transfer.py |
| GET /agent/restores/{identity} | restore | ogygia/vault_transfer.py |
| POST /agent/restores/{identity}/commit | restore | ogygia/vault_transfer.py |
| POST /agent/rules/apply-existing | read for dry_run; write for apply | ogygia/workspace_api.py |
| POST /agent/rules/preview | read | ogygia/workspace_api.py |
| POST /agent/search/query | read | ogygia/local_read.py |
| GET /agent/search/status | read | ogygia/local_read.py |
| POST /agent/sync | sync | ogygia/server.py |
| GET /agent/sync/schedules | manage_sync | ogygia/local_sync_api.py |
| POST /agent/sync/schedules | manage_sync; enabled also sync | ogygia/local_sync_api.py |
| DELETE /agent/sync/schedules/{schedule_id} | manage_sync | ogygia/local_sync_api.py |
| GET /agent/sync/schedules/{schedule_id} | manage_sync | ogygia/local_sync_api.py |
| PUT /agent/sync/schedules/{schedule_id} | manage_sync; enabled also sync | ogygia/local_sync_api.py |
| GET /agent/sync/status | read OR sync (initiator history) | ogygia/server.py |
| GET /agent/views | read | ogygia/workspace_api.py |
| POST /agent/views | write | ogygia/workspace_api.py |
| DELETE /agent/views/{view_id} | write | ogygia/workspace_api.py |
| GET /agent/views/{view_id} | read | ogygia/workspace_api.py |
| PUT /agent/views/{view_id} | write | ogygia/workspace_api.py |
