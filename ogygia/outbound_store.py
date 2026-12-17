"""Private revisioned drafts and immutable submissions inside SQLCipher."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.parser import Parser
from email.utils import make_msgid, parseaddr
from html import unescape

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbound_accounts(account_id INTEGER PRIMARY KEY, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbound_drafts(id TEXT PRIMARY KEY, principal TEXT NOT NULL,
 account_id INTEGER NOT NULL, sender_id TEXT NOT NULL, revision INTEGER NOT NULL,
 payload TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_outbound_drafts_scope ON outbound_drafts(principal,account_id,updated_at);
CREATE TABLE IF NOT EXISTS outbound_blobs(id TEXT PRIMARY KEY, draft_id TEXT NOT NULL,
 filename TEXT NOT NULL, content_type TEXT NOT NULL, size INTEGER NOT NULL, data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS idx_outbound_blob_parent ON outbound_blobs(draft_id);
CREATE TABLE IF NOT EXISTS outbound_jobs(id TEXT PRIMARY KEY, principal TEXT NOT NULL,
 account_id INTEGER NOT NULL, sender_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
 request_hash TEXT NOT NULL, payload TEXT NOT NULL, mime BLOB NOT NULL, status TEXT NOT NULL,
 result TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, lease_owner TEXT, lease_until REAL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(principal,idempotency_key));
CREATE INDEX IF NOT EXISTS idx_outbound_job_scope ON outbound_jobs(principal,account_id,created_at);
CREATE TABLE IF NOT EXISTS outbound_audit(id INTEGER PRIMARY KEY, principal TEXT NOT NULL,
 account_id INTEGER NOT NULL, job_id TEXT, action TEXT NOT NULL, created_at TEXT NOT NULL);
"""
MAX_FILE, MAX_TOTAL, MAX_FILES = 5 * 1024**2, 10 * 1024**2, 10


def stamp():
    return datetime.now(timezone.utc).isoformat()


def principal(ctx):
    return "owner" if ctx.initiator.get("type") == "owner" else str(ctx.initiator["id"])


class OutboundConflict(ValueError):
    def __init__(self, revision, message="The draft changed. Reload and review before saving again."):
        super().__init__(message)
        self.revision = revision


def check_target(ctx, account_id, sender_id=None):
    if ctx.allowed_account_ids is not None and account_id not in ctx.allowed_account_ids:
        raise PermissionError("No access to the selected account.")
    if sender_id is not None and ctx.sender_ids is not None and f"{account_id}:{sender_id}" not in ctx.sender_ids:
        raise PermissionError("No access to the selected sender identity.")


def list_scope(ctx, account_id=None):
    """Apply metadata ceilings before the bounded list window reads content."""
    clauses, values = ["principal=?"], [principal(ctx)]
    if account_id is not None:
        check_target(ctx, account_id)
        clauses.append("account_id=?")
        values.append(account_id)
    for column, allowed in (("account_id", ctx.allowed_account_ids),
                            ("CAST(account_id AS TEXT)||':'||sender_id", ctx.sender_ids)):
        if allowed is not None:
            scope = sorted(allowed)
            clauses.append(f"{column} IN ({','.join('?' for _ in scope)})" if scope else "0")
            values.extend(scope)
    return " AND ".join(clauses), values


def decode_attachment(data):
    filename, content_type = data["filename"], data.get("content_type") or "application/octet-stream"
    if (not filename or len(filename) > 200 or filename in {".", ".."}
            or any(c in filename for c in '/\\\r\n\x00') or any(ord(c) < 32 or ord(c) == 127 for c in filename)):
        raise ValueError("Use a filename without paths or control characters.")
    if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", content_type):
        raise ValueError("Invalid attachment media type.")
    encoded = data.get("data_base64", "")
    if not isinstance(encoded, str) or len(encoded) > (MAX_FILE + 2) // 3 * 4:
        raise ValueError("Attachment exceeds the 5 MiB limit.")
    try:
        blob = base64.b64decode(encoded, validate=True)
    except Exception:
        raise ValueError("Invalid attachment encoding.") from None
    if len(blob) > MAX_FILE:
        raise ValueError("Attachment exceeds the 5 MiB limit.")
    return {"filename": filename, "content_type": content_type, "data": blob, "size": len(blob)}


