"""Account-bound delegated key issuance and stable-principal rotation."""
from __future__ import annotations

import base64
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, Security
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from .permissions import (PERMISSIONS, accounts, account_text, descendant,
                          effective_slot, grants, validate_permissions, within, senders, sender_text)
from .vault_runtime import vault_runtime


class GrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    permissions: list[str]
    account_ids: list[int] | None = None
    sender_ids: list[str] | None = None


class ManagedKey(BaseModel):
    id: int
    name: str
    fingerprint: str
    permissions: str
    account_ids: str
    created_at: str
    revoked: bool
    parent_id: int | None = None
    active: bool
    effective_permissions: list[str]
    effective_account_ids: list[int] | None
    sender_ids: str = ""
    effective_sender_ids: list[str] | None = None


class ManagedKeys(BaseModel):
    keys: list[ManagedKey]


class IssuedKey(BaseModel):
    id: int
    key: str
    principal: ManagedKey


class RotatedKey(BaseModel):
    id: int
    key: str


class RevokedKey(BaseModel):
    id: int
    status: str


def _gate(vault):
    return vault_runtime.gate("keyring:" + str(vault._keyring.sidecar_path.resolve()).casefold())


def principal_id(ctx):
    if ctx.initiator.get("type") == "owner":
        return None
    return int(str(ctx.initiator["id"]).rsplit("_", 1)[1])


def safe_slot(slot, data):
    effective = effective_slot(data, int(slot["id"]))
    return {k: slot.get(k) for k in ("id", "name", "fingerprint", "permissions",
            "account_ids", "created_at", "revoked", "parent_id")} | {
            "sender_ids": slot.get("sender_ids", ""),
            "active": effective is not None,
            "effective_permissions": sorted(grants(effective)) if effective else [],
            "effective_account_ids": sorted(accounts(effective)) if effective and accounts(effective) is not None else None,
            "effective_sender_ids": sorted(senders(effective)) if effective and senders(effective) is not None else None}


def _caller(ctx, data):
    identity = principal_id(ctx)
    if identity is None:
        return None
    slot = effective_slot(data, identity)
    if slot is None:
        raise HTTPException(401, {"code": "key_revoked", "message": "Key is no longer active."})
    if "manage_keys" not in grants(slot):
        raise HTTPException(403, {"code": "permission_denied", "message": "manage_keys is required."})
    return slot


def _target(ctx, data, key_id):
    caller = _caller(ctx, data)
    target = next((s for s in data.get("key_slots", []) if s["id"] == key_id), None)
    if target is None or caller and not descendant(data, key_id, int(caller["id"])):
        raise HTTPException(404, {"code": "key_not_found", "message": "Managed key not found."})
    return caller, target


def _requested(vault, req, caller):
    if not req.name.strip():
        raise HTTPException(400, {"code": "invalid_name", "message": "Key name must not be empty."})
    try:
        perms = validate_permissions(req.permissions)
    except ValueError as exc:
        raise HTTPException(400, {"code": "invalid_grant", "message": str(exc)}) from exc
    existing = {a["id"] for a in vault.list_accounts()}
    scope = set(req.account_ids) if req.account_ids is not None else accounts(caller) if caller else None
    if scope is not None and (not scope or any(v < 0 for v in scope) or not scope.issubset(existing)):
        raise HTTPException(400, {"code": "invalid_account_scope", "message": "Select existing allowed accounts."})
    if caller and (not perms.issubset(grants(caller)) or not within(scope, accounts(caller))):
        raise HTTPException(403, {"code": "delegation_ceiling", "message": "Child access exceeds the current parent boundary."})
    sender_scope = set(req.sender_ids) if req.sender_ids is not None else senders(caller) if caller else None
    if sender_scope is not None:
        import re
        if not sender_scope or any(not re.fullmatch(r"[1-9]\d*:[A-Za-z0-9_.-]{1,64}", value) for value in sender_scope):
            raise HTTPException(400, "Select valid account-qualified sender IDs.")
        if scope is not None and any(int(value.split(":")[0]) not in scope for value in sender_scope):
            raise HTTPException(403, "Sender scope exceeds account scope.")
    if caller and not within(sender_scope, senders(caller)):
        raise HTTPException(403, "Sender scope exceeds parent boundary.")
    return perms, scope, sender_scope


def _audit(vault, operation, identity, target):
    # Audit lives in the encrypted vault; no bearer/public-key/sealed password.
    conn = vault._get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS key_admin_audit (id INTEGER PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL, principal TEXT NOT NULL, key_id INTEGER NOT NULL)")
    conn.execute("INSERT INTO key_admin_audit(at,action,principal,key_id) VALUES(?,?,?,?)",
                 (datetime.now(timezone.utc).isoformat(), operation, identity, target))
    conn.commit()


def list_managed(ctx):
    with _gate(ctx.vault):
        data = ctx.vault._keyring._ensure_sidecar()
        caller = _caller(ctx, data)
        return {"keys": [safe_slot(s, data) for s in data.get("key_slots", [])
                         if caller is None or descendant(data, int(s["id"]), int(caller["id"]))]}


