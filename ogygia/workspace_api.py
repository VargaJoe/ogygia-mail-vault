"""Typed owner and private-key API for the encrypted mail workspace.

Both route families use the same policy and storage operations. Authorization
is supplied by server.py, so a private key never depends on an owner session.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Security
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator


class QueryFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int | None = Field(default=None, ge=0)
    account_ids: list[int] | None = None
    folder: str | None = None
    folders: list[str] | None = None
    all_folders: bool = False
    include_deleted: bool = False
    search: str | None = None
    search_account: str | None = None
    search_date: str | None = None
    is_read: bool | None = None
    is_flagged: bool | None = None
    date_from: str | None = None
    date_to: str | None = None
    sender: str | None = None
    recipient: str | None = None
    subject: str | None = None
    body: str | None = None
    label: str | None = None
    labels: list[str] | None = None
    has_attachment: bool | None = None
    sort: Literal["date_desc", "date_asc"] = "date_desc"

    @model_validator(mode="after")
    def validate_filters(self):
        if self.account_ids is not None and any(value < 0 for value in self.account_ids):
            raise ValueError("Account IDs must be non-negative.")
        for value in (self.date_from, self.date_to):
            if value is not None:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be later than date_to.")
        return self


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filters: QueryFilters = Field(default_factory=QueryFilters)
    limit: int = Field(default=100, ge=1, le=1000)
    cursor: str | None = None
    offset: int = Field(default=0, ge=0)


class MessageSummary(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int
    account_id: int = 0
    folder: str = "INBOX"
    subject: str | None = None
    sender: str | None = None
    recipients: str | None = None
    cc: str | None = None
    date: str | None = None
    account_name: str | None = None
    uid: str | None = None
    message_id: str | None = None
    has_attachments: bool | int = False
    received_date: str | None = None
    is_read: bool | int = False
    is_flagged: bool | int = False
    labels: str | list[str] | None = None
    is_deleted: bool | int = False
    in_reply_to: str | None = None
    references_: str | None = None
    workspace_revision: int = 0


class QueryResponse(BaseModel):
    items: list[MessageSummary]
    count: int
    next_cursor: str | None = None


class AttachmentMetadata(BaseModel):
    id: int
    email_id: int
    filename: str | None = None
    content_type: str | None = None
    content_id: str | None = None
    size: int = 0


class MessageDetail(MessageSummary):
    body: str | None = None
    html_body: str | None = None
    attachments: list[AttachmentMetadata] = Field(default_factory=list)
    capture_envelope: dict[str, Any] | None = None


class MessageContent(BaseModel):
    html_content: str | None = None
    plain_text_content: str | None = None


class AttachmentsResponse(BaseModel):
    attachments: list[AttachmentMetadata]


class ThreadResponse(BaseModel):
    thread: list[MessageSummary]
    count: int


class CountResponse(BaseModel):
    count: int


class TotalResponse(BaseModel):
    total: int


class AccountPublic(BaseModel):
    id: int
    name: str
    source_kind: str = "imap"
    imap_host: str
    imap_port: int
    imap_user: str
    use_ssl: int | bool
    sync_mark_read: int | bool
    sync_archive: int | bool
    max_messages: int
    enabled: int | bool
    sync_folders: str
    sort_order: int = 0
    mailbox_roles: dict[str, str] = Field(default_factory=dict)
    created_at: str


class AccountsResponse(BaseModel):
    accounts: list[AccountPublic]


class FolderPublic(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    account_id: int | None = None
    message_count: int = 0
    unread_count: int = 0
    last_sync: str | None = None


class FoldersResponse(BaseModel):
    folders: list[FolderPublic]


class LabelsResponse(BaseModel):
    labels: list[str]


class FilterPublic(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int
    account_id: int
    name: str
    criteria: str
    action: str
    action_value: str | None = None
    enabled: bool | int


class FiltersResponse(BaseModel):
    filters: list[FilterPublic]


class FilterCreatedResponse(BaseModel):
    id: int


class ActionResponse(BaseModel):
    status: str


class LabelsChangedResponse(BaseModel):
    status: str
    labels: str


class SavedViewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    filters: QueryFilters = Field(default_factory=QueryFilters)


class SavedView(SavedViewRequest):
    model_config = ConfigDict(extra="allow")
    id: int


class ViewsResponse(BaseModel):
    views: list[SavedView]


class BulkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_ids: list[int] | None = None
    selector: QueryFilters | None = None
    action: Literal["read", "unread", "star", "unstar", "move", "label_add", "label_remove"]
    value: str | None = None
    dry_run: bool = False
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)
    max_items: int = Field(default=1000, ge=1, le=5000)

    @model_validator(mode="after")
    def validate_selection(self):
        if (self.message_ids is None) == (self.selector is None):
            raise ValueError("Supply message_ids or selector, exclusively.")
        if self.message_ids is not None:
            if not self.message_ids or len(self.message_ids) > self.max_items:
                raise ValueError("Explicit selection must contain 1..max_items messages.")
            if any(value <= 0 for value in self.message_ids):
                raise ValueError("Message IDs must be positive.")
        if self.action in {"move", "label_add", "label_remove"} and not (self.value or "").strip():
            raise ValueError("This action requires a nonempty value.")
        return self


class MessageState(BaseModel):
    account_id: int
    folder: str
    is_read: int | bool
    is_flagged: int | bool
    labels: str
    workspace_revision: int


class ItemResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int | None = None
    status: str
    account_id: int | None = None
    before: MessageState | None = None
    after: MessageState | None = None
    filter_ids: list[int] | None = None


class BulkResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    operation_id: str | int | None = None
    dry_run: bool = False
    items: list[ItemResult] = Field(default_factory=list)
    matched: int | None = None
    changed: int | None = None
    message_ids: list[int] = Field(default_factory=list)
    replayed: bool = False


class RuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filter_ids: list[int] | None = None
    message_ids: list[int] | None = None
    selector: QueryFilters | None = None
    dry_run: bool = False
    max_items: int = Field(default=1000, ge=1, le=5000)
    idempotency_key: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_selection(self):
        if self.message_ids is not None and self.selector is not None:
            raise ValueError("Supply message_ids or selector, exclusively.")
        if self.message_ids is not None and (not self.message_ids or len(self.message_ids) > self.max_items):
            raise ValueError("Explicit selection must contain 1..max_items messages.")
        return self


class RuleResponse(BulkResponse):
    pass


class WorkspaceOperation(BaseModel):
    operation_id: str
    initiator: str
    account_scope: list[int]
    result: BulkResponse
    created_at: str
    undone_at: str | None = None


class OperationsResponse(BaseModel):
    operations: list[WorkspaceOperation]


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int | None = Field(default=None, ge=0)
    account_ids: list[int] | None = None
    folders: list[str] | None = None

    @model_validator(mode="after")
    def validate_scope(self):
        if self.account_id is not None and self.account_ids is not None:
            raise ValueError("Supply account_id or account_ids, exclusively.")
        if self.account_ids is not None and (not self.account_ids or any(v <= 0 for v in self.account_ids)):
            raise ValueError("account_ids must contain positive account IDs.")
        if self.folders is not None and (not self.folders or any(not v.strip() for v in self.folders)):
            raise ValueError("folders must contain nonempty mailbox names.")
        return self


class JobInitiator(BaseModel):
    type: Literal["owner", "agent", "scheduler", "idle"]
    id: str
    name: str | None = None


class SyncWarning(BaseModel):
    model_config = ConfigDict(extra="allow")
    warning_code: str | None = None
    warning: str | None = None
    account_id: int | None = None
    folder: str | None = None
    uidvalidity: int | None = None
    previous_uidvalidity: int | None = None
    error_code: str | None = None
    retryable: bool | None = None


class SyncProgress(BaseModel):
    model_config = ConfigDict(extra="allow")
    phase: str
    account_id: int | None = None
    account_name: str | None = None
    account_index: int | None = None
    account_total: int | None = None
    folder: str | None = None
    folder_index: int | None = None
    folder_total: int | None = None
    message_index: int | None = None
    message_total: int | None = None
    downloaded: int = 0
    failed: int = 0
    scanned: int | None = Field(default=0, ge=0)
    downloaded_messages: int | None = Field(default=0, ge=0)
    committed: int | None = Field(default=0, ge=0)
    retry_attempt: int | None = Field(default=None, ge=0)
    retry_limit: int | None = Field(default=None, ge=0)
    retry_delay_seconds: float | None = Field(default=None, ge=0)
    error_code: str | None = None
    retryable: bool | None = None
    percent: float | None = None
    elapsed_seconds: float = 0
    eta_seconds: float | None = None
    started_at: str | None = None
    updated_at: str | None = None
    warnings: list[SyncWarning] = Field(default_factory=list)


class SyncJob(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    status: Literal["queued", "running", "stopping", "completed", "failed", "cancelled", "stopped", "interrupted"]
    account_ids: list[int]
    folders: list[str] | None = None
    initiator: JobInitiator
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    progress: SyncProgress | None = None
    warnings: list[SyncWarning] = Field(default_factory=list)
    result: dict[str, dict[str, int]] | None = None
    error: str | None = None
    error_code: str | None = None
    retryable: bool | None = None
    retry_of: str | None = None


class JobsResponse(BaseModel):
    jobs: list[SyncJob]


class SyncStartedResponse(BaseModel):
    status: str
    message: str
    job_id: str
    job: SyncJob


class SyncStatusResponse(BaseModel):
    in_progress: bool
    last_result: dict[str, dict[str, int] | str | int | list[SyncWarning]] | None = None
    progress: SyncProgress | None = None
    job_id: str | None = None
    job: SyncJob | None = None


class AutosyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    interval_seconds: int = Field(default=300, ge=30, le=86400)
    account_ids: list[int] | None = None
    folders: list[str] | None = None


class AutosyncStatus(AutosyncRequest):
    model_config = ConfigDict(extra="allow")
    paused: bool = False
    next_run_at: str | None = None
    last_run_at: str | None = None
    last_job_id: str | None = None


class WorkspaceEvent(BaseModel):
    model_config = ConfigDict(extra="allow")
    kind: str
    account_id: int | None = None
    email_id: int | None = None
    payload: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    created_at: str
    cursor: str


class EventsResponse(BaseModel):
    events: list[WorkspaceEvent]
    next_cursor: str | None = None
    resync_required: bool = False


class CapabilitiesResponse(BaseModel):
    api_version: int = 2
    permissions: list[str]
    account_ids: list[int] | None
    sender_ids: list[str] | None = None
    features: list[str]
    limits: dict[str, int]
    openapi_url: str = "/openapi.json"


@dataclass
class WorkspaceContext:
    vault: Any
    allowed_account_ids: set[int] | None
    initiator: dict[str, Any]
    permissions: set[str]
    sender_ids: set[str] | None = None

    def validate_accounts(self, filters: dict[str, Any]) -> None:
        requested = filters.get("account_ids")
        if filters.get("account_id") is not None:
            requested = list(requested or []) + [filters["account_id"]]
        if requested is not None:
            if self.allowed_account_ids is not None and not set(requested).issubset(self.allowed_account_ids):
                raise HTTPException(403, "API key does not have access to this account.")
            selected = sorted(set(requested))
            if not selected:
                return
            # Existence validation needs only already-authorized IDs, never
            # every account's provider settings or stored credentials.
            existing = {row[0] for row in self.vault._get_conn().execute(
                "SELECT id FROM accounts WHERE id IN (" + ",".join("?" for _ in selected) + ")", selected)}
            if not set(selected).issubset(existing):
                raise HTTPException(404, "Account not found.")


def capabilities_payload(ctx: WorkspaceContext) -> dict[str, Any]:
    """Supported features are separate from the principal's live grants."""
    return {"api_version": 2, "permissions": sorted(ctx.permissions),
            "account_ids": sorted(ctx.allowed_account_ids) if ctx.allowed_account_ids is not None else None,
            "sender_ids": sorted(ctx.sender_ids) if ctx.sender_ids is not None else None,
            "features": ["query", "count", "cursor-pagination", "saved-views", "threads", "bulk",
                         "dry-run", "idempotency", "undo", "rules", "sync-jobs", "stop", "retry", "events",
                         "encrypted-fts", "raw-mime", "scoped-exports", "attachment-ranges",
                         "local-folders", "label-rename-merge", "trash-restore", "revision-preconditions",
                         "purge-previews", "remote-write-previews", "account-management", "key-delegation",
                         "key-rotation", "scoped-schedules", "encrypted-backup", "isolated-restore",
                         "delegated-client", "client-bootstrap", "split-bootstrap", "remote-images",
                         "outbound-correspondence", "encrypted-drafts", "smtp-outbox", "sender-scopes",
                         "archive-import", "chunked-archive-transfer", "archive-recovery", "smtp-test-capture"],
            "limits": {"query_page": 1000, "bulk_items": 5000, "event_page": 1000,
                       "purge_items": 1000, "backup_bytes": 20 * 1024**3,
                       "archive_input_bytes": 128 * 1024**2, "archive_chunk_bytes": 1024**2,
                       "archive_message_bytes": 8 * 1024**2, "archive_messages": 10000,
                       "outbound_attachment_bytes": 5 * 1024**2, "outbound_total_bytes": 10 * 1024**2,
                       "outbound_attachments": 10, "outbound_recipients": 100}, "openapi_url": "/openapi.json"}


