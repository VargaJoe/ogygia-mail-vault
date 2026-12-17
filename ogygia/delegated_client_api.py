"""First-party client bootstrap without granting mail access implicitly."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import Response

from ogygia.workspace_api import AccountPublic, WorkspaceContext, _call, capabilities_payload


def account_metadata(ctx: WorkspaceContext, *, minimal: bool = True) -> list[dict[str, Any]]:
    """Read only scoped account projections; never retrieve stored passwords."""
    ctx.vault._require_open()
    fields = ("id", "name") if minimal else tuple(
        name for name in AccountPublic.model_fields
        if name != "mailbox_roles"
    )
    selected = sorted(ctx.allowed_account_ids) if ctx.allowed_account_ids is not None else None
    if selected == []:
        return []
    where = " WHERE id IN (" + ",".join("?" for _ in selected) + ")" if selected is not None else ""
    cursor = ctx.vault._get_conn().execute(
        "SELECT " + ",".join(fields) + " FROM accounts" + where + " ORDER BY sort_order,id", selected or []
    )
    result = [dict(zip(fields, row)) for row in cursor.fetchall()]
    if not minimal:
        for value in result:
            value["mailbox_roles"] = ctx.vault._user_mailbox_roles(value["id"])
    return result


def folders(ctx: WorkspaceContext, account_id: int | None = None) -> list[dict[str, Any]]:
    if account_id is not None or ctx.allowed_account_ids is None:
        return ctx.vault.list_folders(account_id)
    by_name: dict[str, dict[str, Any]] = {}
    for account in sorted(ctx.allowed_account_ids):
        for value in ctx.vault.list_folders(account):
            aggregate = by_name.setdefault(value["name"], {
                "name": value["name"], "message_count": 0, "unread_count": 0, "last_sync": None})
            for field in ("message_count", "unread_count"):
                aggregate[field] += value.get(field) or 0
            if value.get("last_sync") and (aggregate["last_sync"] is None or value["last_sync"] > aggregate["last_sync"]):
                aggregate["last_sync"] = value["last_sync"]
    return [by_name[name] for name in sorted(by_name)]


def labels(ctx: WorkspaceContext, account_id: int | None = None) -> list[str]:
    if account_id is None and ctx.allowed_account_ids is not None:
        return sorted({label for account in ctx.allowed_account_ids for label in ctx.vault.list_labels(account)})
    return ctx.vault.list_labels(account_id)


def status(ctx: WorkspaceContext) -> dict[str, Any]:
    """Authentication metadata only: no physical path or mailbox/job data."""
    return {"locked": False, "vault_name": Path(ctx.vault.vault_path).stem, "client_mode": "agent",
            "sync_in_progress": False, "last_sync": None, "sync_progress": None}


def bootstrap(ctx: WorkspaceContext) -> dict[str, Any]:
    can_read = "read" in ctx.permissions
    result = {"status": status(ctx), "accounts": account_metadata(ctx, minimal=not can_read),
              "folders": [], "labels": [], "messages": [], "total": None, "folder": "INBOX",
              "capabilities": capabilities_payload(ctx)}
    if can_read:
        page = _call(ctx.vault.query_messages, {"folder": "INBOX", "sort": "date_desc"},
                     account_ids=ctx.allowed_account_ids, limit=50)
        result.update(messages=page["items"], total=page["count"], folders=folders(ctx), labels=labels(ctx))
    return result


def inline_image(ctx: WorkspaceContext, attachment_id: int) -> Response:
    """Authorize the attachment's parent before reading any attachment bytes."""
    parent = ctx.vault._get_conn().execute("SELECT email_id FROM attachments WHERE id=?", (attachment_id,)).fetchone()
    if parent is None:
        raise HTTPException(404, "Inline image not found.")
    _call(ctx.vault.require_message_scope, parent[0], account_ids=ctx.allowed_account_ids)
    data = ctx.vault.get_attachment_data(attachment_id)
    if data is None:
        raise HTTPException(404, "Inline image not found.")
    from ogygia.remote_images import RemoteImageError, validate_raster_image
    try:
        image = validate_raster_image(data)
    except RemoteImageError as exc:
        raise HTTPException(415, "Unsupported inline image format.") from exc
    return Response(content=image.content, media_type=image.content_type,
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
