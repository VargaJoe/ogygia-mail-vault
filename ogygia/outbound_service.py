"""Bounded lock-independent outbox workers; no SMTP replay after ambiguous DATA."""
from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .key_admin import validate_principal
from .outbound_store import check_target, stamp
from .outbound_transport import SMTPTransport, file_sent
from .storage import OgygiaStorage
from .vault_runtime import vault_runtime
from .workspace_api import WorkspaceContext


class OutboundService:
    def __init__(self, transport_factory=SMTPTransport, filing=file_sent, *, after_smtp=None):
        self.transport_factory, self.filing, self.after_smtp = transport_factory, filing, after_smtp
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ogygia-outbound")
        self._lock = threading.RLock()
        self._active = {}

    def live(self, ctx, account_id, sender_id, *, expected_address=None):
        live = validate_principal(ctx.vault, ctx.initiator)
        if not live or "send" not in live["permissions"]:
            raise PermissionError("Sending authority was revoked.")
        if ctx.initiator.get("type") == "agent" and live.get("fingerprint") != ctx.initiator.get("fingerprint"):
            raise PermissionError("Sending key was rotated.")
        current = WorkspaceContext(ctx.vault, live["account_ids"], ctx.initiator, live["permissions"], live.get("sender_ids"))
        check_target(current, account_id, sender_id)
        identity = ctx.vault.outbound_identity(current, account_id, sender_id, enabled=True)
        if expected_address is not None and identity["address"] != expected_address:
            raise PermissionError("Sender address is no longer approved for this snapshot.")
        return current, identity

    def _smtp_settings(self, vault, account_id):
        settings = vault.outbound_settings(account_id)
        if settings.get("auth") == "imap":
            account = vault.get_account(account_id)
            if account.get("source_kind") == "smtp_capture":
                raise ValueError("Capture accounts require separate outgoing SMTP authentication.")
            settings = settings | {"username": account["imap_user"], "password": account["imap_pass"]}
        return {k: settings.get(k) for k in ("host", "port", "tls", "auth", "username", "password", "timeout")}

    def _filing_target(self, vault, account_id):
        settings, account = vault.outbound_settings(account_id), vault.get_account(account_id)
        if account.get("source_kind") == "smtp_capture":
            settings = settings | {"sent_enabled": False}
        return ({k: settings.get(k) for k in ("sent_enabled", "sent_folder", "sent_tls", "timeout")},
                {k: account.get(k) for k in ("imap_host", "imap_port", "imap_user", "imap_pass", "use_ssl")})

    def recover(self, vault):
        path = str(Path(vault.vault_path).resolve()).casefold()
        with vault_runtime.gate("outbound-recover:" + path):
            vault.outbound_recover()
            with vault.outbound_transaction() as conn:
                for identity, raw in conn.execute("SELECT id,result FROM outbound_jobs WHERE status='accepted'").fetchall():
                    result = json.loads(raw)
                    if result.get("filing_status") == "filing" and result.get("filing_until", 0) < time.time():
                        result.update(filing_status="filing_unknown", filing_error="interrupted")
                        conn.execute("UPDATE outbound_jobs SET result=?,revision=revision+1 WHERE id=?", (json.dumps(result), identity))

    def tick(self, vault):
        """Drain a bounded durable queue using an already-open service handle.

        Queued work has explicit enqueue/resume authorization; restart and worker
        capacity do not withdraw it. Every worker still revalidates that original
        authority. Held jobs and ambiguous SMTP outcomes are never selected.
        The coordinator repeats this tick after capacity becomes available.
        """
        self.recover(vault)
        rows = vault._get_conn().execute(
            "SELECT id FROM outbound_jobs WHERE status='queued' ORDER BY created_at,id LIMIT 80"
        ).fetchall()
        return sum(bool(self.launch(vault, row[0])) for row in rows)

    def launch(self, vault, identity, *, filing_only=False):
        path = str(Path(vault.vault_path).resolve()).casefold()
        target = (path, identity, filing_only)
        with self._lock:
            if target in self._active:
                return False
            if len(self._active) >= 80:
                # The durable queue is the backlog. Saturation must not require
                # a browser unlock or retain another password/handle in memory.
                return False
            self._active[target] = None
        worker = OgygiaStorage(vault.vault_path)
        handles = []
        token = vault_runtime.request_handles.set(handles)
        try:
            worker.open(vault._password)
            vault_runtime.lease(worker)
        except BaseException:
            with self._lock:
                self._active.pop(target, None)
            vault_runtime.retire(worker)
            vault_runtime.release(handles)
            raise
        finally:
            vault_runtime.request_handles.reset(token)
        try:
            future = self._pool.submit(self._run, worker, identity, target, handles, filing_only)
            with self._lock:
                # The task can complete before submit returns.
                if target in self._active:
                    self._active[target] = future
        except BaseException:
            with self._lock:
                self._active.pop(target, None)
            vault_runtime.retire(worker)
            vault_runtime.release(handles)
            raise
        return True

    def _snapshot(self, vault, identity, worker):
        row = vault._get_conn().execute("SELECT principal,account_id,sender_id,payload,result FROM outbound_jobs WHERE id=? AND lease_owner=?", (identity, worker)).fetchone()
        if not row:
            raise PermissionError("Worker no longer owns this submission.")
        payload = json.loads(row[3])
        authorization = json.loads(row[4]).get("authorization") or payload["initiator"]
        ctx = WorkspaceContext(vault, {row[1]}, authorization, {"send"})
        self.live(ctx, row[1], row[2], expected_address=payload["from_address"])
        vault.relay_live(ctx, payload)
        mime = bytes(vault._get_conn().execute("SELECT mime FROM outbound_jobs WHERE id=? AND lease_owner=?", (identity, worker)).fetchone()[0])
        return ctx, payload, mime

    def _run(self, vault, identity, target, handles, filing_only):
        worker = uuid.uuid4().hex
        try:
            if filing_only:
                self._file(vault, identity)
                return
            if not vault.outbound_claim(identity, worker):
                return
            ctx, payload, mime = self._snapshot(vault, identity, worker)
            settings = self._smtp_settings(vault, payload["account_id"])
            self.live(ctx, payload["account_id"], payload["sender_id"], expected_address=payload["from_address"])
            vault.relay_live(ctx, payload)
            def before_data(accepted, refused):
                try:
                    self.live(ctx, payload["account_id"], payload["sender_id"], expected_address=payload["from_address"])
                    vault.relay_live(ctx, payload)
                    if settings != self._smtp_settings(vault, payload["account_id"]):
                        raise PermissionError("SMTP target or credentials changed.")
                except (PermissionError, ValueError, KeyError):
                    vault.outbound_transition(identity, worker, "cancelled", {"error_code": "authority_or_settings_changed", "retryable": False}, expected=("preparing",))
                    return False
                return vault.outbound_transition(identity, worker, "submitting",
                    {"accepted": accepted, "refused": refused}, expected=("preparing",))
            outcome = self.transport_factory(settings).submit(mime, payload["from_address"], payload["envelope"], before_data)
            if self.after_smtp:
                self.after_smtp(outcome)
            try:
                self.live(ctx, payload["account_id"], payload["sender_id"], expected_address=payload["from_address"])
                vault.relay_live(ctx, payload)
                outcome["authority_changed_during_submit"] = False
            except (PermissionError, ValueError, KeyError):
                outcome["authority_changed_during_submit"] = True
            state = outcome.pop("status")
            if vault.outbound_transition(identity, worker, state, outcome) and state == "accepted":
                self._local_sent(vault, identity, payload, mime)
                self._file(vault, identity)
        except (PermissionError, ValueError, KeyError):
            # A failure during the pre-DATA checks has no delivery side effect.
            vault.outbound_transition(identity, worker, "cancelled", {"error_code": "authority_or_settings_changed", "retryable": False}, expected=("preparing",))
        except Exception:
            # Unexpected storage error after the durable submitting marker is
            # conservative. Never put it back into a retryable queue.
            try:
                if not vault.outbound_transition(identity, worker, "delivery_unknown", {"error_code": "submission_interrupted", "retryable": False}, expected=("submitting",)):
                    vault.outbound_transition(identity, worker, "failed", {"error_code": "worker_failed", "retryable": False}, expected=("preparing",))
            except Exception:
                pass  # Expired durable lease will expose the same uncertainty.
        finally:
            vault_runtime.retire(vault)
            vault_runtime.release(handles)
            with self._lock:
                self._active.pop(target, None)

    def _local_sent(self, vault, identity, payload, mime):
        from .sync import SyncEngine
        parsed = SyncEngine._parse_message(mime, "outbound:" + identity, "Sent", payload["account_id"])
        parsed["email"]["is_read"] = True
        path = str(Path(vault.vault_path).resolve()).casefold()
        # Acceptance and an explicit filing retry can use independent handles.
        # Keep the UID check, insertion and attachments in one shared critical
        # section so an ignored duplicate insert cannot append attachments again.
        with vault_runtime.gate("outbound-local-sent:" + path + ":" + identity):
            vault.store_synced_message(parsed)

    def _file(self, vault, identity):
        owner = uuid.uuid4().hex
        with vault.outbound_transaction() as conn:
            row = conn.execute("SELECT account_id,sender_id,payload,result FROM outbound_jobs WHERE id=? AND status='accepted'", (identity,)).fetchone()
            if not row:
                return
            aid, sender, payload, result = row[0], row[1], json.loads(row[2]), json.loads(row[3])
            if result.get("filing_status") == "filing" and result.get("filing_until", 0) >= time.time():
                return
            ctx = WorkspaceContext(vault, {aid}, result.get("authorization") or payload["initiator"], {"send"})
            try:
                self.live(ctx, aid, sender, expected_address=payload["from_address"])
            except (PermissionError, ValueError, KeyError):
                result.update(filing_status="failed", filing_error="authority_changed")
                conn.execute("UPDATE outbound_jobs SET result=? WHERE id=?", (json.dumps(result), identity))
                return
            previous_filing = result.get("filing_status")
            settings, account = self._filing_target(vault, aid)
            result.update(filing_status="filing", filing_owner=owner, filing_until=time.time() + 180)
            conn.execute("UPDATE outbound_jobs SET result=?,revision=revision+1 WHERE id=?", (json.dumps(result), identity))
            mime = bytes(conn.execute("SELECT mime FROM outbound_jobs WHERE id=?", (identity,)).fetchone()[0])
        self._local_sent(vault, identity, payload, mime)
        if not settings.get("sent_enabled") or previous_filing == "filed":
            with vault.outbound_transaction() as conn:
                current = json.loads(conn.execute("SELECT result FROM outbound_jobs WHERE id=?", (identity,)).fetchone()[0])
                if current.get("filing_owner") == owner:
                    current.update(filing_status="filed" if previous_filing == "filed" else "disabled", filing_until=0)
                    conn.execute("UPDATE outbound_jobs SET result=?,revision=revision+1,updated_at=? WHERE id=?", (json.dumps(current), stamp(), identity))
            return
        def before_append():
            self.live(ctx, aid, sender, expected_address=payload["from_address"])
            if (settings, account) != self._filing_target(vault, aid):
                return False
            current = json.loads(vault._get_conn().execute("SELECT result FROM outbound_jobs WHERE id=?", (identity,)).fetchone()[0])
            return current.get("filing_owner") == owner
        # Recheck before connecting as well as immediately before APPEND.
        try:
            if not before_append():
                outcome = {"status": "failed", "error_code": "filing_aborted"}
            else:
                outcome = self.filing(account, settings, mime, payload["message_id"], before_append)
        except Exception:
            outcome = {"status": "failed", "error_code": "filing_state_failed"}
        with vault.outbound_transaction() as conn:
            current = json.loads(conn.execute("SELECT result FROM outbound_jobs WHERE id=?", (identity,)).fetchone()[0])
            if current.get("filing_owner") != owner:
                return
            current.update(filing_status=outcome["status"], filing_error=outcome.get("error_code"), filing_until=0)
            conn.execute("UPDATE outbound_jobs SET result=?,revision=revision+1,updated_at=? WHERE id=?", (json.dumps(current), stamp(), identity))
            vault._outbound_audit(conn, "owner" if payload["initiator"]["type"] == "owner" else payload["initiator"]["id"], aid, identity, "sent_" + outcome["status"])

    def join(self, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                if not self._active:
                    return
                pending = [f for f in self._active.values() if f]
            for future in pending:
                try:
                    future.result(timeout=max(.01, end - time.monotonic()))
                except BaseException:
                    pass
            time.sleep(.01)
        raise TimeoutError("Outbound worker did not finish in time.")

    def shutdown(self, *, wait=False):
        # Ordinary application exit must allow an in-flight SMTP decision and
        # its durable receipt to finish; it must not manufacture uncertainty.
        self._pool.shutdown(wait=wait)


outbound_service = OutboundService()
