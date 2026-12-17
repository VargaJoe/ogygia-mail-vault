"""Revisioned capture relay policies sharing the immutable outbound queue."""
from __future__ import annotations

import json
import re
import hashlib
import uuid
from email import policy
from email.parser import BytesHeaderParser
from email.utils import make_msgid

from .outbound_store import OutboundConflict, check_target, principal, stamp
from .outbound_transport import MAX_MIME_BYTES, SMTPTransport, envelope_addresses
from .relay_mime import recipient_rules, rewrite_headers, select_recipients


SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_policies (
 account_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capture_relay (
 event_id INTEGER PRIMARY KEY, status TEXT NOT NULL, reason TEXT,
 job_id TEXT, policy_revision INTEGER NOT NULL, skipped_recipients TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS relay_event_delete AFTER DELETE ON capture_events BEGIN
 DELETE FROM capture_relay WHERE event_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS relay_account_delete AFTER DELETE ON accounts BEGIN
 DELETE FROM relay_policies WHERE account_id=OLD.id;
END;
"""
DEFAULT_POLICY = {"enabled": False, "automatic": False, "mode": "fixed",
                  "destinations": [], "allowed_recipients": [], "sender_id": ""}


class RelayBlocked(ValueError):
    def __init__(self, reason, skipped_recipients=None):
        self.reason = reason
        self.skipped_recipients = skipped_recipients or []
        super().__init__("Capture relay is blocked: " + reason + ".")


def normalized_policy(data):
    if not isinstance(data, dict) or set(data) - DEFAULT_POLICY.keys():
        raise ValueError("Unknown capture relay settings.")
    result = dict(DEFAULT_POLICY) | data
    for key in ("enabled", "automatic"):
        if type(result[key]) is not bool:
            raise ValueError(f"{key} must be boolean.")
    if not isinstance(result["mode"], str) or result["mode"] not in {"fixed", "original"}:
        raise ValueError("Choose fixed or original relay recipients.")
    if not isinstance(result["sender_id"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", result["sender_id"]):
        raise ValueError("Invalid relay sender identity.")
    if not isinstance(result["destinations"], list) or len(result["destinations"]) > 100:
        raise ValueError("Use at most 100 fixed relay destinations.")
    result["destinations"] = envelope_addresses(result["destinations"])
    result["allowed_recipients"] = recipient_rules(result["allowed_recipients"])
    if result["enabled"]:
        if not result["sender_id"]:
            raise ValueError("Choose an approved outgoing sender identity.")
        selected = result["destinations"] if result["mode"] == "fixed" else result["allowed_recipients"]
        if not selected:
            raise ValueError("Configure fixed destinations or an original-recipient allowlist.")
    return result


class RelayStorageMixin:
    def _init_relay_schema(self, conn):
        conn.executescript(SCHEMA)
        conn.commit()

    def relay_policy(self, account_id):
        self.capture_get(account_id)
        row = self._get_conn().execute("SELECT revision,settings FROM relay_policies WHERE account_id=?", (account_id,)).fetchone()
        settings = json.loads(row[1]) if row else normalized_policy({})
        authorizer = settings.pop("authorizing_principal", None)
        return settings | {"revision": row[0] if row else 1,
                           "authorizer": "owner" if authorizer and authorizer.get("type") == "owner" else None,
                           "allow_all_warning": "*" in settings["allowed_recipients"]}

    def relay_save_policy(self, ctx, account_id, data):
        if ctx.initiator.get("type") != "owner" or "manage_accounts" not in ctx.permissions:
            raise PermissionError("Only the owner can administer capture relay policies.")
        check_target(ctx, account_id)
        data = dict(data)
        revision = data.pop("revision", None)
        settings = normalized_policy(data)
        if settings["enabled"]:
            self.outbound_identity(ctx, account_id, settings["sender_id"])
            SMTPTransport(self.outbound_settings(account_id))
        with self._capture_transaction() as conn:
            current = self.relay_policy(account_id)
            if type(revision) is not int or revision != current["revision"]:
                raise OutboundConflict(current["revision"], "Capture relay policy changed. Reload and review it.")
            settings["authorizing_principal"] = {"type": "owner", "id": "owner"}
            conn.execute("INSERT OR REPLACE INTO relay_policies VALUES(?,?,?)",
                         (account_id, revision + 1, json.dumps(settings)))
            # A policy edit withdraws its previous immutable authorization.
            # A worker already preparing still checks again before DATA.
            rows = conn.execute("""SELECT id,principal,result FROM outbound_jobs WHERE account_id=?
                AND status IN ('queued','awaiting_unlock') AND json_extract(payload,'$.relay') IS NOT NULL""", (account_id,)).fetchall()
            for identity, who, raw_result in rows:
                result = json.loads(raw_result) | {"error_code": "relay_policy_changed", "retryable": False}
                conn.execute("UPDATE outbound_jobs SET status='cancelled',result=?,revision=revision+1,updated_at=? WHERE id=?",
                             (json.dumps(result), stamp(), identity))
                self._outbound_audit(conn, who, account_id, identity, "relay_policy_changed")
        return self.relay_policy(account_id)

    def capture_relay_result(self, event_id):
        row = self._get_conn().execute("""SELECT r.status,r.reason,r.job_id,r.policy_revision,r.skipped_recipients,
            j.status,j.result FROM capture_relay r LEFT JOIN outbound_jobs j ON j.id=r.job_id WHERE r.event_id=?""", (event_id,)).fetchone()
        if not row:
            return None
        result = {"status": row[5] or row[0], "reason": row[1], "job_id": row[2],
                  "policy_revision": row[3], "skipped_recipients": json.loads(row[4])}
        if row[6]:
            outcome = json.loads(row[6])
            result.update({key: outcome[key] for key in ("accepted", "refused", "error_code", "retryable", "filing_status") if key in outcome})
        return result

    def _relay_source(self, ctx, account_id, event_id):
        if not {"read", "send"}.issubset(ctx.permissions):
            raise PermissionError("Reading and sending are both required for capture relay.")
        check_target(ctx, account_id)
        self.capture_get(account_id)
        conn = self._get_conn()
        row = conn.execute("SELECT email_id FROM capture_events WHERE id=? AND account_id=?", (event_id, account_id)).fetchone()
        if not row:
            raise KeyError("Capture event not found.")
        self.require_message_scope(row[0], account_ids={account_id})
        event = self._capture_event(conn, event_id) | {"account_id": account_id}
        raw = self.get_original_mime_scoped(row[0], account_ids={account_id})
        if raw is None:
            raise ValueError("Captured original MIME is unavailable.")
        return event, raw

    def _relay_plan(self, ctx, event, raw):
        account_id = event["account_id"]
        settings = self.relay_policy(account_id)
        headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
        result = {"event_id": event["id"], "account_id": account_id,
                  "policy_revision": settings["revision"], "mode": settings["mode"],
                  "sender_id": settings["sender_id"], "from_address": "",
                  "recipients": [], "skipped_recipients": [], "can_release": False,
                  "reason": None, "subject": str(headers.get("Subject") or ""),
                  "headers": {"from": str(headers.get("From") or ""),
                              "to": str(headers.get("To") or ""),
                              "cc": str(headers.get("Cc") or ""),
                              "bcc": "",
                              "reply_to": str(headers.get("Reply-To") or ""),
                              "return_path": "",
                              "return_path_generated_by_receiver": True,
                              "message_id": str(headers.get("Message-ID") or ""),
                              "message_id_generated_if_missing": not bool(headers.get("Message-ID"))}}
        if settings["sender_id"]:
            identity = self.outbound_identity(ctx, account_id, settings["sender_id"])
            result["from_address"] = identity["address"]
        if not settings["enabled"]:
            result["reason"] = "relay_disabled"
        elif not self.capture_get(account_id)["enabled"]:
            result["reason"] = "capture_disabled"
        elif headers.get_all("X-Ogygia-Relay"):
            result["reason"] = "relay_loop"
        elif len(raw) > MAX_MIME_BYTES:
            result["reason"] = "message_too_large"
        else:
            try:
                if settings["mode"] == "fixed":
                    result["recipients"] = settings["destinations"]
                else:
                    result["recipients"], result["skipped_recipients"] = select_recipients(event["rcpt_to"], settings["allowed_recipients"])
                if not result["recipients"]:
                    result["reason"] = "no_allowed_recipients"
            except ValueError:
                result["reason"] = "invalid_envelope_recipient"
        result["can_release"] = result["reason"] is None
        return result

    def relay_preview(self, ctx, account_id, event_id):
        event, raw = self._relay_source(ctx, account_id, event_id)
        plan = self._relay_plan(ctx, event, raw)
        plan["previous_relay"] = self.capture_relay_result(event_id)
        return plan

    def _relay_mime(self, raw, plan):
        headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
        replacements = {"Bcc": None, "Resent-Bcc": None,
                        "Return-Path": None,
                        "X-Ogygia-Relay": str(plan["event_id"])}
        message_id = str(headers.get("Message-ID") or "")
        if not message_id:
            message_id = make_msgid(domain="ogygia.local")
            replacements["Message-ID"] = message_id
        # These signatures cover headers that a relay necessarily changes.
        # Retaining them would falsely suggest the new header block is signed.
        remove = {"DKIM-Signature", "ARC-Seal", "ARC-Message-Signature", "ARC-Authentication-Results",
                  "Authentication-Results", "Received", "Delivered-To", "X-Envelope-To", "Envelope-To",
                  "X-Original-To", "X-Rcpt-To", "X-Original-Recipient"}
        mime = rewrite_headers(raw, replacements, remove=remove)
        if len(mime) > MAX_MIME_BYTES:
            raise ValueError("Relayed MIME exceeds the outgoing size limit.")
        return mime, message_id

    @staticmethod
    def _relay_record(conn, event_id, status, reason, policy_revision, *, job_id=None, skipped=None):
        conn.execute("INSERT OR REPLACE INTO capture_relay VALUES(?,?,?,?,?,?)",
                     (event_id, status, reason, job_id, policy_revision, json.dumps(skipped or [])))

    def _relay_enqueue(self, conn, ctx, event, raw, request, validate_live, *, automatic=False):
        key, who = request["idempotency_key"], principal(ctx)
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key):
            raise ValueError("Invalid relay idempotency key.")
        request_hash = hashlib.sha256(json.dumps({"account_id": event["account_id"], "event_id": event["id"],
                    "policy_revision": request["policy_revision"], "automatic": automatic}, sort_keys=True).encode()).hexdigest()
        existing = conn.execute("SELECT id,request_hash FROM outbound_jobs WHERE principal=? AND idempotency_key=?", (who, key)).fetchone()
        if existing:
            self._outbound_job_meta(ctx, existing[0])
            if existing[1] != request_hash:
                raise OutboundConflict(0, "Idempotency key was already used for another submission.")
            return self.outbound_job(ctx, existing[0])
        plan = self._relay_plan(ctx, event, raw)
        if type(request["policy_revision"]) is not int or request["policy_revision"] != plan["policy_revision"]:
            raise OutboundConflict(plan["policy_revision"], "Capture relay policy changed. Preview it again.")
        if not plan["can_release"]:
            raise RelayBlocked(plan["reason"], plan["skipped_recipients"])
        account_id, sender_id = plan["account_id"], plan["sender_id"]
        validate_live(ctx, account_id, sender_id, expected_address=plan["from_address"])
        try:
            SMTPTransport(self.outbound_settings(account_id))  # Validate only; never connect here.
        except ValueError:
            raise RelayBlocked("outgoing_settings_invalid", plan["skipped_recipients"]) from None
        try:
            self._outbound_capacity(conn, who, account_id)
        except ValueError:
            raise RelayBlocked("outbox_full", plan["skipped_recipients"]) from None
        try:
            mime, message_id = self._relay_mime(raw, plan)
        except ValueError:
            raise RelayBlocked("invalid_mime", plan["skipped_recipients"]) from None
        initiator = dict(ctx.initiator) if ctx.initiator.get("type") != "owner" else {"type": "owner", "id": "owner"}
        metadata = {"event_id": event["id"], "mode": plan["mode"], "policy_revision": plan["policy_revision"],
                    "source_revision": self.capture_get(account_id)["revision"],
                    "automatic": automatic, "skipped_recipients": plan["skipped_recipients"]}
        payload = {"account_id": account_id, "sender_id": sender_id, "subject": plan["subject"],
                   "envelope": plan["recipients"], "from_address": plan["from_address"], "message_id": message_id,
                   "initiator": initiator, "relay": metadata}
        self.relay_live(ctx, payload)
        identity = uuid.uuid4().hex
        result = {"accepted": [], "refused": {}, "error_code": None, "retryable": False, "filing_status": "pending"}
        conn.execute("INSERT INTO outbound_jobs(id,principal,account_id,sender_id,idempotency_key,request_hash,payload,mime,status,result,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     (identity, who, account_id, sender_id, key, request_hash, json.dumps(payload), mime, "queued", json.dumps(result), stamp(), stamp()))
        self._outbound_audit(conn, who, account_id, identity, "relay_enqueue")
        self._relay_record(conn, event["id"], "queued", None, plan["policy_revision"], job_id=identity, skipped=plan["skipped_recipients"])
        return self.outbound_job(ctx, identity)

    def relay_release(self, ctx, account_id, event_id, request, validate_live):
        with self._capture_transaction() as conn:
            event, raw = self._relay_source(ctx, account_id, event_id)
            return self._relay_enqueue(conn, ctx, event, raw, request, validate_live)

    def _relay_capture(self, conn, event, raw):
        # This hook runs once inside acceptance's write transaction, before its
        # final SMTP acknowledgement. Reprocessing an event never backfills or
        # creates a second automatic release.
        previous = self.capture_relay_result(event["id"])
        if previous is not None:
            return previous
        settings = self.relay_policy(event["account_id"])
        loop = bool(BytesHeaderParser(policy=policy.default).parsebytes(raw).get_all("X-Ogygia-Relay"))
        if loop or not settings["enabled"] or not settings["automatic"]:
            reason = "relay_loop" if loop else "relay_disabled" if not settings["enabled"] else "manual_release_required"
            self._relay_record(conn, event["id"], "suppressed" if loop else "held", reason, settings["revision"])
            return self.capture_relay_result(event["id"])
        from .outbound_service import outbound_service
        from .workspace_api import WorkspaceContext

        # Only an owner policy can authorize unattended release. The original
        # owner identity, not inbound SMTP credentials, supplies its authority.
        stored = json.loads(conn.execute("SELECT settings FROM relay_policies WHERE account_id=?", (event["account_id"],)).fetchone()[0])
        initiator = stored.get("authorizing_principal")
        if not initiator or initiator.get("type") != "owner":
            self._relay_record(conn, event["id"], "suppressed", "owner_authorization_missing", settings["revision"])
            return self.capture_relay_result(event["id"])
        ctx = WorkspaceContext(self, None, initiator, {"read", "send"})
        conn.execute("SAVEPOINT capture_relay_enqueue")
        try:
            self._relay_enqueue(conn, ctx, event, raw, {"policy_revision": settings["revision"],
                "idempotency_key": "relay-auto:" + str(event["id"])}, outbound_service.live, automatic=True)
        except Exception as exc:
            # Outbox pressure, withdrawn settings or malformed relay headers
            # must not discard an otherwise durable inbound capture.
            conn.execute("ROLLBACK TO capture_relay_enqueue")
            reason = getattr(exc, "reason", None) or ("authority_changed" if isinstance(exc, PermissionError) else "relay_enqueue_failed")
            self._relay_record(conn, event["id"], "suppressed", reason, settings["revision"],
                               skipped=getattr(exc, "skipped_recipients", None))
        finally:
            conn.execute("RELEASE capture_relay_enqueue")
        return self.capture_relay_result(event["id"])

    def relay_live(self, ctx, payload):
        """Revalidate relay authority immediately before every SMTP DATA."""
        from .key_admin import validate_principal
        from .workspace_api import WorkspaceContext

        metadata = payload.get("relay")
        if not metadata:
            return
        live = validate_principal(self, ctx.initiator)
        if not live or not {"read", "send"}.issubset(live["permissions"]):
            raise PermissionError("Capture relay reading or sending authority was revoked.")
        current = WorkspaceContext(self, live["account_ids"], ctx.initiator, live["permissions"], live.get("sender_ids"))
        account_id = payload["account_id"]
        check_target(current, account_id, payload["sender_id"])
        settings = self.relay_policy(account_id)
        mailbox = self.capture_get(account_id)
        if (not settings["enabled"] or settings["revision"] != metadata["policy_revision"]
                or settings["sender_id"] != payload["sender_id"] or settings["authorizer"] != "owner"
                or metadata.get("automatic") and not settings["automatic"]
                or not mailbox["enabled"] or mailbox["revision"] != metadata.get("source_revision")):
            raise PermissionError("Capture relay policy or source mailbox changed.")
        row = self._get_conn().execute("SELECT email_id FROM capture_events WHERE id=? AND account_id=?",
                                       (metadata["event_id"], account_id)).fetchone()
        if not row:
            raise PermissionError("Capture relay source no longer exists.")
        self.require_message_scope(row[0], account_ids={account_id})
        if settings["mode"] == "fixed":
            allowed = settings["destinations"]
        else:
            event = self._capture_event(self._get_conn(), metadata["event_id"])
            allowed, _ = select_recipients(event["rcpt_to"], settings["allowed_recipients"])
        if not payload["envelope"] or not set(payload["envelope"]).issubset(allowed):
            raise PermissionError("Capture relay recipients are no longer allowed.")
