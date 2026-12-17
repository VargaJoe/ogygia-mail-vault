# Delegated client mode

[Outbound correspondence](outbound-correspondence.md) covers the composer,
encrypted drafts, separate draft and send grants, sender restrictions,
SMTP settings and durable outbox. For server-side checks see
[local client permissions](local-client-permissions.md).
Backend permission and account checks remain authoritative.

## Action × route × permission

The local UI selects the `/agent` namespace only after API-key sign-in. Routes
below are relative to that namespace; owner sign-in continues to use `/api`.
Capabilities authorize actions; a server feature flag alone never does.

| UI action | Delegated route | Required permission / account check |
| --- | --- | --- |
| Connect and paint the first screen | `GET /capabilities`, `GET /client/bootstrap`, `GET /status/metadata` | Valid key; bootstrap loads mail only with `read`, otherwise scoped account IDs/names only |
| List/open/search/thread/source/attachment | `GET /messages`, `/messages/{id}`, `/messages/{id}/content`, `/messages/{id}/thread`, `/messages/{id}/raw`, `/messages/{id}/attachments`; `POST /query`, `/query/count` | `read`; message/account scope before retrieval |
| Inline image / explicitly requested remote image | `GET /inline-images/{id}`; `POST /remote-images` | `read`; parent message scope for inline image; existing URL and image protections |
| Download / export | `GET /messages/{id}/raw/download`, `/messages/{id}/attachments/{attachment_id}`; `POST /exports`; `GET /exports/{id}`, `/exports/{id}/download` | `read`; caller-bound selection/job and account scope |
| Folder/label/view/rule/history reads | `GET /folders`, `/labels`, `/views`, `/filters`, `/operations`, `/events`, `/search/status`; `POST /rules/preview` | `read`; scope; read-only opening never sends mark-read |
| Read/star/spam/local move/Trash/restore/labels | Mutation `/messages/{id}/read`, `/flag`, `/spam`, `/move`, `/trash`, `/restore`, `/labels` | `write`; displayed revision and message scope |
| Local organization / batch / rules | `/local-folders`, `/local-folders/rename`, `/labels/preview`, `/labels/rename`, `/labels/merge`, `/bulk`, `/bulk/{id}/undo`, `/rules/apply-existing`; mutation `/views`, `/filters` | `write`; scoped selection and revision/preview checks |
| Permanent delete / Empty Trash / retention | `POST /purge/preview`, `/purge/apply` | Independent `purge`; caller/scope-bound preview and explicit count confirmation |
| Start/stop/retry import and discover mailboxes | `POST /sync`, `/jobs/{id}/stop`, `/jobs/{id}/retry`; `GET /accounts/{id}/remote-folders` | `sync`; account scope; no implicit provider write |
| Current sync status / history | `GET /sync/status`; `GET /jobs`, `/jobs/{id}` | Status `read` or `sync`; ordinary history `read` |
| Account connection settings / test | `/accounts/{id}/settings`, `POST /accounts/{id}/test-connection` | `manage_accounts`; existing scoped account only |
| Import policy and schedules | `/accounts/{id}/sync-policy`, `/sync/schedules` | `manage_sync`; enabling schedules also requires `sync`; provider opt-ins remain owner-only |
| Provider preview/apply/history/reconcile/retry | `/remote-actions`, `/remote-actions/preview`, `/remote-actions/apply`, `/remote-actions/{id}/reconcile`, `/remote-actions/{id}/retry` | `remote_write`; account owner opt-in and bound preview still required |
| Descendant key management | `/keys`, `/keys/{id}`, `/keys/{id}/revoke`, `/keys/{id}/rotate` | `manage_keys`; grant/account ceilings and ancestor authorization |
| Encrypted backup / isolated restore | `/backups`, `/backups/{id}/download`; `/restores/validate`, `/restores/{id}/commit` | Independent `backup` / `restore`, both require whole-vault scope |
| Account create/delete/reorder, provider opt-in, master password, phantom items | No delegated route | Owner-only controls and handlers; no owner fallback |

