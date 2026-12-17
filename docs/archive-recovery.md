# Archive portability, recovery and Settings

Accepted archive work runs on the server after a view closes or the user signs
out. Security also exposes explicit background service controls. Deployment
credential setup and cold restart behavior are described in
[Background service lifecycle](background-services.md).

Settings is the single gear entry. Accounts, Security, API keys,
Filters & Rules, Archive & Recovery, and Mail operations load only data the
current principal can access. Mail operations contains the former workspace's
advanced Search, Sync jobs, Provider actions, Purge and Batch results inside the
same Settings dialog. The separate sliders entry is removed. Advanced-search,
job-history and batch-result shortcuts open the corresponding Settings section.
Quick search, account selection, Sync now, compose, folders, undo and Lock remain
part of the mail workflow. Account Receive/Send editors retain
their own dirty forms; changing a Settings tab never saves them implicitly.

## Authority and transport matrix

All paths below have owner `/api` and delegated `/agent` prefixes unless marked
owner only. UI visibility and direct JavaScript handler checks supplement the
server route checks. Feature discovery does not authorize an operation.

| UI action | Route | Required authority | Boundary |
|---|---|---|---|
| Open Settings / tab / direct handler | No blanket admin fetch; lazy tab-specific routes | Each tab's grants below | No owner fallback; permission refresh clears old session views |
| Master password / rekey | `/change-password` (owner only) | Owner | Maintenance and request leases; independent from saved client sign-in and backup password |
| Account Receive / Send / identities | `/accounts/{id}/settings`, `/outbound/accounts/{id}/smtp` | `manage_accounts` | Account ceiling; account creation/deletion/reorder remains owner only |
| Sync policy / schedules | `/accounts/{id}/sync-policy`, `/sync/schedules` | `manage_sync` | Scoped accounts; provider-write opt-in remains owner only |
| Key create / narrow / rotate / revoke | `/keys`, `/keys/{id}`, `/keys/{id}/rotate`, `/keys/{id}/revoke` | `manage_keys` | Descendants only; parent grant/account/sender ceiling; no automatic new `import` grant |
| Rule create / edit | `/filters` | `write` | Scoped accounts, shared-rule protections |
| Rule preview / apply | `/rules/preview`, `/rules/apply-existing` | `read` / `write` | Server query and mutation ceilings |
| Import create / upload / preview | `/archive/imports`, `/{id}/chunks`, `/{id}/preview` | `import` | Existing permitted target account; job principal and vault; local folder only |
| Import commit / advance / status / cancel / retry | `/archive/imports/{id}` and named actions | `import` | Live grants/account existence and enabled state checked again; no job-ID bypass |
| Legacy export / status / download | `/exports`, `/exports/{id}`, `/exports/{id}/download` | `read` | Existing 1,000-message / 64 MiB compatibility limit; principal/account/TTL |
| Large export / advance / part download | `/archive/exports` and job actions | `read` | Ordered bounded parts; job principal and current account ceiling |
| Encrypted backup / status / download | `/backups`, `/backups/{id}`, `/backups/{id}/download` | `backup` | Unrestricted whole-vault key; live revalidation |
| Restore validate / status / explicit commit | `/restores/validate`, `/restores/{id}`, `/restores/{id}/commit` | `restore` | Unrestricted whole-vault key; new target only; no implicit profile switch |

Downloads use the existing `apiDownload`/native save path and retain authorization
and lifecycle checks. Import chunks use raw binary requests, never multipart or
base64. Server ingress bounds each chunk to 1 MiB, control requests to 64 KiB,
and simultaneous buffered archive requests to eight, with a 30-second read timeout.
The bound also covers the desktop custom-DNS relay. The relay forwards the same
`/api` or `/agent` namespace and never retries an uncertain mutation. Archive
downloads are bounded parts; the existing whole-backup relay remains buffered.

## Import contract

Supported inputs are a single RFC822 `.eml`, MBOX, and the exact Ogygia EML-ZIP
export structure. TXT is an export format, not a lossless archive input. ZIP
member names, counts, expansion sizes, duplicates and file types are validated;
arbitrary ZIP hierarchies and filesystem links are rejected.

An import targets an existing permitted account and a local import folder. The
source account ID is descriptive provenance, never target authority. Imported
Drafts/Outbox folder names do not create drafts or sending tasks. No credentials,
grants, schedules, provider bindings or sending authority are imported.

The user-selected input and explicitly saved export are plaintext archives.
Server staging, checkpoints, raw MIME and parsed mail live in SQLCipher;
plaintext is processed only in bounded memory. Job state survives a server or
client restart. A browser cannot silently reopen a previously selected file:
resuming an incomplete upload requires file reselection and content verification.
Partial commits remain visible; retry continues from the durable checkpoint.

Raw EML bytes and decoded attachments are preserved. Deduplication uses target
account and content identity, not Message-ID alone. Identical Message-ID with
different content remains distinct; content in separate accounts stays separate.
Reconstructed provenance remains reconstructed across export and import. MBOX
envelope removal and From-line escaping normalize the container; compare recovered
MIME and attachments, not whole MBOX container bytes.

