"""Encrypted workspace queries, reversible changes and change-feed persistence.

All tables live in the existing SQLCipher connection.  LIKE is the portable
fallback for substring search: no unencrypted external search index is created.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from typing import Any


_LIST_METADATA_INDEX = """
CREATE INDEX IF NOT EXISTS idx_workspace_list_metadata ON emails(
 id,account_id,uid,folder,subject,sender,recipients,cc,date,received_date,
 is_read,is_flagged,has_attachments,labels,is_deleted,message_id,in_reply_to,
 references_,workspace_revision
);
"""

WORKSPACE_SCHEMA = """
CREATE TABLE IF NOT EXISTS saved_views (
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT '', filters TEXT NOT NULL,
 account_scope TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_operations (
 operation_id TEXT PRIMARY KEY, initiator TEXT NOT NULL, idempotency_key TEXT,
 request_hash TEXT NOT NULL, account_scope TEXT NOT NULL, result TEXT NOT NULL,
 changes TEXT NOT NULL, created_at TEXT NOT NULL, undone_at TEXT,
 UNIQUE(initiator, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_workspace_operations_date ON workspace_operations(created_at DESC,operation_id DESC);
CREATE TABLE IF NOT EXISTS workspace_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, account_id INTEGER,
 email_id INTEGER, payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workspace_event_scope ON workspace_events(account_id,id);
CREATE TABLE IF NOT EXISTS sync_jobs (job_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mailbox_roles (
 account_id INTEGER NOT NULL, role TEXT NOT NULL, mailbox TEXT NOT NULL,
 source TEXT NOT NULL DEFAULT 'fallback', PRIMARY KEY(account_id,role,source)
);
CREATE TABLE IF NOT EXISTS email_thread_tokens (
 email_id INTEGER NOT NULL, account_id INTEGER NOT NULL, token TEXT NOT NULL,
 PRIMARY KEY(email_id,token)
);
CREATE INDEX IF NOT EXISTS idx_thread_token_scope ON email_thread_tokens(account_id,token,email_id);
CREATE INDEX IF NOT EXISTS idx_workspace_all_dates ON emails(is_deleted,COALESCE(NULLIF(date,''),received_date) DESC,id DESC);
CREATE INDEX IF NOT EXISTS idx_workspace_account_dates ON emails(account_id,is_deleted,COALESCE(NULLIF(date,''),received_date) DESC,id DESC);
CREATE INDEX IF NOT EXISTS idx_workspace_folder_dates ON emails(account_id,folder,is_deleted,COALESCE(NULLIF(date,''),received_date) DESC,id DESC);
CREATE INDEX IF NOT EXISTS idx_workspace_global_folder_dates ON emails(folder,is_deleted,COALESCE(NULLIF(date,''),received_date) DESC,id DESC);
CREATE INDEX IF NOT EXISTS idx_workspace_search_metadata ON emails(
 is_deleted,COALESCE(NULLIF(date,''),received_date) DESC,id DESC,
 account_id,folder,subject,sender,recipients,cc,is_read,is_flagged,has_attachments
);
CREATE TRIGGER IF NOT EXISTS workspace_email_insert AFTER INSERT ON emails BEGIN
 INSERT INTO workspace_events(kind,account_id,email_id,created_at)
 VALUES('message.imported',NEW.account_id,NEW.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
END;
CREATE TRIGGER IF NOT EXISTS workspace_email_update AFTER UPDATE ON emails
 WHEN NEW.workspace_revision=OLD.workspace_revision BEGIN
 UPDATE emails SET workspace_revision=OLD.workspace_revision+1 WHERE id=NEW.id;
 INSERT INTO workspace_events(kind,account_id,email_id,created_at)
 VALUES('message.updated',NEW.account_id,NEW.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
END;
CREATE TRIGGER IF NOT EXISTS workspace_email_delete AFTER DELETE ON emails BEGIN
 DELETE FROM email_thread_tokens WHERE email_id=OLD.id;
 INSERT INTO workspace_events(kind,account_id,email_id,created_at)
 VALUES('message.deleted',OLD.account_id,OLD.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
END;
CREATE TRIGGER IF NOT EXISTS workspace_event_retention AFTER INSERT ON workspace_events BEGIN
 DELETE FROM workspace_events WHERE id <= NEW.id-10000;
END;
"""

_DATE = "COALESCE(NULLIF(e.date,''),e.received_date)"
_SUMMARY = """e.id,e.account_id,e.uid,e.folder,e.subject,e.sender,e.recipients,e.cc,
e.date,e.received_date,e.is_read,e.is_flagged,e.has_attachments,e.labels,
e.is_deleted,e.message_id,e.in_reply_to,e.references_,e.workspace_revision,
a.name AS account_name"""
_FILTER_KEYS = frozenset({
    "account_id", "account_ids", "folder", "folders", "all_folders", "include_deleted",
    "search", "search_body", "body", "search_from", "sender", "search_to", "recipient",
    "search_subject", "subject", "search_account", "search_date", "date_from", "date_to",
    "is_read", "read", "is_flagged", "star", "label", "labels", "has_attachment",
    "has_attachments", "sort",
})
_ACTIONS = {"read", "unread", "star", "unstar", "move", "label_add", "label_remove"}
_STATE_KEYS = ("account_id", "folder", "is_read", "is_flagged", "labels", "workspace_revision", "trash_previous_folder")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _rows(cursor: Any) -> list[dict[str, Any]]:
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _ids(value: Any) -> list[int]:
    if not isinstance(value, (list, tuple, set)) or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in value):
        raise ValueError("Account/message IDs must be a list of non-negative integers")
    return sorted(set(value))


def _scope(account_ids: list[int] | None) -> list[int] | None:
    return None if account_ids is None else _ids(account_ids)


def _visible_scope(saved: list[int] | None, allowed: list[int] | None) -> bool:
    return allowed is None or (saved is not None and set(saved).issubset(allowed))


def _tokens(value: str | None) -> set[str]:
    # Message-ID tokens are compared exactly, never as substring/dedup keys.
    return set(re.findall(r"<[^<>\s]+>", value or "")) or set((value or "").split())


class WorkspaceStorageMixin:
    def _list_metadata_index_ready(self, conn: Any) -> bool:
        # Check the current snapshot, not a process cache: a background CREATE
        # becomes usable only after its transaction commits.
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_workspace_list_metadata'").fetchone() is not None

    def _ensure_list_metadata_index(self, conn: Any) -> None:
        # Only the cancellable background index worker calls this. Index
        # creation can traverse gigabytes of encrypted message overflow pages.
        if conn.in_transaction:
            raise RuntimeError("Metadata index build requires an independent transaction")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(_LIST_METADATA_INDEX)
            conn.execute("DELETE FROM vault_meta WHERE key='workspace_list_metadata_error'")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def _init_workspace_schema(self, conn: Any, *, backfill: bool = False) -> None:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(emails)")}
        if "workspace_revision" not in columns:
            conn.execute("ALTER TABLE emails ADD COLUMN workspace_revision INTEGER NOT NULL DEFAULT 0")
        conn.executescript(WORKSPACE_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO vault_meta(key,value) VALUES('workspace_cursor_secret',?)", (secrets.token_hex(32),))
        if backfill:
            for row in conn.execute("SELECT id,account_id,message_id,in_reply_to,references_ FROM emails").fetchall():
                self._index_thread_tokens(conn, *row)
            # Repair old rule writes which bypassed the normalized label index.
            conn.execute("DELETE FROM email_labels")
            conn.execute("DELETE FROM label_usage")
            for eid, aid, labels, deleted in conn.execute("SELECT id,account_id,labels,is_deleted FROM emails").fetchall():
                self._replace_email_labels(conn, eid, aid, [], self._parse_labels(labels), bool(deleted))
            conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) SELECT account_id,folder,folder FROM emails")
            conn.execute("UPDATE folders SET message_count=(SELECT COUNT(*) FROM emails e WHERE e.account_id=folders.account_id AND e.folder=folders.name AND e.is_deleted=0),unread_count=(SELECT COUNT(*) FROM emails e WHERE e.account_id=folders.account_id AND e.folder=folders.name AND e.is_deleted=0 AND e.is_read=0)")
        conn.execute("INSERT OR REPLACE INTO vault_meta(key,value) VALUES('schema_version','16')")
        conn.commit()

    def clone_open(self) -> Any:
        """An independent open handle for a worker surviving owner UI lock."""
        self._require_open()
        clone = type(self)(self.vault_path)
        clone.open(self._password)
        return clone

    def _index_thread_tokens(self, conn: Any, email_id: int, account_id: int, message_id: str, in_reply_to: str, references_: str) -> None:
        values = _tokens(message_id) | _tokens(in_reply_to) | _tokens(references_)
        conn.executemany("INSERT OR IGNORE INTO email_thread_tokens(email_id,account_id,token) VALUES(?,?,?)", [(email_id, account_id, token) for token in values])

    def _validated_filters(self, filters: dict[str, Any] | None, account_ids: list[int] | None) -> tuple[dict[str, Any], list[int] | None]:
        if filters is not None and not isinstance(filters, dict):
            raise ValueError("Filters must be an object")
        f = {key: value for key, value in (filters or {}).items() if value is not None}
        unknown = set(f) - _FILTER_KEYS
        if unknown:
            raise ValueError("Unknown filters: " + ", ".join(sorted(unknown)))
        allowed = _scope(account_ids)
        requested = _ids(f["account_ids"]) if "account_ids" in f else None
        if "account_id" in f:
            aid = f["account_id"]
            if isinstance(aid, bool) or not isinstance(aid, int) or aid < 0:
                raise ValueError("Invalid account_id")
            requested = [aid] if requested is None else sorted(set(requested) & {aid})
        if allowed is not None and requested is not None and not set(requested).issubset(allowed):
            raise PermissionError("Requested account is outside the authorized scope")
        selected = allowed if requested is None else requested
        for field in ("all_folders", "include_deleted", "is_read", "read", "is_flagged", "star", "has_attachment", "has_attachments"):
            if field in f and not isinstance(f[field], bool):
                raise ValueError(field + " must be a boolean")
        for field in ("folders", "labels"):
            if field in f and (not isinstance(f[field], list) or any(not isinstance(x, str) or not x.strip() for x in f[field])):
                raise ValueError(field + " must be a list of nonempty strings")
        for field in _FILTER_KEYS - {"account_id", "account_ids", "folders", "labels", "all_folders", "include_deleted", "is_read", "read", "is_flagged", "star", "has_attachment", "has_attachments"}:
            if field in f and not isinstance(f[field], str):
                raise ValueError(field + " must be a string")
        if f.get("sort", "date_desc") not in ("date_desc", "date_asc"):
            raise ValueError("Unsupported sort")
        return f, selected

    def _query_where(self, filters: dict[str, Any] | None, account_ids: list[int] | None) -> tuple[str, list[Any], dict[str, Any], list[int] | None]:
        f, selected = self._validated_filters(filters, account_ids)
        terms = ["1=1"]
        params: list[Any] = []
        if selected is not None:
            terms.append("e.account_id IN (" + ",".join("?" for _ in selected) + ")" if selected else "0=1")
            params.extend(selected)
        if not f.get("include_deleted", False):
            terms.append("e.is_deleted=0")
        labels = f.get("labels", []) + ([f["label"]] if f.get("label") else [])
        # Labels are smart folders across physical folders unless explicitly scoped.
        if "folders" in f:
            folders = f["folders"]
            terms.append("e.folder IN (" + ",".join("?" for _ in folders) + ")" if folders else "0=1")
            params.extend(folders)
        elif not f.get("all_folders", False) and not labels:
            terms.append("e.folder=?")
            params.append(f.get("folder", "INBOX"))
        elif "folder" in f and not f.get("all_folders", False):
            terms.append("e.folder=?")
            params.append(f["folder"])
        for label in sorted(set(labels)):
            terms.append("EXISTS(SELECT 1 FROM email_labels el WHERE el.email_id=e.id AND el.label=?)")
            params.append(label)
        for names, column in ((("is_read", "read"), "e.is_read"), (("is_flagged", "star"), "e.is_flagged"), (("has_attachment", "has_attachments"), "e.has_attachments")):
            key = next((key for key in names if key in f), None)
            if key:
                terms.append(column + "=?")
                params.append(int(f[key]))
        def like(columns: list[str], value: str) -> None:
            terms.append("(" + " OR ".join(column + " LIKE ? ESCAPE '\\'" for column in columns) + ")")
            literal = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.extend(["%" + literal + "%"] * len(columns))
        if f.get("search"):
            like(["e.subject", "e.sender", "e.recipients", "e.cc", "a.name", _DATE], f["search"])
        for names, columns in ((("body", "search_body"), ["e.body"]), (("sender", "search_from"), ["e.sender"]), (("recipient", "search_to"), ["e.recipients", "e.cc"]), (("subject", "search_subject"), ["e.subject"]), (("search_account",), ["a.name"]), (("search_date",), [_DATE])):
            key = next((key for key in names if f.get(key)), None)
            if key:
                like(columns, f[key])
        for name, op in (("date_from", ">="), ("date_to", "<=")):
            if f.get(name):
                value = f[name]
                try:
                    datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ValueError("Invalid " + name) from exc
                if name == "date_to" and len(value) == 10:
                    value += "T23:59:59.999999"
                terms.append(_DATE + op + "?")
                params.append(value)
        return " AND ".join(terms), params, f, selected

    def _encode_cursor(self, kind: str, data: dict[str, Any]) -> str:
        from nacl.secret import SecretBox

        payload = _json({"kind": kind, **data}).encode()
        # Fixed-size padding also hides sequence digit-count changes from
        # restricted consumers observing only events in their own accounts.
        payload += b"\x00" * (-len(payload) % 256)
        secret = bytes.fromhex(self.get_meta("workspace_cursor_secret"))
        # Encrypt sequence positions too: scoped agents cannot infer activity
        # in other accounts by decoding a shared global event sequence.
        return base64.urlsafe_b64encode(bytes(SecretBox(secret).encrypt(payload))).decode().rstrip("=")

    def _decode_cursor(self, token: str, kind: str) -> dict[str, Any]:
        from nacl.secret import SecretBox

        try:
            if not isinstance(token, str) or len(token) > 8192:
                raise ValueError()
            value = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            secret = bytes.fromhex(self.get_meta("workspace_cursor_secret"))
            payload = SecretBox(secret).decrypt(value)
            data = json.loads(payload.rstrip(b"\x00"))
            if data["kind"] != kind:
                raise ValueError()
            return data
        except Exception as exc:
            raise ValueError("Invalid or incompatible cursor") from exc

    @contextmanager
    def _workspace_read_snapshot(self):
        conn = self._get_conn()
        owned = not conn.in_transaction
        if owned:
            conn.execute("BEGIN")
        try:
            yield
        finally:
            if owned:
                conn.rollback()

    @staticmethod
    def _query_source(filters: dict[str, Any], selected: list[int] | None) -> str:
        """Keep scope/count/order on covering indexes before decrypting bodies.

        The cursor's rowid ceiling can otherwise make SQLite choose its narrow
        deletion index, decrypt every matching row and sort whole email bodies.
        This portable index choice also covers multi-account IN predicates.
        """
        labels = filters.get("label") or filters.get("labels")
        folder_scope = "folders" in filters or (not filters.get("all_folders", False) and (not labels or "folder" in filters))
        metadata_filter = any(key in filters for key in ("search", "sender", "search_from", "recipient", "search_to", "subject", "search_subject", "search_account", "is_read", "read", "is_flagged", "star", "has_attachment", "has_attachments"))
        if metadata_filter:
            index = "idx_workspace_search_metadata"
        elif selected is not None:
            index = "idx_workspace_folder_dates" if folder_scope else "idx_workspace_account_dates"
        else:
            index = "idx_workspace_global_folder_dates" if folder_scope else "idx_workspace_all_dates"
        source = " FROM emails e INDEXED BY " + index
        if filters.get("search") or filters.get("search_account"):
            source += " LEFT JOIN accounts a ON a.id=e.account_id"
        return source + " WHERE "

    def query_messages(self, filters: dict[str, Any] | None = None, *, account_ids: list[int] | None = None, limit: int = 100, cursor: str | None = None, offset: int = 0) -> dict[str, Any]:
        with self._workspace_read_snapshot():
            return self._query_messages(filters, account_ids=account_ids, limit=limit, cursor=cursor, offset=offset)

    def _query_messages(self, filters: dict[str, Any] | None = None, *, account_ids: list[int] | None = None, limit: int = 100, cursor: str | None = None, offset: int = 0) -> dict[str, Any]:
        self._require_open()
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5001 or not isinstance(offset, int) or offset < 0:
            raise ValueError("Invalid pagination bounds")
        if cursor and offset:
            raise ValueError("Cursor and offset cannot be combined")
        where, params, f, selected = self._query_where(filters, account_ids)
        fingerprint = hashlib.sha256(_json([f, selected]).encode()).hexdigest()
        conn = self._get_conn()
        maximum = conn.execute("SELECT COALESCE(MAX(id),0) FROM emails").fetchone()[0]
        previous = self._decode_cursor(cursor, "messages") if cursor else None
        if previous:
            if previous.get("scope") != fingerprint:
                raise ValueError("Cursor does not match this query/account scope")
            maximum = previous["maximum"]
        where += " AND e.id<=?"
        params.append(maximum)
        base = self._query_source(f, selected)
        total = int(conn.execute("SELECT COUNT(*)" + base + where, params).fetchone()[0])
        ascending = f.get("sort", "date_desc") == "date_asc"
        if previous:
            comparator = ">" if ascending else "<"
            where += f" AND ({_DATE}{comparator}? OR ({_DATE}=? AND e.id{comparator}?))"
            params.extend([previous["date"], previous["date"], previous["id"]])
        order = "ASC" if ascending else "DESC"
        page_ids = "SELECT e.id" + base + where + f" ORDER BY {_DATE} {order},e.id {order} LIMIT ? OFFSET ?"
        metadata_index = " INDEXED BY idx_workspace_list_metadata" if self._list_metadata_index_ready(conn) else " NOT INDEXED"
        cur = conn.execute("SELECT " + _SUMMARY + " FROM (" + page_ids + ") page JOIN emails e" + metadata_index + " ON e.id=page.id LEFT JOIN accounts a ON a.id=e.account_id" + f" ORDER BY {_DATE} {order},e.id {order}", [*params, limit + 1, offset])
        items = _rows(cur)
        more = len(items) > limit
        items = items[:limit]
        next_cursor = None
        if more:
            last = items[-1]
            next_cursor = self._encode_cursor("messages", {"scope": fingerprint, "maximum": maximum, "date": last["date"] or last["received_date"], "id": last["id"]})
        return {"items": items, "count": total, "next_cursor": next_cursor}

    def count_messages(self, filters: dict[str, Any] | None = None, *, account_ids: list[int] | None = None) -> int:
        self._require_open()
        where, params, f, selected = self._query_where(filters, account_ids)
        return int(self._get_conn().execute("SELECT COUNT(*)" + self._query_source(f, selected) + where, params).fetchone()[0])

    def get_thread_for_email(self, email_id: int, *, account_ids: list[int] | None = None) -> list[dict[str, Any]]:
        self._require_open()
        allowed = _scope(account_ids)
        # Resolve the account boundary before reading even the anchor metadata.
        try:
            self.require_message_scope(email_id, account_ids=allowed)
        except KeyError:
            return []
        anchor = self.get_email_scoped(email_id, account_ids=allowed, include_content=False)
        if not anchor:
            return []
        if allowed is not None and anchor["account_id"] not in allowed:
            raise PermissionError("Thread anchor is outside the authorized scope")
        if anchor["is_deleted"]:
            return []
        cur = self._get_conn().execute("""WITH RECURSIVE connected(id) AS (
 SELECT id FROM emails WHERE id=? AND is_deleted=0
 UNION
 SELECT peer.email_id FROM connected c
 JOIN email_thread_tokens own ON own.email_id=c.id
 JOIN email_thread_tokens peer ON peer.account_id=own.account_id AND peer.token=own.token
 JOIN emails m ON m.id=peer.email_id AND m.is_deleted=0
 ) SELECT """ + _SUMMARY + " FROM connected c JOIN emails e ON e.id=c.id LEFT JOIN accounts a ON a.id=e.account_id ORDER BY " + _DATE + " ASC,e.id ASC", (email_id,))
        return _rows(cur)

    def get_thread_by_message_id(self, message_id: str, account_id: int | None = None) -> list[dict[str, Any]]:
        rows = self._get_conn().execute("SELECT id FROM emails WHERE message_id=? AND is_deleted=0" + (" AND account_id=?" if account_id is not None else "") + " ORDER BY id", [message_id, *([account_id] if account_id is not None else [])]).fetchall()
        found = {}
        for (email_id,) in rows:
            for message in self.get_thread_for_email(email_id, account_ids=[account_id] if account_id is not None else None):
                found[message["id"]] = message
        return sorted(found.values(), key=lambda m: (m["date"] or m["received_date"], m["id"]))

    def list_saved_views(self, *, account_ids: list[int] | None = None) -> list[dict[str, Any]]:
        self._require_open()
        allowed = _scope(account_ids)
        result = []
        for view in _rows(self._get_conn().execute("SELECT * FROM saved_views ORDER BY name,id")):
            view["account_scope"] = json.loads(view["account_scope"])
            if _visible_scope(view["account_scope"], allowed):
                view["filters"] = json.loads(view["filters"])
                result.append(view)
        return result

    def get_saved_view(self, view_id: int, *, account_ids: list[int] | None = None) -> dict[str, Any] | None:
        return next((view for view in self.list_saved_views(account_ids=account_ids) if view["id"] == view_id), None)

    def _require_saved_view(self, view_id: int, account_ids: list[int] | None) -> dict[str, Any]:
        view = self.get_saved_view(view_id, account_ids=account_ids)
        if view is None:
            if self._get_conn().execute("SELECT 1 FROM saved_views WHERE id=?", (view_id,)).fetchone():
                raise PermissionError("Saved view is outside the authorized scope")
            raise KeyError("Saved view not found")
        return view

    def save_saved_view(self, data: dict[str, Any], *, view_id: int | None = None, account_ids: list[int] | None = None) -> dict[str, Any]:
        self._require_open()
        name = data.get("name", "")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("Saved view requires a name of at most 200 characters")
        filters, selected = self._validated_filters(data.get("filters", {}), account_ids)
        if selected is not None:
            filters.pop("account_id", None)
            filters["account_ids"] = selected
        description = data.get("description", "")
        if not isinstance(description, str) or len(description) > 2000:
            raise ValueError("Invalid saved view description")
        conn = self._get_conn()
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            if view_id is not None:
                self._require_saved_view(view_id, account_ids)
            if view_id is None:
                view_id = conn.execute("INSERT INTO saved_views(name,description,filters,account_scope,created_at,updated_at) VALUES(?,?,?,?,?,?)", (name.strip(), description, _json(filters), _json(selected), _now(), _now())).lastrowid
            else:
                conn.execute("UPDATE saved_views SET name=?,description=?,filters=?,account_scope=?,updated_at=? WHERE id=?", (name.strip(), description, _json(filters), _json(selected), _now(), view_id))
            for aid in selected or [None]:
                self.append_event("view.saved", account_id=aid, payload={"view_id": view_id}, _commit=False)
        return self.get_saved_view(view_id, account_ids=account_ids)

    def delete_saved_view(self, view_id: int, *, account_ids: list[int] | None = None) -> None:
        conn = self._get_conn()
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            view = self._require_saved_view(view_id, account_ids)
            conn.execute("DELETE FROM saved_views WHERE id=?", (view_id,))
            for aid in view["account_scope"] or [None]:
                self.append_event("view.deleted", account_id=aid, payload={"view_id": view_id}, _commit=False)

    def _select_batch(self, request: dict[str, Any], account_ids: list[int] | None) -> list[dict[str, Any]]:
        explicit = request.get("message_ids", request.get("ids"))
        selector = request.get("selector")
        if explicit is not None and selector is not None:
            raise ValueError("Choose explicit message_ids or a selector")
        maximum = request.get("max_items", 1000)
        if isinstance(maximum, bool) or not isinstance(maximum, int) or not 1 <= maximum <= 5000:
            raise ValueError("max_items must be between 1 and 5000")
        if explicit is not None:
            ids = _ids(explicit)
            if len(ids) > maximum:
                raise ValueError("Selection exceeds max_items")
            rows = []
            allowed = _scope(account_ids)
            # Authorize the complete selection before fetching any content.
            for offset in range(0, len(ids), 500):
                chunk = ids[offset:offset + 500]
                meta = self._get_conn().execute("SELECT id,account_id FROM emails WHERE id IN (" + ",".join("?" for _ in chunk) + ")", chunk).fetchall()
                if allowed is not None and any(aid not in allowed for _, aid in meta):
                    raise PermissionError("Message selection is outside the authorized scope")
                if len(meta) != len(chunk):
                    raise KeyError("One or more selected messages no longer exist")
            for offset in range(0, len(ids), 500):
                chunk = ids[offset:offset + 500]
                scope_sql = "" if allowed is None else " AND account_id IN (" + ",".join("?" for _ in allowed) + ")"
                rows.extend(_rows(self._get_conn().execute("SELECT * FROM emails WHERE id IN (" + ",".join("?" for _ in chunk) + ")" + scope_sql, [*chunk, *(allowed or [])])))
            rows.sort(key=lambda row: row["id"])
            allowed = _scope(account_ids)
            if allowed is not None and any(row["account_id"] not in allowed for row in rows):
                raise PermissionError("Message selection is outside the authorized scope")
            if len(rows) != len(ids):
                raise KeyError("One or more selected messages no longer exist")
            return rows
        if selector is None:
            raise ValueError("message_ids or selector is required")
        result = self.query_messages(selector, account_ids=account_ids, limit=maximum + 1)
        if result["count"] > maximum:
            raise ValueError("Selection exceeds max_items; narrow the query or use explicit snapshot IDs")
        return [self.get_email(row["id"]) | {"workspace_revision": row["workspace_revision"]} for row in result["items"]]

    @staticmethod
    def _state(message: dict[str, Any]) -> dict[str, Any]:
        return {key: message.get(key) if key == "trash_previous_folder" else message[key] for key in _STATE_KEYS}

    def _set_workspace_state(self, conn: Any, message: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        old = self._state(message)
        if not message["is_deleted"] and old["folder"] != state["folder"]:
            conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,?,?)", (message["account_id"], state["folder"], state["folder"]))
            self._adjust_folder_counts(conn, message["account_id"], old["folder"], -1, -1 if not old["is_read"] else 0)
            self._adjust_folder_counts(conn, message["account_id"], state["folder"], 1, 0 if state["is_read"] else 1)
        elif not message["is_deleted"] and bool(old["is_read"]) != bool(state["is_read"]):
            self._adjust_folder_counts(conn, message["account_id"], state["folder"], 0, -1 if state["is_read"] else 1)
        self._replace_email_labels(conn, message["id"], message["account_id"], self._parse_labels(old["labels"]), self._parse_labels(state["labels"]), bool(message["is_deleted"]))
        conn.execute("UPDATE emails SET trash_previous_folder=?,folder=?,is_read=?,is_flagged=?,labels=? WHERE id=?", (state.get("trash_previous_folder"), state["folder"], int(state["is_read"]), int(state["is_flagged"]), state["labels"], message["id"]))
        current = dict(state)
        current["workspace_revision"] = conn.execute("SELECT workspace_revision FROM emails WHERE id=?", (message["id"],)).fetchone()[0]
        return current

    def _validate_action(self, action: str, value: Any) -> None:
        if action not in _ACTIONS:
            raise ValueError("Unsupported batch action")
        if action in ("move", "label_add", "label_remove"):
            if not isinstance(value, str) or not value.strip() or len(value) > 255 or any(char in value for char in "\r\n\x00"):
                raise ValueError("Action requires a nonempty value of at most 255 characters")
            if action.startswith("label_") and ("," in value or value.startswith(("\\", "/"))):
                raise ValueError("Invalid label")

    def _action_state(self, message: dict[str, Any], action: str, value: Any) -> dict[str, Any]:
        state = self._state(message)
        if action in ("read", "unread"):
            state["is_read"] = int(action == "read")
        elif action in ("star", "unstar"):
            state["is_flagged"] = int(action == "star")
        elif action == "move":
            destination = value.strip()
            if destination == "Trash" and state["folder"] != "Trash":
                state["trash_previous_folder"] = state["folder"]
            elif destination != "Trash":
                state["trash_previous_folder"] = None
            state["folder"] = value.strip()
        elif action in ("label_add", "label_remove"):
            labels = self._parse_labels(state["labels"])
            label = value.strip()
            labels = list(dict.fromkeys([*labels, label])) if action == "label_add" else [x for x in labels if x != label]
            state["labels"] = ",".join(labels)
        return state

    def _batch_apply(self, request: dict[str, Any], account_ids: list[int] | None, initiator: str, *, rules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self._require_open()
        if not isinstance(request.get("dry_run", False), bool):
            raise ValueError("dry_run must be boolean")
        if rules is None:
            self._validate_action(request.get("action"), request.get("value"))
        key = request.get("idempotency_key")
        if key is not None and (not isinstance(key, str) or not key or len(key) > 200):
            raise ValueError("Invalid idempotency key")
        digest = hashlib.sha256(_json([request, _scope(account_ids), rules]).encode()).hexdigest()
        conn = self._get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if key and not request.get("dry_run", False):
                prior = conn.execute("SELECT request_hash,result,account_scope FROM workspace_operations WHERE initiator=? AND idempotency_key=?", (initiator, key)).fetchone()
                if prior:
                    if not _visible_scope(json.loads(prior[2]), _scope(account_ids)):
                        raise PermissionError("Operation is outside the authorized scope")
                    if prior[0] != digest:
                        raise ValueError("Idempotency key was already used for a different request")
                    conn.rollback()
                    return {**json.loads(prior[1]), "replayed": True}
            messages = self._select_batch(request, account_ids)
            items, changes = [], []
            from .storage import _matches_filter_criteria
            for message in messages:
                before = self._state(message)
                after = dict(before)
                matched = []
                if rules is None:
                    after = self._action_state(message, request["action"], request.get("value"))
                else:
                    for rule in rules:
                        shadow = {**message, **after}
                        if rule["enabled"] and rule["account_id"] == message["account_id"] and _matches_filter_criteria(shadow, rule["criteria"]):
                            matched.append(rule["id"])
                            action = {"label": "label_add", "mark_read": "read", "mark_flagged": "star"}.get(rule["action"], rule["action"])
                            after = self._action_state(shadow, action, rule["action_value"])
                changed = before != after
                item = {"id": message["id"], "account_id": message["account_id"], "status": "changed" if changed else "unchanged", "before": before, "after": after}
                if rules is not None:
                    item["filter_ids"] = matched
                if changed:
                    if not request.get("dry_run", False):
                        after = self._set_workspace_state(conn, message, after)
                        item["after"] = after
                    changes.append({"id": message["id"], "before": before, "after": after})
                items.append(item)
            result = {"operation_id": None, "dry_run": request.get("dry_run", False), "matched": len(messages), "changed": len(changes), "items": items, "message_ids": [m["id"] for m in messages], "replayed": False}
            if request.get("dry_run", False):
                conn.rollback()
                return result
            result["operation_id"] = uuid.uuid4().hex
            accounts = sorted({m["account_id"] for m in messages})
            conn.execute("INSERT INTO workspace_operations(operation_id,initiator,idempotency_key,request_hash,account_scope,result,changes,created_at) VALUES(?,?,?,?,?,?,?,?)", (result["operation_id"], initiator, key, digest, _json(accounts), _json(result), _json(changes), _now()))
            for aid in accounts:
                self.append_event("rules.applied" if rules is not None else "bulk.applied", account_id=aid, payload={"operation_id": result["operation_id"], "action": request.get("action", "rules"), "changed": sum(i["status"] == "changed" and i["account_id"] == aid for i in items)}, _commit=False)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise

    def bulk_messages(self, request: dict[str, Any], *, account_ids: list[int] | None = None, initiator: str = "owner") -> dict[str, Any]:
        return self._batch_apply(request, account_ids, initiator)

    def undo_bulk(self, operation_id: str, *, account_ids: list[int] | None = None) -> dict[str, Any]:
        self._require_open()
        conn = self._get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT account_scope,changes,undone_at,result FROM workspace_operations WHERE operation_id=?", (operation_id,)).fetchone()
            if not row:
                raise KeyError("Operation not found")
            if not _visible_scope(json.loads(row[0]), _scope(account_ids)):
                raise PermissionError("Operation is outside the authorized scope")
            if row[2]:
                conn.rollback()
                return {"operation_id": operation_id, "items": json.loads(row[3]).get("undo_items", []), "replayed": True}
            items = []
            for change in json.loads(row[1]):
                current_rows = _rows(conn.execute("SELECT * FROM emails WHERE id=?", (change["id"],)))
                # v16 operations have no Trash return pointer. Compare their
                # original keys and revision, preserving optimistic protection.
                current = self._state(current_rows[0]) if current_rows else {}
                if not current_rows or {k: current[k] for k in change["after"]} != change["after"]:
                    items.append({"id": change["id"], "status": "conflict"})
                    continue
                before = dict(change["before"])
                before.setdefault("trash_previous_folder", current.get("trash_previous_folder") if before["folder"] == current["folder"] else None)
                self._set_workspace_state(conn, current_rows[0], before)
                items.append({"id": change["id"], "status": "undone"})
            original = json.loads(row[3])
            original["undo_items"] = items
            conn.execute("UPDATE workspace_operations SET undone_at=?,result=? WHERE operation_id=?", (_now(), _json(original), operation_id))
            for aid in json.loads(row[0]):
                self.append_event("bulk.undone", account_id=aid, payload={"operation_id": operation_id}, _commit=False)
            conn.commit()
            return {"operation_id": operation_id, "items": items, "replayed": False}
        except BaseException:
            conn.rollback()
            raise

    def list_operations(self, *, account_ids: list[int] | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Recent authorized operations and durable undo availability."""
        self._require_open()
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Invalid operation history limit")
        allowed = _scope(account_ids)
        result = []
        cur = self._get_conn().execute("SELECT operation_id,initiator,account_scope,result,created_at,undone_at FROM workspace_operations ORDER BY created_at DESC,operation_id DESC")
        names = [column[0] for column in cur.description]
        for row in cur:
            item = dict(zip(names, row))
            item["account_scope"] = json.loads(item["account_scope"])
            if _visible_scope(item["account_scope"], allowed):
                item["result"] = json.loads(item["result"])
                result.append(item)
                if len(result) >= limit:
                    break
        return result

    def _requested_rules(self, request: dict[str, Any], account_ids: list[int] | None) -> list[dict[str, Any]]:
        allowed = _scope(account_ids)
        wanted = _ids(request["filter_ids"]) if request.get("filter_ids") is not None else None
        rules = self.list_filters()
        if wanted is not None:
            rules = [r for r in rules if r["id"] in wanted]
            if allowed is not None and any(r["account_id"] not in allowed for r in rules):
                raise PermissionError("Rule is outside the authorized scope")
            if len(rules) != len(wanted):
                raise KeyError("Rule not found")
        elif allowed is not None:
            rules = [r for r in rules if r["account_id"] in allowed]
        for rule in rules:
            action = {"label": "label_add", "mark_read": "read", "mark_flagged": "star"}.get(rule["action"], rule["action"])
            self._validate_action(action, rule["action_value"])
        return rules

    def preview_filters(self, request: dict[str, Any], *, account_ids: list[int] | None = None) -> dict[str, Any]:
        request = {**request, "dry_run": True}
        if request.get("message_ids") is None and request.get("selector") is None:
            request["selector"] = {"all_folders": True}
        return self._batch_apply(request, account_ids, "preview", rules=self._requested_rules(request, account_ids))

    def apply_existing_filters(self, request: dict[str, Any], *, account_ids: list[int] | None = None, initiator: str = "owner") -> dict[str, Any]:
        request = dict(request)
        if request.get("message_ids") is None and request.get("selector") is None:
            request["selector"] = {"all_folders": True}
        return self._batch_apply(request, account_ids, initiator, rules=self._requested_rules(request, account_ids))

    def append_event(self, kind: str, account_id: int | None = None, email_id: int | None = None, payload: dict[str, Any] | None = None, *, _commit: bool = True) -> int:
        self._require_open()
        safe_keys = {"job_id", "operation_id", "view_id", "state", "status", "action", "changed", "count", "downloaded", "total", "skipped", "failed", "interrupted", "dry_run", "retry_of", "filter_id", "revision"}
        safe = {k: v for k, v in (payload or {}).items() if k in safe_keys and isinstance(v, (str, int, float, bool, type(None)))}
        conn = self._get_conn()
        event_id = conn.execute("INSERT INTO workspace_events(kind,account_id,email_id,payload,created_at) VALUES(?,?,?,?,?)", (kind, account_id, email_id, _json(safe), _now())).lastrowid
        if _commit:
            conn.commit()
        return event_id

    def prune_events(self, retention: int = 10000) -> int:
        if isinstance(retention, bool) or not isinstance(retention, int) or retention < 1:
            raise ValueError("retention must be a positive integer")
        conn = self._get_conn()
        threshold = conn.execute("SELECT id FROM workspace_events ORDER BY id DESC LIMIT 1 OFFSET ?", (retention - 1,)).fetchone()
        if not threshold:
            return 0
        cur = conn.execute("DELETE FROM workspace_events WHERE id<?", (threshold[0],))
        conn.commit()
        return cur.rowcount

    def list_events(self, *, account_ids: list[int] | None = None, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        with self._workspace_read_snapshot():
            return self._list_events(account_ids=account_ids, cursor=cursor, limit=limit)

    def _list_events(self, *, account_ids: list[int] | None = None, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        self._require_open()
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("Invalid event page limit")
        allowed = _scope(account_ids)
        fingerprint = hashlib.sha256(_json(allowed).encode()).hexdigest()
        previous = self._decode_cursor(cursor, "events") if cursor else None
        if previous and previous["scope"] != fingerprint:
            raise ValueError("Cursor does not match this account scope")
        last = previous["id"] if previous else 0
        conn = self._get_conn()
        floor, latest = conn.execute("SELECT COALESCE(MIN(id),0),COALESCE(MAX(id),0) FROM workspace_events").fetchone()
        if previous and last < floor - 1:
            return {"events": [], "next_cursor": self._encode_cursor("events", {"id": latest, "scope": fingerprint}), "resync_required": True}
        terms, params = ["id>?", "id<=?"], [last, latest]
        if allowed is not None:
            terms.append("account_id IN (" + ",".join("?" for _ in allowed) + ")" if allowed else "0=1")
            params.extend(allowed)
        rows = _rows(conn.execute("SELECT * FROM workspace_events WHERE " + " AND ".join(terms) + " ORDER BY id LIMIT ?", [*params, limit + 1]))
        more = len(rows) > limit
        events = rows[:limit]
        observed = events[-1]["id"] if more else latest
        for event in events:
            event["payload"] = json.loads(event["payload"])
            event["cursor"] = self._encode_cursor("events", {"id": event["id"], "scope": fingerprint})
            del event["id"]
        return {"events": events, "next_cursor": self._encode_cursor("events", {"id": observed, "scope": fingerprint}), "resync_required": False}

    def set_mailbox_role(self, account_id: int, role: str, mailbox: str, source: str = "fallback") -> None:
        if role not in ("inbox", "archive", "sent", "drafts", "trash", "spam", "all") or source not in ("user", "fallback", "special_use"):
            raise ValueError("Invalid mailbox role or source")
        if not isinstance(mailbox, str) or not mailbox.strip():
            raise ValueError("Mailbox is required")
        conn = self._get_conn()
        conn.execute("INSERT OR REPLACE INTO mailbox_roles(account_id,role,mailbox,source) VALUES(?,?,?,?)", (account_id, role, mailbox, source))
        conn.commit()

    @staticmethod
    def _validated_mailbox_roles(value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("mailbox_roles must be a role-to-mailbox object")
        roles = {"inbox", "archive", "sent", "drafts", "trash", "spam", "all"}
        for role, mailbox in value.items():
            if role not in roles or not isinstance(mailbox, str) or len(mailbox) > 1000 or any(char in mailbox for char in "\r\n\x00"):
                raise ValueError("Invalid mailbox role mapping")
        return {role: mailbox.strip() for role, mailbox in value.items()}

    def _save_user_mailbox_roles(self, conn: Any, account_id: int, roles: dict[str, str]) -> None:
        for role, mailbox in roles.items():
            if mailbox:
                conn.execute("INSERT OR REPLACE INTO mailbox_roles(account_id,role,mailbox,source) VALUES(?,?,?,'user')", (account_id, role, mailbox))
            else:
                conn.execute("DELETE FROM mailbox_roles WHERE account_id=? AND role=? AND source='user'", (account_id, role))

    def _user_mailbox_roles(self, account_id: int) -> dict[str, str]:
        return dict(self._get_conn().execute("SELECT role,mailbox FROM mailbox_roles WHERE account_id=? AND source='user'", (account_id,)))

    def list_mailbox_roles(self, account_id: int) -> list[dict[str, Any]]:
        return _rows(self._get_conn().execute("SELECT account_id,role,mailbox,source FROM mailbox_roles WHERE account_id=? ORDER BY role,source", (account_id,)))

    def get_mailbox_role(self, account_id: int, role: str) -> str | None:
        # User mapping, server SPECIAL-USE, then discovered standard names.
        row = self._get_conn().execute("SELECT mailbox FROM mailbox_roles WHERE account_id=? AND role=? ORDER BY CASE source WHEN 'user' THEN 0 WHEN 'special_use' THEN 1 ELSE 2 END LIMIT 1", (account_id, role)).fetchone()
        return row[0] if row else None
