"""Live delegation ceilings shared by requests, schedules and key administration."""
from __future__ import annotations

PERMISSIONS = frozenset({"read", "sync", "write", "purge", "remote_write",
                         "manage_accounts", "manage_keys", "manage_sync", "backup", "restore", "draft", "send", "import"})


def senders(slot: dict) -> set[str] | None:
    raw = str(slot.get("sender_ids", "")).strip()
    return set(raw.split(",")) if raw else None


def sender_text(scope: set[str] | None) -> str:
    return "" if scope is None else ",".join(sorted(scope)) or "-"


def grants(slot: dict) -> set[str]:
    return set(str(slot.get("permissions", "")).split(",")) & PERMISSIONS


def accounts(slot: dict) -> set[int] | None:
    raw = str(slot.get("account_ids", "")).strip()
    return {int(v) for v in raw.split(",") if v.strip().isdigit()} if raw else None


def account_text(scope: set[int] | None) -> str:
    # An empty effective allow-list must never become the unrestricted sentinel.
    return "" if scope is None else ",".join(str(v) for v in sorted(scope)) or "-"


def within(requested: set[int] | None, ceiling: set[int] | None) -> bool:
    return ceiling is None or requested is not None and requested.issubset(ceiling)


def effective_slot(data: dict, identity: int) -> dict | None:
    slots = {int(s["id"]): s for s in data.get("key_slots", [])}
    slot = slots.get(identity)
    if slot is None:
        return None
    result = dict(slot)
    allowed, scope, sender_scope, seen = set(PERMISSIONS), None, None, set()
    current = slot
    while current is not None:
        cid = int(current["id"])
        if cid in seen or len(seen) >= 16 or current.get("revoked"):
            return None
        seen.add(cid)
        allowed &= grants(current)
        bound = accounts(current)
        if bound is not None:
            scope = set(bound) if scope is None else scope & bound
        sender_bound = senders(current)
        if sender_bound is not None:
            sender_scope = set(sender_bound) if sender_scope is None else sender_scope & sender_bound
        parent = current.get("parent_id")
        if parent is None:
            break
        current = slots.get(int(parent))
        if current is None:
            return None
    result["permissions"] = ",".join(sorted(allowed))
    result["account_ids"] = account_text(scope)
    result["sender_ids"] = sender_text(sender_scope)
    return result


def descendant(data: dict, identity: int, parent: int) -> bool:
    slots = {int(s["id"]): s for s in data.get("key_slots", [])}
    seen = set()
    current = slots.get(identity)
    while current is not None and len(seen) < 16:
        pid = current.get("parent_id")
        if pid is None or int(current["id"]) in seen:
            return False
        seen.add(int(current["id"]))
        if int(pid) == parent:
            return identity != parent
        current = slots.get(int(pid))
    return False


def validate_permissions(values) -> set[str]:
    requested = set(values)
    if not requested or not requested.issubset(PERMISSIONS):
        raise ValueError("Select one or more implemented permissions.")
    return requested
