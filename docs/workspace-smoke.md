# Agent Mail Workspace smoke checklist

Use a disposable vault and a test IMAP mailbox. Local batches change only the
vault. Remote mark-read/archive act on the test mailbox when explicitly enabled.

## Windows owner and external agent

- Unlock a disposable vault, configure two test accounts, and import mail with
  Cc, attachment and linked References/In-Reply-To headers.
- In Settings → Mail operations, search across accounts/folders using recipient/Cc, date,
  unread, star, label and attachment fields. Save and reopen a smart folder.
  With more than 50 results, use Next/Previous after a remote-client login.
- Preview selected messages and all matches; apply read/star/move/label changes.
  Check folder unread counts and labels. Undo through history after restarting.
  Edit one message after a batch and confirm its undo reports a conflict.
- Start account/selected-folder sync, request Stop during downloading, and Retry.
  Confirm committed bodies/attachments are not fetched twice. Restart during
  a job and check interrupted history on the next unlock.
- Enable autosync for one account. Check next run, last result and warnings.
  Log out the owner and expire its session: schedules and an active agent job
  continue through the enabled service. Explicitly disable the service or
  schedule: no future run starts. Re-enable it and confirm due runs resume.
- Create a scoped read/write/sync key. Run the external example using
  OGYGIA_AGENT_KEY from a secret manager, first with --once, then --apply --retry.
  Undo its operation ID. Confirm foreign account detail/thread/attachment/bulk
  and job requests are denied. Revoke the warm key and confirm the next request
  fails; do not print or save its value.
- Import another test message while observing /agent/events. Confirm only its
  allowed account produces visible events and expired cursors require resync.
- With remote opt-ins enabled, verify Seen/Flagged import and archive on a
  server supporting MOVE, and on UIDPLUS without MOVE. Include an unrelated
  already-Deleted test message: it must survive archive. On an unsupported
  server, confirm a warning and preserved source/downloaded copy.

## Raspberry Pi and ARM64 deployment

- Build or pull the intended ARM64 image and launch it with a new
  disposable data mount. Check /api/info and owner unlock from Windows.
- Repeat scoped agent workflow, owner lock/autosync, Stop/Retry, restart recovery
  and actual provider archive checks above. Inspect warnings and attachment data.
- Run `python scripts/benchmark_workspace.py --rows 50000` inside the intended
  runtime. Compare page and count latency and memory across repeated runs.
- Confirm ARM64 startup, SQLCipher-backed reopening and persistent job/view/
  operation history after a container restart. Record the device, image digest,
  provider/capabilities, commands and results before claiming device validation.

## Repeatable regression gates

Provide OpenSSL 1.1.1 or later for loopback TLS tests. Browser checks use
Playwright from Node module resolution or the `PLAYWRIGHT_MODULE_PATH`
environment variable.

For clean npm installs, compiled CSS checks and the Tailwind 4 CLI/source
contract, see [Frontend asset baseline](frontend-assets.md).