class OutboundStorageMixin:
    def _init_outbound_schema(self, conn):
        conn.executescript(SCHEMA)
        conn.commit()

    @contextmanager
    def outbound_transaction(self):
        conn = self._get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def outbound_settings(self, account_id):
        row = self._get_conn().execute("SELECT settings FROM outbound_accounts WHERE account_id=?", (account_id,)).fetchone()
        return json.loads(row[0]) if row else {"host": "", "port": 587, "tls": "starttls", "auth": "none",
            "username": "", "password": "", "timeout": 15, "identities": [], "sent_enabled": False,
            "sent_folder": "Sent", "sent_tls": "ssl"}

    def outbound_save_settings(self, account_id, settings):
        account = self.get_account(account_id)
        if account is None:
            raise KeyError("Account not found.")
        if account.get("source_kind") == "smtp_capture":
            if settings.get("auth") == "imap":
                raise ValueError("Capture accounts require separate outgoing SMTP authentication.")
            if settings.get("sent_enabled"):
                raise ValueError("Capture accounts have no IMAP Sent folder.")
        with self.outbound_transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO outbound_accounts VALUES(?,?)", (account_id, json.dumps(settings)))

    def outbound_identity(self, ctx, account_id, sender_id, *, enabled=False):
        check_target(ctx, account_id, sender_id)
        row = self._get_conn().execute("SELECT enabled,source_kind FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not row:
            raise KeyError("Account not found.")
        active = self.capture_get(account_id)["enabled"] if row[1] == "smtp_capture" else bool(row[0])
        if enabled and not active:
            raise ValueError("Account is disabled.")
        identity = next((i for i in self.outbound_settings(account_id)["identities"] if i["id"] == sender_id), None)
        if not identity:
            raise PermissionError("Sender identity is no longer approved.")
        return identity

    def _draft_meta(self, ctx, identity, revision=None):
        row = self._get_conn().execute("SELECT principal,account_id,sender_id,revision FROM outbound_drafts WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise KeyError("Draft not found.")
        if row[0] != principal(ctx):
            raise PermissionError("Draft belongs to another principal.")
        self.outbound_identity(ctx, row[1], row[2])
        if revision is not None and row[3] != revision:
            raise OutboundConflict(row[3])
        return row

    def outbound_draft(self, ctx, identity):
        self._draft_meta(ctx, identity)
        row = self._get_conn().execute("SELECT payload,revision,created_at,updated_at FROM outbound_drafts WHERE id=?", (identity,)).fetchone()
        attachments = [dict(zip(("id", "filename", "content_type", "size"), a)) for a in self._get_conn().execute(
            "SELECT id,filename,content_type,size FROM outbound_blobs WHERE draft_id=? ORDER BY rowid", (identity,))]
        return json.loads(row[0]) | {"id": identity, "revision": row[1], "created_at": row[2], "updated_at": row[3], "attachments": attachments}

    def outbound_drafts(self, ctx, account_id=None):
        scope, values = list_scope(ctx, account_id)
        # The vault caps all retained drafts at 1000. Scan metadata only so
        # withdrawn identities cannot consume the 200 visible-result window.
        rows = self._get_conn().execute(f"SELECT id,account_id,sender_id,revision,updated_at FROM outbound_drafts WHERE {scope} ORDER BY updated_at DESC LIMIT 1000", values).fetchall()
        result = []
        for identity, aid, sender, revision, updated in rows:
            try:
                self.outbound_identity(ctx, aid, sender)
            except (PermissionError, KeyError):
                continue
            payload = json.loads(self._get_conn().execute("SELECT payload FROM outbound_drafts WHERE id=?", (identity,)).fetchone()[0])
            result.append({"id": identity, "account_id": aid, "sender_id": sender, "revision": revision,
                           "subject": payload["subject"], "updated_at": updated})
            if len(result) == 200:
                break
        return result

    def outbound_context(self, ctx, data):
        from .outbound_transport import parse_addresses
        aid, sender = data["account_id"], data["sender_id"]
        identity = self.outbound_identity(ctx, aid, sender)
        if "read" not in ctx.permissions:
            raise PermissionError("read is required for reply or forward context.")
        origin = data["origin_email_id"]
        self.require_message_scope(origin, account_ids={aid})
        source = self.get_email_scoped(origin, account_ids={aid})
        headers = Parser(policy=policy.default).parsestr(source.get("raw_headers") or "")
        mode = data["mode"]
        own = {parseaddr(i["address"])[1].lower() for i in self.outbound_settings(aid)["identities"]}
        targets = parse_addresses(str(headers.get("Reply-To") or source.get("sender") or ""))
        carbon = []
        if mode == "reply_all":
            targets += parse_addresses(source.get("recipients") or "") if source.get("recipients") else []
            carbon = parse_addresses(source.get("cc") or "") if source.get("cc") else []
        seen = set(own)
        def unique(values):
            result = []
            for value in values:
                address = parseaddr(value)[1].lower()
                if address not in seen:
                    seen.add(address)
                    result.append(value)
            return result
        to, cc = unique(targets), unique(carbon)
        if mode == "forward":
            to, cc = [], []
        subject = re.sub(r"[\x00-\x1f\x7f]", " ", source.get("subject") or "")[:900]
        prefix = "Fwd: " if mode == "forward" else "Re: "
        if not subject.lower().startswith(prefix.lower()):
            subject = prefix + subject
        body = source.get("body") or unescape(re.sub(r"<[^>]*>", "", source.get("html_body") or ""))
        quote = "\n".join("> " + line for line in body[:100000].splitlines())
        refs = re.findall(r"<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+>", (source.get("references_") or "") + " " + (source.get("message_id") or ""))[-30:]
        msgid = re.findall(r"<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+>", source.get("message_id") or "")[:1]
        result = {"account_id": aid, "sender_id": sender, "to": to, "cc": cc, "bcc": [], "subject": subject,
                  "body": "\n\n" + identity.get("signature", "") + "\n\n" + quote, "html_body": "",
                  "mode": mode, "origin_email_id": origin, "in_reply_to": msgid[0] if msgid and mode != "forward" else "",
                  "references": refs if mode != "forward" else [], "attachments": []}
        if mode == "forward":
            metadata = self.get_attachments(origin)
            if len(metadata) > MAX_FILES or sum(a["size"] for a in metadata) > MAX_TOTAL or any(a["size"] > MAX_FILE for a in metadata):
                raise ValueError("Forward attachments exceed composer limits.")
            for attachment in metadata:
                result["attachments"].append({"filename": attachment["filename"], "content_type": attachment["content_type"],
                    "data_base64": base64.b64encode(self.get_attachment_data(attachment["id"]) or b"").decode()})
        return result

    def outbound_save_draft(self, ctx, data, identity=None, revision=None):
        data = dict(data)
        data.pop("attachments", None)
        aid, sender = data["account_id"], data["sender_id"]
        self.outbound_identity(ctx, aid, sender)
        with self.outbound_transaction() as conn:
            if identity:
                meta = self._draft_meta(ctx, identity, revision)
                if meta[1] != aid:
                    raise ValueError("Start a new draft when changing accounts.")
                existing = json.loads(conn.execute("SELECT payload FROM outbound_drafts WHERE id=?", (identity,)).fetchone()[0])
                for field in ("origin_email_id", "mode", "in_reply_to", "references"):
                    data[field] = existing.get(field)
                conn.execute("UPDATE outbound_drafts SET sender_id=?,revision=revision+1,payload=?,updated_at=? WHERE id=? AND revision=?",
                             (sender, json.dumps(data), stamp(), identity, revision))
            else:
                count = conn.execute("SELECT COUNT(*) FROM outbound_drafts WHERE principal=? AND account_id=?", (principal(ctx), aid)).fetchone()[0]
                total = conn.execute("SELECT COUNT(*) FROM outbound_drafts").fetchone()[0]
                if count >= 100 or total >= 1000:
                    raise ValueError("Draft limit reached. Delete unused drafts first.")
                attachments = []
                if data.get("origin_email_id"):
                    context = self.outbound_context(ctx, data)
                    data["in_reply_to"], data["references"] = context["in_reply_to"], context["references"]
                    attachments = context["attachments"]
                else:
                    data.update(in_reply_to="", references=[], mode="new")
                identity = uuid.uuid4().hex
                conn.execute("INSERT INTO outbound_drafts VALUES(?,?,?,?,?,?,?,?)",
                    (identity, principal(ctx), aid, sender, 1, json.dumps(data), stamp(), stamp()))
                for attachment in attachments:
                    blob = decode_attachment(attachment)
                    conn.execute("INSERT INTO outbound_blobs VALUES(?,?,?,?,?,?)", (uuid.uuid4().hex, identity,
                        blob["filename"], blob["content_type"], blob["size"], blob["data"]))
            # Read the acknowledged revision under the same write transaction;
            # a competing writer must not replace the body before this response.
            result = self.outbound_draft(ctx, identity)
        return result

    def outbound_delete_draft(self, ctx, identity, revision):
        with self.outbound_transaction() as conn:
            self._draft_meta(ctx, identity, revision)
            conn.execute("DELETE FROM outbound_blobs WHERE draft_id=?", (identity,))
            conn.execute("DELETE FROM outbound_drafts WHERE id=?", (identity,))

    def outbound_add_blob(self, ctx, identity, revision, data):
        self._draft_meta(ctx, identity, revision)
        blob = decode_attachment(data)
        with self.outbound_transaction() as conn:
            self._draft_meta(ctx, identity, revision)
            count, size = conn.execute("SELECT COUNT(*),COALESCE(SUM(size),0) FROM outbound_blobs WHERE draft_id=?", (identity,)).fetchone()
            principal_size = conn.execute("SELECT COALESCE(SUM(b.size),0) FROM outbound_blobs b JOIN outbound_drafts d ON d.id=b.draft_id WHERE d.principal=?", (principal(ctx),)).fetchone()[0]
            if count >= MAX_FILES or size + blob["size"] > MAX_TOTAL or principal_size + blob["size"] > 100 * 1024**2:
                raise ValueError("Attachment count or total size limit reached.")
            conn.execute("INSERT INTO outbound_blobs VALUES(?,?,?,?,?,?)", (uuid.uuid4().hex, identity, blob["filename"], blob["content_type"], blob["size"], blob["data"]))
            conn.execute("UPDATE outbound_drafts SET revision=revision+1,updated_at=? WHERE id=?", (stamp(), identity))
        return self.outbound_draft(ctx, identity)

    def outbound_blob(self, ctx, identity, blob_id, *, remove_revision=None):
        with self.outbound_transaction() as conn:
            self._draft_meta(ctx, identity, remove_revision)
            metadata = conn.execute("SELECT filename,content_type,size FROM outbound_blobs WHERE id=? AND draft_id=?", (blob_id, identity)).fetchone()
            if not metadata:
                raise KeyError("Attachment not found.")
            if remove_revision is not None:
                conn.execute("DELETE FROM outbound_blobs WHERE id=? AND draft_id=?", (blob_id, identity))
                conn.execute("UPDATE outbound_drafts SET revision=revision+1,updated_at=? WHERE id=?", (stamp(), identity))
                return None
            blob = conn.execute("SELECT data FROM outbound_blobs WHERE id=? AND draft_id=?", (blob_id, identity)).fetchone()[0]
            return dict(zip(("filename", "content_type", "size"), metadata)) | {"data": bytes(blob)}

    def _outbound_job_meta(self, ctx, identity):
        row = self._get_conn().execute("SELECT principal,account_id,sender_id FROM outbound_jobs WHERE id=?", (identity,)).fetchone()
        if not row:
            raise KeyError("Submission not found.")
        if row[0] != principal(ctx):
            raise PermissionError("Submission belongs to another principal.")
        check_target(ctx, row[1], row[2])
        return row

    def outbound_job(self, ctx, identity):
        self._outbound_job_meta(ctx, identity)
        row = self._get_conn().execute("SELECT payload,status,result,revision,created_at,updated_at FROM outbound_jobs WHERE id=?", (identity,)).fetchone()
        payload = json.loads(row[0])
        result = json.loads(row[2])
        result.pop("authorization", None)
        if payload.get("relay"):
            result["relay"] = payload["relay"]
        return {"id": identity, "account_id": payload["account_id"], "sender_id": payload["sender_id"],
                "subject": payload["subject"], "status": row[1], "revision": row[3], "created_at": row[4],
                "updated_at": row[5], **result}

    def outbound_outbox(self, ctx, account_id=None):
        scope, values = list_scope(ctx, account_id)
        rows = self._get_conn().execute(f"SELECT id,account_id,sender_id FROM outbound_jobs WHERE {scope} ORDER BY created_at DESC LIMIT 200", values).fetchall()
        result = []
        for identity, aid, sender in rows:
            try:
                check_target(ctx, aid, sender)
                result.append(self.outbound_job(ctx, identity))
            except PermissionError:
                continue
        return result

    def _outbound_audit(self, conn, who, aid, identity, action):
        conn.execute("INSERT INTO outbound_audit(principal,account_id,job_id,action,created_at) VALUES(?,?,?,?,?)", (who, aid, identity, action, stamp()))

    def outbound_enqueue(self, ctx, request, validate_live):
        from .outbound_transport import build_mime, envelope_addresses
        key, who = request["idempotency_key"], principal(ctx)
        request_hash = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        with self.outbound_transaction() as conn:
            existing = conn.execute("SELECT id,request_hash FROM outbound_jobs WHERE principal=? AND idempotency_key=?", (who, key)).fetchone()
            if existing:
                self._outbound_job_meta(ctx, existing[0])
                if existing[1] != request_hash:
                    raise OutboundConflict(0, "Idempotency key was already used for another submission.")
                return self.outbound_job(ctx, existing[0])
            if request.get("draft_id"):
                if "draft" not in ctx.permissions:
                    raise PermissionError("draft is required to submit a stored draft.")
                meta = self._draft_meta(ctx, request["draft_id"], request["revision"])
                validate_live(ctx, meta[1], meta[2])
                draft = self.outbound_draft(ctx, request["draft_id"])
                attachments = [dict(zip(("filename", "content_type", "data"), conn.execute(
                    "SELECT filename,content_type,data FROM outbound_blobs WHERE draft_id=? AND id=?", (draft["id"], a["id"])).fetchone())) for a in draft["attachments"]]
                message = {k: v for k, v in draft.items() if k not in {"attachments", "id", "revision", "created_at", "updated_at"}}
            else:
                message = dict(request["message"])
                check_target(ctx, message["account_id"], message["sender_id"])
                validate_live(ctx, message["account_id"], message["sender_id"])
                if message.get("origin_email_id"):
                    context = self.outbound_context(ctx, message)
                    message["in_reply_to"], message["references"] = context["in_reply_to"], context["references"]
                else:
                    message.update(in_reply_to="", references=[])
                attachments = [decode_attachment(a) for a in message.pop("attachments", [])]
            aid, sender = message["account_id"], message["sender_id"]
            identity = self.outbound_identity(ctx, aid, sender, enabled=True)
            validate_live(ctx, aid, sender)
            if len(attachments) > MAX_FILES or sum(len(a["data"]) for a in attachments) > MAX_TOTAL:
                raise ValueError("Submission attachments exceed limits.")
            self._outbound_capacity(conn, who, aid)
            envelope = envelope_addresses([v for field in ("to", "cc", "bcc") for v in message.get(field, [])])
            if not envelope:
                raise ValueError("Select between 1 and 100 recipients.")
            msgid = make_msgid(domain="ogygia.local")
            mime = build_mime(message, identity, attachments, msgid)
            initiator = dict(ctx.initiator) if ctx.initiator.get("type") != "owner" else {"type": "owner", "id": "owner"}
            payload = message | {"envelope": envelope, "from_address": identity["address"], "message_id": msgid,
                "initiator": initiator, "draft_id": request.get("draft_id"), "draft_revision": request.get("revision")}
            job_id = uuid.uuid4().hex
            result = {"accepted": [], "refused": {}, "error_code": None, "retryable": False, "filing_status": "pending"}
            conn.execute("INSERT INTO outbound_jobs(id,principal,account_id,sender_id,idempotency_key,request_hash,payload,mime,status,result,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, who, aid, sender, key, request_hash, json.dumps(payload), mime, "queued", json.dumps(result), stamp(), stamp()))
            self._outbound_audit(conn, who, aid, job_id, "enqueue")
        return self.outbound_job(ctx, job_id)

    def outbound_recover(self):
        with self.outbound_transaction() as conn:
            rows = conn.execute("SELECT id,principal,account_id,status,result FROM outbound_jobs WHERE lease_until<? AND status IN ('preparing','submitting')", (time.time(),)).fetchall()
            for identity, who, aid, state, raw_result in rows:
                # The durable pre-DATA marker separates safe automatic recovery
                # from an outcome that might already have reached the provider.
                status = "delivery_unknown" if state == "submitting" else "queued"
                result = json.loads(raw_result) | {"error_code": "interrupted", "retryable": False}
                conn.execute("UPDATE outbound_jobs SET status=?,result=?,lease_owner=NULL,lease_until=NULL,revision=revision+1,updated_at=? WHERE id=?", (status, json.dumps(result), stamp(), identity))
                self._outbound_audit(conn, who, aid, identity, "recover_" + status)

    def outbound_claim(self, identity, worker):
        with self.outbound_transaction() as conn:
            return bool(conn.execute("UPDATE outbound_jobs SET status='preparing',lease_owner=?,lease_until=?,revision=revision+1,updated_at=? WHERE id=? AND status='queued'", (worker, time.time() + 180, stamp(), identity)).rowcount)

    def outbound_transition(self, identity, worker, status, result=None, *, expected=("preparing", "submitting")):
        with self.outbound_transaction() as conn:
            row = conn.execute("SELECT principal,account_id,status,result FROM outbound_jobs WHERE id=? AND lease_owner=?", (identity, worker)).fetchone()
            if row is None or row[2] not in expected:
                return False
            values = json.loads(row[3]) | (result or {})
            conn.execute("UPDATE outbound_jobs SET status=?,result=?,revision=revision+1,updated_at=? WHERE id=? AND lease_owner=?", (status, json.dumps(values), stamp(), identity, worker))
            self._outbound_audit(conn, row[0], row[1], identity, status)
            return True

    def outbound_control(self, ctx, identity, operation, data=None):
        data = data or {}
        with self.outbound_transaction() as conn:
            self._outbound_job_meta(ctx, identity)
            row = conn.execute("SELECT status,result,payload FROM outbound_jobs WHERE id=?", (identity,)).fetchone()
            state, result, payload = row[0], json.loads(row[1]), json.loads(row[2])
            if operation in {"resume", "retry"} or operation == "resolve" and data.get("decision") == "retry":
                self.relay_live(ctx, payload)
            if operation == "cancel":
                if state not in {"queued", "preparing", "awaiting_unlock"}:
                    raise OutboundConflict(0, "This submission can no longer be cancelled.")
                next_state = "cancelled"
            elif operation == "resume":
                if state not in {"awaiting_unlock", "queued"}:
                    raise OutboundConflict(0, "Only a paused submission can be resumed.")
                next_state = "queued"
            elif operation == "retry" and state == "failed" and result.get("retryable"):
                self._outbound_capacity(conn, principal(ctx), payload["account_id"], adding=False)
                if result.get("attempts", 0) >= 3:
                    raise ValueError("Retry limit reached. Create and review a new message.")
                result["attempts"] = result.get("attempts", 0) + 1
                next_state = "queued"
            elif operation == "resolve" and state == "delivery_unknown" and data.get("acknowledge_duplicate_risk"):
                if result.get("resolution"):
                    raise OutboundConflict(0, "This uncertainty was already resolved.")
                if data.get("decision") == "assume_accepted":
                    next_state = "accepted"
                    # A known RCPT refusal remains definitive even if the DATA
                    # acknowledgement for the other recipients was lost.
                    result.update(accepted=result.get("accepted") or [r for r in payload["envelope"] if r not in result.get("refused", {})], resolution="assume_accepted", filing_status="pending")
                elif data.get("decision") == "retry":
                    return self._outbound_copy_retry(conn, ctx, identity, payload["envelope"], "explicit_unknown_retry")
                else:
                    raise ValueError("Choose an explicit uncertainty decision.")
            elif operation == "retry" and state == "accepted" and result.get("refused"):
                recipients = data.get("recipients") or list(result["refused"])
                if not recipients or not set(recipients).issubset(result["refused"]):
                    raise ValueError("Retry only previously refused recipients.")
                if result.get("refused_retry_id"):
                    raise OutboundConflict(0, "Refused recipients already have a retry submission.")
                return self._outbound_copy_retry(conn, ctx, identity, recipients, "refused_retry")
            else:
                raise OutboundConflict(0, "This submission is not safely retryable.")
            if next_state in {"queued", "accepted"}:
                # Explicit current authorization can resume/retry the same
                # principal's bytes after rotation. Untouched jobs keep the
                # original fingerprint and therefore still fail closed.
                result["authorization"] = dict(ctx.initiator)
            conn.execute("UPDATE outbound_jobs SET status=?,result=?,lease_owner=NULL,lease_until=NULL,revision=revision+1,updated_at=? WHERE id=?", (next_state, json.dumps(result), stamp(), identity))
            self._outbound_audit(conn, principal(ctx), payload["account_id"], identity, operation)
        return self.outbound_job(ctx, identity)

    def _outbound_copy_retry(self, conn, ctx, identity, recipients, action):
        row = conn.execute("SELECT account_id,sender_id,payload,mime,result FROM outbound_jobs WHERE id=?", (identity,)).fetchone()
        payload, result = json.loads(row[2]), json.loads(row[4])
        self._outbound_capacity(conn, principal(ctx), row[0])
        payload.update(envelope=recipients, initiator=dict(ctx.initiator), retry_of=identity)
        copied = uuid.uuid4().hex
        conn.execute("INSERT INTO outbound_jobs(id,principal,account_id,sender_id,idempotency_key,request_hash,payload,mime,status,result,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (copied, principal(ctx), row[0], row[1], copied, copied, json.dumps(payload), row[3], "queued", json.dumps({"accepted": [], "refused": {}, "retryable": False, "filing_status": "pending"}), stamp(), stamp()))
        result["resolution" if action == "explicit_unknown_retry" else "refused_retry_id"] = copied
        conn.execute("UPDATE outbound_jobs SET result=?,revision=revision+1 WHERE id=?", (json.dumps(result), identity))
        self._outbound_audit(conn, principal(ctx), row[0], copied, action)
        return self.outbound_job(ctx, copied)

    def _outbound_capacity(self, conn, who, aid, *, adding=True):
        total = conn.execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM outbound_jobs WHERE status IN ('queued','preparing','submitting','awaiting_unlock') AND (principal=? OR account_id=?)", (who, aid)).fetchone()[0]
        if (adding and total >= 1000) or active >= 50:
            raise ValueError("Outbox limit reached.")

    def outbound_authorize_filing(self, ctx, identity):
        with self.outbound_transaction() as conn:
            self._outbound_job_meta(ctx, identity)
            row = conn.execute("SELECT status,result,account_id FROM outbound_jobs WHERE id=?", (identity,)).fetchone()
            if row[0] != "accepted":
                raise OutboundConflict(0, "Only accepted mail can be filed in Sent.")
            result = json.loads(row[1]) | {"authorization": dict(ctx.initiator)}
            conn.execute("UPDATE outbound_jobs SET result=?,revision=revision+1,updated_at=? WHERE id=?", (json.dumps(result), stamp(), identity))
            self._outbound_audit(conn, principal(ctx), row[2], identity, "authorize_sent_retry")