def _call(operation: Callable, *args, **kwargs):
    """Translate domain errors without hiding batch item outcomes."""
    try:
        return operation(*args, **kwargs)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _request_data(req: BaseModel) -> dict[str, Any]:
    return req.model_dump(exclude_none=True)


def job_status(vault, allowed_account_ids=None, initiator=None) -> dict[str, Any] | None:
    from ogygia.sync_jobs import sync_jobs

    jobs = sync_jobs.list_jobs(vault, allowed_account_ids=allowed_account_ids, initiator=initiator, limit=50)
    if not jobs:
        return None
    active = next((job for job in jobs if job["status"] in {"queued", "running", "stopping"}), None)
    job = active or jobs[0]
    progress = dict(job.get("progress") or {})
    progress["warnings"] = job.get("warnings", [])
    if active is None:
        progress["phase"] = {"completed": "complete_with_warnings" if job.get("warnings") else "complete",
                             "cancelled": "cancelled", "stopped": "cancelled", "failed": "failed", "interrupted": "interrupted"}[job["status"]]
    result = dict(job["result"]) if job.get("result") is not None else None
    if result is not None and job.get("warnings"):
        result["_warnings"] = job["warnings"]
    if job["status"] in {"failed", "interrupted", "cancelled", "stopped"}:
        result = result or {}
        result["error"] = job.get("error") or "Sync stopped safely. Retry to continue."
    return {
        "in_progress": active is not None,
        "last_result": result,
        "progress": progress,
        "job_id": job["id"],
        "job": job,
    }