Configured import limits: 128 MiB input, 8 MiB per message, 256 MiB expanded data,
10,000 messages, two live jobs per principal/four per vault, 24-hour job lifetime.
These bounds describe this implementation, not a claim of 20 GB mobile support.

## Backup and restored outbound safety

Backup uses the existing independently password-encrypted verified whole-vault
format. Restore is validate → inspect result and target → **Restore as new vault**.
Validation alone never commits. Back, cancel, tab switch, lock and permission
changes invalidate late callbacks. Existing vaults and the source backup remain.

The snapshot includes draft revisions, MIME snapshots, attachments/blobs,
recipients, outbox delivery evidence and Sent filing state. Restored API keys
remain disabled. Restore disables sync schedules, provider-write opt-ins and
automatic Sent filing, and pauses unsent work. SMTP acceptance, refusal and
delivery uncertainty remain evidence; restoring/opening a vault never requeues
an accepted message or silently sends mail. Device DPAPI/Keystore profiles are
not portable backup data.

Copied in-progress archive jobs also pause until an explicit resume; opening
Archive Settings in the restored vault cannot continue an old import silently.
The encrypted publication journal records target/file hashes before publishing
the restored pair. A retry finishes matching publication or cleans only a
verified partial file; unrelated targets are preserved and rejected.

## Verification

Run the checks from a clean checkout with a SQLCipher-capable Python environment.

```powershell
pwsh -NoProfile -File scripts/check_local_ci.ps1 -OutputDirectory .build/archive-recovery-ci-review
pwsh -NoProfile -File scripts/check_outbound_browser.ps1 -Python (Get-Command python.exe).Source
```

Use disposable two-account fixtures for all import, restore and provider tests.
Never use a personal vault or production provider for these checks. Android is
still a remote HTTPS client. Packaging tests are distinct from physical device
file-picker, save and Back verification.
For the integrated browser acceptance (two accounts, import-only/read-only/
backup-only/restore-only clients, 1005-message MBOX, concurrent health and mail
navigation, MIME hashes, Settings and explicit restore):

```powershell
pwsh -NoProfile -File scripts/check_outbound_browser.ps1 -Python (Get-Command python.exe).Source -Scenario archive
```

For the actual portable executable's local-cookie, remote-owner and scoped-agent
HTTP import/export/restore paths, after building into a new output directory:

```powershell
python scripts/check_packaged_archive.py --executable .build/archive-windows-review/dist/Ogygia/Ogygia.exe
```

The packaged runner starts a hidden, bounded smoke process with a new isolated
runtime/profile/vault directory. It checks served UI byte parity and real HTTP
behavior; it does not simulate Windows WebView clicks. Android's native archive
save uses the system document picker and streams HTTPS into the selected file,
without a base64 copy or broad storage permission. Lock/profile teardown cancels
the pending picker or transfer. JVM/bridge tests and APK compilation do not prove
physical-device picker/save/share behavior.

## Manual smoke after checkout

Use a fresh disposable vault with two accounts and synthetic mail:

1. Open Settings. Check all owner tabs, keyboard arrows, Escape and narrow-screen
   scrolling. Edit Receive/Send settings; switching/closing must preserve edits
   or ask before discarding. Preview Rules after previously opening Workspace;
   Escape returns to Filters & Rules in the same Settings dialog. Open Mail
   operations from the single gear; check all five allowed operation sections.
   Compose and daily navigation remain available.
2. Import an EML with a binary attachment: select account A and a new local
   folder. Preview must not insert mail. Explicit commit makes the folder and
   message visible. Repeat it: duplicate count increases, message count does not.
3. Import the same EML into account B: it remains a separate message. Test MBOX
   and Ogygia EML-ZIP, Unicode, Bcc, attachments and reconstructed provenance.
4. Sign in with a read-only key: no usable import/rekey/key administration. With
   an import-only key, only allowed account metadata/import actions are available.
   Backup-only and restore-only keys must not acquire each other's actions.
5. Export EML-ZIP, compare SHA256/raw attachment bytes, then re-import. For a
   large export, save every ordered part. TXT remains a reading export.
6. Create an encrypted backup with a separate password. Validate it: no target
   vault exists yet. Choose a new name/password and explicitly restore. Open it
   separately; drafts and delivery evidence remain, send/sync work stays paused,
   copied keys fail, and no provider mutation occurs.
7. Try wrong backup password, damaged/truncated ZIP and an existing target name:
   each fails without overwriting a vault. Cancel an import between batches,
   reload and resume. For interrupted upload reselect the same file; changed
   accepted chunks fail. Read status after an interrupted commit before retrying.
8. On an isolated Android fixture, test file selection and native save/cancel,
   Back through nested editor → Settings → mail, then lock/profile change while
   a save is pending. Verify remembered sign-in survives cold start.
