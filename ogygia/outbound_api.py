"""Typed owner/delegated outbound routes; every content and I/O target is scoped."""
from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Security
from fastapi.responses import Response
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .mail_oauth import smtp_credentials
from .outbound_store import OutboundConflict, check_target
from .outbound_transport import SMTPTransport, normalize_message, envelope_addresses


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Attachment(Strict):
    filename: str = Field(min_length=1, max_length=200)
    content_type: str = Field(default="application/octet-stream", max_length=200)
    data_base64: str = Field(max_length=6990512)


class Message(Strict):
    account_id: int = Field(ge=1)
    sender_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    to: list[str] = Field(default_factory=list, max_length=100)
    cc: list[str] = Field(default_factory=list, max_length=100)
    bcc: list[str] = Field(default_factory=list, max_length=100)
    subject: str = Field(default="", max_length=998)
    body: str = Field(default="", max_length=1048576)
    html_body: str = Field(default="", max_length=1048576)
    origin_email_id: int | None = Field(default=None, ge=1)
    mode: Literal["new", "reply", "reply_all", "forward"] = "new"
    in_reply_to: str = ""
    references: list[str] | str = Field(default_factory=list)

    def data(self):
        value = self.model_dump()
        return value | normalize_message(value)


class DraftUpdate(Message):
    revision: int = Field(ge=1)


class InlineMessage(Message):
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)


class Submission(Strict):
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    draft_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    revision: int | None = Field(default=None, ge=1)
    message: InlineMessage | None = None

    @model_validator(mode="after")
    def one_snapshot(self):
        if (self.draft_id is not None) == (self.message is not None) or self.draft_id is not None and self.revision is None:
            raise ValueError("Choose exactly one inline message or revisioned draft.")
        if self.message is not None and self.revision is not None:
            raise ValueError("Inline messages do not reference draft revisions.")
        return self


class BlobUpload(Attachment):
    revision: int = Field(ge=1)


class ContextRequest(Strict):
    account_id: int = Field(ge=1)
    sender_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    origin_email_id: int = Field(ge=1)
    mode: Literal["reply", "reply_all", "forward"]


class Identity(Strict):
    id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    address: str = Field(min_length=3, max_length=254)
    name: str = Field(default="", max_length=512)
    signature: str = Field(default="", max_length=16384)


class SMTPSettings(Strict):
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=587, ge=1, le=65535)
    tls: Literal["ssl", "starttls", "loopback"] = "starttls"
    auth: Literal["none", "password", "imap"] = "none"
    username: str = Field(default="", max_length=512)
    password: SecretStr | None = None
    timeout: int = Field(default=15, ge=1, le=30)
    identities: list[Identity] = Field(min_length=1, max_length=20)
    sent_enabled: bool = False
    sent_folder: str = Field(default="Sent", min_length=1, max_length=1024)
    sent_tls: Literal["ssl", "starttls", "loopback"] = "ssl"


class Retry(Strict):
    recipients: list[str] | None = Field(default=None, min_length=1, max_length=100)


class Resolve(Strict):
    decision: Literal["assume_accepted", "retry"]
    acknowledge_duplicate_risk: bool


