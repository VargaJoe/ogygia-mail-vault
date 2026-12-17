"""Local organization with atomic revisions and a separate purge protocol.

All state, previews, audits and source tombstones live in SQLCipher. No method
in this module connects to a provider. Purge never forgets the source identity.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request, Security
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from .workspace_store import _json, _now, _rows, _scope, _visible_scope


LOCAL_WRITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_uid_tombstones (
 account_id INTEGER NOT NULL, uid TEXT NOT NULL, purged_at TEXT NOT NULL,
 operation_id TEXT NOT NULL, PRIMARY KEY(account_id,uid)
);
CREATE TRIGGER IF NOT EXISTS local_write_no_reimport BEFORE INSERT ON emails
 WHEN EXISTS(SELECT 1 FROM source_uid_tombstones t
             WHERE t.account_id=NEW.account_id AND t.uid=NEW.uid)
 BEGIN SELECT RAISE(IGNORE); END;
CREATE TABLE IF NOT EXISTS local_write_audit (
 operation_id TEXT PRIMARY KEY, initiator TEXT NOT NULL, action TEXT NOT NULL,
 account_scope TEXT NOT NULL, summary TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS local_purge_previews (
 preview_id TEXT PRIMARY KEY, initiator TEXT NOT NULL, account_scope TEXT NOT NULL,
 selection TEXT NOT NULL, total_bytes INTEGER NOT NULL, created_at TEXT NOT NULL,
 expires_at TEXT NOT NULL, applied_at TEXT, result TEXT
);
CREATE INDEX IF NOT EXISTS local_purge_expiry ON local_purge_previews(expires_at);
CREATE TABLE IF NOT EXISTS local_label_previews (
 preview_id TEXT PRIMARY KEY, initiator TEXT NOT NULL, account_id INTEGER NOT NULL,
 request TEXT NOT NULL, selection TEXT NOT NULL, expires_at TEXT NOT NULL
);
"""

_LOCAL_FIELDS = ("account_id", "folder", "is_read", "is_flagged", "labels",
                 "is_deleted", "trash_previous_folder", "workspace_revision")
_METADATA = "id,account_id,uid,folder,is_read,is_flagged,labels,is_deleted,trash_previous_folder,workspace_revision"
SYSTEM_FOLDERS = {"INBOX", "Trash", "Spam", "Archive", "Sent", "Drafts"}


class LocalWriteError(Exception):
    def __init__(self, status: int, code: str, message: str, **safe: Any):
        self.status = status
        self.detail = {"code": code, "message": message, **safe}
        super().__init__(message)


def revision(value: str | int | None) -> int:
    """Accept the documented integer or quoted revision ETag, never '*'."""
    if value is None:
        raise LocalWriteError(428, "revision_required", "If-Match revision is required.")
    if isinstance(value, bool) or not re.fullmatch(r'(?:\d+|"\d+")', str(value)):
        raise ValueError("If-Match must contain one non-negative message revision")
    return int(str(value).strip('"'))


