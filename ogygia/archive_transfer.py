"""Resumable, principal-bound archive jobs, entirely inside SQLCipher.

Accepted work advances in small server transactions, with fresh principal
authorization for each batch. Preview completion never authorizes import.
No plaintext temporary files or provider operations.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import struct
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request, Security
from fastapi.responses import Response
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .local_read import _disposition, _filename, _now, _principal
from .key_admin import validate_principal
from .workspace_api import WorkspaceContext, _call
from .workspace_store import _rows, _scope
from .vault_runtime import vault_runtime

CHUNK_BYTES = 1024 * 1024
MAX_INPUT_BYTES = 128 * CHUNK_BYTES
MAX_MESSAGE_BYTES = 8 * CHUNK_BYTES
MAX_EXPANDED_BYTES = 256 * CHUNK_BYTES
MAX_MESSAGES = 10000
MAX_PRINCIPAL_BYTES = 384 * CHUNK_BYTES
MAX_VAULT_BYTES = 768 * CHUNK_BYTES
EXPORT_PART_BYTES = 16 * CHUNK_BYTES
MAX_BATCH = 100
LIMITS = {"chunk_bytes": CHUNK_BYTES, "input_bytes": MAX_INPUT_BYTES,
          "message_bytes": MAX_MESSAGE_BYTES, "expanded_bytes": MAX_EXPANDED_BYTES,
          "messages": MAX_MESSAGES, "batch_messages": MAX_BATCH, "ttl_hours": 24}

ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_jobs(
 id TEXT PRIMARY KEY, principal TEXT NOT NULL, kind TEXT NOT NULL,
 account_scope TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL,
 created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_chunks(
 job_id TEXT NOT NULL, offset INTEGER NOT NULL, content BLOB NOT NULL,
 PRIMARY KEY(job_id,offset), FOREIGN KEY(job_id) REFERENCES archive_jobs(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS archive_items(
 job_id TEXT NOT NULL, ordinal INTEGER NOT NULL, digest TEXT, provenance TEXT,
 mime BLOB, error TEXT, email_id INTEGER, outcome TEXT, source_name TEXT,
 PRIMARY KEY(job_id,ordinal), FOREIGN KEY(job_id) REFERENCES archive_jobs(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS archive_imported_messages(
 email_id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, digest TEXT NOT NULL,
 provenance TEXT NOT NULL, source_format TEXT NOT NULL,
 UNIQUE(account_id,digest,provenance),
 FOREIGN KEY(email_id) REFERENCES emails(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS archive_export_parts(
 job_id TEXT NOT NULL, ordinal INTEGER NOT NULL, content BLOB NOT NULL, manifest TEXT NOT NULL,
 PRIMARY KEY(job_id,ordinal), FOREIGN KEY(job_id) REFERENCES archive_jobs(id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS archive_job_delete AFTER DELETE ON archive_jobs BEGIN
 DELETE FROM archive_chunks WHERE job_id=OLD.id;
 DELETE FROM archive_items WHERE job_id=OLD.id;
 DELETE FROM archive_export_parts WHERE job_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS archive_email_delete AFTER DELETE ON emails BEGIN
 DELETE FROM archive_imported_messages WHERE email_id=OLD.id;
END;
"""


class ChunkReader(io.RawIOBase):
    """Seekable view of encrypted upload chunks; never joins the whole file."""
    def __init__(self, conn, job_id, size):
        self.conn, self.job_id, self.size, self.position = conn, job_id, size, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        pos = offset if whence == 0 else self.position + offset if whence == 1 else self.size + offset
        if pos < 0:
            raise ValueError("Invalid archive offset")
        self.position = pos
        return pos

    def read(self, size=-1):
        count = max(0, self.size - self.position) if size < 0 else min(size, max(0, self.size - self.position))
        result = bytearray()
        while count:
            row = self.conn.execute("SELECT offset,content FROM archive_chunks WHERE job_id=? AND offset<=? ORDER BY offset DESC LIMIT 1", (self.job_id, self.position)).fetchone()
            if not row:
                raise ValueError("Incomplete archive upload")
            start, data = row
            part = bytes(data)[self.position - start:self.position - start + count]
            if not part:
                raise ValueError("Incomplete archive upload")
            result.extend(part)
            self.position += len(part)
            count -= len(part)
        return bytes(result)

    def readinto(self, target):
        data = self.read(len(target))
        target[:len(data)] = data
        return len(data)


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _archive_principal(initiator):
    identity = _principal(initiator)  # Still require an authenticated identity.
    kind = initiator.get("kind") or initiator.get("type") or "owner"
    # The containing SQLCipher vault supplies the boundary. Owner unlock
    # sessions have equal authority and must recover jobs after browser restart.
    return "archive-owner" if kind == "owner" else identity