All JSON and binary requests share the same transport gate. Direct fetches are
restricted to login, capability refresh, the scoped rebootstrap, and best-effort
retirement of an issued owner token. The custom-DNS relay explicitly carries the
selected `api` or `agent` namespace; it retains its target, TLS, header and cookie
restrictions and does not turn agent authentication into owner authentication.

Account metadata for clients without `read` comes from authenticated client
bootstrap, which exposes only allowed IDs and names. Administrative entry must
not automatically issue message, folder, label, rule, view or event requests.
Agent key administration uses `/agent/keys`; permanent key deletion remains an
owner operation. Unsupported owner-only hidden-item routes are not probed by an
agent. Delegated inline-image and explicitly requested remote-image reads use
authenticated `read` routes with the same content/URL protections as the owner.

## Implementation and validation contract

Shared transport denies unsupported routes and missing grants before a request.
Each action also checks its grant before a prompt, confirmation or mutation.
Static and dynamically rendered controls reflect the current capability set.
The browser batch editing workflow requires `write` even for its initial
preview; the backend retains its separately available `read` dry-run contract.
Connection and import policy sections load and save independently. Import-only
sync never submits provider opt-ins; provider changes retain bound preview and
owner opt-in checks. Backup and restore controls are independent, and the server
continues to enforce whole-vault scope.

Permission changes, revocation, expiry and account changes invalidate pending
UI work and sensitive surfaces through the shared client lifecycle. A 401/403
remains an authorization failure, rather than an empty list or successful action.

### Regression checks

Use the frontend tests to verify that keyboard shortcuts and directly invoked
handlers respect permissions before prompting or issuing requests.

```powershell
node --test tests/test_delegated_actions_ui.mjs tests/test_delegated_review_ui.mjs tests/test_delegated_transport_ui.mjs tests/test_local_write_ui.mjs tests/test_workspace_ui.mjs tests/test_search_index_ui.mjs tests/test_sync_identity_ui.mjs tests/test_vault_transfer_ui.mjs
```

Manual review should use an isolated fixture vault: read-only key opens unread
mail without changing its read state; scoped `read,write` edits only its allowed
account; `manage_keys` without `read` sees descendant keys/account names without
mail requests; `sync` without `remote_write` imports only; `manage_accounts` and
`manage_sync` expose independent forms; `backup` and `restore` expose independent
whole-vault actions. A `purge`-only key can use the Purge tab without mail-read
requests; cancel the count confirmation once, then confirm deletion in the
disposable fixture. Revoke, rotate or narrow the key while connected and verify
that sensitive panels clear and old responses cannot refill them. Return to an
owner session and verify owner account, key and recovery controls remain usable.

## Remembered native sign-in

After successful sign-in, the explicit device checkbox can save either the
owner master password or the delegated private key. Windows uses CurrentUser
DPAPI; Android uses an app Keystore key and AES-GCM with authenticated profile
metadata. Browser storage remains metadata-only and bearer sessions remain in
memory. Startup and normal foreground restore the connection and render mail,
without a required app PIN or per-open biometric prompt. Lock/sign out
suppresses immediate restoration; Forget removes the saved sign-in separately.
Offline failures retain it, while invalid/revoked credentials stop retries.

Generation checks protect requests before transport, after headers and body,
and at startup continuation boundaries. Profile/input changes and lifecycle
callbacks clear sensitive surfaces and prevent an old lookup from overwriting
new manual credentials. A late native bridge attaches without loading its old
profile after manual interaction. Login captures its target, credential kind
and remember choice before asynchronous authentication; persistence uses that
snapshot even if UI fields later change. Owner Forget retires its captured
session; key Forget does not revoke the key or send an owner lock request.
Capacitor bridge logging
is disabled because its debug method-data logging could include a credential.