def _name(value: str, *, label: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("Name must be a string")
    value = value.strip()
    if not value or len(value) > 255 or any(ord(c) < 32 for c in value):
        raise ValueError("Name must contain 1 to 255 printable characters")
    if label and ("," in value or value.startswith(("\\", "/"))):
        raise ValueError("Invalid custom label")
    return value


def _begin(conn: Any) -> None:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except Exception as exc:
        if exc.__class__.__name__ == "OperationalError" and any(x in str(exc).lower() for x in ("locked", "busy")):
            raise LocalWriteError(409, "vault_busy", "The vault is busy. Refresh and try again.") from exc
        raise


class LocalWriteStorageMixin:
    def _init_local_write_schema(self, conn: Any) -> None:
        if "trash_previous_folder" not in {row[1] for row in conn.execute("PRAGMA table_info(emails)")}:
            conn.execute("ALTER TABLE emails ADD COLUMN trash_previous_folder TEXT")
        conn.executescript(LOCAL_WRITE_SCHEMA)
        conn.commit()

    @staticmethod
    def _local_state(message: dict[str, Any]) -> dict[str, Any]:
        return {key: message[key] for key in _LOCAL_FIELDS}

    def _local_message(self, conn: Any, email_id: int, allowed: list[int] | None) -> dict[str, Any]:
        # Do not fetch bodies even to reject an unauthorized mutation.
        rows = _rows(conn.execute(f"SELECT {_METADATA} FROM emails WHERE id=?", (email_id,)))
        if not rows:
            raise KeyError("Message not found")
        message = rows[0]
        if allowed is not None and message["account_id"] not in allowed:
            raise PermissionError("Message is outside the authorized scope")
        return message

    def _local_audit(self, conn: Any, initiator: str, action: str, accounts: list[int], summary: dict[str, Any]) -> str:
        operation_id = uuid.uuid4().hex
        conn.execute("INSERT INTO local_write_audit VALUES(?,?,?,?,?,?)",
                     (operation_id, initiator, action, _json(sorted(set(accounts))), _json(summary), _now()))
        for aid in set(accounts):
            self.append_event("local." + action, account_id=aid,
                              payload={"operation_id": operation_id, "count": summary.get("count", 1)}, _commit=False)
        return operation_id

    def _local_apply_state(self, conn: Any, message: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        """One checked UPDATE; counters and normalized labels in the same transaction."""
        before = self._local_state(message)
        if before == after:
            return before
        aid = message["account_id"]
        if not before["is_deleted"]:
            self._adjust_folder_counts(conn, aid, before["folder"], -1, -int(not before["is_read"]))
            self._adjust_label_usage(conn, aid, self._parse_labels(before["labels"]), -1)
        conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,?,NULL)", (aid, after["folder"]))
        if not after["is_deleted"]:
            self._adjust_folder_counts(conn, aid, after["folder"], 1, int(not after["is_read"]))
        # Label rows include hidden legacy messages; usage counters do not.
        conn.execute("DELETE FROM email_labels WHERE email_id=?", (message["id"],))
        conn.executemany("INSERT INTO email_labels(email_id,account_id,label) VALUES(?,?,?)",
                         [(message["id"], aid, x) for x in self._parse_labels(after["labels"])])
        if not after["is_deleted"]:
            self._adjust_label_usage(conn, aid, self._parse_labels(after["labels"]), 1)
        result = conn.execute("UPDATE emails SET folder=?,is_read=?,is_flagged=?,labels=?,is_deleted=?,"
                              "trash_previous_folder=?,workspace_revision=workspace_revision+1 WHERE id=? AND workspace_revision=?",
                              (after["folder"], after["is_read"], after["is_flagged"], after["labels"], after["is_deleted"],
                               after["trash_previous_folder"], message["id"], before["workspace_revision"]))
        if result.rowcount != 1:
            raise LocalWriteError(409, "mutation_conflict", "Message changed during mutation.")
        after["workspace_revision"] = before["workspace_revision"] + 1
        self.append_event("message.updated", account_id=aid, email_id=message["id"],
                          payload={"revision": after["workspace_revision"]}, _commit=False)
        return after

    def mutate_local_message(self, email_id: int, action: str, value: Any = None, *,
                             expected_revision: str | int | None, account_ids: list[int] | None = None,
                             initiator: str = "owner") -> dict[str, Any]:
        self._require_open()
        allowed = _scope(account_ids)
        conn = self._get_conn()
        _begin(conn)
        try:
            message = self._local_message(conn, email_id, allowed)
            expected = revision(expected_revision)
            if message["workspace_revision"] != expected:
                raise LocalWriteError(412, "revision_stale", "Message changed. Refresh before editing.",
                                      current_revision=message["workspace_revision"])
            before = self._local_state(message)
            after = dict(before)
            fallback = False
            if action in ("read", "flag"):
                if not isinstance(value, bool):
                    raise ValueError("State must be boolean")
                after["is_read" if action == "read" else "is_flagged"] = int(value)
            elif action in ("trash", "move", "spam"):
                destination = "Trash" if action == "trash" else "Spam" if action == "spam" else _name(value)
                if destination == "Trash" and before["folder"] != "Trash":
                    after["trash_previous_folder"] = before["folder"]
                elif destination != "Trash":
                    after["trash_previous_folder"] = None
                after["folder"] = destination
                after["is_deleted"] = 0
            elif action == "restore":
                if before["folder"] != "Trash" and not before["is_deleted"]:
                    raise LocalWriteError(409, "not_in_trash", "Only a Trash or legacy deleted message can be restored.")
                destination = before["trash_previous_folder"]
                exists = destination and conn.execute("SELECT 1 FROM folders WHERE account_id=? AND name=?", (message["account_id"], destination)).fetchone()
                if not exists or destination == "Trash":
                    destination, fallback = "INBOX", True
                after.update(folder=destination, is_deleted=0, trash_previous_folder=None)
            elif action in ("label_add", "label_remove", "labels"):
                labels = self._parse_labels(before["labels"])
                if action == "labels":
                    if not isinstance(value, list):
                        raise ValueError("Labels must be a list")
                    labels = list(dict.fromkeys(_name(x, label=True) for x in value))
                else:
                    label = _name(value, label=True)
                    if action == "label_add" and label not in labels:
                        labels.append(label)
                    if action == "label_remove":
                        labels = [x for x in labels if x != label]
                after["labels"] = ",".join(labels)
            else:
                raise ValueError("Unsupported local mutation")
            after = self._local_apply_state(conn, message, after)
            operation_id = self._local_audit(conn, initiator, action, [message["account_id"]],
                                            {"id": email_id, "before": before, "after": after, "fallback": fallback})
            conn.commit()
            return {"status": "ok", "id": email_id, "operation_id": operation_id,
                    **after, "restore_fallback": fallback}
        except BaseException:
            conn.rollback()
            raise

    def _local_account(self, conn: Any, aid: int, allowed: list[int] | None) -> None:
        if allowed is not None and aid not in allowed:
            raise PermissionError("Account is outside the authorized scope")
        if not conn.execute("SELECT 1 FROM accounts WHERE id=?", (aid,)).fetchone():
            raise KeyError("Account not found")

    def create_local_folder(self, account_id: int, name: str, *, account_ids=None, initiator="owner") -> dict[str, Any]:
        self._require_open()
        name = _name(name)
        conn = self._get_conn()
        _begin(conn)
        try:
            self._local_account(conn, account_id, _scope(account_ids))
            if conn.execute("SELECT 1 FROM folders WHERE account_id=? AND name=?", (account_id, name)).fetchone():
                raise LocalWriteError(409, "folder_exists", "Folder already exists.")
            conn.execute("INSERT INTO folders(account_id,name,imap_name) VALUES(?,?,NULL)", (account_id, name))
            operation_id = self._local_audit(conn, initiator, "folder.created", [account_id], {"name": name})
            conn.commit()
            return {"status": "ok", "name": name, "account_id": account_id, "operation_id": operation_id}
        except BaseException:
            conn.rollback()
            raise

    def _rewrite_local_references(self, conn: Any, aid: int, kind: str, old: str, new: str, policy: str) -> dict[str, Any]:
        """Explicit preserve or update policy; shared views cannot be rewritten partially."""
        if policy not in ("preserve", "update"):
            raise ValueError("reference_policy must be preserve or update")
        touched = {"views": 0, "rules": 0}
        for vid, filters, scope in conn.execute("SELECT id,filters,account_scope FROM saved_views").fetchall():
            selected = json.loads(scope)
            f = json.loads(filters)
            scalar, plural = ("label", "labels") if kind == "label" else ("folder", "folders")
            matches = f.get(scalar) == old or old in f.get(plural, [])
            if not matches or (selected is not None and aid not in selected):
                continue
            if policy == "update":
                if selected != [aid]:
                    raise LocalWriteError(409, "shared_view_reference", "A shared saved view references this name. Choose preserve references or narrow the view first.")
                if f.get(scalar) == old:
                    f[scalar] = new
                if old in f.get(plural, []):
                    f[plural] = list(dict.fromkeys(new if x == old else x for x in f[plural]))
                conn.execute("UPDATE saved_views SET filters=?,updated_at=? WHERE id=?", (_json(f), _now(), vid))
                touched["views"] += 1
        for fid, criteria, action, value in conn.execute("SELECT id,criteria,action,action_value FROM filters WHERE account_id=?", (aid,)).fetchall():
            c = json.loads(criteria)
            changed = False
            if policy == "update":
                field = "label" if kind == "label" else "folder"
                if c.get(field) == old:
                    c[field], changed = new, True
                plural = "labels" if kind == "label" else "folders"
                if old in c.get(plural, []):
                    c[plural] = list(dict.fromkeys(new if x == old else x for x in c[plural]))
                    changed = True
                if value == old and action in (("label", "label_add", "label_remove") if kind == "label" else ("move",)):
                    value, changed = new, True
                if changed:
                    conn.execute("UPDATE filters SET criteria=?,action_value=? WHERE id=?", (_json(c), value, fid))
                    touched["rules"] += 1
        return {"reference_policy": policy, "references_updated": touched}

    def rename_local_folder(self, account_id: int, old_name: str, new_name: str, *, reference_policy="preserve", account_ids=None, initiator="owner") -> dict[str, Any]:
        self._require_open()
        old_name, new_name = _name(old_name), _name(new_name)
        if old_name in SYSTEM_FOLDERS or new_name in SYSTEM_FOLDERS:
            raise LocalWriteError(409, "system_folder", "System folders cannot be renamed or replaced.")
        conn = self._get_conn()
        _begin(conn)
        try:
            self._local_account(conn, account_id, _scope(account_ids))
            if not conn.execute("SELECT 1 FROM folders WHERE account_id=? AND name=?", (account_id, old_name)).fetchone():
                raise KeyError("Folder not found")
            if conn.execute("SELECT 1 FROM folders WHERE account_id=? AND name=?", (account_id, new_name)).fetchone():
                raise LocalWriteError(409, "folder_exists", "Destination folder already exists.")
            references = self._rewrite_local_references(conn, account_id, "folder", old_name, new_name, reference_policy)
            # imap_name and UID are source identities and are intentionally unchanged.
            conn.execute("UPDATE folders SET name=? WHERE account_id=? AND name=?", (new_name, account_id, old_name))
            count = conn.execute("UPDATE emails SET folder=? WHERE account_id=? AND folder=?", (new_name, account_id, old_name)).rowcount
            conn.execute("UPDATE emails SET trash_previous_folder=? WHERE account_id=? AND trash_previous_folder=?", (new_name, account_id, old_name))
            result = {"status": "ok", "account_id": account_id, "old_name": old_name, "new_name": new_name, "count": count, **references}
            result["operation_id"] = self._local_audit(conn, initiator, "folder.renamed", [account_id], result)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise

    def preview_local_label(self, account_id: int, old_name: str, new_name: str, *, merge=False, reference_policy="preserve", account_ids=None, initiator="owner") -> dict[str, Any]:
        self._require_open()
        old_name, new_name = _name(old_name, label=True), _name(new_name, label=True)
        if old_name == new_name:
            raise LocalWriteError(409, "same_label", "Source and destination labels must differ.")
        if reference_policy not in ("preserve", "update"):
            raise ValueError("Invalid reference policy")
        conn = self._get_conn()
        _begin(conn)
        try:
            self._local_account(conn, account_id, _scope(account_ids))
            rows = conn.execute("SELECT e.id,e.workspace_revision FROM emails e JOIN email_labels l ON l.email_id=e.id WHERE e.account_id=? AND l.label=? ORDER BY e.id LIMIT 1001", (account_id, old_name)).fetchall()
            if not rows:
                raise KeyError("Label not found")
            if len(rows) > 1000:
                raise ValueError("Label change exceeds the 1000-message preview bound")
            target = conn.execute("SELECT 1 FROM email_labels WHERE account_id=? AND label=? LIMIT 1", (account_id, new_name)).fetchone()
            if bool(target) != bool(merge):
                raise LocalWriteError(409, "label_destination", "Choose rename for a new destination or merge for an existing label.")
            preview_id = uuid.uuid4().hex
            expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
            captured = [{"id": row[0], "revision": row[1]} for row in rows]
            data = {"old_name": old_name, "new_name": new_name, "merge": merge, "reference_policy": reference_policy}
            conn.execute("DELETE FROM local_label_previews WHERE expires_at<?", (datetime.now(timezone.utc).isoformat(),))
            conn.execute("INSERT INTO local_label_previews VALUES(?,?,?,?,?,?)", (preview_id, initiator, account_id, _json(data), _json(captured), expiry))
            conn.commit()
            return {"preview_id": preview_id, "count": len(rows), "account_id": account_id, "items": captured, "expires_at": expiry, **data}
        except BaseException:
            conn.rollback()
            raise

    def rename_local_label(self, account_id: int, old_name: str, new_name: str, *, merge=False, reference_policy="preserve", account_ids=None, initiator="owner", preview_id=None) -> dict[str, Any]:
        self._require_open()
        old_name, new_name = _name(old_name, label=True), _name(new_name, label=True)
        if old_name == new_name:
            raise LocalWriteError(409, "same_label", "Source and destination labels must differ.")
        conn = self._get_conn()
        _begin(conn)
        try:
            self._local_account(conn, account_id, _scope(account_ids))
            messages = _rows(conn.execute(f"SELECT {_METADATA} FROM emails WHERE account_id=? AND id IN (SELECT email_id FROM email_labels WHERE account_id=? AND label=?) ORDER BY id LIMIT 1001", (account_id, account_id, old_name)))
            if not messages:
                if preview_id:
                    raise LocalWriteError(409, "preview_stale", "Label selection changed. Create a new preview.")
                raise KeyError("Label not found")
            if len(messages) > 1000:
                raise ValueError("Label change exceeds the 1000-message preview bound")
            if preview_id is not None:
                preview = conn.execute("SELECT initiator,account_id,request,selection,expires_at FROM local_label_previews WHERE preview_id=?", (preview_id,)).fetchone()
                if not preview or preview[0] != initiator:
                    raise KeyError("Label preview not found")
                expected = {"old_name": old_name, "new_name": new_name, "merge": merge, "reference_policy": reference_policy}
                captured = [{"id": m["id"], "revision": m["workspace_revision"]} for m in messages]
                if preview[1] != account_id or json.loads(preview[2]) != expected or json.loads(preview[3]) != captured:
                    raise LocalWriteError(409, "preview_stale", "Label selection changed. Create a new preview.")
                if datetime.fromisoformat(preview[4]) <= datetime.now(timezone.utc):
                    raise LocalWriteError(409, "preview_expired", "Create a new label preview.")
            target = conn.execute("SELECT 1 FROM email_labels WHERE account_id=? AND label=? LIMIT 1", (account_id, new_name)).fetchone()
            if target and not merge:
                raise LocalWriteError(409, "label_exists", "Destination label exists. Use merge.")
            if merge and not target:
                raise LocalWriteError(409, "label_missing", "Merge requires an existing destination label.")
            references = self._rewrite_local_references(conn, account_id, "label", old_name, new_name, reference_policy)
            for message in messages:
                after = self._local_state(message)
                labels = list(dict.fromkeys(new_name if x == old_name else x for x in self._parse_labels(after["labels"])))
                after["labels"] = ",".join(labels)
                self._local_apply_state(conn, message, after)
            result = {"status": "ok", "account_id": account_id, "old_name": old_name, "new_name": new_name,
                      "count": len(messages), "merged": merge, **references}
            result["operation_id"] = self._local_audit(conn, initiator, "label.merged" if merge else "label.renamed", [account_id], result)
            if preview_id:
                conn.execute("DELETE FROM local_label_previews WHERE preview_id=?", (preview_id,))
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise

    @staticmethod
    def _purge_size(conn: Any, email_id: int) -> int:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(emails)")}
        fields = ["body", "html_body", "raw_headers"] + (["raw_mime"] if "raw_mime" in columns else [])
        expression = "+".join(f"COALESCE(length(CAST({x} AS BLOB)),0)" for x in fields)
        size = conn.execute(f"SELECT {expression} FROM emails WHERE id=?", (email_id,)).fetchone()
        raw = 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='email_original_mime'").fetchone():
            raw = int(conn.execute("SELECT COALESCE(SUM(length(mime)),0) FROM email_original_mime WHERE email_id=?", (email_id,)).fetchone()[0])
        return int(size[0]) + raw + int(conn.execute("SELECT COALESCE(SUM(length(data)),0) FROM attachments WHERE email_id=?", (email_id,)).fetchone()[0])

    def preview_local_purge(self, data: dict[str, Any], *, account_ids=None, initiator="owner", ttl_seconds=600) -> dict[str, Any]:
        self._require_open()
        maximum, max_bytes = data.get("max_items", 1000), data.get("max_bytes", 512 * 1024 * 1024)
        if isinstance(maximum, bool) or not isinstance(maximum, int) or not 1 <= maximum <= 1000:
            raise ValueError("max_items must be between 1 and 1000")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= 1024**4:
            raise ValueError("Invalid max_bytes")
        allowed = _scope(account_ids)
        conn = self._get_conn()
        _begin(conn)
        try:
            explicit = data.get("message_ids")
            mode = data.get("mode", "selected")
            if mode == "selected":
                if not isinstance(explicit, list) or not explicit or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in explicit):
                    raise ValueError("A nonempty message_ids selection is required")
                ids = sorted(set(explicit))
                if len(ids) > maximum:
                    raise ValueError("Selection exceeds max_items")
                messages = [self._local_message(conn, eid, allowed) for eid in ids]
            elif mode in ("trash", "retention"):
                if explicit is not None:
                    raise ValueError("Choose a mode or explicit message_ids")
                requested = data.get("account_id")
                accounts = allowed
                if requested is not None:
                    self._local_account(conn, requested, allowed)
                    accounts = [requested]
                params: list[Any] = []
                where = "folder='Trash'"
                if accounts is not None:
                    where += " AND account_id IN (" + (",".join("?" for _ in accounts) or "NULL") + ")"
                    params.extend(accounts)
                if mode == "retention":
                    cutoff = data.get("older_than")
                    if not isinstance(cutoff, str):
                        raise ValueError("Retention requires an ISO older_than date")
                    try:
                        cutoff_dt = datetime.fromisoformat(cutoff.replace("Z", "+00:00"))
                        if cutoff_dt.tzinfo is None:
                            cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
                    except ValueError as exc:
                        raise ValueError("Invalid retention date") from exc
                    if cutoff_dt > datetime.now(timezone.utc):
                        raise ValueError("Retention cutoff cannot be in the future")
                    where += " AND julianday(received_date)<julianday(?)"
                    params.append(cutoff_dt.isoformat())
                messages = _rows(conn.execute(f"SELECT {_METADATA} FROM emails WHERE {where} ORDER BY id LIMIT ?", (*params, maximum + 1)))
                if len(messages) > maximum:
                    raise ValueError("Selection exceeds max_items; narrow account or use explicit IDs")
            else:
                raise ValueError("Invalid purge mode")
            selection = [{"id": m["id"], "account_id": m["account_id"], "uid": m["uid"],
                          "revision": m["workspace_revision"], "bytes": self._purge_size(conn, m["id"])} for m in messages]
            total = sum(x["bytes"] for x in selection)
            if total > max_bytes:
                raise ValueError("Selection exceeds max_bytes")
            preview_id, now = uuid.uuid4().hex, datetime.now(timezone.utc)
            expiry = (now + timedelta(seconds=max(1, min(ttl_seconds, 600)))).isoformat()
            accounts = sorted({x["account_id"] for x in selection})
            conn.execute("DELETE FROM local_purge_previews WHERE expires_at<? AND applied_at IS NULL", (now.isoformat(),))
            conn.execute("INSERT INTO local_purge_previews(preview_id,initiator,account_scope,selection,total_bytes,created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
                         (preview_id, initiator, _json(accounts), _json(selection), total, now.isoformat(), expiry))
            conn.commit()
            return {"preview_id": preview_id, "count": len(selection), "total_bytes": total, "account_scope": accounts,
                    "items": [{k: v for k, v in x.items() if k != "uid"} for x in selection],
                    "expires_at": expiry, "identity_policy": "retain_tombstone", "irreversible": True}
        except BaseException:
            conn.rollback()
            raise

    def apply_local_purge(self, preview_id: str, *, account_ids=None, initiator="owner") -> dict[str, Any]:
        self._require_open()
        conn = self._get_conn()
        conn.execute("PRAGMA secure_delete=ON")
        _begin(conn)
        try:
            row = conn.execute("SELECT initiator,account_scope,selection,total_bytes,expires_at,applied_at,result FROM local_purge_previews WHERE preview_id=?", (preview_id,)).fetchone()
            if not row or row[0] != initiator:
                raise KeyError("Purge preview not found")
            if not _visible_scope(json.loads(row[1]), _scope(account_ids)):
                raise PermissionError("Preview is outside the current authorized scope")
            if row[5]:
                conn.rollback()
                return {**json.loads(row[6]), "replayed": True}
            if datetime.fromisoformat(row[4]) <= datetime.now(timezone.utc):
                raise LocalWriteError(409, "preview_expired", "Create a new purge preview.")
            selection = json.loads(row[2])
            messages = []
            for item in selection:
                try:
                    m = self._local_message(conn, item["id"], _scope(account_ids))
                except KeyError as exc:
                    raise LocalWriteError(409, "preview_stale", "A selected message no longer exists. Create a new preview.") from exc
                if m["workspace_revision"] != item["revision"] or m["account_id"] != item["account_id"] or m["uid"] != item["uid"] or self._purge_size(conn, m["id"]) != item["bytes"]:
                    raise LocalWriteError(409, "preview_stale", "A selected message changed. Create a new preview.")
                messages.append(m)
            result = {"status": "ok", "preview_id": preview_id, "count": len(messages), "total_bytes": row[3],
                      "message_ids": [m["id"] for m in messages], "identity_policy": "retain_tombstone", "replayed": False}
            operation_id = self._local_audit(conn, initiator, "purged", json.loads(row[1]), result)
            has_raw = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='email_original_mime'").fetchone()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='read_exports'").fetchone():
                # Prepared exports contain content copies. Revoke downloads
                # whose captured selection contains a purged source message.
                for m in messages:
                    conn.execute("DELETE FROM read_exports WHERE EXISTS(SELECT 1 FROM json_each(read_exports.manifest) WHERE json_extract(value,'$.id')=?)", (m["id"],))
            for m in messages:
                conn.execute("INSERT OR IGNORE INTO source_uid_tombstones VALUES(?,?,?,?)", (m["account_id"], m["uid"], _now(), operation_id))
                if not m["is_deleted"]:
                    self._adjust_folder_counts(conn, m["account_id"], m["folder"], -1, -int(not m["is_read"]))
                    self._adjust_label_usage(conn, m["account_id"], self._parse_labels(m["labels"]), -1)
                conn.execute("DELETE FROM email_labels WHERE email_id=?", (m["id"],))
                conn.execute("DELETE FROM attachments WHERE email_id=?", (m["id"],))
                if has_raw:
                    conn.execute("DELETE FROM email_original_mime WHERE email_id=?", (m["id"],))
                conn.execute("DELETE FROM emails WHERE id=?", (m["id"],))
            result["operation_id"] = operation_id
            conn.execute("UPDATE local_purge_previews SET applied_at=?,result=? WHERE preview_id=?", (_now(), _json(result), preview_id))
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise

    def list_local_audit(self, *, account_ids=None, limit=100) -> list[dict[str, Any]]:
        self._require_open()
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Invalid audit limit")
        result = []
        for row in _rows(self._get_conn().execute("SELECT * FROM local_write_audit ORDER BY created_at DESC,operation_id DESC")):
            row["account_scope"] = json.loads(row["account_scope"])
            if _visible_scope(row["account_scope"], _scope(account_ids)):
                row["summary"] = json.loads(row["summary"])
                result.append(row)
                if len(result) == limit:
                    break
        return result


