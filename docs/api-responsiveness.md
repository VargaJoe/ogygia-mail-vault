# API responsiveness and vault lifetimes

SQLCipher queries, first-open migrations, sidecar operations and IMAP calls run
in FastAPI workers. A long mailbox operation leaves the ASGI event loop free
for other requests. `/health` is an asynchronous process-liveness probe that
performs no vault I/O and does not wait for worker capacity or session cleanup.
Docker uses this endpoint with a four-second request timeout.

`/api/info` has the same independence. These public endpoints describe a live
server; they do not verify a vault password or a provider connection.

## Concurrency contracts

- `vault_requests.VaultRequestRoute` binds storage leases to synchronous
  endpoint execution. Client cancellation can end the outer HTTP task, but an
  accepted worker retains its handle until storage work finishes.
- Owner lock and agent-cache expiry remove future access immediately and defer
  closing handles that accepted requests still use. Agent keys remain independent
  of owner lock and are verified against the live sidecar on every request.
- `vault_runtime` serializes cold opens and migrations per resolved vault path;
  concurrent requests using one key recheck the cache after waiting.
- Rekey returns HTTP 409 while other requests, cold opens or durable sync work
  use the vault. New requests also receive 409 during exclusive maintenance.
- Storage registers thread-local connections, closes them when the handle is
  retired, and invalidates idle connections after password rotation.
- Keyring read-modify-write operations share a per-sidecar lock across handles.
  Concurrent create/delete/revoke/reseal cannot overwrite each other's changes
  or restore revoked keys from an older snapshot.

## Regression and manual smoke

```powershell
python -m unittest discover -s tests -v
node --test tests/*.mjs
docker inspect ogygia-mail-vault --format '{{.State.Health.Status}}'
```

The regression suite covers migrations, query and count performance, worker
capacity, owner lock, rekey, expiry, cancellation and keyring concurrency.

For manual smoke, open the owner UI, unlock a vault and start a large body query.
In a second tab check `/health` and `/api/info`, then read account/label metadata
with a configured key. Lock the owner UI during another query: future owner reads
must be denied, while the accepted query finishes and agent reads remain allowed.
Use disposable vaults for rekey, revocation and client-cancellation trials.

## Background indexing

Background encrypted index migration returns before backfill, retains a durable checkpoint, and ordinary secondary handle closure does not stop its primary builder. Snapshot/rekey pauses all index workers for that vault before touching encrypted pages. Worker request leases and public health/info isolation remain covered by the full suite. Transfer/provider maintenance reserves one vault under a short job-service lock, so another vault can still register/touch an owner, inspect progress or start sync during a long snapshot.

## Navigation and initial owner access

Owner registration, refresh
and lock use a short in-memory registry lock, independent of scheduler/history
SQL. Scheduled launches bind an independent service token and check it again
after preparation, before accepting a worker. Owner logout/expiry does not
revoke that service. Explicit service disable denies future scheduled launches;
accepted operations retain their storage lifetime and independent workers finish.
Internal scheduler/start work holds a lifecycle lease through durable cancellation
or acceptance. After queued-job SQL, enabled accounts and delegated grants/scope
are rechecked and `remote_write` is refreshed before a worker can launch.
Initial UI access requests `/api/status?include_sync=false`, while the complete
status response computes one consistent sync snapshot instead of three.

Full-text indexing accelerates body search. Label/folder lists have a separate
encrypted covering index, `idx_workspace_list_metadata`, containing summary
fields and excluding body, HTML, raw MIME and attachment contents. This avoids
reading wide email-row overflow pages just to render metadata. It is created
once when an older vault, including an existing schema-17 vault, next opens.

Construction runs in the existing background index worker, before body backfill;
cold open publishes the handle first. Until the metadata index is committed,
message queries retain the previous summary path. Later requests automatically
switch to the covering index. Existing schema-17 vaults with ready body search
also start the missing metadata build. Search status reports `metadata_ready`,
`metadata_phase` and a sanitized `metadata_error_code` independently of body
readiness; the UI keeps polling while either index is building. Cancellation
interrupts index SQL and must finish before connection closure or maintenance;
an unfinished stop fails closed. The missing index remains a restart checkpoint.

Encrypted connections use persistent WAL before migrations and background work.
This permits reads during index writes, including cache spill; DELETE journaling
can block those reads even when the builder runs in another thread. A busy
journal transition is bounded and returns a retryable 409 for owner and agent
opens, while an existing owner session remains available. Snapshot/rekey still
stop builders and checkpoint encrypted pages before maintenance. WAL and shared
memory sidecars stay outside Git and Docker build context.

Opening a request connection skips `PRAGMA optimize`, which can trigger
`ANALYZE` and wait for an active writer. A current schema requires no migration.
Older schemas still migrate, and newer schemas remain rejected. Regression
coverage opens a fresh thread, a separate owner handle and a scoped private-key
handle during the actual index statement, preserving scoped pages and status.

Backup publication stays inside maintenance: the verified package digest,
durable transfer record and audit event commit before indexing restarts.
See [local client permissions](local-client-permissions.md) for the route matrix.
