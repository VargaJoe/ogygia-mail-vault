"""Scoped provider administration and durable, explicitly opted-in IMAP writes.

All state lives in SQLCipher. No provider password, bearer, unlock secret or mail
body is persisted in schedule/action metadata. Uncertain MOVE is never replayed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request, Security
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from ogygia.sync import ProviderError, SyncEngine, _mailbox_arg, provider_error, remote_write_enabled
from ogygia.sync_jobs import SyncBusyError, SyncScheduleUnavailable, _path, _stamp, sync_jobs
from ogygia.workspace_api import WorkspaceContext

REMOTE_LIMIT = 100
REMOTE_EXPIRY_SECONDS = 600
_lock = threading.RLock()
_vault_locks: dict[str, threading.RLock] = {}


def vault_lock(vault):
    with _lock:
        return _vault_locks.setdefault(_path(vault), threading.RLock())


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProviderFailure(BaseModel):
    code: str
    message: str
    retryable: bool = False


class ProviderFailureResponse(BaseModel):
    detail: ProviderFailure


class AccountSettings(BaseModel):
    id: int
    name: str
    imap_host: str
    imap_port: int
    imap_user: str
    use_ssl: bool
    enabled: bool
    credential_configured: bool
    oauth_provider: str = ""
    idle_enabled: bool = False
    idle_status: str = "disabled"
    remote_write_enabled: bool = False


class AccountSettingsUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    imap_host: str | None = Field(default=None, min_length=1, max_length=253)
    imap_port: int | None = Field(default=None, ge=1, le=65535)
    imap_user: str | None = Field(default=None, min_length=1, max_length=320)
    imap_pass: SecretStr | None = None
    use_ssl: bool | None = None
    enabled: bool | None = None
    owner_rebind_credentials: bool = False
    idle_enabled: bool | None = None

    @model_validator(mode="after")
    def clean(self):
        for name in ("name", "imap_host", "imap_user"):
            value = getattr(self, name)
            if value is not None and (not value.strip() or any(ord(c) < 32 for c in value)):
                raise ValueError("Account settings must contain nonempty text without control characters.")
        if self.imap_host is not None and any(c in self.imap_host for c in "/\\ @?#"):
            raise ValueError("Use an IMAP hostname, not a URL.")
        return self


class SyncPolicyUpdate(StrictModel):
    max_messages: int | None = Field(default=None, ge=0, le=1000000)
    sync_folders: str | None = Field(default=None, max_length=4096)
    sync_mark_read: bool | None = None
    sync_archive: bool | None = None
    mailbox_roles: dict[str, str] | None = None

    @model_validator(mode="after")
    def clean(self):
        if self.sync_folders is not None and any(ord(c) < 32 for c in self.sync_folders):
            raise ValueError("Mailbox names must not contain control characters.")
        return self


class SyncPolicy(BaseModel):
    account_id: int
    max_messages: int
    sync_folders: str
    sync_mark_read: bool
    sync_archive: bool
    mailbox_roles: dict[str, Any]
    remote_write_enabled: bool


class RemoteOptIn(StrictModel):
    enabled: bool


class ConnectionResult(BaseModel):
    status: Literal["ok"] = "ok"
    account_id: int
    folders: list[str] = Field(default_factory=list)


class RemoteFolders(BaseModel):
    folders: list[str]


class ScheduleRequest(StrictModel):
    enabled: bool = False
    interval_seconds: int = Field(default=300, ge=30, le=86400)
    account_ids: list[int] = Field(min_length=1, max_length=1000)
    folders: list[str] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def clean(self):
        if any(value < 0 for value in self.account_ids):
            raise ValueError("Account IDs must be nonnegative.")
        if self.folders is not None and (not self.folders or any(
                not value.strip() or len(value) > 1024 or any(ord(c) < 32 for c in value) for value in self.folders)):
            raise ValueError("Select valid, nonempty mailbox names.")
        return self


class Schedule(BaseModel):
    id: str
    enabled: bool
    interval_seconds: int
    account_ids: list[int]
    folders: list[str] | None = None
    issuer: dict[str, str]
    next_run_at: str | None = None
    last_run_at: str | None = None
    last_job_id: str | None = None
    paused: bool = True
    pause_reason: str | None = None


class Schedules(BaseModel):
    schedules: list[Schedule]


class RemotePreviewRequest(StrictModel):
    message_ids: list[int] = Field(min_length=1, max_length=REMOTE_LIMIT)
    operation: Literal["seen", "flagged", "move", "delete"]
    value: bool | None = None
    destination: str | None = Field(default=None, max_length=1024)

    @model_validator(mode="after")
    def clean(self):
        if any(value <= 0 for value in self.message_ids):
            raise ValueError("Select existing message IDs.")
        if self.operation in {"seen", "flagged"}:
            if self.value is None or self.destination is not None:
                raise ValueError("Flag operations require value and do not accept destination.")
        elif self.value is not None:
            raise ValueError("Move/delete do not accept flag values.")
        if self.operation == "move":
            if not self.destination or not self.destination.strip() or any(ord(c) < 32 for c in self.destination):
                raise ValueError("Select a valid destination mailbox.")
        elif self.destination is not None:
            raise ValueError("Only move accepts destination.")
        return self


class RemoteApplyRequest(StrictModel):
    preview_id: str = Field(min_length=32, max_length=32)


class RemoteItem(BaseModel):
    message_id: int
    account_id: int
    mailbox: str
    uidvalidity: int
    uid: str
    outcome: Literal["pending", "inflight", "applied", "failed", "unknown"]
    attempts: int = 0
    error: ProviderFailure | None = None
    phase: str | None = None


class RemoteAction(BaseModel):
    id: str
    operation: Literal["seen", "flagged", "move", "delete"]
    value: bool | None = None
    destination: str | None = None
    status: Literal["preview", "applying", "applied", "partial", "failed", "unknown"]
    created_at: str
    expires_at: str
    items: list[RemoteItem]
    limits: dict[str, int]


class RemoteActions(BaseModel):
    actions: list[RemoteAction]


class Status(BaseModel):
    status: Literal["ok"] = "ok"


def fail(code: str, message: str, status: int = 400, retryable: bool = False):
    raise HTTPException(status, {"code": code, "message": message, "retryable": retryable})


@contextmanager
def mutation_guard(vault):
    try:
        with sync_jobs.provider_maintenance(vault):
            yield
    except SyncBusyError:
        fail("sync_active", "Finish or stop the active sync before changing provider state.", 409)


def principal(ctx: WorkspaceContext) -> str:
    source = ctx.initiator
    if source.get("type") == "owner":
        # Unlock sessions authenticate the same owner of this encrypted vault.
        # Unknown outcomes must remain recoverable after lock/restart/login.
        return "owner"
    identity = str(source.get("id", ""))
    if source.get("type") != "agent":
        identity = hashlib.sha256(identity.encode()).hexdigest()
    return str(source.get("type", "owner")) + ":" + identity


def account(ctx: WorkspaceContext, account_id: int) -> dict:
    ctx.validate_accounts({"account_id": account_id})
    value = ctx.vault.get_account(account_id)
    if value is None:
        fail("account_not_found", "Account not found.", 404)
    if value.get("source_kind") == "smtp_capture":
        fail("capture_source", "Capture mailboxes have no IMAP provider. Use capture mailbox settings.", 409)
    return value


def settings(ctx: WorkspaceContext, account_id: int) -> dict:
    value = account(ctx, account_id)
    return {**{name: value[name] for name in ("id", "name", "imap_host", "imap_port", "imap_user", "use_ssl", "enabled")},
            "credential_configured": bool(value.get("imap_pass") or value.get("oauth_provider")),
            "oauth_provider": value.get("oauth_provider", ""),
            "idle_enabled": bool(value.get("idle_enabled")),
            "idle_status": (sync_jobs.idle_status(ctx.vault).get(str(account_id), "paused")
                            if value.get("idle_enabled") else "disabled"),
            "remote_write_enabled": remote_write_enabled(ctx.vault, account_id)}


def update_settings(ctx: WorkspaceContext, account_id: int, req: AccountSettingsUpdate) -> dict:
    current = account(ctx, account_id)
    if req.idle_enabled is not None and ctx.initiator.get("type") != "owner":
        fail("owner_required", "Only the owner can change IDLE monitoring.", 403)
    if req.owner_rebind_credentials and ctx.initiator.get("type") != "owner":
        fail("owner_required", "Only the owner can rebind existing credentials.", 403)
    data = req.model_dump(exclude_none=True, exclude={"owner_rebind_credentials"})
    if req.imap_pass is not None:
        password = req.imap_pass.get_secret_value().rstrip("\r\n")
        if not password or len(password) > 4096:
            fail("invalid_credentials", "Replacement credentials must be nonempty and at most 4096 characters.")
        data["imap_pass"] = password
    changed = any(name in data and data[name] != current[name]
                  for name in ("imap_host", "imap_port", "imap_user", "use_ssl"))
    if current.get("oauth_provider") and (changed or req.imap_pass is not None):
        fail("oauth_connected", "Disconnect OAuth before changing the provider or password.", 409)
    if changed and not data.get("imap_pass") and not req.owner_rebind_credentials:
        fail("fresh_credentials_required", "Provider changes require replacement credentials or explicit owner rebinding.", 409)
    ctx.vault.update_account(account_id, data)
    ctx.vault.append_event("account_configuration_updated", account_id=account_id,
                           payload={"credentials_replaced": bool(data.get("imap_pass")), "provider_changed": changed})
    return settings(ctx, account_id)


def policy(ctx: WorkspaceContext, account_id: int) -> dict:
    value = account(ctx, account_id)
    return {"account_id": account_id,
            **{name: value.get(name) for name in ("max_messages", "sync_folders", "sync_mark_read", "sync_archive", "mailbox_roles")},
            "remote_write_enabled": remote_write_enabled(ctx.vault, account_id)}


def _schedule_table(vault):
    conn = vault._get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS delegated_sync_schedules (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    return conn


def _schedules(vault) -> list[dict]:
    return [json.loads(row[0]) for row in _schedule_table(vault).execute("SELECT payload FROM delegated_sync_schedules")]


def _save_schedule(vault, value):
    conn = _schedule_table(vault)
    conn.execute("INSERT OR REPLACE INTO delegated_sync_schedules VALUES (?,?)", (value["id"], json.dumps(value)))
    conn.commit()


def _schedule_scope(ctx, value):
    if ctx.allowed_account_ids is not None and not set(value["account_ids"]).issubset(ctx.allowed_account_ids):
        fail("schedule_not_found", "Schedule not found in this scope.", 404)


def _schedule_status(service, vault, value):
    value = copy.deepcopy(value)
    accessible = bool(service.service_snapshots(vault))
    reason = None if value["enabled"] and accessible else "disabled" if not value["enabled"] else "service_unavailable"
    if value["issuer"].get("type") == "agent" and value["enabled"]:
        try:
            live = service.principal_validator(vault, value["issuer"]) if service.principal_validator else None
        except Exception:
            live = None
        if not live or not {"manage_sync", "sync"}.issubset(set(live.get("permissions", []))):
            reason = "issuer_invalid"
        elif live.get("account_ids") is not None and not set(value["account_ids"]).issubset(set(live["account_ids"])):
            reason = "issuer_scope_changed"
    existing = {row["id"] for row in vault.list_accounts() if row.get("enabled")}
    if value["enabled"] and not set(value["account_ids"]).issubset(existing):
        reason = "account_unavailable"
    value.update(paused=reason is not None, pause_reason=reason)
    return value


def delegated_schedule_tick(service, vault, now: float) -> list[dict]:
    started = []
    for value in _schedules(vault):
        status = _schedule_status(service, vault, value)
        if status["paused"] or value.get("next_run_at") and datetime.fromisoformat(value["next_run_at"]).timestamp() > now:
            continue
        issuer = value["issuer"]
        live = service.principal_validator(vault, issuer) if issuer.get("type") == "agent" else {"permissions": {"remote_write"}}
        if issuer.get("type") == "agent" and (not live or not {"manage_sync", "sync"}.issubset(set(live.get("permissions", []))) or
                live.get("account_ids") is not None and not set(value["account_ids"]).issubset(set(live["account_ids"]))):
            continue
        services = service.service_snapshots(vault)
        if not services:
            continue
        try:
            job = service.start(vault, issuer, account_ids=set(value["account_ids"]), folders=value["folders"],
                                allow_remote_write="remote_write" in set(live.get("permissions", [])), schedule_service=services[0],
                                schedule_check=lambda: value in _schedules(vault))
        except (SyncBusyError, SyncScheduleUnavailable):
            break
        value.update(last_run_at=_stamp(now), next_run_at=_stamp(now + value["interval_seconds"]), last_job_id=job["id"])
        _save_schedule(vault, value)
        started.append(job)
    return started


class RemoteActionService:
    def __init__(self, engine_factory: Callable = SyncEngine):
        self.engine_factory = engine_factory

    @staticmethod
    def _conn(vault):
        conn = vault._get_conn()
        conn.execute("CREATE TABLE IF NOT EXISTS remote_actions (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS remote_move_claims (account_id INTEGER NOT NULL, mailbox TEXT NOT NULL, uidvalidity INTEGER NOT NULL, uid TEXT NOT NULL, action_id TEXT NOT NULL, PRIMARY KEY(account_id,mailbox,uidvalidity,uid))")
        return conn

    def _move_claim(self, ctx, item):
        return self._conn(ctx.vault).execute("SELECT action_id FROM remote_move_claims WHERE account_id=? AND mailbox=? AND uidvalidity=? AND uid=?",
                                           tuple(item[name] for name in ("account_id", "mailbox", "uidvalidity", "uid"))).fetchone()

    def _claim_move(self, ctx, item, action_id):
        previous = self._move_claim(ctx, item)
        if previous and previous[0] != action_id:
            fail("provider_outcome_unresolved", "The source has an unresolved MOVE outcome. Reconcile the previous action before another provider mutation.", 409)
        self._conn(ctx.vault).execute("INSERT OR IGNORE INTO remote_move_claims VALUES (?,?,?,?,?)",
                                     (*tuple(item[name] for name in ("account_id", "mailbox", "uidvalidity", "uid")), action_id))

    def _release_move(self, ctx, item, action_id):
        self._conn(ctx.vault).execute("DELETE FROM remote_move_claims WHERE account_id=? AND mailbox=? AND uidvalidity=? AND uid=? AND action_id=?",
                                     (*tuple(item[name] for name in ("account_id", "mailbox", "uidvalidity", "uid")), action_id))

    def _save(self, vault, value):
        conn = self._conn(vault)
        conn.execute("INSERT OR REPLACE INTO remote_actions VALUES (?,?)", (value["id"], json.dumps(value)))
        conn.commit()

    def get(self, ctx, action_id: str) -> dict:
        with vault_lock(ctx.vault):
            return self._get(ctx, action_id)

    def list(self, ctx, limit=50) -> list[dict]:
        with vault_lock(ctx.vault):
            rows = self._conn(ctx.vault).execute("SELECT id,payload FROM remote_actions WHERE json_extract(payload,'$.principal')=? ORDER BY json_extract(payload,'$.created_at') DESC", (principal(ctx),))
            result = []
            for action_id, payload in rows:
                value = json.loads(payload)
                if ctx.allowed_account_ids is None or {item["account_id"] for item in value["items"]}.issubset(ctx.allowed_account_ids):
                    result.append(self._get(ctx, action_id))
                    if len(result) >= limit:
                        break
            return result

    def _get(self, ctx, action_id: str) -> dict:
        row = self._conn(ctx.vault).execute("SELECT payload FROM remote_actions WHERE id=?", (action_id,)).fetchone()
        if not row:
            fail("remote_action_not_found", "Remote action not found.", 404)
        value = json.loads(row[0])
        if value["principal"] != principal(ctx) or (ctx.allowed_account_ids is not None and not
                {item["account_id"] for item in value["items"]}.issubset(ctx.allowed_account_ids)):
            fail("remote_action_not_found", "Remote action not found in this scope.", 404)
        for item in value["items"]:
            if item["outcome"] == "inflight":
                item.update(outcome="unknown", error=ProviderError("provider_outcome_unknown", "The previous provider outcome needs reconciliation.").as_dict())
        if value["status"] == "applying":
            self._summarize(value)
            self._save(ctx.vault, value)
        return value

    @staticmethod
    def _source(ctx, message_id: int) -> dict:
        # Scope is part of SQL before any source identity is loaded; no body fetch.
        args: list[Any] = [message_id]
        scope = ""
        if ctx.allowed_account_ids is not None:
            if not ctx.allowed_account_ids:
                fail("message_not_found", "Message not found in this scope.", 404)
            scope = " AND account_id IN (" + ",".join("?" for _ in ctx.allowed_account_ids) + ")"
            args.extend(sorted(ctx.allowed_account_ids))
        row = ctx.vault._get_conn().execute("SELECT id,account_id,uid FROM emails WHERE id=?" + scope, args).fetchone()
        if not row:
            fail("message_not_found", "Message not found in this scope.", 404)
        key = str(row[2] or "")
        try:
            if key.startswith("imap:"):
                mailbox, validity, uid = json.loads(key[5:])
            else:
                mailbox, uid = key.rsplit("/", 1)
                identity = ctx.vault._get_conn().execute(
                    "SELECT legacy_uidvalidity FROM mailbox_identities WHERE account_id=? AND mailbox=?", (row[1], mailbox)).fetchone()
                if not identity:
                    raise ValueError()
                validity = int(identity[0])
            if not isinstance(mailbox, str) or not mailbox or any(ord(c) < 32 for c in mailbox) or not re.fullmatch(r"[0-9]+", str(uid)) or not 0 < int(uid) <= 0xFFFFFFFF or not 0 < int(validity) <= 0xFFFFFFFF:
                raise ValueError()
        except (ValueError, TypeError):
            fail("source_identity_unavailable", "This message has no verified imported provider identity.", 409)
        return {"message_id": int(row[0]), "account_id": int(row[1]), "mailbox": mailbox,
                "uidvalidity": int(validity), "uid": str(uid), "outcome": "pending", "attempts": 0}

    @staticmethod
    def _opt_in(ctx, item):
        current = account(ctx, item["account_id"])
        binding = hashlib.sha256(json.dumps([current[name] for name in ("imap_host", "imap_port", "imap_user", "use_ssl")], ensure_ascii=True).encode()).hexdigest()
        if item.get("provider_binding") is not None and item["provider_binding"] != binding:
            fail("provider_configuration_changed", "Provider configuration changed; create a fresh remote preview.", 409)
        if not remote_write_enabled(ctx.vault, item["account_id"]):
            fail("remote_write_opt_in_required", "The owner must enable remote writes for this account.", 403)
        if not current.get("enabled"):
            fail("account_unavailable", "The selected provider account is disabled.", 409)
        return current

    def _open(self, ctx, item, readonly: bool):
        current = self._opt_in(ctx, item)
        engine = self.engine_factory(ctx.vault)
        try:
            engine._connect(current)
            status, _ = engine._imap.select(_mailbox_arg(item["mailbox"]), readonly=readonly)
            if status != "OK":
                raise ProviderError("provider_folder", "The source provider mailbox is unavailable.")
            if engine._selected_uidvalidity() != item["uidvalidity"]:
                raise ProviderError("provider_identity", "The source mailbox identity changed; create a fresh preview.")
            return engine
        except Exception:
            engine._disconnect()
            raise

    @staticmethod
    def _presence(engine, item):
        status, data = engine._imap.uid("FETCH", item["uid"], "(UID FLAGS)")
        if status != "OK":
            raise ProviderError("provider_rejected", "The provider rejected source identity verification.")
        headers = [part[0] if isinstance(part, tuple) else part for part in data or []]
        matching = [part for part in headers if isinstance(part, bytes) and re.search(rb"\bUID\s+" + item["uid"].encode() + rb"\b", part, re.I)]
        present = bool(matching)
        if present and not any(re.search(rb"\bFLAGS\s*\(", part, re.I) for part in matching):
            raise ProviderError("provider_identity", "The provider source flags could not be verified.")
        return present, SyncEngine._message_flags(data or [])

    @staticmethod
    def _support(engine, operation):
        caps = {str(value.decode() if isinstance(value, bytes) else value).upper() for value in getattr(engine._imap, "capabilities", ())}
        if operation == "move" and "MOVE" not in caps:
            raise ProviderError("provider_safe_move_unsupported", "This provider must advertise UID MOVE for explicit moves.")
        if operation == "delete" and "UIDPLUS" not in caps:
            raise ProviderError("provider_targeted_delete_unsupported", "This provider must advertise UIDPLUS for targeted deletion.")

    def preview(self, ctx, req: RemotePreviewRequest):
        with vault_lock(ctx.vault):
            items = [self._source(ctx, mid) for mid in dict.fromkeys(req.message_ids)]
            for item in items:
                if self._move_claim(ctx, item):
                    fail("provider_outcome_unresolved", "The source has an unresolved MOVE outcome. Reconcile the previous action before another provider mutation.", 409)
                engine = None
                try:
                    current = self._opt_in(ctx, item)
                    item["provider_binding"] = hashlib.sha256(json.dumps([current[name] for name in ("imap_host", "imap_port", "imap_user", "use_ssl")], ensure_ascii=True).encode()).hexdigest()
                    engine = self._open(ctx, item, True)
                    self._support(engine, req.operation)
                    present, _ = self._presence(engine, item)
                    if not present:
                        raise ProviderError("provider_source_missing", "The imported source UID is no longer present.")
                    if req.operation == "move" and req.destination == item["mailbox"]:
                        fail("same_mailbox", "Move destination must differ from source.")
                    if req.operation == "move" and req.destination not in {row["name"] for row in engine._discover_mailbox_roles(item["account_id"], strict=True)}:
                        raise ProviderError("provider_folder", "The destination provider mailbox is unavailable.")
                except ProviderError as exc:
                    fail(exc.code, str(exc), 409 if exc.code in {"provider_identity", "provider_source_missing"} else 502, exc.retryable)
                except HTTPException:
                    raise
                except Exception as exc:
                    error = provider_error(exc)
                    fail(error.code, str(error), 502, error.retryable)
                finally:
                    if engine:
                        engine._disconnect()
            value = {"id": uuid.uuid4().hex, "principal": principal(ctx), "operation": req.operation,
                     "value": req.value, "destination": req.destination, "status": "preview",
                     "created_at": _stamp(), "expires_at": _stamp(time.time() + REMOTE_EXPIRY_SECONDS),
                     "items": items, "limits": {"max_items": REMOTE_LIMIT, "max_attempts": 3, "preview_ttl_seconds": REMOTE_EXPIRY_SECONDS}}
            self._save(ctx.vault, value)
            return value

    @staticmethod
    def _summarize(value):
        outcomes = [item["outcome"] for item in value["items"]]
        value["status"] = "applied" if all(item == "applied" for item in outcomes) else "unknown" if "unknown" in outcomes else "partial" if "applied" in outcomes else "failed"

    def reconcile(self, ctx, action_id):
        with vault_lock(ctx.vault), mutation_guard(ctx.vault):
            value = self.get(ctx, action_id)
            for item in value["items"]:
                if item["outcome"] != "unknown":
                    continue
                engine = None
                try:
                    engine = self._open(ctx, item, True)
                    present, flags = self._presence(engine, item)
                    operation = value["operation"]
                    if operation == "move":
                        # Absence proves no safe destination identity. Presence cannot
                        # exclude a late completion on the disconnected connection.
                        item["error"] = ProviderError("provider_outcome_unknown", "An uncertain MOVE cannot be replayed. Verify the destination with the provider.").as_dict()
                    elif operation == "delete" and not present:
                        item.update(outcome="applied", error=None)
                    elif operation in {"seen", "flagged"} and present:
                        desired = "\\seen" if operation == "seen" else "\\flagged"
                        item.update(outcome="applied" if (desired in flags) == value["value"] else "failed", error=None)
                    elif operation == "delete" and present:
                        # Setting Deleted and UID EXPUNGE on this same UID is idempotent.
                        item.update(outcome="failed", error=None)
                    else:
                        item["error"] = ProviderError("provider_outcome_unknown", "Source UID is unavailable; the outcome cannot be confirmed.").as_dict()
                except HTTPException:
                    raise
                except Exception as exc:
                    item["error"] = provider_error(exc).as_dict()
                finally:
                    if engine:
                        engine._disconnect()
                self._save(ctx.vault, value)
            if value["status"] != "preview":
                self._summarize(value)
            self._save(ctx.vault, value)
            return value

    def apply(self, ctx, action_id, *, retry=False):
        with vault_lock(ctx.vault), mutation_guard(ctx.vault):
            value = self.get(ctx, action_id)
            if value["status"] != "applied" and datetime.fromisoformat(value["expires_at"]).timestamp() <= time.time():
                fail("preview_expired", "Remote preview expired; create a new preview.", 409)
            for item in value["items"]:
                self._opt_in(ctx, item)
            if value["status"] != "preview" and not retry:
                return value  # Applying a consumed preview is always idempotent.
            if retry:
                value = self.reconcile(ctx, action_id)
            value["status"] = "applying"
            self._save(ctx.vault, value)
            for item in value["items"]:
                if item["outcome"] in {"applied", "unknown"} or item["attempts"] >= 3:
                    continue
                # Recheck the immutable local source binding before opening IMAP.
                try:
                    fresh = self._source(ctx, item["message_id"])
                except HTTPException:
                    item.update(outcome="failed", error=ProviderError("source_identity_unavailable", "The local source binding is no longer available.").as_dict())
                    self._save(ctx.vault, value)
                    continue
                if any(fresh[name] != item[name] for name in ("account_id", "mailbox", "uidvalidity", "uid")):
                    item.update(outcome="failed", error=ProviderError("provider_identity", "The local source identity changed; create a new preview.").as_dict())
                    continue
                engine = None
                sent = False
                try:
                    engine = self._open(ctx, item, False)
                    self._support(engine, value["operation"])
                    present, _ = self._presence(engine, item)
                    if not present:
                        raise ProviderError("provider_source_missing", "The imported source UID is no longer present.")
                    previous = self._move_claim(ctx, item)
                    if previous and previous[0] != action_id:
                        raise ProviderError("provider_outcome_unresolved", "The source has an unresolved MOVE outcome; no further provider mutation was sent.")
                    item.update(outcome="inflight", attempts=item["attempts"] + 1, error=None, phase="sending")
                    if value["operation"] == "move":
                        self._claim_move(ctx, item, action_id)
                    self._save(ctx.vault, value)  # Durable before the first mutation.
                    operation, uid = value["operation"], item["uid"]
                    sent = True
                    if operation in {"seen", "flagged"}:
                        flag = "(\\Seen)" if operation == "seen" else "(\\Flagged)"
                        status, _ = engine._imap.uid("STORE", uid, "+FLAGS.SILENT" if value["value"] else "-FLAGS.SILENT", flag)
                    elif operation == "move":
                        status, _ = engine._imap.uid("MOVE", uid, _mailbox_arg(value["destination"]))
                    else:
                        status, _ = engine._imap.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                        if status == "OK":
                            item["phase"] = "delete_marked"
                            self._save(ctx.vault, value)
                            engine._verify_source_identity(item["mailbox"], item["uidvalidity"])
                            status, _ = engine._imap.uid("EXPUNGE", uid)
                    if status != "OK":
                        raise ProviderError("provider_rejected", "The provider rejected the remote mutation.")
                    item.update(outcome="applied", error=None, phase="acknowledged")
                    if operation == "move":
                        self._release_move(ctx, item, action_id)
                    self._save(ctx.vault, value)
                    try:
                        ctx.vault.append_event("remote_action_applied", account_id=item["account_id"], email_id=item["message_id"],
                                               payload={"action_id": value["id"], "operation": operation})
                    except Exception:
                        # An audit failure cannot erase an acknowledged provider result.
                        item["audit_warning"] = "The provider outcome was saved; its audit event could not be appended."
                except HTTPException:
                    raise
                except Exception as exc:
                    error = provider_error(exc)
                    # A lost response after sending may already have changed IMAP.
                    uncertain = sent and (value["operation"] == "move" or error.code != "provider_rejected")
                    item.update(outcome="unknown" if uncertain else "failed", error=error.as_dict())
                finally:
                    if engine:
                        engine._disconnect()
                self._save(ctx.vault, value)
            self._summarize(value)
            self._save(ctx.vault, value)
            return value


remote_actions = RemoteActionService()


def install_routes(app: FastAPI, context: Callable[[Request, str], WorkspaceContext],
                   principal_validator: Callable | None = None) -> None:
    if principal_validator is not None:
        sync_jobs.principal_validator = principal_validator
    for prefix in ("/api", "/agent"):
        router = APIRouter(prefix=prefix, tags=["Provider administration"], route_class=app.router.route_class,
                           responses={status: {"model": ProviderFailureResponse} for status in (400, 403, 404, 409, 502)})
        if prefix == "/agent":
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        @router.get("/accounts/{account_id}/remote-folders", response_model=RemoteFolders)
        def remote_folders(account_id: int, request: Request):
            ctx = context(request, "sync")
            account(ctx, account_id)
            try:
                return {"folders": SyncEngine(ctx.vault).list_remote_folders(account_id)}
            except Exception as exc:
                error = provider_error(exc)
                fail(error.code, str(error), 502, error.retryable)

        @router.get("/accounts/{account_id}/settings", response_model=AccountSettings)
        def get_settings(account_id: int, request: Request):
            return settings(context(request, "manage_accounts"), account_id)

        @router.put("/accounts/{account_id}/settings", response_model=AccountSettings)
        def put_settings(account_id: int, req: AccountSettingsUpdate, request: Request):
            ctx = context(request, "manage_accounts")
            with vault_lock(ctx.vault), mutation_guard(ctx.vault):
                return update_settings(ctx, account_id, req)

        @router.post("/accounts/{account_id}/test-connection", response_model=ConnectionResult)
        def test_connection(account_id: int, request: Request):
            ctx = context(request, "manage_accounts")
            account(ctx, account_id)
            try:
                return {"status": "ok", "account_id": account_id, "folders": SyncEngine(ctx.vault).list_remote_folders(account_id)}
            except Exception as exc:
                error = provider_error(exc)
                fail(error.code, str(error), 502, error.retryable)

        @router.get("/accounts/{account_id}/sync-policy", response_model=SyncPolicy)
        def get_policy(account_id: int, request: Request):
            return policy(context(request, "manage_sync"), account_id)

        @router.put("/accounts/{account_id}/sync-policy", response_model=SyncPolicy)
        def put_policy(account_id: int, req: SyncPolicyUpdate, request: Request):
            ctx = context(request, "manage_sync")
            account(ctx, account_id)
            if ctx.initiator.get("type") != "owner" and (req.sync_mark_read is not None or req.sync_archive is not None):
                fail("owner_required", "Only the owner can change post-import provider mutation opt-ins.", 403)
            with vault_lock(ctx.vault), mutation_guard(ctx.vault):
                try:
                    ctx.vault.update_account(account_id, req.model_dump(exclude_none=True))
                except ValueError:
                    fail("invalid_sync_policy", "The sync policy contains an invalid mailbox role.")
                ctx.vault.append_event("sync_policy_updated", account_id=account_id, payload={})
                return policy(ctx, account_id)

        @router.put("/accounts/{account_id}/remote-write", response_model=RemoteOptIn)
        def opt_in(account_id: int, req: RemoteOptIn, request: Request):
            ctx = context(request, "remote_write")
            if ctx.initiator.get("type") != "owner":
                fail("owner_required", "Only the owner can enable provider writes.", 403)
            account(ctx, account_id)
            with vault_lock(ctx.vault), mutation_guard(ctx.vault):
                remote_write_enabled(ctx.vault, account_id)
                conn = ctx.vault._get_conn()
                conn.execute("INSERT OR REPLACE INTO account_remote_policy VALUES (?,?)", (account_id, int(req.enabled)))
                conn.commit()
                ctx.vault.append_event("remote_write_opt_in", account_id=account_id, payload={"enabled": req.enabled})
            return {"enabled": req.enabled}

        @router.get("/sync/schedules", response_model=Schedules)
        def list_schedules(request: Request):
            ctx = context(request, "manage_sync")
            with sync_jobs._lock:
                values = [value for value in _schedules(ctx.vault) if ctx.allowed_account_ids is None or set(value["account_ids"]).issubset(ctx.allowed_account_ids)]
                return {"schedules": [_schedule_status(sync_jobs, ctx.vault, value) for value in values]}

        @router.post("/sync/schedules", response_model=Schedule)
        @router.put("/sync/schedules/{schedule_id}", response_model=Schedule)
        def put_schedule(req: ScheduleRequest, request: Request, schedule_id: str | None = None):
            ctx = context(request, "manage_sync")
            ctx.validate_accounts({"account_ids": req.account_ids})
            for account_id in req.account_ids:
                account(ctx, account_id)
            if req.enabled and "sync" not in ctx.permissions:
                fail("sync_required", "Enabling a schedule also requires sync.", 403)
            with sync_jobs._lock:
                current = next((value for value in _schedules(ctx.vault) if value["id"] == schedule_id), None)
                if schedule_id and current is None:
                    fail("schedule_not_found", "Schedule not found.", 404)
                if current:
                    _schedule_scope(ctx, current)
                source = ctx.initiator
                issuer = {"type": source.get("type", "owner"), "id": str(source["id"]) if source.get("type") == "agent" else "owner"}
                value = {**(current or {}), **req.model_dump(), "id": schedule_id or uuid.uuid4().hex,
                         "account_ids": sorted(set(req.account_ids)), "issuer": issuer,
                         "next_run_at": _stamp(time.time() + req.interval_seconds) if req.enabled else None,
                         "last_run_at": current.get("last_run_at") if current else None,
                         "last_job_id": current.get("last_job_id") if current else None}
                _save_schedule(ctx.vault, value)
                for aid in value["account_ids"]:
                    ctx.vault.append_event("sync_schedule_updated", account_id=aid, payload={"schedule_id": value["id"], "enabled": req.enabled})
                return _schedule_status(sync_jobs, ctx.vault, value)

        @router.get("/sync/schedules/{schedule_id}", response_model=Schedule)
        def get_schedule(schedule_id: str, request: Request):
            ctx = context(request, "manage_sync")
            value = next((value for value in _schedules(ctx.vault) if value["id"] == schedule_id), None)
            if value is None:
                fail("schedule_not_found", "Schedule not found.", 404)
            _schedule_scope(ctx, value)
            return _schedule_status(sync_jobs, ctx.vault, value)

        @router.delete("/sync/schedules/{schedule_id}", response_model=Status)
        def delete_schedule(schedule_id: str, request: Request):
            ctx = context(request, "manage_sync")
            with sync_jobs._lock:
                value = next((value for value in _schedules(ctx.vault) if value["id"] == schedule_id), None)
                if value is None:
                    fail("schedule_not_found", "Schedule not found.", 404)
                _schedule_scope(ctx, value)
                conn = _schedule_table(ctx.vault)
                conn.execute("DELETE FROM delegated_sync_schedules WHERE id=?", (schedule_id,))
                conn.commit()
            return {"status": "ok"}

        @router.post("/remote-actions/preview", response_model=RemoteAction)
        def preview_remote(req: RemotePreviewRequest, request: Request):
            ctx = context(request, "remote_write")
            return remote_actions.preview(ctx, req)

        @router.get("/remote-actions", response_model=RemoteActions)
        def list_remote(request: Request):
            return {"actions": remote_actions.list(context(request, "remote_write"))}

        @router.post("/remote-actions/apply", response_model=RemoteAction)
        def apply_remote(req: RemoteApplyRequest, request: Request):
            return remote_actions.apply(context(request, "remote_write"), req.preview_id)

        @router.get("/remote-actions/{action_id}", response_model=RemoteAction)
        def get_remote(action_id: str, request: Request):
            return remote_actions.get(context(request, "remote_write"), action_id)

        @router.post("/remote-actions/{action_id}/reconcile", response_model=RemoteAction)
        def reconcile_remote(action_id: str, request: Request):
            return remote_actions.reconcile(context(request, "remote_write"), action_id)

        @router.post("/remote-actions/{action_id}/retry", response_model=RemoteAction)
        def retry_remote(action_id: str, request: Request):
            return remote_actions.apply(context(request, "remote_write"), action_id, retry=True)

        app.include_router(router)