For long-query/migration, health, concurrent lock/cache expiry and cancellation
checks, see [API responsiveness and vault lifetimes](api-responsiveness.md).

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -s tests -v
node --test tests/*.mjs
npm run build:assets
python build.py
docker compose config --quiet
python -m compileall -q ogygia scripts tests
git diff --check
```

On Windows with an external PYTHONPYCACHEPREFIX, use
`python -X pycache_prefix=.build/pycache-workspace -m compileall -q ogygia scripts tests`.

## Local client permission migration and focused smoke

The extension policy is documented in
[Local client permissions](local-client-permissions.md) and the actual routes in
[Agent API](agent-api.md#local-client-permission-extensions). Existing keys retain
their grants. Agent sync without `remote_write` is now import-only and reports
`remote_write_required` for configured post-import actions. The new owner
remote-write switch defaults off. Owner legacy Seen/archive opt-ins remain
supported; delegates cannot enable either those flags or the new switch.
Individual local edits now require the displayed `If-Match` revision; direct
permanent deletion must use a captured purge preview.

The local fixture suites use disposable encrypted vaults and simulated IMAP.
They verify protocol behavior without changing a real provider. Repeat with the
working Windows Python runtime:

```powershell
python -m unittest discover -s tests -p test_local_sync_api.py -v
python -m unittest discover -s tests -p test_workspace_sync.py -v
python -m unittest discover -s tests -p test_sync_progress.py -v
python -m unittest discover -s tests -p test_uidvalidity_identity.py -v
node --test tests/test_workspace_ui.mjs tests/test_sync_identity_ui.mjs
```

Use the fixture suites for denial/defaults, foreign-account targets, write-only
credentials, endpoint rebinding, bounded network retry, partial results,
UIDVALIDITY changes, interrupted inflight recovery, unknown MOVE/no replay,
new-preview replay denial, target-only deletion and unrelated Deleted messages.
Schedule fixtures check live issuer revocation/narrowing, a second launch-time
grant/scope check, owner lock and independent active jobs. Provider leases must
reject same-vault sync/key/snapshot changes while unrelated vaults stay usable.

Manual owner/client checks on a disposable vault:

- Edit an existing account. Confirm the password stays blank/write-only and
  changing host/port/user/TLS requires replacement credentials. Test the saved
  connection. Confirm invalid credentials/network/TLS show a safe typed error.
- Discover remote mailboxes and run a selected-folder job. Observe separate
  scan/download/commit progress; interrupt a connection and confirm bounded
  retry only fetches uncommitted UIDs. Stop and retry without duplicate rows or
  attachments. An old sync key must never send STORE/MOVE/EXPUNGE.
- Turn on the owner account switch explicitly, select messages and open Mail
  workspace → Provider actions. Preview flags/MOVE/delete and inspect bound
  source identities before apply. Reopen saved outcomes after a new owner
  unlock. A failed/unknown MOVE must not be replayed by Retry or a new preview.
- In Sync and schedule, create/edit/delete an account schedule. Check its scope,
  interval, issuer and pause reason. Revoke/narrow a delegated issuer while its
  schedule is due; no future job should launch. Owner logout preserves schedules.
  Explicit service or schedule disable stops future launches. Accepted jobs
  remain independent of owner sessions; service/issuer revocation is checked
  again at provider boundaries.
- Read FTS backfill status, import exact original MIME, and export both original
  and legacy reconstructed EML/MBOX. Check provenance, MIME attachments and
  escaped From-lines. Verify scoped foreign bodies/raw/attachments are denied
  before content retrieval. Close a second handle during backfill and confirm
  the primary index worker continues.
- Exercise local folder/label rename, Trash/previous-folder restore, stale
  `If-Match` rejection and bulk undo after a newer edit. Include Trash → Archive
  → undo → restore and ensure the original previous folder survives.
- Preview selected/Trash/retention purge, change a selected revision, and confirm
  stale apply fails. Apply a new preview, then sync: tombstoned identities stay
  absent and prepared exports containing purged content are unavailable.
- Create a narrow descendant key, rotate it, then narrow/revoke its ancestor.
  Verify immediate warm-cache denial and no self/parent/sibling escalation.
- Create/download an independently encrypted whole-vault backup. Deny a scoped
  backup/restore key. Validate a corrupted/newer-schema package and reject an
  existing target name. Restore to a new disposable vault and confirm old keys
  are disabled, the original vault/input remain intact, and reopening/search
  work after owner-issued replacement keys.

Actual provider connectivity/flags/MOVE/deletion require a separately authorized
test mailbox smoke. Raspberry Pi, installed desktop/mobile and physical-device
coverage remain separate checks; fixture and build results do not prove them.

Navigation smoke after a local runtime update:

- Reload and unlock the owner UI. The first open builds a missing compact
  encrypted list index once; subsequent navigation must not rebuild it.
- Switch between Inbox and several labels, then repeat the same switches.
  Confirm rows/counts agree and loading completes. Record first and repeat
  timings separately; full-text backfill is a separate background operation.
- Keep a sync-history request waiting on a disposable fixture and navigate or
  lock the owner UI. Navigation and lock must respond without that request
  finishing. Owner logout and expiry preserve service-backed schedules. A future
  launch must stop after service/schedule disable or issuer revoke/narrowing,
  including changes during SQL preparation.
- An accepted history/scheduler operation must finish or record cancellation
  after owner lock without a closed-connection error or an orphan queued job.
  Use the SQL-gated `test_sync_maintenance.py` regressions for this concurrency
  check; do not alter a real provider for a navigation test.
