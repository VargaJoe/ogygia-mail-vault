# Ogygia Agent API Documentation

The Agent API allows external applications — AI agents, scripts, and tools like
[OpenClaw](https://openclaw.io) — to programmatically access emails stored in an
Ogygia vault.

## Why `/api` and `/agent` are separate

The two branches serve different trust models:

- `/api` is the vault-owner UI and session-authenticated control plane.
- `/agent` is the API-key-authenticated automation plane for external tools.

Keeping them separate lets the UI continue using the broader session-based API,
while agent keys receive explicit, independent grants and an account boundary.
The complete policy and route matrix is in
[Local client permissions](local-client-permissions.md).

## Authentication

All agent endpoints require a **Bearer token** (API key) in the `Authorization`
header:

```
Authorization: Bearer <base64-encoded X25519 private key>
```

The API key is a base64-encoded X25519 private key generated when you create a
key in the Ogygia web UI. Each key can independently open the vault it was
created for — no pre-opened session or master password is required at request
time.

Locking the vault in the web UI removes only that owner's interactive session.
It does not revoke API keys, stop agent requests, or cancel a sync already
running in the background. Revoke or delete an API key explicitly to remove
agent access.

API key data is stored in a `.cbox.keys` sidecar file next to the vault.
Deleting the sidecar instantly invalidates all API keys; the master password
continues to work as always since it is the vault's native encryption key.

### Creating an API key

1. Open your vault in the Ogygia web UI.
2. Click the **Accounts** icon in the top bar (@ icon).
3. Scroll down to the **API Keys** section.
4. Click **New Key** and fill in:
   - **Key Name**: a label for your reference (e.g. "OpenClaw Agent").
   - **Permissions**: select the grants needed for this key. `read`, `sync` and
     `write` retain their separate roles; the seven additional grants are
     `manage_accounts`, `manage_keys`, `manage_sync`, `purge`, `remote_write`,
     `backup` and `restore`.
   - **Allowed Accounts**: leave empty for all accounts, or enter comma-
     separated account IDs to restrict access.
5. Click **Create**. Copy the key immediately — it won't be shown again.

### Revoking a key

Click the ⊘ icon next to any key in the API Keys list. Revoked keys immediately
stop working. You can also permanently delete a key. Revocation, deletion and
ancestor narrowing are checked on the next request, including warm cached
handles. Managed rotation replaces the credential for the same principal and
immediately denies the old credential; it returns the replacement secret once.

---


## Endpoints

Base URL: `https://mail.example.test/agent`

### List Accounts

```
GET /agent/accounts
```

Returns accounts the API key has access to (sensitive fields like `imap_pass`
are stripped).

**Response:**

```json
{
  "accounts": [
    {
      "id": 1,
      "name": "Personal mail",
      "imap_host": "imap.example.test",
      "imap_port": 993,
      "imap_user": "user@example.test",
      "enabled": 1,
      "max_messages": 200
    }
  ]
}
```

### List Folders

```
GET /agent/folders?account_id=1
```

| Parameter    | Type | Required | Description                        |
|-------------|------|----------|------------------------------------|
| `account_id` | int  | No       | Filter by account. Omit for all.  |

### List Messages

```
GET /agent/messages?folder=INBOX&account_id=1&offset=0&limit=50&search=invoice
```

| Parameter    | Type   | Required | Default | Description            |
|-------------|--------|----------|---------|------------------------|
| `folder`     | string | No       | INBOX   | Folder name            |
| `account_id` | int    | No       | —       | Account filter         |
| `offset`     | int    | No       | 0       | Pagination offset      |
| `limit`      | int    | No       | 50      | Items per page         |
| `search`     | string | No       | —       | Metadata search query  |

**Response:**

```json
[
  {
    "id": 42,
    "subject": "Your Invoice #1234",
    "sender": "billing@example.test",
    "date": "2025-01-15T10:30:00",
    "is_read": 1,
    "is_flagged": 0,
    "has_attachments": 1,
    "folder": "INBOX",
    "account_id": 1
  }
]
```

Notes:

1. The endpoint returns the message list directly (array), not a wrapped `{ emails, total }` object.
2. `GET /agent/messages/count` returns an account-scoped count for legacy query
   parameters. `POST /agent/query/count` counts the typed rich query.
3. Counts cover the complete matching selection, not the current page or a fixed
   UI page size. `/api/messages/count` uses owner authentication separately.

### Get Single Message

```
GET /agent/messages/{email_id}
```

Returns the full email including `body` (plain text) and `html_body`.

The response also includes an `attachments` array with attachment metadata.

### Get Message Content

```
GET /agent/messages/{email_id}/content
```

Returns only the message body content in a compact JSON object:

```json
{
  "html_content": "<p>Hello</p>",
  "plain_text_content": "Hello"
}
```

One of the fields may be `null` depending on how the message was stored.

### List Attachments

```
GET /agent/messages/{email_id}/attachments
```

Returns attachment metadata (filename, content_type, size) without binary data.

### Download Attachment

```
GET /agent/messages/{email_id}/attachments/{attachment_id}
```

Downloads use `application/octet-stream`, private no-store caching and
`nosniff`. Byte ranges return 206 or 416. The separate `/preview` suffix accepts
only validated raster images, bounded to 5 MiB; it never renders active HTML/SVG.

### Update Message State

```
PATCH /agent/messages/{email_id}/read
PATCH /agent/messages/{email_id}/flag
POST /agent/messages/{email_id}/spam
PATCH /agent/messages/{email_id}/move
PATCH /agent/messages/{email_id}/labels
```

All of these endpoints require the `write` permission.
Send `If-Match: <workspace_revision>` from the displayed message. Missing
preconditions return 428, stale revisions return 412 with a safe current
revision, and structural/maintenance conflicts return 409. These are local
vault changes; provider changes require the separate remote protocol below.

Examples:

```json
{ "is_read": true }
```

```json
{ "folder": "Archive" }
```

```json
{ "tags": ["package-tracking", "urgent"] }
```

Notes:

1. `/agent/messages/{email_id}/labels` replaces the full custom-label set for that message.
2. System labels are filtered by storage rules.

### Trigger Sync

```
POST /agent/sync?account_id=1
```

Requires the `sync` permission. Omit `account_id` to sync all permitted
accounts. Sync runs in the background.
An agent without `remote_write` imports only, even if the owner previously
enabled post-import Seen/archive. It receives `remote_write_required` when
those actions are configured. Agents with `remote_write` also require the
owner's explicit per-account remote-write opt-in. Owner-initiated sync retains
the owner's existing post-import opt-ins. Existing keys receive no new grants.

### Check Sync Status

```
GET /agent/sync/status
```

**Response:**

```json
{
  "in_progress": true,
  "last_result": null,
  "progress": {
    "phase": "downloading",
    "account_name": "Primary",
    "folder": "INBOX",
    "message_index": 25,
    "message_total": 100,
    "elapsed_seconds": 42.1,
    "eta_seconds": 126,
    "percent": 25.0
  }
}
```

Progress is persisted per job and scoped by account. Sync requests are serialized
per vault; a second owner or agent trigger receives HTTP 409 while that vault is
busy. Different vaults, including matching key slot numbers, are independent.

---

## HTTP client configuration

Adapt the following example to your client and load the token from a secret manager.

```yaml
tools:
  - name: ogygia-vault
    type: http
    base_url: "https://mail.example.test"
    auth:
      type: bearer
      token: "<your base64-encoded private key>"
    endpoints:
      list_emails:
        method: GET
        path: /agent/messages
        params: [folder, account_id, offset, limit, search]
      read_email:
        method: GET
        path: /agent/messages/{email_id}
      read_email_content:
        method: GET
        path: /agent/messages/{email_id}/content
      list_accounts:
        method: GET
        path: /agent/accounts
      sync:
        method: POST
        path: /agent/sync
```

---

## Workspace API (version 2)

`GET /agent/capabilities` reports the granted permissions, account scope,
features and bounds. `/openapi.json` describes bearer security and the typed
workspace requests/responses. Omitted account IDs mean **all authorized accounts**,
including on the legacy raw-array `GET /agent/messages`. Explicit foreign IDs are
rejected. Filtering happens before pagination and counts. These contracts are
also available under `/api` using an owner cookie or remote-client session.

| Operation | Endpoint | Permission |
| --- | --- | --- |
| Rich query/count | `POST /agent/query`, `/agent/query/count` | read |
| Saved views | `GET /agent/views`, `GET /agent/views/{id}` | read |
| Saved view CRUD | `POST /agent/views`, `PUT`/`DELETE /agent/views/{id}` | write |
| Thread | `GET /agent/messages/{id}/thread` | read |
| Batch preview/application | `POST /agent/bulk` | read for dry-run, write to apply |
| Durable operation history/undo | `GET /agent/operations`, `POST /agent/bulk/{id}/undo` | read/write |
| Rule preview/application | `POST /agent/rules/preview`, `/agent/rules/apply-existing` | read/write |
| Start/stop/retry sync | `POST /agent/jobs`, `/agent/jobs/{id}/stop`, `/retry` | sync |
| Job history/detail | `GET /agent/jobs`, `/agent/jobs/{id}` | read |
| Compatibility status | `GET /agent/sync/status` | read, or sync for that initiator's jobs |
| Scoped changes | `GET /agent/events?cursor=...&limit=100` | read |

### Query and saved views

```json
{
  "filters": {
    "account_ids": [1, 2], "all_folders": true,
    "is_read": false, "is_flagged": true,
    "date_from": "2026-09-01", "date_to": "2026-09-30",
    "sender": "sender@example.test", "recipient": "copy@example.test",
    "subject": "invoice", "body": "reference", "labels": ["Reviewed"],
    "has_attachment": true, "sort": "date_desc"
  },
  "limit": 50, "cursor": null
}
```

Response: `{items, count, next_cursor}`. Reuse the same filters and the returned
opaque cursor. `folders` accepts several mailbox names; omit folder scope and
set `all_folders:true` to search everywhere. Recipient searches include Cc.
`search` covers metadata, `body` is explicit; substring metacharacters are
literal. Dates use ISO values and a date-only upper bound includes that day.
Page bounds are 1–1,000. Cursors are authenticated and bound to query/account
scope; changing either requires a new query. New imports are excluded from an
existing cursor sequence; updates/deletes can change membership, so refresh for
the current count. Saved views accept `{name, description?, filters}`. A scoped
key cannot see or modify a global or broader-account saved view.

Threads traverse both In-Reply-To and References tokens within the anchor
account. Repeated Message-IDs remain separate stored messages; they are never
used as email deduplication keys. Source mailbox + UIDVALIDITY + UID defines the
IMAP import identity.

### Atomic local batches and undo

```json
{
  "selector": {"account_ids": [1], "all_folders": true, "is_read": false},
  "action": "label_add", "value": "Reviewed", "dry_run": true,
  "max_items": 1000
}
```

Use either `selector` or `message_ids`, exclusively. Actions are `read`,
`unread`, `star`, `unstar`, `move`, `label_add`, `label_remove`. Preview returns
`message_ids`, `matched`, `changed`, and item `before`/`after` local fields. Apply
the returned IDs with `dry_run:false` and an `idempotency_key` to preserve
preview membership. A selector over its bound rejects the whole request;
`max_items` defaults to 1,000 and cannot exceed 5,000. Invalid/missing/foreign
items reject the transaction before any change. Every success is one local
transaction with normalized folder and label counts.

The same initiator/key/request replays its stored result; a changed request
using the same idempotency key is rejected. Application uses current fields,
so previews do not lock messages. The returned `operation_id` persists in the
encrypted vault. Undo restores only rows whose state and revision still match
the operation; item outcomes are `undone` or `conflict`, with later edits kept.
Repeating undo replays its stored outcome. Operation history makes recovery
possible after a client or server restart.

Rules use `{filter_ids?, message_ids? | selector?, max_items, idempotency_key?}`.
Preview returns captured IDs and cumulative rule outcomes; apply-existing is
explicit and local, with the same atomic/undo semantics. Multiple label rules
accumulate and update the normalized label index.

### Jobs and change feed

Create a job with `{account_id:1, folders:["INBOX","Projects"]}` or
`{account_ids:[1,2]}`; omit folders to use account settings. Job states are
`queued`, `running`, `stopping`, `completed`, `failed`, `cancelled`, `interrupted`.
Jobs include an opaque ID, complete account scope, initiator, timestamps,
progress, warnings, result and optional `retry_of`. Visibility requires the
**entire job scope** to be authorized. HTTP 409 indicates a busy vault. Stop
waits for an atomic message/attachment write; the socket timeout is 30 seconds.
Retry rescans safely, skipping committed source identities. Owner lock does
not cancel workers or future schedules. `/api/autosync` persists interval/scope
and runs through the explicitly enabled background service, independently of
interactive owner sessions. Disabling that service pauses future runs.

Events are ordered and persist in the encrypted vault with a 10,000-event
retention bound. Imports, local changes, jobs, batches/undo and saved views
produce events; payloads contain references and operation metadata, never
bodies, credentials or attachments. Each event and page exposes an opaque
cursor. Reuse `next_cursor` even on empty pages. If retention removes the
cursor range, response is `{events:[],next_cursor,resync_required:true}`:
rebuild the current scoped state with query/job endpoints, then continue from
that cursor. An absent cursor starts at the retained history. A cursor from
another account scope is rejected.

### Runnable external agent

`scripts/agent_workspace.py` uses only the Python standard library. It discovers
capabilities, runs and observes sync, optionally retries, reads scoped changes,
queries unread mail, previews a bounded batch, and optionally labels it.

```powershell
# Set OGYGIA_AGENT_KEY through your local secret manager/environment.
python scripts/agent_workspace.py --server https://mail.example.test --account 1 --once
python scripts/agent_workspace.py --server https://mail.example.test --account 1 --apply --retry --interval 300
python scripts/agent_workspace.py --server https://mail.example.test --undo OPERATION_ID
```

The default run previews local changes; `--apply` commits them. Its state file
stores only cursors/job/operation IDs. The example processes up to 1,000 matches
per run and prints whether more exist. It never stores or prints the bearer key.

## Local client permission extensions

Grants are independent: `write` does not imply `read`, `sync` does not imply
`remote_write`, and administration does not implicitly authorize content access.
Missing grants are denied. Existing read/sync/write keys retain their exact
grants and account boundaries. See the complete
[permission and migration contract](local-client-permissions.md).

| Grant | Agent routes and boundary |
| --- | --- |
| `read` | Existing queries/counts plus `/search/status`, `/search/query`, message `/raw` and `/raw/download`, safe attachment `/preview`, and bounded `/exports`. Account authorization precedes body/raw/blob retrieval. |
| `sync` | `/accounts/{id}/remote-folders` and existing manual job start/stop/retry. Provider discovery is read-only. |
| `write` | Local folder create/rename, label preview/rename/merge, message `/trash` and `/restore`, existing revision-checked individual edits and reversible batches. |
| `manage_accounts` | `GET`/`PUT /accounts/{id}/settings`, `POST /accounts/{id}/test-connection`; existing authorized accounts only. |
| `manage_keys` | `GET`/`POST /keys`, `PUT /keys/{id}`, `POST /keys/{id}/revoke` and `/rotate`; descendants only and live ancestor ceilings. |
| `manage_sync` | `GET`/`PUT /accounts/{id}/sync-policy`, schedule CRUD under `/sync/schedules`. Enabling schedules additionally requires `sync`. |
| `purge` | `POST /purge/preview`, `/purge/apply`; a captured, scoped, revision/byte-bound selection, maximum 1,000 messages. |
| `remote_write` | `/remote-actions` history, `/preview`, `/apply`, `/{id}`, `/{id}/reconcile` and `/{id}/retry`; authorized source identities plus owner account opt-in. |
| `backup` | `POST /backups`, `GET /backups/{id}` and `/download`; unrestricted whole-vault scope only. |
| `restore` | `POST /restores/validate`, `GET /restores/{id}`, `POST /restores/{id}/commit`; unrestricted scope, isolated validation and creation of a new vault. |

These typed routes also exist under `/api` for an unlocked owner. OpenAPI reports
their request/response schemas. Server limits, complete selection scope and live
effective grants still apply when a caller holds multiple grants.

### Search, MIME and exports

`POST /agent/search/query` accepts a `full_text` FTS5 expression separately from
existing literal substring fields. `/search/status` reports only the visible
accounts' indexed/remaining counts. Backfill is resumable inside the encrypted
vault; pending explicit full-text requests return `search_index_building`.
Trigram candidates preserve the existing literal body predicate and short-query
fallback. No plaintext external search index is created.

New IMAP imports retain exact original MIME bytes in the import transaction.
Legacy messages report `provenance: reconstructed`; they are never refetched to
claim an original. Raw JSON previews are bounded; `/raw/download` provides the
EML. `POST /exports` captures explicit message IDs or a scoped filter and returns
a principal/account-bound result. EML/TXT exports use ZIP and include provenance;
MBOX uses escaped From-lines. Exports are limited to 1,000 messages and 64 MiB,
expire after 15 minutes, and remain encrypted in the vault spool. See the
[read contracts](local-client-permissions.md) for concurrency and quota details.

### Provider settings, schedules and diagnostics

Account settings never return `imap_pass`; `credential_configured` is a boolean.
Replacement credentials are write-only. Changes to host/port/user/TLS require
fresh credentials or the owner's explicit `owner_rebind_credentials`. Delegates
cannot use owner rebinding, create/delete/reorder accounts, or enable remote
opt-ins. `sync_mark_read` and `sync_archive` are owner-only policy changes.

Create a schedule with an explicit `account_ids` list, an interval of
30–86,400 seconds and optional selected `folders`. All its accounts must be
authorized. Every delegated launch revalidates the issuing principal's live
`manage_sync` + `sync` grants and the entire account boundary. Revocation or
narrowing pauses future launches. Owner logout and session expiry leave the
background service and schedules running. Explicit service disable or schedule
disable prevents future launches and is rechecked before worker acceptance;
accepted jobs retain independent handles and recheck service/issuer authority
at provider boundaries. Schedule records contain no unlock secret.

Provider errors use safe `code`, `message` and `retryable` fields. Examples are
`provider_auth`, `provider_network`, `provider_tls`, `provider_folder` and
`provider_identity`. Raw IMAP responses and credentials are not returned.
Sync reconnect uses at most two automatic retries with bounded backoff, rescans
UIDVALIDITY/dedup state and preserves committed imports. Progress separates
`scanned`, `downloaded_messages` and `committed`, with retry attempt/delay fields
while retrying. Stop remains cooperative between bounded network operations.

### Explicit provider actions

The owner enables `/api/accounts/{id}/remote-write` explicitly; it defaults off
and delegates cannot change it. This opt-in and the `remote_write` grant are both
required for delegated post-import actions and explicit provider mutations.
Legacy owner-configured post-import flags/archive remain owner opt-ins.

Example preview:

```json
{"message_ids": [42], "operation": "seen", "value": true}
```

Operations are `seen`, `flagged`, `move` (requires `destination`) and `delete`.
The preview binds at most 100 imported messages to account, provider endpoint,
mailbox, UIDVALIDITY and source UID for 600 seconds. Apply sends
`{"preview_id":"<id>"}`. It rechecks the opt-in, full current scope, source
binding and provider identity. MOVE requires advertised UID MOVE; targeted
deletion requires UIDPLUS. Unqualified EXPUNGE/CLOSE is never used.

Per-item results persist as `applied`, `failed` or `unknown`. Reapplying a consumed
preview returns its saved result. Retry first reconciles unknown state and skips
applied items; it permits at most three sent attempts per item. A disconnected
or non-OK MOVE can have uncertain effects: it remains `unknown`, is never
automatically replayed, and blocks another preview against that source. Its
destination needs provider verification; a retryable transport error does not
authorize blind replay. Flags and targeted deletion can be reconciled against
the same verified source identity. History is bounded to 50 outcomes and hidden
outside the issuing principal's complete account scope. Owner outcomes remain
available after a new unlock session of the same vault.

### Destructive and whole-vault operations

Purge captures IDs, revisions, total bytes, account scope and expiry before
application. It never reruns a selector at apply. Source identity tombstones are
retained to prevent silent reimport, while bodies/MIME/attachments and exports
containing those messages are removed. Old direct permanent-delete/empty-folder
endpoints require migration to preview/apply. See
[purge policy](local-client-permissions.md).

Backup is a verified encrypted DB/sidecar package using a separate supplied
backup password; an old scoped API key cannot decrypt an offline snapshot by
itself. Keyring/rekey/sync operations are serialized with the snapshot. Restore
uploads and validates the package in isolation before committing a new named
vault, never replacing a live vault. Name collisions and newer schemas are
rejected. The original encrypted input is retained; restored agent access stays
disabled until the owner issues new keys. Account-restricted principals cannot
use backup/restore. Refer to the
[transfer and key policies](local-client-permissions.md) for the full protocol.

## FAQ

### Is it safe to give an AI agent access to my emails?

An authorized key opens its vault independently of the owner UI lock. The key
restricts accounts and actions. Every request revalidates the live key sidecar,
including a previously cached handle; revoke/delete takes effect on the next
request. An already authorized running sync continues with its own handle and
can be stopped through an authorized owner/job endpoint.

### Can the agent delete or modify my emails?

`write` changes the local copy. `purge` permits captured permanent local deletion.
`remote_write` plus the owner's account opt-in permits the explicit provider
protocol. Each operation requires its own grant; administration grants have
their own narrower boundaries.

### Does the agent connect to my IMAP server directly?

No. The agent reads from the local vault copy. If you grant the `sync`
permission, Ogygia imports emails from IMAP. Keys without `remote_write` perform
import-only sync. Explicit provider actions run through Ogygia's opted-in,
identity-checked remote protocol; credentials remain inside the vault.

### Can I restrict the agent to specific accounts?

Yes. When creating an API key, specify the account IDs (comma-separated) in the
**Allowed Accounts** field. The agent will only see emails from those accounts.

### What if I forget to revoke a key?

Owner lock does not revoke agent access. Revoke or delete the key to remove it.
Shutdown makes the server unavailable; valid keys work independently after it
restarts. Unfinished durable jobs become interrupted when their vault is next
opened and require an explicit retry.

### Best practices

1. **Use descriptive key names** so you know which agent uses which key.
2. **Limit permissions** — only grant `sync` if the agent genuinely needs it.
3. **Restrict accounts** — don't give a key full access unless necessary.
4. **Rotate keys** through managed rotation when maintaining the same principal;
   copy the replacement once and retire the old credential.
5. **Monitor usage** — the API Keys panel shows when each key was last used.