def create_managed(ctx, req):
    with _gate(ctx.vault):
        ring = ctx.vault._keyring
        data = ring._ensure_sidecar()
        caller = _caller(ctx, data)
        perms, scope, sender_scope = _requested(ctx.vault, req, caller)
        if caller:
            # Reject creation beyond the ancestry traversal limit.
            depth, current = 1, caller
            slots = {s["id"]: s for s in data["key_slots"]}
            while current.get("parent_id") is not None:
                depth += 1
                current = slots[current["parent_id"]]
            if depth >= 16:
                raise HTTPException(400, {"code": "delegation_depth", "message": "Delegation depth limit reached."})
        identity, raw = ring.add_key_slot(ctx.vault._password, req.name.strip(),
                                        ",".join(sorted(perms)), account_text(scope))
        data = ring.load()
        slot = next(s for s in data["key_slots"] if s["id"] == identity)
        slot["parent_id"] = int(caller["id"]) if caller else None
        slot["sender_ids"] = sender_text(sender_scope)
        ring.save(data)
        _audit(ctx.vault, "issue", ctx.initiator["id"], identity)
        return {"id": identity, "key": raw, "principal": safe_slot(slot, data)}


def change_managed(ctx, key_id, req):
    with _gate(ctx.vault):
        ring = ctx.vault._keyring
        data = ring.load()
        caller, target = _target(ctx, data, key_id)
        perms, scope, sender_scope = _requested(ctx.vault, req, caller)
        if caller and (not perms.issubset(grants(target)) or not within(scope, accounts(target))):
            raise HTTPException(403, {"code": "grant_expansion_denied", "message": "Delegates can only narrow managed access."})
        if caller and not within(sender_scope, senders(target)):
            raise HTTPException(403, "Delegates can only narrow sender access.")
        target.update(name=req.name.strip(), permissions=",".join(sorted(perms)), account_ids=account_text(scope), sender_ids=sender_text(sender_scope))
        ring.save(data)
        _audit(ctx.vault, "update", ctx.initiator["id"], key_id)
        return safe_slot(target, data)


def revoke_managed(ctx, key_id, *, rotate=False):
    with _gate(ctx.vault):
        ring = ctx.vault._keyring
        data = ring.load()
        _caller_slot, target = _target(ctx, data, key_id)
        if rotate:
            if effective_slot(data, key_id) is None:
                raise HTTPException(409, {"code": "inactive_key", "message": "Inactive keys cannot be rotated."})
            from nacl.public import PrivateKey, SealedBox
            private = PrivateKey.generate()
            target.update(pubkey=base64.b64encode(bytes(private.public_key)).decode(),
                          fingerprint=ring.fingerprint_for_pubkey(bytes(private.public_key)),
                          sealed_password=base64.b64encode(SealedBox(private.public_key).encrypt(ctx.vault._password.encode())).decode())
            raw = base64.b64encode(bytes(private)).decode()
        else:
            target["revoked"] = True
        ring.save(data)
        _audit(ctx.vault, "rotate" if rotate else "revoke", ctx.initiator["id"], key_id)
        return {"id": key_id, "key": raw} if rotate else {"status": "ok", "id": key_id}


def validate_principal(vault, initiator):
    if initiator.get("type") == "owner":
        return {"permissions": set(PERMISSIONS), "account_ids": None, "sender_ids": None}
    try:
        identity = int(str(initiator["id"]).rsplit("_", 1)[1])
        data = vault._keyring.load()
        slot = effective_slot(data, identity)
        return {"permissions": grants(slot), "account_ids": accounts(slot), "sender_ids": senders(slot),
                "fingerprint": slot.get("fingerprint")} if slot else None
    except (ValueError, KeyError, OSError):
        return None


def install_routes(app, context):
    for prefix in ("/api", "/agent"):
        router = APIRouter(prefix=prefix, tags=["Delegated keys"], route_class=app.router.route_class)
        if prefix == "/agent":
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        @router.get("/keys", response_model=ManagedKeys)
        def keys(request: Request):
            return list_managed(context(request, "manage_keys"))

        @router.post("/keys", status_code=201, response_model=IssuedKey)
        def issue(req: GrantRequest, request: Request):
            return create_managed(context(request, "manage_keys"), req)

        @router.put("/keys/{key_id}", response_model=ManagedKey)
        def update(key_id: int, req: GrantRequest, request: Request):
            return change_managed(context(request, "manage_keys"), key_id, req)

        @router.post("/keys/{key_id}/revoke", response_model=RevokedKey)
        def revoke(key_id: int, request: Request):
            return revoke_managed(context(request, "manage_keys"), key_id)

        @router.post("/keys/{key_id}/rotate", response_model=RotatedKey)
        def rotate(key_id: int, request: Request):
            return revoke_managed(context(request, "manage_keys"), key_id, rotate=True)

        app.include_router(router)