def call(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except OutboundConflict as exc:
        raise HTTPException(409, {"code": "outbound_conflict", "message": str(exc), "current_revision": exc.revision}) from None
    except PermissionError as exc:
        raise HTTPException(403, {"code": "permission_denied", "message": str(exc)}) from None
    except KeyError:
        raise HTTPException(404, "Outbound item not found.") from None
    except ValueError as exc:
        raise HTTPException(400, {"code": "invalid_outbound_request", "message": str(exc)}) from None


def service():
    from .outbound_service import outbound_service
    return outbound_service


def public_settings(settings):
    return {k: v for k, v in settings.items() if k != "password"} | {"credential_configured": bool(settings.get("password"))}


def install_routes(app, context):
    for prefix in ("/api/outbound", "/agent/outbound"):
        router = APIRouter(prefix=prefix, tags=["Outbound correspondence"], route_class=app.router.route_class)
        if prefix.startswith("/agent"):
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        def compose_ctx(request):
            ctx = context(request, "discover")
            if not ctx.permissions.intersection({"draft", "send"}):
                raise HTTPException(403, "draft or send is required.")
            return ctx

        @router.get("/identities")
        def identities(request: Request, account_id: int = Query(ge=1)):
            ctx = compose_ctx(request)
            call(check_target, ctx, account_id)
            ctx.validate_accounts({"account_id": account_id})
            settings = ctx.vault.outbound_settings(account_id)
            return {"account_id": account_id, "smtp_configured": bool(settings.get("host")),
                    "identities": [i for i in settings["identities"] if ctx.sender_ids is None or f"{account_id}:{i['id']}" in ctx.sender_ids]}

        @router.post("/context")
        def quoted_context(req: ContextRequest, request: Request):
            ctx = compose_ctx(request)
            return call(ctx.vault.outbound_context, ctx, req.model_dump())

        @router.get("/drafts")
        def drafts(request: Request, account_id: int | None = Query(default=None, ge=1)):
            ctx = context(request, "draft")
            return {"drafts": call(ctx.vault.outbound_drafts, ctx, account_id)}

        @router.post("/drafts", status_code=201)
        def create_draft(req: Message, request: Request):
            ctx = context(request, "draft")
            call(check_target, ctx, req.account_id, req.sender_id)
            return call(ctx.vault.outbound_save_draft, ctx, call(req.data))

        @router.get("/drafts/{draft_id}")
        def draft(draft_id: str, request: Request):
            ctx = context(request, "draft")
            return call(ctx.vault.outbound_draft, ctx, draft_id)

        @router.put("/drafts/{draft_id}")
        def update_draft(draft_id: str, req: DraftUpdate, request: Request):
            ctx = context(request, "draft")
            call(ctx.vault._draft_meta, ctx, draft_id, req.revision)
            data = call(req.data)
            data.pop("revision", None)
            return call(ctx.vault.outbound_save_draft, ctx, data, draft_id, req.revision)

        @router.delete("/drafts/{draft_id}")
        def delete_draft(draft_id: str, request: Request, revision: int = Query(ge=1)):
            ctx = context(request, "draft")
            call(ctx.vault.outbound_delete_draft, ctx, draft_id, revision)
            return {"status": "deleted"}

        @router.post("/drafts/{draft_id}/attachments")
        def upload(draft_id: str, req: BlobUpload, request: Request):
            ctx = context(request, "draft")
            return call(ctx.vault.outbound_add_blob, ctx, draft_id, req.revision, req.model_dump())

        @router.get("/drafts/{draft_id}/attachments/{blob_id}")
        def download(draft_id: str, blob_id: str, request: Request):
            ctx = context(request, "draft")
            blob = call(ctx.vault.outbound_blob, ctx, draft_id, blob_id)
            return Response(blob["data"], media_type=blob["content_type"], headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote(blob["filename"], safe="")})

        @router.delete("/drafts/{draft_id}/attachments/{blob_id}")
        def remove_attachment(draft_id: str, blob_id: str, request: Request, revision: int = Query(ge=1)):
            ctx = context(request, "draft")
            call(ctx.vault.outbound_blob, ctx, draft_id, blob_id, remove_revision=revision)
            return call(ctx.vault.outbound_draft, ctx, draft_id)

        @router.get("/accounts/{account_id}/smtp")
        def smtp_settings(account_id: int, request: Request):
            ctx = context(request, "manage_accounts")
            ctx.validate_accounts({"account_id": account_id})
            call(check_target, ctx, account_id)
            return public_settings(ctx.vault.outbound_settings(account_id))

        @router.put("/accounts/{account_id}/smtp")
        def save_smtp(account_id: int, req: SMTPSettings, request: Request):
            ctx = context(request, "manage_accounts")
            ctx.validate_accounts({"account_id": account_id})
            call(check_target, ctx, account_id)
            settings = req.model_dump(exclude={"password"})
            previous = ctx.vault.outbound_settings(account_id)
            settings["password"] = req.password.get_secret_value() if req.password and req.password.get_secret_value() else previous.get("password", "")
            identity_ids = [i["id"] for i in settings["identities"]]
            if len(set(identity_ids)) != len(identity_ids):
                raise HTTPException(400, "Sender identity IDs must be unique.")
            for identity in settings["identities"]:
                if len(call(envelope_addresses, identity["address"])) != 1 or any(ord(c) < 32 for c in identity["name"]):
                    raise HTTPException(400, "Use a single sender address and a name without control characters.")
            if any(ord(c) < 32 for c in settings["sent_folder"]):
                raise HTTPException(400, "Sent folder must not contain control characters.")
            resolved = dict(settings)
            if req.auth == "imap":
                account = ctx.vault.get_account(account_id)
                if account.get("source_kind") == "smtp_capture":
                    raise HTTPException(400, "Capture accounts require separate outgoing SMTP authentication.")
                resolved.update(call(smtp_credentials, ctx.vault, account))
            call(SMTPTransport, resolved)  # Validates only. This does not connect.
            call(ctx.vault.outbound_save_settings, account_id, settings)
            return public_settings(settings)

        @router.post("/accounts/{account_id}/smtp/test")
        def test_smtp(account_id: int, request: Request):
            ctx = context(request, "manage_accounts")
            ctx.validate_accounts({"account_id": account_id})
            call(check_target, ctx, account_id)
            settings = ctx.vault.outbound_settings(account_id)
            if settings.get("auth") == "imap":
                account = ctx.vault.get_account(account_id)
                if account.get("source_kind") == "smtp_capture":
                    raise HTTPException(400, "Capture accounts require separate outgoing SMTP authentication.")
                settings.update(call(smtp_credentials, ctx.vault, account))
            result = call(SMTPTransport, settings).test_connection()
            if result["status"] != "connected":
                raise HTTPException(400, {"code": result["error_code"], "message": "SMTP connection test failed. No message was sent."})
            return {"status": "connected", "message": "SMTP connection verified. No message was sent."}

        @router.post("/submissions", status_code=202)
        def submit(req: Submission, request: Request):
            ctx = context(request, "send")
            service().recover(ctx.vault)
            data = req.model_dump(exclude_none=True)
            if req.message:
                call(check_target, ctx, req.message.account_id, req.message.sender_id)
                data["message"] = call(req.message.data)
            row = call(ctx.vault.outbound_enqueue, ctx, data, service().live)
            if row["status"] == "queued":
                service().launch(ctx.vault, row["id"])
            return row

        @router.get("/outbox")
        def outbox(request: Request, account_id: int | None = Query(default=None, ge=1)):
            ctx = context(request, "send")
            service().recover(ctx.vault)
            return {"outbox": call(ctx.vault.outbound_outbox, ctx, account_id)}

        @router.get("/outbox/{job_id}")
        def submission(job_id: str, request: Request):
            ctx = context(request, "send")
            service().recover(ctx.vault)
            return call(ctx.vault.outbound_job, ctx, job_id)

        def control(ctx, job_id, operation, data=None):
            service().recover(ctx.vault)
            meta = call(ctx.vault._outbound_job_meta, ctx, job_id)
            if operation != "cancel":
                call(service().live, ctx, meta[1], meta[2])
            row = call(ctx.vault.outbound_control, ctx, job_id, operation, data)
            if row["status"] == "queued":
                service().launch(ctx.vault, row["id"])
            elif operation == "resolve" and row["status"] == "accepted":
                service().launch(ctx.vault, row["id"], filing_only=True)
            return row

        @router.post("/outbox/{job_id}/cancel")
        def cancel(job_id: str, request: Request):
            return control(context(request, "send"), job_id, "cancel")

        @router.post("/outbox/{job_id}/resume")
        def resume(job_id: str, request: Request):
            return control(context(request, "send"), job_id, "resume")

        @router.post("/outbox/{job_id}/retry")
        def retry(job_id: str, request: Request, req: Retry | None = None):
            return control(context(request, "send"), job_id, "retry", req.model_dump() if req else {})

        @router.post("/outbox/{job_id}/resolve")
        def resolve(job_id: str, req: Resolve, request: Request):
            return control(context(request, "send"), job_id, "resolve", req.model_dump())

        @router.post("/outbox/{job_id}/filing/retry")
        def filing_retry(job_id: str, request: Request):
            ctx = context(request, "send")
            meta = call(ctx.vault._outbound_job_meta, ctx, job_id)
            call(service().live, ctx, meta[1], meta[2])
            call(ctx.vault.outbound_authorize_filing, ctx, job_id)
            service().launch(ctx.vault, job_id, filing_only=True)
            return call(ctx.vault.outbound_job, ctx, job_id)

        app.include_router(router)
