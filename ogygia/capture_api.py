"""Scoped SMTP test capture administration and run-correlated event reads."""
from __future__ import annotations

import ipaddress
import time

from fastapi import APIRouter, HTTPException, Query, Request, Security
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator


class MailboxSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    host: str = Field(default="127.0.0.1", min_length=2, max_length=64)
    port: int = Field(default=1025, ge=1024, le=65535)
    enabled: bool = False
    allow_network: bool = False
    max_message_bytes: int = Field(default=10 * 1024**2, ge=1024, le=100 * 1024**2)
    max_messages: int = Field(default=500, ge=1, le=10000)
    max_bytes: int = Field(default=100 * 1024**2, ge=1024, le=10 * 1024**3)
    retention_hours: int = Field(default=168, ge=1, le=8760)

    @model_validator(mode="after")
    def safe_listener(self):
        if not self.name.strip() or any(ord(c) < 32 for c in self.name):
            raise ValueError("Use a nonempty mailbox name without control characters.")
        try:
            address = ipaddress.ip_address(self.host)
        except ValueError:
            raise ValueError("The listener host must be a literal IP address.") from None
        if not address.is_loopback and not self.allow_network:
            raise ValueError("A network listener requires explicit allow_network consent.")
        return self


class MailboxUpdate(MailboxSettings):
    revision: int = Field(ge=1)


def call(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except KeyError:
        raise HTTPException(404, "Capture mailbox not found.") from None
    except PermissionError:
        raise HTTPException(403, "Capture operation is not permitted in this scope.") from None
    except ValueError as exc:
        if hasattr(exc, "revision"):
            raise HTTPException(409, {"code": "capture_conflict", "message": str(exc),
                                      "current_revision": exc.revision}) from None
        # Store validation messages are stable, authored strings; never return
        # exception text from socket, TLS, authentication or provider code.
        raise HTTPException(400, {"code": "invalid_capture_request", "message": str(exc)}) from None


def service():
    from .capture_service import smtp_capture
    return smtp_capture


def public(value, *, secret=False):
    fields = {"id", "name", "host", "port", "enabled", "allow_network", "max_message_bytes",
              "max_messages", "max_bytes", "retention_hours", "revision", "username"}
    if secret:
        fields.add("password")
    return {key: value[key] for key in fields if key in value}


def listener_status(vault, identity):
    try:
        return service().status(vault, identity)
    except Exception:
        return {"state": "unavailable", "message": "Capture listener status is unavailable."}


def reconcile(vault):
    try:
        service().reconcile(vault)
    except Exception:
        # The settings are durable even if a listener cannot currently bind.
        # Its safe status exposes the failure without leaking system details.
        pass


def install_routes(app, context):
    for prefix in ("/api/capture", "/agent/capture"):
        router = APIRouter(prefix=prefix, tags=["SMTP test capture"], route_class=app.router.route_class)
        if prefix.startswith("/agent"):
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        def owner(request):
            ctx = context(request, "manage_accounts")
            if ctx.initiator.get("type") != "owner":
                raise HTTPException(403, "Only the owner can administer capture mailboxes.")
            return ctx

        def scoped(request, identity, permission="read"):
            ctx = context(request, permission)
            ctx.validate_accounts({"account_id": identity})
            call(ctx.vault.capture_get, identity)
            return ctx

        def mailbox(vault, value, *, secret=False):
            return public(value, secret=secret) | {"status": listener_status(vault, value["id"])}

        @router.get("/mailboxes")
        def list_mailboxes(request: Request):
            ctx = context(request, "read")
            values = call(ctx.vault.capture_list)
            return {"items": [mailbox(ctx.vault, value) for value in values
                              if ctx.allowed_account_ids is None or value["id"] in ctx.allowed_account_ids]}

        @router.post("/mailboxes", status_code=201)
        def create_mailbox(req: MailboxSettings, request: Request):
            ctx = owner(request)
            value = call(ctx.vault.capture_create, req.model_dump())
            reconcile(ctx.vault)
            return mailbox(ctx.vault, value, secret=True)

        @router.put("/mailboxes/{identity}")
        def update_mailbox(identity: int, req: MailboxUpdate, request: Request):
            ctx = owner(request)
            ctx.validate_accounts({"account_id": identity})
            value = call(ctx.vault.capture_update, identity, req.model_dump())
            reconcile(ctx.vault)
            return mailbox(ctx.vault, value)

        @router.post("/mailboxes/{identity}/rotate")
        def rotate_mailbox(identity: int, request: Request):
            ctx = owner(request)
            ctx.validate_accounts({"account_id": identity})
            value = call(ctx.vault.capture_update, identity, {}, rotate=True)
            reconcile(ctx.vault)
            return mailbox(ctx.vault, value, secret=True)

        @router.post("/mailboxes/{identity}/self-test")
        def self_test(identity: int, request: Request):
            ctx = owner(request)
            ctx.validate_accounts({"account_id": identity})
            call(ctx.vault.capture_get, identity)
            try:
                event = service().self_test(ctx.vault, identity)
            except Exception:
                raise HTTPException(409, {"code": "capture_self_test_failed",
                                          "message": "The SMTP capture self-test failed. Check listener status and settings."}) from None
            return {"event": event}

        @router.get("/mailboxes/{identity}/messages")
        def messages(identity: int, request: Request,
                     run_id: str | None = Query(default=None, min_length=1, max_length=128),
                     recipient: str | None = Query(default=None, min_length=1, max_length=320),
                     after_id: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=1000),
                     timeout: float = Query(default=0, ge=0, le=30)):
            if timeout and run_id is None and recipient is None:
                raise HTTPException(400, "Waiting for capture requires run_id or recipient correlation.")
            deadline = time.monotonic() + timeout
            while True:
                # Sync endpoints use the threadpool and the app's request lease.
                # Reload live grants each pass so revoke/narrowing ends a wait.
                ctx = scoped(request, identity)
                items = call(ctx.vault.capture_query, identity, run_id=run_id, recipient=recipient,
                             after_id=after_id, limit=limit)
                items = [item | {"relay": ctx.vault.capture_relay_result(item["id"])} for item in items]
                if items or time.monotonic() >= deadline:
                    if timeout:
                        scoped(request, identity)
                    return {"items": items, "timed_out": bool(timeout and not items)}
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))

        @router.delete("/mailboxes/{identity}/messages")
        def cleanup(identity: int, request: Request,
                    run_id: str | None = Query(default=None, min_length=1, max_length=128),
                    clear_all: bool = False):
            ctx = scoped(request, identity, "purge")
            if (run_id is None) == (not clear_all):
                raise HTTPException(400, "Choose run_id or explicit clear_all=true.")
            result = call(ctx.vault.capture_cleanup, identity, run_id=run_id)
            return result if isinstance(result, dict) else {"deleted": result}

        app.include_router(router)