def _call(fn: Callable, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LocalWriteError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _actor(ctx: Any) -> str:
    return ctx.initiator["type"] + ":" + ctx.initiator["id"]


def mutate_route(ctx: Any, request: Request, email_id: int, action: str, value=None):
    return _call(ctx.vault.mutate_local_message, email_id, action, value,
                 expected_revision=request.headers.get("if-match"), account_ids=ctx.allowed_account_ids, initiator=_actor(ctx))


class FolderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int = Field(ge=0)
    name: str


class RenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int = Field(ge=0)
    old_name: str
    new_name: str
    reference_policy: Literal["preserve", "update"] = "preserve"
    preview_id: str | None = Field(default=None, max_length=64)


class LabelPreviewRequest(RenameRequest):
    merge: bool = False


class PurgePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["selected", "trash", "retention"] = "selected"
    message_ids: list[int] | None = None
    account_id: int | None = Field(default=None, ge=0)
    older_than: str | None = None
    max_items: int = Field(default=1000, ge=1, le=1000)
    max_bytes: int = Field(default=512 * 1024 * 1024, ge=1, le=1024**4)


class PurgeApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(min_length=1, max_length=64)


class LocalMutationResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str
    id: int
    workspace_revision: int
    operation_id: str
    restore_fallback: bool = False


class LocalResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str
    operation_id: str


class PurgePreviewResult(BaseModel):
    preview_id: str
    count: int
    total_bytes: int
    account_scope: list[int]
    items: list[dict[str, int]]
    expires_at: str
    identity_policy: Literal["retain_tombstone"]
    irreversible: bool


def install_routes(app: FastAPI, context: Callable) -> None:
    for prefix in ("/api", "/agent"):
        router = APIRouter(prefix=prefix, tags=["Local mail organization"], route_class=app.router.route_class,
                           responses={403: {"description": "Permission or account scope denied"},
                                      409: {"description": "Structural conflict or stale preview"},
                                      412: {"description": "Stale message revision"},
                                      428: {"description": "If-Match revision required"}})
        if prefix == "/agent":
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        @router.post("/local-folders", response_model=LocalResult)
        def create_folder(req: FolderCreate, request: Request):
            ctx = context(request, "write")
            return _call(ctx.vault.create_local_folder, req.account_id, req.name, account_ids=ctx.allowed_account_ids, initiator=_actor(ctx))

        @router.post("/local-folders/rename", response_model=LocalResult)
        def rename_folder(req: RenameRequest, request: Request):
            ctx = context(request, "write")
            return _call(ctx.vault.rename_local_folder, req.account_id, req.old_name, req.new_name,
                         reference_policy=req.reference_policy, account_ids=ctx.allowed_account_ids, initiator=_actor(ctx))

        @router.post("/labels/rename", response_model=LocalResult)
        def rename_label(req: RenameRequest, request: Request):
            ctx = context(request, "write")
            if not req.preview_id:
                raise HTTPException(428, {"code": "preview_required", "message": "Create a bounded label preview first."})
            return _call(ctx.vault.rename_local_label, req.account_id, req.old_name, req.new_name,
                         reference_policy=req.reference_policy, account_ids=ctx.allowed_account_ids, initiator=_actor(ctx), preview_id=req.preview_id)

        @router.post("/labels/merge", response_model=LocalResult)
        def merge_label(req: RenameRequest, request: Request):
            ctx = context(request, "write")
            if not req.preview_id:
                raise HTTPException(428, {"code": "preview_required", "message": "Create a bounded label preview first."})
            return _call(ctx.vault.rename_local_label, req.account_id, req.old_name, req.new_name, merge=True,
                         reference_policy=req.reference_policy, account_ids=ctx.allowed_account_ids, initiator=_actor(ctx), preview_id=req.preview_id)

        @router.post("/labels/preview")
        def label_preview(req: LabelPreviewRequest, request: Request):
            ctx = context(request, "write")
            return _call(ctx.vault.preview_local_label, req.account_id, req.old_name, req.new_name, merge=req.merge,
                         reference_policy=req.reference_policy, account_ids=ctx.allowed_account_ids, initiator=_actor(ctx))

        @router.patch("/messages/{email_id}/trash", response_model=LocalMutationResult)
        def trash(email_id: int, request: Request):
            return mutate_route(context(request, "write"), request, email_id, "trash")

        @router.post("/messages/{email_id}/restore", response_model=LocalMutationResult)
        def restore(email_id: int, request: Request):
            return mutate_route(context(request, "write"), request, email_id, "restore")

        @router.post("/purge/preview", response_model=PurgePreviewResult)
        def preview(req: PurgePreviewRequest, request: Request):
            ctx = context(request, "purge")
            return _call(ctx.vault.preview_local_purge, req.model_dump(exclude_none=True),
                         account_ids=ctx.allowed_account_ids, initiator=_actor(ctx))

        @router.post("/purge/apply", response_model=LocalResult)
        def apply(req: PurgeApplyRequest, request: Request):
            ctx = context(request, "purge")
            return _call(ctx.vault.apply_local_purge, req.preview_id, account_ids=ctx.allowed_account_ids, initiator=_actor(ctx))

        @router.get("/local-audit")
        def audit(request: Request, limit: int = 100):
            ctx = context(request, "read")
            return {"operations": _call(ctx.vault.list_local_audit, account_ids=ctx.allowed_account_ids, limit=limit)}

        app.include_router(router)
