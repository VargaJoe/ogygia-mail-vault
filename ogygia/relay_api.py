"""Owner-only relay policy administration and scoped preview/release routes."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Security
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from .outbound_api import call, service
from .outbound_store import check_target


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RelayPolicy(Strict):
    enabled: bool = False
    automatic: bool = False
    mode: Literal["fixed", "original"] = "fixed"
    destinations: list[str] = Field(default_factory=list, max_length=100)
    allowed_recipients: list[str] = Field(default_factory=list, max_length=100)
    sender_id: str = Field(default="", pattern=r"^[A-Za-z0-9_.-]{0,64}$")
    revision: int = Field(ge=1)


class RelayPreview(Strict):
    pass


class RelayRelease(Strict):
    policy_revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")


def install_routes(app, context):
    for prefix in ("/api/capture", "/agent/capture"):
        router = APIRouter(prefix=prefix, tags=["SMTP capture relay"], route_class=app.router.route_class)
        if prefix.startswith("/agent"):
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        def scoped(request, account_id, *, sending=False):
            ctx = context(request, "send" if sending else "read")
            if sending and "read" not in ctx.permissions:
                raise HTTPException(403, "Reading and sending are both required for capture relay.")
            call(check_target, ctx, account_id)
            ctx.validate_accounts({"account_id": account_id})
            return ctx

        @router.get("/mailboxes/{account_id}/relay")
        def policy(account_id: int, request: Request):
            ctx = scoped(request, account_id)
            return call(ctx.vault.relay_policy, account_id)

        @router.put("/mailboxes/{account_id}/relay")
        def save_policy(account_id: int, req: RelayPolicy, request: Request):
            ctx = context(request, "manage_accounts")
            return call(ctx.vault.relay_save_policy, ctx, account_id, req.model_dump())

        @router.post("/mailboxes/{account_id}/messages/{event_id}/relay-preview")
        def preview(account_id: int, event_id: int, req: RelayPreview, request: Request):
            ctx = scoped(request, account_id, sending=True)
            return call(ctx.vault.relay_preview, ctx, account_id, event_id)

        @router.post("/mailboxes/{account_id}/messages/{event_id}/relay", status_code=202)
        def release(account_id: int, event_id: int, req: RelayRelease, request: Request):
            ctx = scoped(request, account_id, sending=True)
            service().recover(ctx.vault)
            result = call(ctx.vault.relay_release, ctx, account_id, event_id, req.model_dump(), service().live)
            if result["status"] == "queued":
                service().launch(ctx.vault, result["id"])
            return result

        app.include_router(router)