def advance_pending(vault, *, batch_size=MAX_BATCH, max_jobs=4):
    """Advance bounded accepted work under the caller's service runtime lease.

    Browser sessions are observers. The encrypted job's stable principal is
    revalidated under the keyring gate before each transaction, using its live
    grants and account scope. Cancelled, restored-held and ready previews are
    never selected. Key rotation does not change the accepted job's principal.
    """
    if not 1 <= batch_size <= MAX_BATCH or not 1 <= max_jobs <= 4:
        raise ValueError("Invalid archive service batch bound")
    rows = vault._get_conn().execute(
        "SELECT id,principal,kind FROM archive_jobs WHERE state IN ('previewing','importing','exporting') AND expires_at>? ORDER BY created_at,id LIMIT ?",
        (_now(), max_jobs)).fetchall()
    advanced = 0
    for job_id, principal, kind in rows:
        try:
            if principal == "archive-owner":
                initiator = {"type": "owner", "id": "archive-service"}
            else:
                identity_kind, identity = json.loads(principal)
                if identity_kind not in {"agent", "api_key", "key"}:
                    continue
                initiator = {"type": identity_kind, "id": identity}
        except (ValueError, TypeError):
            continue
        gate = "keyring:" + str(vault._keyring.sidecar_path.resolve()).casefold()
        with vault_runtime.gate(gate):
            live = validate_principal(vault, initiator)
            permission = "import" if kind == "import" else "read"
            if live is None or permission not in live["permissions"]:
                continue
            try:
                method = vault.advance_archive_import if kind == "import" else vault.advance_archive_export
                method(job_id, initiator=initiator, account_ids=live["account_ids"], batch_size=batch_size)
                advanced += 1
            except (PermissionError, KeyError):
                # Deleted accounts/messages, scope narrowing and revocation
                # never authorize fallback to owner access or a wider scope.
                continue
            except (ValueError, RuntimeError, zipfile.BadZipFile, NotImplementedError, OverflowError):
                conn = vault._get_conn()
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    job = vault._archive_job(conn, job_id, initiator, live["account_ids"], kind=kind)
                    if job["state"] in {"previewing", "importing", "exporting"}:
                        job["data"].update(resume_state=job["state"], error="archive_processing_failed")
                        job["state"] = "failed"
                        vault._archive_save(conn, job)
    return advanced


def _checked_zip(source):
    # Bound central-directory allocation *before* ZipFile constructs ZipInfo
    # objects. ZIP64, split archives and a second trailing container are outside
    # this explicitly small Ogygia interchange format.
    source.seek(0, 2)
    size = source.tell()
    source.seek(max(0, size - 65557))
    tail = source.read(65557)
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or len(tail) - pos < 22:
        raise ValueError("Invalid EML-ZIP directory")
    _, disk, central_disk, disk_entries, entries, central_size, central_offset, comment = struct.unpack("<4s4H2IH", tail[pos:pos + 22])
    if disk or central_disk or entries != disk_entries or not 1 <= entries <= MAX_MESSAGES + 1 or central_size > 8 * CHUNK_BYTES or central_offset + central_size > size or pos + 22 + comment != len(tail):
        raise ValueError("Unsupported or excessive EML-ZIP directory")
    source.seek(0)
    return zipfile.ZipFile(source)


def _folder(value):
    value = value.strip()
    if not value or len(value) > 200 or any(ord(c) < 32 for c in value) or value in {".", ".."}:
        raise ValueError("Choose a valid local import folder")
    return value


def _metadata(hint):
    hint = hint or {}
    labels = hint.get("labels", [])
    if not isinstance(labels, list) or len(labels) > 50 or any(not isinstance(s, str) or len(s) > 100 or not s.strip() or "," in s or any(ord(c) < 32 for c in s) for s in labels):
        raise ValueError("Invalid archive label metadata")
    if any(key in hint and not isinstance(hint[key], bool) for key in ("is_read", "is_flagged")):
        raise ValueError("Invalid archive message flags")
    return {"labels": labels, "is_read": hint.get("is_read", False), "is_flagged": hint.get("is_flagged", False)}


def _parse(raw, account_id=0, folder="Imported", provenance=None):
    if not raw or len(raw) > MAX_MESSAGE_BYTES:
        raise ValueError("message_byte_limit")
    separators = [offset for offset in (raw.find(b"\r\n\r\n"), raw.find(b"\n\n")) if offset >= 0]
    header_end = min(separators) if separators else len(raw)
    if header_end > 256 * 1024 or raw[:header_end].count(b"\n") > 2000:
        raise ValueError("mime_header_limit")
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if not list(message.keys()) or message.defects:
        raise ValueError("malformed_message")
    # Bound MIME trees before the shared parser decodes attachments. Its walk
    # is intentionally iterative so malformed nesting cannot exhaust Python's
    # recursion stack after the standard parser has returned.
    pending, parts = [(message, 0)], 0
    while pending:
        part, depth = pending.pop()
        parts += 1
        if depth > 30 or parts > 1000:
            raise ValueError("mime_structure_limit")
        if part.is_multipart():
            pending.extend((child, depth + 1) for child in part.get_payload())
    reconstructed = any(str(value).strip().lower() == "reconstructed" for value in message.get_all("X-Ogygia-MIME-Provenance", []))
    provenance = "reconstructed" if provenance == "reconstructed" or reconstructed else "original"
    # Reuse the production incoming MIME parser without invoking its transport.
    from .sync import SyncEngine
    parsed = SyncEngine._parse_message(raw, "archive:" + provenance + ":" + _digest(raw), folder, account_id)
    for attachment in parsed["attachments"]:
        attachment["filename"] = _filename(attachment.get("filename"), "attachment")
    return parsed, provenance