def start_job(ctx: WorkspaceContext, req: JobRequest) -> dict[str, Any]:
    from ogygia.sync_jobs import SyncBusyError, sync_jobs

    data = _request_data(req)
    ctx.validate_accounts(data)
    account_ids = set(req.account_ids) if req.account_ids is not None else ctx.allowed_account_ids
    try:
        return sync_jobs.start(ctx.vault, ctx.initiator, account_id=req.account_id,
                               account_ids=account_ids, folders=req.folders,
                               allow_remote_write=ctx.initiator.get("type") == "owner" or "remote_write" in ctx.permissions)
    except SyncBusyError as exc:
        detail = {"message": "This vault is already syncing."}
        if sync_jobs.get(ctx.vault, exc.job_id, allowed_account_ids=ctx.allowed_account_ids) is not None:
            detail["job_id"] = exc.job_id
        raise HTTPException(409, detail) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def install_routes(app: FastAPI, context: Callable[[Request, str], WorkspaceContext],
                   owner_id: Callable[[], str]) -> None:
    for prefix in ("/api", "/agent"):
        router = APIRouter(prefix=prefix, tags=["Mail workspace"], route_class=app.router.route_class)
        if prefix == "/agent":
            # The server validates X25519 private keys against the live sidecar.
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        @router.post("/query", response_model=QueryResponse)
        def query(req: QueryRequest, request: Request):
            ctx = context(request, "read")
            data = _request_data(req.filters)
            ctx.validate_accounts(data)
            return _call(ctx.vault.query_messages, data, account_ids=ctx.allowed_account_ids,
                         limit=req.limit, cursor=req.cursor, offset=req.offset)

        @router.post("/query/count", response_model=CountResponse)
        def query_count(req: QueryRequest, request: Request):
            ctx = context(request, "read")
            data = _request_data(req.filters)
            ctx.validate_accounts(data)
            return {"count": _call(ctx.vault.count_messages, data, account_ids=ctx.allowed_account_ids)}

        @router.get("/views", response_model=ViewsResponse)
        def views(request: Request):
            ctx = context(request, "read")
            return {"views": _call(ctx.vault.list_saved_views, account_ids=ctx.allowed_account_ids)}

        @router.post("/views", response_model=SavedView)
        def create_view(req: SavedViewRequest, request: Request):
            ctx = context(request, "write")
            data = _request_data(req)
            ctx.validate_accounts(data["filters"])
            # An omitted account selection in a restricted key becomes a durable
            # explicit scope, so the resulting view cannot later expand access.
            if ctx.allowed_account_ids is not None and not any(k in data["filters"] for k in ("account_id", "account_ids")):
                data["filters"]["account_ids"] = sorted(ctx.allowed_account_ids)
            return _call(ctx.vault.save_saved_view, data, account_ids=ctx.allowed_account_ids)

        @router.get("/views/{view_id}", response_model=SavedView)
        def get_view(view_id: int, request: Request):
            ctx = context(request, "read")
            view = _call(ctx.vault.get_saved_view, view_id, account_ids=ctx.allowed_account_ids)
            if view is None:
                raise HTTPException(404, "Saved view not found.")
            return view

        @router.put("/views/{view_id}", response_model=SavedView)
        def update_view(view_id: int, req: SavedViewRequest, request: Request):
            ctx = context(request, "write")
            data = _request_data(req)
            ctx.validate_accounts(data["filters"])
            if ctx.allowed_account_ids is not None and not any(k in data["filters"] for k in ("account_id", "account_ids")):
                data["filters"]["account_ids"] = sorted(ctx.allowed_account_ids)
            return _call(ctx.vault.save_saved_view, data, view_id=view_id, account_ids=ctx.allowed_account_ids)

        @router.delete("/views/{view_id}", response_model=ActionResponse)
        def delete_view(view_id: int, request: Request):
            ctx = context(request, "write")
            _call(ctx.vault.delete_saved_view, view_id, account_ids=ctx.allowed_account_ids)
            return {"status": "ok"}

        @router.post("/bulk", response_model=BulkResponse)
        def bulk(req: BulkRequest, request: Request):
            ctx = context(request, "read" if req.dry_run else "write")
            data = _request_data(req)
            ctx.validate_accounts(data.get("selector", {}))
            return _call(ctx.vault.bulk_messages, data, account_ids=ctx.allowed_account_ids,
                         initiator=ctx.initiator["id"])

        @router.post("/bulk/{operation_id}/undo", response_model=BulkResponse)
        def undo(operation_id: str, request: Request):
            ctx = context(request, "write")
            return _call(ctx.vault.undo_bulk, operation_id, account_ids=ctx.allowed_account_ids)

        @router.get("/operations", response_model=OperationsResponse)
        def operations(request: Request, limit: int = Query(50, ge=1, le=200)):
            ctx = context(request, "read")
            return {"operations": _call(ctx.vault.list_operations, account_ids=ctx.allowed_account_ids, limit=limit)}

        @router.post("/rules/preview", response_model=RuleResponse)
        def preview(req: RuleRequest, request: Request):
            ctx = context(request, "read")
            data = _request_data(req)
            ctx.validate_accounts(data.get("selector", {}))
            return _call(ctx.vault.preview_filters, data, account_ids=ctx.allowed_account_ids)

        @router.post("/rules/apply-existing", response_model=RuleResponse)
        def apply_rules(req: RuleRequest, request: Request):
            ctx = context(request, "read" if req.dry_run else "write")
            data = _request_data(req)
            ctx.validate_accounts(data.get("selector", {}))
            return _call(ctx.vault.apply_existing_filters, data, account_ids=ctx.allowed_account_ids,
                         initiator=ctx.initiator["id"])

        @router.post("/jobs", response_model=SyncJob)
        def create_job(req: JobRequest, request: Request):
            return start_job(context(request, "sync"), req)

        @router.get("/jobs", response_model=JobsResponse)
        def jobs(request: Request, limit: int = Query(50, ge=1, le=200)):
            from ogygia.sync_jobs import sync_jobs

            ctx = context(request, "read")
            return {"jobs": sync_jobs.list_jobs(ctx.vault, allowed_account_ids=ctx.allowed_account_ids, limit=limit)}

        @router.get("/jobs/{job_id}", response_model=SyncJob)
        def get_job(job_id: str, request: Request):
            from ogygia.sync_jobs import sync_jobs

            ctx = context(request, "read")
            job = sync_jobs.get(ctx.vault, job_id, allowed_account_ids=ctx.allowed_account_ids)
            if job is None:
                raise HTTPException(404, "Sync job not found.")
            return job

        @router.post("/jobs/{job_id}/stop", response_model=SyncJob)
        def stop_job(job_id: str, request: Request):
            from ogygia.sync_jobs import sync_jobs

            ctx = context(request, "sync")
            if sync_jobs.get(ctx.vault, job_id, allowed_account_ids=ctx.allowed_account_ids) is None:
                raise HTTPException(404, "Sync job not found.")
            return _call(sync_jobs.stop, ctx.vault, job_id)

        @router.post("/jobs/{job_id}/retry", response_model=SyncJob)
        def retry_job(job_id: str, request: Request):
            from ogygia.sync_jobs import SyncBusyError, sync_jobs

            ctx = context(request, "sync")
            if sync_jobs.get(ctx.vault, job_id, allowed_account_ids=ctx.allowed_account_ids) is None:
                raise HTTPException(404, "Sync job not found.")
            try:
                return _call(sync_jobs.retry, ctx.vault, job_id, ctx.initiator,
                             allowed_account_ids=ctx.allowed_account_ids,
                             allow_remote_write=ctx.initiator.get("type") == "owner" or "remote_write" in ctx.permissions)
            except SyncBusyError as exc:
                detail = {"message": "This vault is already syncing."}
                if sync_jobs.get(ctx.vault, exc.job_id, allowed_account_ids=ctx.allowed_account_ids) is not None:
                    detail["job_id"] = exc.job_id
                raise HTTPException(409, detail) from exc

        @router.get("/events", response_model=EventsResponse)
        def events(request: Request, cursor: str | None = None, limit: int = Query(100, ge=1, le=1000)):
            ctx = context(request, "read")
            return _call(ctx.vault.list_events, account_ids=ctx.allowed_account_ids, cursor=cursor, limit=limit)

        @router.get("/capabilities", response_model=CapabilitiesResponse)
        def capabilities(request: Request):
            ctx = context(request, "discover")
            return capabilities_payload(ctx)

        app.include_router(router)

    @app.get("/api/autosync", response_model=AutosyncStatus, tags=["Mail workspace"])
    def autosync(request: Request):
        from ogygia.sync_jobs import sync_jobs

        ctx = context(request, "sync")
        return sync_jobs.scheduler_status(ctx.vault)

    @app.put("/api/autosync", response_model=AutosyncStatus, tags=["Mail workspace"])
    def configure_autosync(req: AutosyncRequest, request: Request):
        from ogygia.sync_jobs import sync_jobs

        ctx = context(request, "sync")
        ctx.validate_accounts(_request_data(req))
        return _call(sync_jobs.configure, ctx.vault, owner_id(), enabled=req.enabled,
                     interval_seconds=req.interval_seconds, account_ids=set(req.account_ids) if req.account_ids is not None else None,
                     folders=req.folders)
