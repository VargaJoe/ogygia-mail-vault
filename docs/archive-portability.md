# Archive portability

When upgrading a v18 vault, the v19 migration creates the
encrypted archive tables without replacing mail, attachments or key slots.
Existing delegated grants remain unchanged; importing needs explicit delegation.
The alpha.6 development build uses schema 22. Back up before upgrading. An older application may
reject a migrated vault. Always restore to a new vault.

Archive import requires the separate `import` grant. Existing `read`, `write`,
`sync`, `backup`, or `restore` grants do not imply it. Archive export requires
`read`. Owner and delegated routes use the same storage operations under
`/api/archive/` and `/agent/archive/` respectively.

## Files and mapping

Supported input formats are a single RFC822/MIME `.eml`, an **mboxrd** mailbox,
and an Ogygia EML-ZIP. TXT exports remain available for reading; they cannot be
imported as original MIME.

An Ogygia EML-ZIP contains only top-level `00001_subject.eml` style members and
one `ogygia-export.json` manifest with an ordered `messages` array. Every row
must declare `original` or `reconstructed` provenance. Older Ogygia exports bind
rows by member insertion order. New exports also include member names and raw
MIME SHA256 values, which are checked on import. Duplicate members, nested
paths, symlinks, encrypted members, extra files, split/ZIP64 archives, excessive
directories and excessive expansion are rejected. Arbitrary mail-client ZIPs
are outside this format.

The user chooses an existing, enabled, authorized account and a **local** target
folder. Existing folders with an IMAP binding cannot be targets. The source
account ID and folder never select a destination. New Ogygia ZIPs preserve local
labels and read/flagged state; older ZIPs and plain EML/MBOX default to unread,
unflagged, and no labels. Source folder metadata remains descriptive. A folder
named Drafts or Outbox contains ordinary imported messages, never executable
drafts or delivery jobs. The import never creates provider identities,
credentials, key grants, schedules, or send/sync work.

Retained MIME is byte-for-byte identical for EML and EML-ZIP. Attachments are
decoded using the production incoming MIME parser; safe attachment download
names are used while the original filename remains inside the unchanged MIME.
The original Bcc, folded headers, CID payload, and thread headers remain in MIME.
Preview does not execute HTML or load external images.

MBOX removes the envelope, normalizes CRLF/CR to LF as the existing Ogygia
exporter does, removes one container separator newline, and unquotes one `>`
from mboxrd `>From` lines. This preserves decoded attachment bytes and reversible
MIME content, **not the original mailbox-file bytes or original line endings**.
MBOX has no independent per-message provenance manifest; reconstructed MIME
remains reconstructed through its `X-Ogygia-MIME-Provenance` header. If a legacy
ZIP declared reconstructed provenance only in its manifest, standalone EML
download and MBOX export conservatively prepend that marker header. These
reconstructed bytes are therefore annotated for portability. EML-ZIP keeps the
retained bytes unchanged with provenance in its manifest; true original MIME
is never annotated or otherwise changed.

Deduplication uses the target account, complete MIME SHA256/byte equality, and
provenance. It also recognizes identical retained provider MIME in that account.
Message-ID alone never removes a message. Duplicate imported content in another
account is a separate message. Import UIDs use an `archive:` namespace without
IMAP UID/UIDVALIDITY bindings. Existing purge tombstones remain authoritative.
Duplicate messages keep their existing local folder/labels/state rather than
being overwritten by an archive. Preview counts are advisory; each commit batch
rechecks deduplication and reports actual imported, duplicate, and purged counts.

## Durable import protocol

1. `POST /archive/imports` JSON:
   `{format, filename, bytes, sha256?, account_id, folder}`. `format` is `eml`,
   `mbox`, or `eml-zip`. SHA256 is optional for a new upload; the server computes
   and returns the accepted hash before preview. The result includes a job ID.
2. `PUT /archive/imports/{id}/chunks?offset=N` with raw
   `application/octet-stream`, at most 1 MiB. Offsets must equal the accepted
   checkpoint. An identical chunk retried at its original offset is idempotent;
   different bytes are rejected. No multipart/UploadFile spool is used.
3. `POST /archive/imports/{id}/preview` verifies complete length and SHA256,
   validates the container, and enters `previewing`.
4. The server advances bounded preview batches until `ready`. Read progress
   with `GET /archive/imports/{id}`. It reports new, duplicate, invalid, reconstructed,
   byte counts, and up to 20 safe item error codes. No mail is inserted here.
5. A separate user action calls `POST /archive/imports/{id}/commit`, entering
   `importing`. The server commits bounded batches until
   `completed`. Message MIME, attachments, indexes, counters, provenance and
   the checkpoint share each SQLCipher transaction. A lost response can be
   resolved by reading status; it does not imply the batch did not commit.