class ArchiveStorageMixin:
    def _init_archive_schema(self, conn):
        conn.executescript(ARCHIVE_SCHEMA)
        conn.commit()

    def archive_mime_provenance(self, email_id):
        row = self._get_conn().execute("SELECT provenance FROM archive_imported_messages WHERE email_id=?", (email_id,)).fetchone()
        return row[0] if row else "original"

    def _archive_cleanup(self, conn):
        conn.execute("DELETE FROM archive_jobs WHERE expires_at<=?", (_now(),))

    def _archive_account(self, conn, aid, account_ids, *, importing=False):
        allowed = _scope(account_ids)
        if allowed is not None and aid not in allowed:
            raise PermissionError("Archive account is outside the current scope")
        row = conn.execute("SELECT enabled,source_kind FROM accounts WHERE id=?", (aid,)).fetchone()
        if not row:
            raise KeyError("Archive account no longer exists")
        if importing and row[1] == "smtp_capture":
            raise PermissionError("Capture mailboxes accept messages only through their SMTP listener")
        if importing and not row[0]:
            raise PermissionError("The import target account is disabled")

    def _archive_job(self, conn, job_id, initiator, account_ids, *, kind=None):
        rows = _rows(conn.execute("SELECT * FROM archive_jobs WHERE id=? AND principal=? AND expires_at>?", (job_id, _archive_principal(initiator), _now())))
        if not rows or kind is not None and rows[0]["kind"] != kind:
            raise KeyError("Archive job not found or expired")
        job = rows[0]
        for aid in json.loads(job["account_scope"]):
            self._archive_account(conn, aid, account_ids, importing=job["kind"] == "import")
        job["data"] = json.loads(job["payload"])
        return job

    def _archive_save(self, conn, job):
        conn.execute("UPDATE archive_jobs SET state=?,payload=? WHERE id=?", (job["state"], json.dumps(job["data"]), job["id"]))

    def _archive_capacity(self, conn, principal, additional=0, *, creating=False):
        # Include cancelled/failed staging: retaining a retry checkpoint must
        # not allow users to evade quota by repeatedly cancelling uploads.
        own, total = 0, 0
        for owner, used in conn.execute("SELECT j.principal, COALESCE((SELECT SUM(length(content)) FROM archive_chunks WHERE job_id=j.id),0)+COALESCE((SELECT SUM(length(mime)) FROM archive_items WHERE job_id=j.id),0)+COALESCE((SELECT SUM(length(content)) FROM archive_export_parts WHERE job_id=j.id),0) FROM archive_jobs j"):
            total += used
            if owner == principal:
                own += used
        if own + additional > MAX_PRINCIPAL_BYTES or total + additional > MAX_VAULT_BYTES:
            raise ValueError("Encrypted archive staging quota exceeded")
        if creating:
            rows = conn.execute("SELECT principal,state FROM archive_jobs").fetchall()
            active = [(p, s) for p, s in rows if s not in {"completed", "cancelled", "failed"}]
            if len(active) >= 4 or sum(p == principal for p, _ in active) >= 2 or len(rows) >= 40 or sum(p == principal for p, _ in rows) >= 10:
                raise ValueError("Archive job capacity reached; cancel active jobs or wait for expiry")

    def _archive_create(self, conn, principal, kind, accounts, data, state):
        self._archive_cleanup(conn)
        self._archive_capacity(conn, principal, creating=True)
        now = datetime.now(timezone.utc)
        job_id = uuid.uuid4().hex
        conn.execute("INSERT INTO archive_jobs VALUES(?,?,?,?,?,?,?,?)", (job_id, principal, kind, json.dumps(accounts), state, json.dumps(data), now.isoformat(), (now + timedelta(hours=24)).isoformat()))
        return job_id

    def create_archive_import(self, *, initiator, account_ids=None, format, filename, bytes, account_id, folder="Imported", sha256=None):
        if format not in {"eml", "mbox", "eml-zip"} or not 0 < bytes <= MAX_INPUT_BYTES:
            raise ValueError("Unsupported archive format or input byte limit")
        if sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("Invalid SHA256")
        folder = _folder(folder)
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            self._archive_account(conn, account_id, account_ids, importing=True)
            data = {"format": format, "filename": _filename(filename), "total_bytes": bytes, "uploaded_bytes": 0,
                    "sha256": sha256, "account_id": account_id, "folder": folder, "processed": 0,
                    "total": None, "new": 0, "duplicates": 0, "invalid": 0, "reconstructed": 0,
                    "imported": 0, "expanded_bytes": 0, "cursor": 0, "commit_cursor": 0, "errors": []}
            data.update({"commit_duplicates": 0, "purged": 0})
            job_id = self._archive_create(conn, _archive_principal(initiator), "import", [account_id], data, "uploading")
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)

    def get_archive_job(self, job_id, *, initiator, account_ids=None, kind=None):
        conn = self._get_conn()
        job = self._archive_job(conn, job_id, initiator, account_ids, kind=kind)
        data = dict(job["data"])
        for key in ("selection", "zip_entries", "zip_provenance"):
            data.pop(key, None)
        data.update({"id": job_id, "kind": job["kind"], "status": job["state"], "created_at": job["created_at"], "expires_at": job["expires_at"], "limits": LIMITS})
        if job["kind"] == "export":
            data["parts"] = [json.loads(row[0]) for row in conn.execute("SELECT manifest FROM archive_export_parts WHERE job_id=? ORDER BY ordinal", (job_id,))]
        return data

    def list_archive_jobs(self, *, initiator, account_ids=None, kind="import"):
        result = []
        for row in self._get_conn().execute("SELECT id FROM archive_jobs WHERE principal=? AND kind=? AND expires_at>? ORDER BY created_at DESC LIMIT 40", (_archive_principal(initiator), kind, _now())).fetchall():
            try:
                result.append(self.get_archive_job(row[0], initiator=initiator, account_ids=account_ids))
            except (PermissionError, KeyError):
                continue
        return {"jobs": result, "limits": LIMITS}

    def upload_archive_chunk(self, job_id, offset, content, *, initiator, account_ids=None):
        if not content or len(content) > CHUNK_BYTES or offset < 0:
            raise ValueError("Invalid archive upload chunk")
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._archive_job(conn, job_id, initiator, account_ids, kind="import")
            d = job["data"]
            if job["state"] != "uploading":
                raise ValueError("Archive upload is no longer accepting chunks")
            existing = conn.execute("SELECT content FROM archive_chunks WHERE job_id=? AND offset=?", (job_id, offset)).fetchone()
            if existing:
                if bytes(existing[0]) != content:
                    raise ValueError("Upload retry differs from the accepted chunk")
            else:
                if offset != d["uploaded_bytes"] or offset + len(content) > d["total_bytes"]:
                    raise ValueError("Upload offset does not match the accepted checkpoint")
                self._archive_capacity(conn, job["principal"], len(content))
                conn.execute("INSERT INTO archive_chunks VALUES(?,?,?)", (job_id, offset, content))
                d["uploaded_bytes"] += len(content)
                self._archive_save(conn, job)
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)

    def preview_archive_import(self, job_id, *, initiator, account_ids=None):
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._archive_job(conn, job_id, initiator, account_ids, kind="import")
            d = job["data"]
            if job["state"] != "uploading":
                return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)
            if d["uploaded_bytes"] != d["total_bytes"]:
                raise ValueError("Archive upload is incomplete; reselect the same file to resume")
            source = ChunkReader(conn, job_id, d["total_bytes"])
            digest = hashlib.sha256()
            while block := source.read(CHUNK_BYTES):
                digest.update(block)
            if d["sha256"] is not None and digest.hexdigest() != d["sha256"]:
                raise ValueError("Uploaded archive SHA256 does not match")
            d["sha256"] = digest.hexdigest()
            if d["format"] == "eml":
                if d["total_bytes"] > MAX_MESSAGE_BYTES:
                    raise ValueError("EML exceeds the single-message byte limit")
                d["total"] = 1
            elif d["format"] == "eml-zip":
                source.seek(0)
                self._archive_zip_manifest(source, d)
            job["state"] = "previewing"
            self._archive_save(conn, job)
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)

    def _archive_zip_manifest(self, source, data):
        try:
            with _checked_zip(source) as archive:
                infos = archive.infolist()
                names = [x.filename for x in infos]
                if len(infos) > MAX_MESSAGES + 1 or len(set(names)) != len(names) or names.count("ogygia-export.json") != 1:
                    raise ValueError("Unsupported Ogygia EML-ZIP members")
                expanded = 0
                for info in infos:
                    mode = info.external_attr >> 16
                    if info.is_dir() or stat.S_ISLNK(mode) or info.flag_bits & 1 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED} or "/" in info.filename or "\\" in info.filename or not (info.filename == "ogygia-export.json" or re.fullmatch(r"\d{5,}_[A-Za-z0-9._-]+\.eml", info.filename)):
                        raise ValueError("Unsafe or unsupported Ogygia EML-ZIP member")
                    if info.file_size > (2 * CHUNK_BYTES if info.filename == "ogygia-export.json" else MAX_MESSAGE_BYTES):
                        raise ValueError("Archive member byte limit exceeded")
                    expanded += info.file_size
                if expanded > MAX_EXPANDED_BYTES:
                    raise ValueError("Archive expanded byte limit exceeded")
                manifest = json.loads(archive.read("ogygia-export.json"))
                if not isinstance(manifest, dict):
                    raise ValueError("Invalid Ogygia EML-ZIP manifest")
                messages = manifest.get("messages")
                entries = [x.filename for x in infos if x.filename != "ogygia-export.json"]
                if not isinstance(messages, list) or len(entries) != len(messages) or not entries:
                    raise ValueError("Unsupported Ogygia EML-ZIP manifest")
                if any(not isinstance(m, dict) or m.get("provenance") not in {"original", "reconstructed"} for m in messages):
                    raise ValueError("Invalid MIME provenance manifest")
                for message in messages:
                    _metadata(message)
                # Legacy Ogygia ZIPs list members and manifest rows in matching
                # insertion order. New parts additionally bind each row by name.
                if any(m.get("filename", name) != name for m, name in zip(messages, entries)):
                    raise ValueError("Archive manifest member mismatch")
                data["zip_entries"] = entries
                data["zip_provenance"] = messages
                data["total"] = len(entries)
        except (zipfile.BadZipFile, KeyError, json.JSONDecodeError, UnicodeDecodeError, TypeError, RuntimeError, NotImplementedError, OverflowError, RecursionError) as exc:
            raise ValueError("Invalid Ogygia EML-ZIP archive") from exc

    def _archive_next_mbox(self, source, offset):
        source.seek(offset)
        stream = io.BufferedReader(source, buffer_size=64 * 1024)
        first = stream.readline(MAX_MESSAGE_BYTES + 1)
        if not first:
            return None, offset
        if not first.startswith(b"From ") or len(first) > 4096 or not first.endswith(b"\n"):
            raise ValueError("Malformed MBOX envelope")
        try:
            parsedate_to_datetime(first.decode("ascii").strip().split(" ", 2)[2])
        except (IndexError, ValueError, TypeError, UnicodeDecodeError, OverflowError) as exc:
            raise ValueError("Malformed MBOX envelope") from exc
        parts, size = [], 0
        while True:
            pos = stream.tell()
            line = stream.readline(MAX_MESSAGE_BYTES + 1)
            if not line or line.startswith(b"From "):
                next_offset = pos
                break
            size += len(line)
            if size > MAX_MESSAGE_BYTES:
                raise ValueError("MBOX message byte limit exceeded")
            parts.append(line)
        # mboxrd envelope and one separator newline are container syntax.
        raw = b"".join(parts)
        if raw.endswith(b"\n\n"):
            raw = raw[:-1]
        raw = re.sub(br"(?m)^>(>*From )", br"\1", raw)
        stream.detach()
        return raw, next_offset

    def advance_archive_import(self, job_id, *, initiator, account_ids=None, batch_size=MAX_BATCH):
        if not 1 <= batch_size <= MAX_BATCH:
            raise ValueError("Invalid archive batch size")
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._archive_job(conn, job_id, initiator, account_ids, kind="import")
            if job["state"] == "previewing":
                # A bad container fails the job, retaining its last committed
                # checkpoint. Individual malformed MIME items remain skippable.
                before_payload = job["payload"]
                try:
                    self._archive_preview_batch(conn, job, batch_size)
                except (ValueError, zipfile.BadZipFile, RuntimeError, NotImplementedError, OverflowError):
                    # The production pysqlcipher3 adapter implicitly commits
                    # before SAVEPOINT/RELEASE statements. Roll back the whole
                    # batch using the connection API instead, then record its
                    # safe failure in a fresh transaction. A crash between the
                    # two leaves the prior resumable checkpoint intact.
                    conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    job = self._archive_job(conn, job_id, initiator, account_ids, kind="import")
                    # Another authorized request could have progressed or
                    # cancelled this job while the write lock was released.
                    if job["state"] == "previewing" and job["payload"] == before_payload:
                        job["data"]["resume_state"] = "previewing"
                        job["data"]["error"] = "archive_validation_failed"
                        job["state"] = "failed"
            elif job["state"] == "importing":
                self._archive_commit_batch(conn, job, batch_size)
            self._archive_save(conn, job)
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)

    def _archive_preview_batch(self, conn, job, batch_size):
        d, consumed = job["data"], 0
        source = ChunkReader(conn, job["id"], d["total_bytes"])
        archive = _checked_zip(source) if d["format"] == "eml-zip" else None
        try:
            for _ in range(batch_size):
                n, hint, name = d["processed"], None, None
                if n >= MAX_MESSAGES:
                    if d["format"] == "mbox" and d["cursor"] < d["total_bytes"]:
                        raise ValueError("Archive message count limit exceeded")
                    job["state"] = "ready"
                    d["total"] = n
                    break
                if d["format"] == "eml":
                    raw = source.read(MAX_MESSAGE_BYTES + 1) if n == 0 else None
                elif archive:
                    if n >= d["total"]:
                        raw = None
                    else:
                        name = d["zip_entries"][n]
                        raw = archive.read(name)
                        hint = d["zip_provenance"][n]
                        if hint.get("sha256") and hint["sha256"] != _digest(raw):
                            raise ValueError("MIME manifest SHA256 mismatch")
                else:
                    raw, next_offset = self._archive_next_mbox(source, d["cursor"])
                    d["cursor"] = next_offset
                if raw is None:
                    job["state"] = "ready"
                    d["total"] = n
                    break
                d["expanded_bytes"] += len(raw)
                if d["expanded_bytes"] > MAX_EXPANDED_BYTES:
                    raise ValueError("Archive expanded byte limit exceeded")
                digest, provenance, error = _digest(raw), "original", None
                try:
                    _, provenance = _parse(raw, provenance=hint.get("provenance") if hint else None)
                except (ValueError, LookupError, UnicodeError, RecursionError):
                    error = "malformed_message"
                duplicate = not error and (self._archive_duplicate(conn, d["account_id"], digest, provenance, raw) or conn.execute("SELECT 1 FROM archive_items WHERE job_id=? AND digest=? AND provenance=? AND error IS NULL", (job["id"], digest, provenance)).fetchone())
                self._archive_capacity(conn, job["principal"], len(raw) if not error else 0)
                metadata = {"filename": name, **_metadata(hint)}
                conn.execute("INSERT INTO archive_items(job_id,ordinal,digest,provenance,mime,error,source_name) VALUES(?,?,?,?,?,?,?)", (job["id"], n, digest, provenance, raw if not error else None, error, json.dumps(metadata)))
                d["processed"] += 1
                d["invalid"] += bool(error)
                d["duplicates"] += bool(duplicate)
                d["new"] += not error and not duplicate
                d["reconstructed"] += provenance == "reconstructed"
                if error and len(d["errors"]) < 20:
                    d["errors"].append({"ordinal": n, "code": error})
                consumed += len(raw)
                if d["total"] is not None and d["processed"] == d["total"]:
                    job["state"] = "ready"
                    break
                if consumed >= 16 * CHUNK_BYTES:
                    break
        finally:
            if archive:
                archive.close()

    def commit_archive_import(self, job_id, *, initiator, account_ids=None):
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._archive_job(conn, job_id, initiator, account_ids, kind="import")
            if job["state"] not in {"ready", "importing", "completed"}:
                raise ValueError("Preview must finish before explicit import commit")
            if job["state"] == "ready":
                d = job["data"]
                folder = conn.execute("SELECT imap_name FROM folders WHERE account_id=? AND name=?", (d["account_id"], d["folder"])).fetchone()
                if folder is not None and folder[0] is not None:
                    raise ValueError("Choose a local import folder without a provider binding")
                # Explicit commit authorizes server batches; preview never
                # makes this transition and no provider/send work is created.
                job["state"] = "importing"
                self._archive_save(conn, job)
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)

    def _archive_commit_batch(self, conn, job, batch_size):
        d, consumed = job["data"], 0
        existing = conn.execute("SELECT imap_name FROM folders WHERE account_id=? AND name=?", (d["account_id"], d["folder"])).fetchone()
        if existing is not None and existing[0] is not None:
            raise ValueError("The import folder acquired a provider binding")
        conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,?,NULL)", (d["account_id"], d["folder"]))
        rows = conn.execute("SELECT ordinal,digest,provenance,mime,error,source_name FROM archive_items WHERE job_id=? AND ordinal>=? ORDER BY ordinal LIMIT ?", (job["id"], d["commit_cursor"], batch_size))
        for ordinal, digest, provenance, raw, error, source_metadata in rows:
            if error:
                outcome, email_id = "invalid", None
            else:
                prior = self._archive_duplicate(conn, d["account_id"], digest, provenance, bytes(raw))
                if prior:
                    outcome, email_id = "duplicate", prior
                    d["commit_duplicates"] += 1
                else:
                    parsed, _ = _parse(bytes(raw), d["account_id"], d["folder"], provenance)
                    metadata = json.loads(source_metadata)
                    parsed["email"].update({"labels": ",".join(metadata["labels"]), "is_read": metadata["is_read"], "is_flagged": metadata["is_flagged"]})
                    # store_email(_commit=False) participates in this batch's
                    # transaction, including original MIME, attachments, FTS,
                    # folder counters, provenance and the durable checkpoint.
                    email_id = self.store_email(parsed["email"], _commit=False)
                    if not email_id:
                        outcome = "purged"
                        d["purged"] += 1
                    else:
                        for attachment in parsed["attachments"]:
                            self.store_attachment(email_id, attachment, _commit=False)
                        conn.execute("INSERT INTO archive_imported_messages VALUES(?,?,?,?,?)", (email_id, d["account_id"], digest, provenance, d["format"]))
                        outcome = "imported"
                        d["imported"] += 1
                    consumed += len(raw)
            conn.execute("UPDATE archive_items SET outcome=?,email_id=? WHERE job_id=? AND ordinal=?", (outcome, email_id, job["id"], ordinal))
            d["commit_cursor"] = ordinal + 1
            if consumed >= 16 * CHUNK_BYTES:
                break
        if d["commit_cursor"] >= d["processed"]:
            job["state"] = "completed"
            conn.execute("DELETE FROM archive_chunks WHERE job_id=?", (job["id"],))
            conn.execute("UPDATE archive_items SET mime=NULL WHERE job_id=?", (job["id"],))

    def _archive_duplicate(self, conn, account_id, digest, provenance, raw):
        prior = conn.execute("SELECT email_id FROM archive_imported_messages WHERE account_id=? AND digest=? AND provenance=?", (account_id, digest, provenance)).fetchone()
        if prior:
            return prior[0]
        # Retained provider MIME can be deduplicated too. The comparison is
        # account-local and byte-based; Message-ID is never a dedup identity.
        for row in conn.execute("SELECT e.id FROM emails e JOIN email_original_mime r ON r.email_id=e.id WHERE e.account_id=? AND NOT EXISTS(SELECT 1 FROM archive_imported_messages a WHERE a.email_id=e.id) AND length(r.mime)=? AND r.mime=?", (account_id, len(raw), raw)):
            if self.archive_mime_provenance(row[0]) == provenance:
                return row[0]
        return None

    def create_archive_export(self, *, initiator, account_ids=None, filters=None):
        filters = filters or {"all_folders": True}
        ids, accounts, cursor = [], set(), None
        conn = self._get_conn()
        # Capture a bounded selection, not bodies. Later deletion or scope
        # narrowing fails closed before any part is returned.
        with self._workspace_read_snapshot():
            while True:
                page = self.query_messages(filters, account_ids=account_ids, limit=1000, cursor=cursor)
                ids.extend(row["id"] for row in page["items"])
                accounts.update(row["account_id"] for row in page["items"])
                if len(ids) > MAX_MESSAGES:
                    raise ValueError("Archive export exceeds 10000 messages; narrow the selection")
                cursor = page.get("next_cursor")
                if not cursor:
                    break
        if not ids:
            raise KeyError("No messages to export")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for aid in accounts:
                self._archive_account(conn, aid, account_ids)
            data = {"selection": ids, "total": len(ids), "processed": 0, "exported_bytes": 0,
                    "reconstructed": 0, "part_count": 0, "format": "eml-zip", "errors": []}
            job_id = self._archive_create(conn, _archive_principal(initiator), "export", sorted(accounts), data, "exporting")
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)

    def advance_archive_export(self, job_id, *, initiator, account_ids=None, batch_size=MAX_BATCH):
        if not 1 <= batch_size <= MAX_BATCH:
            raise ValueError("Invalid archive batch size")
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._archive_job(conn, job_id, initiator, account_ids, kind="export")
            if job["state"] != "exporting":
                return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)
            d, content, manifest, expanded = job["data"], io.BytesIO(), [], 0
            with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as archive:
                for email_id in d["selection"][d["processed"]:d["processed"] + batch_size]:
                    self.require_message_scope(email_id, account_ids=account_ids)
                    estimate = conn.execute("SELECT COALESCE(length(r.mime),16384+COALESCE(length(CAST(e.body AS BLOB)),0)*2+COALESCE(length(CAST(e.html_body AS BLOB)),0)*2+COALESCE((SELECT SUM(length(a.data)*2+4096) FROM attachments a WHERE a.email_id=e.id),0)) FROM emails e LEFT JOIN email_original_mime r ON r.email_id=e.id WHERE e.id=?", (email_id,)).fetchone()[0]
                    if estimate > MAX_MESSAGE_BYTES:
                        raise ValueError("Archive export message exceeds 8 MiB; use a narrower supported archive")
                    if manifest and expanded + estimate > EXPORT_PART_BYTES:
                        break
                    raw, provenance = self.message_eml(email_id, account_ids=account_ids)
                    if len(raw) > MAX_MESSAGE_BYTES or d["exported_bytes"] + len(raw) > MAX_EXPANDED_BYTES:
                        raise ValueError("Archive export expanded byte limit exceeded")
                    filename = f"{d['processed'] + 1:05d}_message.eml"
                    message = self.get_email_scoped(email_id, account_ids=account_ids, include_content=False)
                    manifest.append({"id": email_id, "filename": filename, "provenance": provenance, "sha256": _digest(raw),
                                     "labels": self._parse_labels(message.get("labels")), "folder": message["folder"],
                                     "is_read": bool(message["is_read"]), "is_flagged": bool(message["is_flagged"])})
                    archive.writestr(filename, raw)
                    d["processed"] += 1
                    d["exported_bytes"] += len(raw)
                    expanded += len(raw)
                    d["reconstructed"] += provenance == "reconstructed"
                archive.writestr("ogygia-export.json", json.dumps({"messages": manifest, "version": 1, "legacy_messages": "MIME-aware reconstruction; originals were not retained"}))
            raw_part = content.getvalue()
            self._archive_capacity(conn, job["principal"], len(raw_part))
            ordinal = d["part_count"]
            part = {"ordinal": ordinal, "messages": len(manifest), "bytes": len(raw_part), "sha256": _digest(raw_part),
                    "filename": f"ogygia-archive-{ordinal + 1:04d}.zip", "download_url": f"/archive/exports/{job_id}/parts/{ordinal}/download"}
            conn.execute("INSERT INTO archive_export_parts VALUES(?,?,?,?)", (job_id, ordinal, raw_part, json.dumps(part)))
            d["part_count"] += 1
            if d["processed"] == d["total"]:
                job["state"] = "completed"
            self._archive_save(conn, job)
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)

    def get_archive_export_part(self, job_id, ordinal, *, initiator, account_ids=None):
        conn = self._get_conn()
        self._archive_job(conn, job_id, initiator, account_ids, kind="export")
        row = conn.execute("SELECT content,manifest FROM archive_export_parts WHERE job_id=? AND ordinal=?", (job_id, ordinal)).fetchone()
        if not row:
            raise KeyError("Archive export part not found")
        return {"content": bytes(row[0]), **json.loads(row[1])}

    def control_archive_job(self, job_id, action, *, initiator, account_ids=None, kind="import"):
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._archive_job(conn, job_id, initiator, account_ids, kind=kind)
            if action == "cancel" and job["state"] not in {"completed", "cancelled"}:
                job["data"]["resume_state"] = job["data"].get("resume_state") if job["state"] == "failed" else job["state"]
                job["state"] = "cancelled"
            elif action == "retry" and job["state"] in {"cancelled", "failed"}:
                self._archive_capacity(conn, job["principal"], creating=True)
                job["state"] = job["data"].get("resume_state", "uploading")
                job["data"].pop("error", None)
            self._archive_save(conn, job)
        return self.get_archive_job(job_id, initiator=initiator, account_ids=account_ids)


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["eml", "mbox", "eml-zip"]
    filename: str = Field(min_length=1, max_length=255)
    bytes: int = Field(gt=0, le=MAX_INPUT_BYTES)
    sha256: str | None = None
    account_id: int = Field(ge=1)
    folder: str = "Imported"


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_size: int = Field(default=MAX_BATCH, ge=1, le=MAX_BATCH)


class ArchiveExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filters: dict[str, Any] | None = None


def install_routes(app: FastAPI, context: Callable[[Request, str], WorkspaceContext]):
    for prefix in ("/api", "/agent"):
        router = APIRouter(prefix=prefix + "/archive", tags=["Archive portability"], route_class=app.router.route_class)
        if prefix == "/agent":
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        def invoke(request, method, *args, permission="import", **kwargs):
            ctx = context(request, permission)
            keyring_path = str(ctx.vault._keyring.sidecar_path.resolve()).casefold()
            # Full context acquisition can take the server's agent-cache gate
            # before reading the keyring. Never call it while holding keyring:
            # validate only the established principal on this leased vault.
            # This preserves agent-cache -> keyring -> SQLite lock ordering.
            with vault_runtime.gate("keyring:" + keyring_path):
                live = validate_principal(ctx.vault, ctx.initiator)
                if live is None:
                    raise HTTPException(401, "Archive principal is no longer active")
                if ctx.initiator.get("type") != "owner" and (not ctx.initiator.get("fingerprint") or live.get("fingerprint") != ctx.initiator["fingerprint"]):
                    raise HTTPException(401, "API key changed; sign in again")
                if permission not in live["permissions"]:
                    raise HTTPException(403, "Archive permission is no longer active")
                ctx = WorkspaceContext(ctx.vault, live["account_ids"], ctx.initiator, set(live["permissions"]), live.get("sender_ids"))
                if method == "create_archive_export":
                    ctx.validate_accounts(kwargs.get("filters") or {})
                return _call(getattr(ctx.vault, method), *args, initiator=ctx.initiator, account_ids=ctx.allowed_account_ids, **kwargs)

        @router.post("/imports")
        def create_import(req: ImportRequest, request: Request):
            return invoke(request, "create_archive_import", **req.model_dump())

        @router.get("/imports")
        def list_imports(request: Request):
            return invoke(request, "list_archive_jobs")

        @router.get("/imports/{job_id}")
        def import_status(job_id: str, request: Request):
            return invoke(request, "get_archive_job", job_id, kind="import")

        @router.put("/imports/{job_id}/chunks", openapi_extra={"requestBody": {
            "required": True, "description": "Raw archive chunk; requires the explicit import grant.",
            "content": {"application/octet-stream": {"schema": {
                "type": "string", "format": "binary", "maxLength": CHUNK_BYTES}}}}})
        async def upload_chunk(job_id: str, request: Request, offset: int):
            # Authenticate before reading a byte; recheck after the asynchronous
            # network read, immediately before accepting encrypted staging.
            context(request, "import")
            if request.headers.get("content-type", "").split(";", 1)[0] != "application/octet-stream":
                raise HTTPException(415, "Upload raw application/octet-stream chunks")
            content = bytearray()
            async for block in request.stream():
                if len(content) + len(block) > CHUNK_BYTES:
                    raise HTTPException(413, "Archive chunk exceeds 1 MiB")
                content.extend(block)
            return await run_in_threadpool(invoke, request, "upload_archive_chunk", job_id, offset, bytes(content))

        @router.post("/imports/{job_id}/preview")
        def preview_import(job_id: str, request: Request):
            return invoke(request, "preview_archive_import", job_id)

        @router.post("/imports/{job_id}/advance")
        def advance_import(job_id: str, req: BatchRequest, request: Request):
            return invoke(request, "advance_archive_import", job_id, batch_size=req.batch_size)

        @router.post("/imports/{job_id}/commit")
        def commit_import(job_id: str, request: Request):
            return invoke(request, "commit_archive_import", job_id)

        @router.post("/imports/{job_id}/cancel")
        def cancel_import(job_id: str, request: Request):
            return invoke(request, "control_archive_job", job_id, "cancel")

        @router.post("/imports/{job_id}/retry")
        def retry_import(job_id: str, request: Request):
            return invoke(request, "control_archive_job", job_id, "retry")

        @router.post("/exports")
        def create_export(req: ArchiveExportRequest, request: Request):
            return invoke(request, "create_archive_export", permission="read", filters=req.filters)

        @router.get("/exports")
        def list_exports(request: Request):
            return invoke(request, "list_archive_jobs", permission="read", kind="export")

        @router.get("/exports/{job_id}")
        def export_status(job_id: str, request: Request):
            return invoke(request, "get_archive_job", job_id, permission="read", kind="export")

        @router.post("/exports/{job_id}/advance")
        def advance_export(job_id: str, req: BatchRequest, request: Request):
            return invoke(request, "advance_archive_export", job_id, permission="read", batch_size=req.batch_size)

        @router.post("/exports/{job_id}/cancel")
        def cancel_export(job_id: str, request: Request):
            return invoke(request, "control_archive_job", job_id, "cancel", permission="read", kind="export")

        @router.post("/exports/{job_id}/retry")
        def retry_export(job_id: str, request: Request):
            return invoke(request, "control_archive_job", job_id, "retry", permission="read", kind="export")

        @router.get("/exports/{job_id}/parts/{ordinal}/download", response_class=Response)
        def download_part(job_id: str, ordinal: int, request: Request):
            part = invoke(request, "get_archive_export_part", job_id, ordinal, permission="read")
            return Response(part["content"], media_type="application/zip", headers={"Content-Disposition": _disposition(part["filename"]), "X-Content-SHA256": part["sha256"], "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

        app.include_router(router)