`GET /archive/imports` returns this principal's currently accessible jobs;
owner jobs use one vault-local owner identity so a fresh owner sign-in can
recover accepted work after a browser or native-client restart. Delegated jobs
remain isolated by their stable key-slot principal; rotation rechecks credentials
without changing job ownership. Every route obtains fresh authority inside the
existing keyring serialization gate before touching the archive transaction.
`GET /archive/imports/{id}` returns status. `POST .../cancel` pauses further work
without deleting already imported messages. `POST .../retry` resumes the last
committed phase/checkpoint. A corrupt container will fail again until a new,
corrected import is created. `failed` and `cancelled` retain bounded staging
until expiry. An interrupted upload requires reselecting the same local file;
retransmitting from offset zero verifies every accepted prefix chunk before
appending. A browser restart grants no silent access to local files.

The server advances accepted preview, import and export work independently of
Settings, tabs and browser sessions. Each tick handles at most four jobs, each
bounded to 100 messages and about 16 MiB MIME. It reconstructs the durable
principal identity and reads live permissions and account scope under the
keyring gate before each batch. Revocation, narrowing, account deletion or
target disablement prevent subsequent writes. The worker never transitions a
`ready` preview to `importing`: explicit commit remains required. Cancelled,
failed and restored-held jobs require explicit retry. Incomplete uploads still
need their source file. Status, retry, cancel and download routes also acquire
fresh authorization. The compatibility `/advance` endpoints remain available,
but the browser only polls status. Accepted checkpoints survive a server
restart and remain queryable with current authorization.

Search index backfill owns a separate encrypted storage handle. Closing the
request/session handle that started it does not close its database connection
or interrupt its batches. Explicit path-wide `stop_search_index()` still
interrupts and joins the worker before maintenance or rekey; indexing resumes
from its committed checkpoint on a later start.

Archive owner jobs belong to the containing vault rather than one browser
unlock cookie, so a newly authenticated owner session can list and resume them.
Delegated jobs retain their stable key principal boundary. Archive routes take
the existing key-administration gate and authorize again before touching SQL or
returning a download; key rotation or scope narrowing that wins that gate is
observed before the next accepted batch. Failed preview batches use a complete
transaction rollback before recording failure, including on the legacy
`pysqlcipher3` adapter that implicitly commits SQL SAVEPOINT statements.

## Large exports and limits

The existing `/exports` endpoint keeps its **1000-message / 64 MiB** package
contract. The separate `POST /archive/exports` accepts `{filters}` and captures
a bounded selection of up to 10000 messages. Server batches create ordered,
independently importable EML-ZIP parts, at most 100 messages and approximately
16 MiB uncompressed MIME per part. The job exposes part filename, message count,
byte size, SHA256 and `/archive/exports/{id}/parts/{ordinal}/download` URL.
`GET` collection/status and `POST` cancel/retry are also available. Deleting a
selected message fails a later batch rather than silently omitting it. Each
download validates the complete selected account scope again.

Current supported bounds:

| Resource | Bound |
| --- | --- |
| Upload | 128 MiB |
| One MIME message | 8 MiB |
| Expanded/imported MIME or exported MIME per job | 256 MiB |
| Messages per job | 10000 |
| MIME nesting / parts | 30 levels / 1000 parts |
| MIME header block / header lines | 256 KiB / 2000 lines |
| Advance request | 100 messages, stopping after about 16 MiB MIME |
| Active jobs | 2 per principal, 4 per vault |
| Retained jobs | 10 per principal, 40 per vault |
| Encrypted staging | 384 MiB per principal, 768 MiB per vault |
| Job and downloadable part lifetime | 24 hours from creation |

Upload chunks, parsed MIME staging, manifests/checkpoints, and export parts live
only in the existing SQLCipher vault and its encrypted WAL. SQLCipher page
authentication protects the metadata and content together; there is no new
cryptographic file format. Completed imports erase staged MIME/chunks while
retaining counters/item outcomes. Expired jobs are inaccessible immediately;
the next job creation deletes expired content using explicit cleanup triggers.
Cancelled work retains its checkpoint and counts toward staging/retained-job
limits. No plaintext temporary file, log, browser localStorage or Preferences
copy is part of this protocol. The user's explicitly selected source file and
downloaded archive are plaintext exports and should be stored accordingly.

## Local verification

Run with a real SQLCipher interpreter:

```powershell
python -m unittest tests.test_archive_transfer tests.test_local_read -v
```

The multipart fixture includes Unicode messages with inline CID and binary
attachments, identical Message-IDs and different bodies. It checks navigation
between preview batches, restart, cancel and retry, exported MIME hashes,
attachment bytes, scope enforcement, malformed archives and encrypted staging.
