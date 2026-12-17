"""Scoped content, encrypted search indexes and bounded MIME exports.

Search indexes, resume state, original MIME and export spools stay inside the
SQLCipher vault. Existing body filters remain literal substring predicates;
trigram MATCH supplies candidates only and LIKE verifies the original semantics.
"""
from __future__ import annotations

import io
import hashlib
import json
import logging
import re
import threading
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, parseaddr, parsedate_to_datetime
from typing import Any, Callable, Literal
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, HTTPException, Request, Security
from fastapi.responses import Response
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .workspace_api import QueryRequest, QueryResponse, WorkspaceContext, _call
from .workspace_store import _rows, _scope

logger = logging.getLogger(__name__)
MAX_EXPORT_MESSAGES = 1000
MAX_EXPORT_BYTES = 64 * 1024 * 1024
MAX_SPOOL_BYTES = 256 * 1024 * 1024
MAX_PREVIEW_BYTES = 5 * 1024 * 1024
RAW_TEXT_BYTES = 256 * 1024
INDEX_BATCH_BYTES = 4 * 1024 * 1024
_INDEXERS_LOCK = threading.RLock()
_INDEXERS: dict[str, tuple[threading.Thread, threading.Event, Any, dict[str, Any]]] = {}


def shutdown_search_indexes() -> None:
    """Drain process-owned indexers after all work producers have stopped."""
    with _INDEXERS_LOCK:
        entries = list(_INDEXERS.values())
        for _thread, stop, _owner, control in entries:
            stop.set()
            if control["connection"] is not None:
                control["connection"].interrupt()
    # Join outside the registry lock: workers remove their entry on exit.
    for thread, _stop, _owner, _control in entries:
        if thread is not threading.current_thread():
            thread.join()

READ_SCHEMA = """
CREATE TABLE IF NOT EXISTS email_original_mime (
 email_id INTEGER PRIMARY KEY, mime BLOB NOT NULL,
 FOREIGN KEY(email_id) REFERENCES emails(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS read_search_indexed (
 email_id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_read_search_account ON read_search_indexed(account_id,email_id);
CREATE TABLE IF NOT EXISTS read_search_state (
 id INTEGER PRIMARY KEY CHECK(id=1), checkpoint INTEGER NOT NULL DEFAULT 0,
 phase TEXT NOT NULL DEFAULT 'pending', updated_at TEXT, error_code TEXT
);
INSERT OR IGNORE INTO read_search_state(id) VALUES(1);
CREATE VIRTUAL TABLE IF NOT EXISTS read_search_tokens USING fts5(
 subject,sender,recipients,cc,body,html_body,tokenize='unicode61'
);
CREATE VIRTUAL TABLE IF NOT EXISTS read_search_trigrams USING fts5(body,tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS read_email_insert AFTER INSERT ON emails BEGIN
 INSERT INTO read_search_tokens(rowid,subject,sender,recipients,cc,body,html_body)
 VALUES(NEW.id,NEW.subject,NEW.sender,NEW.recipients,NEW.cc,NEW.body,NEW.html_body);
 INSERT INTO read_search_trigrams(rowid,body) VALUES(NEW.id,NEW.body);
 INSERT INTO read_search_indexed(email_id,account_id) VALUES(NEW.id,NEW.account_id);
END;
CREATE TRIGGER IF NOT EXISTS read_email_update AFTER UPDATE OF subject,sender,recipients,cc,body,html_body,account_id ON emails BEGIN
 DELETE FROM read_search_tokens WHERE rowid=NEW.id;
 DELETE FROM read_search_trigrams WHERE rowid=NEW.id;
 INSERT INTO read_search_tokens(rowid,subject,sender,recipients,cc,body,html_body)
 VALUES(NEW.id,NEW.subject,NEW.sender,NEW.recipients,NEW.cc,NEW.body,NEW.html_body);
 INSERT INTO read_search_trigrams(rowid,body) VALUES(NEW.id,NEW.body);
 INSERT OR REPLACE INTO read_search_indexed(email_id,account_id) VALUES(NEW.id,NEW.account_id);
END;
CREATE TRIGGER IF NOT EXISTS read_email_delete AFTER DELETE ON emails BEGIN
 DELETE FROM read_search_tokens WHERE rowid=OLD.id;
 DELETE FROM read_search_trigrams WHERE rowid=OLD.id;
 DELETE FROM read_search_indexed WHERE email_id=OLD.id;
 DELETE FROM email_original_mime WHERE email_id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS read_exports (
 id TEXT PRIMARY KEY, principal TEXT NOT NULL, account_scope TEXT NOT NULL,
 format TEXT NOT NULL, mime_type TEXT NOT NULL, filename TEXT NOT NULL,
 manifest TEXT NOT NULL, content BLOB NOT NULL, created_at TEXT NOT NULL,
 expires_at TEXT NOT NULL
);
"""


class SearchIndexPending(ValueError):
    pass


class ExportTooLarge(ValueError):
    pass


class ExportQuotaExceeded(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _predicate(account_ids, alias="e") -> tuple[str, list[int]]:
    scope = _scope(account_ids)
    if scope is None:
        return "1=1", []
    return (alias + ".account_id IN (" + ",".join("?" for _ in scope) + ")", scope) if scope else ("0=1", [])


def _filename(value: Any, default="email") -> str:
    # ASCII fallback is both ZIP-path safe and HTTP-header safe. RFC 5987 is
    # used separately for the original display filename in downloads.
    value = str(value or default).replace("\\", "/").split("/")[-1]
    return re.sub(r"[^A-Za-z0-9._-]", "_", value).strip(".")[:120] or default


def _disposition(filename: str, inline=False) -> str:
    cleaned = str(filename).replace("\r", "").replace("\n", "")
    return f"{'inline' if inline else 'attachment'}; filename=\"{_filename(cleaned)}\"; filename*=UTF-8''{quote(cleaned, safe='')}"


def _principal(initiator: dict[str, Any]) -> str:
    # Stable principal identity survives credential rotation. Owner sessions
    # remain distinct. Never use a bearer secret as an export identity.
    kind = initiator.get("kind") or initiator.get("type") or "owner"
    identity = next((initiator[name] for name in ("principal_id", "key_id", "id", "session_id") if initiator.get(name) is not None), None)
    if identity is None:
        raise ValueError("Export requires an authenticated principal identity")
    return json.dumps([kind, identity], separators=(",", ":"), sort_keys=True)


class LocalReadStorageMixin:
    def _init_local_read_schema(self, conn: Any) -> None:
        conn.executescript(READ_SCHEMA)
        # An empty vault is ready immediately. Existing messages are populated
        # by the background worker, never by a blocking open-time migration.
        conn.execute("UPDATE read_search_state SET phase='ready',updated_at=? WHERE NOT EXISTS(SELECT 1 FROM emails WHERE id NOT IN(SELECT email_id FROM read_search_indexed))", (_now(),))
        conn.commit()

    def _store_raw_mime(self, conn: Any, email_id: int, raw_mime: bytes | None) -> None:
        if raw_mime is not None:
            if not isinstance(raw_mime, bytes):
                raise ValueError("Original MIME must be bytes")
            conn.execute("INSERT OR IGNORE INTO email_original_mime(email_id,mime) VALUES(?,?)", (email_id, raw_mime))

    def index_search_batch(self, *, batch_size: int = 200) -> int:
        """Commit one resumable backfill batch in the same transaction as state.

        BEGIN IMMEDIATE makes import triggers and backfill atomic relative to
        each other, including a concurrent update/delete of a legacy message.
        """
        if not 1 <= batch_size <= 1000:
            raise ValueError("Invalid index batch size")
        conn = self._get_conn()
        if conn.in_transaction:
            raise RuntimeError("Search backfill requires an independent transaction")
        conn.execute("BEGIN IMMEDIATE")
        try:
            checkpoint = conn.execute("SELECT checkpoint FROM read_search_state WHERE id=1").fetchone()[0]
            candidates = conn.execute("SELECT id,COALESCE(length(CAST(body AS BLOB)),0)+COALESCE(length(CAST(html_body AS BLOB)),0) FROM emails WHERE id>? ORDER BY id LIMIT ?", (checkpoint, batch_size)).fetchall()
            ids, batch_bytes = [], 0
            for email_id, size in candidates:
                if ids and batch_bytes + size > INDEX_BATCH_BYTES:
                    break
                ids.append(email_id)
                batch_bytes += size
            rows = conn.execute("SELECT id,account_id,subject,sender,recipients,cc,body,html_body FROM emails WHERE id IN(" + ",".join("?" for _ in ids) + ") ORDER BY id", ids).fetchall() if ids else []
            for row in rows:
                conn.execute("DELETE FROM read_search_tokens WHERE rowid=?", (row[0],))
                conn.execute("DELETE FROM read_search_trigrams WHERE rowid=?", (row[0],))
                conn.execute("INSERT INTO read_search_tokens(rowid,subject,sender,recipients,cc,body,html_body) VALUES(?,?,?,?,?,?,?)", (row[0], *row[2:]))
                conn.execute("INSERT INTO read_search_trigrams(rowid,body) VALUES(?,?)", (row[0], row[6]))
                conn.execute("INSERT OR REPLACE INTO read_search_indexed(email_id,account_id) VALUES(?,?)", row[:2])
            if rows:
                conn.execute("UPDATE read_search_state SET checkpoint=?,phase='building',updated_at=?,error_code=NULL WHERE id=1", (rows[-1][0], _now()))
            else:
                conn.execute("UPDATE read_search_state SET phase='ready',updated_at=?,error_code=NULL WHERE id=1", (_now(),))
            conn.commit()
            return len(rows)
        except BaseException:
            conn.rollback()
            raise

    def _build_list_metadata_index(self, conn: Any, stop: threading.Event) -> None:
        # SQLite's progress callback interrupts the actual CREATE INDEX VM;
        # rollback leaves no partial index and a later open can retry safely.
        conn.set_progress_handler(lambda: int(stop.is_set()), 1000)
        try:
            self._ensure_list_metadata_index(conn)
        finally:
            conn.set_progress_handler(None, 0)

    def start_search_index(self) -> None:
        path = str(self.vault_path.resolve()).casefold()
        conn = self._get_conn()
        phase = conn.execute("SELECT phase FROM read_search_state WHERE id=1").fetchone()[0]
        metadata_ready = self._list_metadata_index_ready(conn)
        if phase == "ready" and metadata_ready:
            return
        with _INDEXERS_LOCK:
            previous = _INDEXERS.get(path)
            if previous and previous[0].is_alive():
                return
            stop = threading.Event()
            control: dict[str, Any] = {"connection": None, "stage": "metadata"}
            # Own the key and connections independently of the browser/request
            # handle. Closing its creator must not cancel accepted backfill.
            # Schema setup already completed before start_search_index, so a
            # worker only opens connections and never recursively starts work.
            index_vault = type(self)(self.vault_path)
            with self._connections_lock:
                self._require_open()
                index_vault._password = self._password
                index_vault._is_open = True

            def worker():
                try:
                    if stop.is_set():
                        return
                    conn = index_vault._get_conn()
                    with _INDEXERS_LOCK:
                        control["connection"] = conn
                    if stop.is_set():
                        return
                    if not index_vault._list_metadata_index_ready(conn):
                        try:
                            index_vault._build_list_metadata_index(conn, stop)
                        except Exception:
                            if stop.is_set():
                                raise
                            # List acceleration is optional. A failed CREATE
                            # must not strand independently resumable body FTS.
                            conn.execute("INSERT OR REPLACE INTO vault_meta(key,value) VALUES('workspace_list_metadata_error','index_build_failed')")
                            conn.commit()
                            logger.warning("Encrypted metadata index build interrupted")
                    control["stage"] = "body"
                    if conn.execute("SELECT phase FROM read_search_state WHERE id=1").fetchone()[0] == "ready":
                        return
                    conn.set_progress_handler(lambda: int(stop.is_set()), 1000)
                    while not stop.is_set() and index_vault.index_search_batch():
                        stop.wait(0.01)
                except Exception:
                    # The durable status exposes a safe code, never provider,
                    # SQL text, body fragments or filesystem paths.
                    if not stop.is_set() and index_vault._is_open:
                        try:
                            conn = index_vault._get_conn()
                            conn.set_progress_handler(None, 0)
                            if control["stage"] == "metadata":
                                conn.execute("INSERT OR REPLACE INTO vault_meta(key,value) VALUES('workspace_list_metadata_error','index_build_failed')")
                            else:
                                conn.execute("UPDATE read_search_state SET phase='error',error_code='index_build_failed',updated_at=? WHERE id=1", (_now(),))
                            conn.commit()
                        except Exception:
                            pass
                        logger.warning("Encrypted search index build interrupted")
                finally:
                    with _INDEXERS_LOCK:
                        control["connection"] = None
                    index_vault.close()
                    with _INDEXERS_LOCK:
                        entry = _INDEXERS.get(path)
                        if entry and entry[0] is threading.current_thread():
                            _INDEXERS.pop(path, None)

            thread = threading.Thread(target=worker, name="ogygia-encrypted-index", daemon=True)
            _INDEXERS[path] = (thread, stop, self, control)
            thread.start()

    def stop_search_index(self, *, owned_only: bool = False, timeout: float | None = 15) -> None:
        path = str(self.vault_path.resolve()).casefold()
        with _INDEXERS_LOCK:
            entry = _INDEXERS.get(path)
            if not entry:
                return
            if owned_only and entry[2] is not self:
                return
            thread, stop, _, control = entry
            stop.set()
            # Also interrupt a busy statement promptly rather than waiting for
            # a whole multi-minute metadata sort to reach its next batch.
            connection = control["connection"]
            if connection is not None:
                connection.interrupt()
        if thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                raise RuntimeError("Search index worker has not stopped safely")

    def search_index_status(self, *, account_ids=None) -> dict[str, Any]:
        scope, values = _predicate(account_ids)
        conn = self._get_conn()
        with self._workspace_read_snapshot():
            total = conn.execute("SELECT COUNT(*) FROM emails e WHERE " + scope, values).fetchone()[0]
            indexed = conn.execute("SELECT COUNT(*) FROM read_search_indexed e WHERE " + scope, values).fetchone()[0]
            state = conn.execute("SELECT phase,updated_at,error_code FROM read_search_state WHERE id=1").fetchone()
            metadata_ready = self._list_metadata_index_ready(conn)
            metadata_error = conn.execute("SELECT value FROM vault_meta WHERE key='workspace_list_metadata_error'").fetchone()
        path = str(self.vault_path.resolve()).casefold()
        with _INDEXERS_LOCK:
            entry = _INDEXERS.get(path)
            metadata_building = bool(entry and entry[0].is_alive() and entry[3]["stage"] == "metadata")
        ready = indexed == total
        # Global timestamps/checkpoints can reveal foreign-account work. A
        # restricted caller receives only its own counts and derived phase.
        return {"phase": "ready" if ready else ("error" if state[0] == "error" else "building"),
                "total": total, "indexed": indexed, "remaining": max(0, total - indexed),
                "ready": ready, "error_code": state[2] if not ready else None,
                "metadata_ready": metadata_ready,
                "metadata_phase": "ready" if metadata_ready else ("error" if metadata_error and not metadata_building else "building"),
                "metadata_error_code": "index_build_failed" if metadata_error and not metadata_ready and not metadata_building else None}

    def _validated_filters(self, filters, account_ids):
        data = dict(filters or {})
        full_text = data.pop("full_text", None)
        normalized, selected = super()._validated_filters(data, account_ids)
        if full_text is not None:
            if not isinstance(full_text, str) or not full_text.strip() or len(full_text) > 2048:
                raise ValueError("full_text must be a nonempty FTS5 expression of at most 2048 characters")
            normalized["full_text"] = full_text
        return normalized, selected

    def _query_where(self, filters, account_ids):
        where, params, normalized, selected = super()._query_where(filters, account_ids)
        body = normalized.get("body") or normalized.get("search_body")
        if body and len(body) >= 3 and "\x00" not in body:
            # Unindexed legacy rows stay visible during backfill. MATCH never
            # replaces the literal LIKE predicate produced by the parent.
            phase = self._get_conn().execute("SELECT phase FROM read_search_state WHERE id=1").fetchone()[0]
            candidate = "e.id IN(SELECT rowid FROM read_search_trigrams WHERE read_search_trigrams MATCH ?)"
            if phase != "ready":
                candidate = "(" + candidate + " OR e.id NOT IN(SELECT email_id FROM read_search_indexed))"
            where += " AND " + candidate
            params.append('"' + body.replace('"', '""') + '"')
        if normalized.get("full_text"):
            if not self.search_index_status(account_ids=selected)["ready"]:
                raise SearchIndexPending("Search index is still building for these accounts")
            expression = normalized["full_text"]
            try:
                # Parse the expression before the larger query, returning a
                # stable client validation error for malformed FTS syntax.
                self._get_conn().execute("SELECT rowid FROM read_search_tokens WHERE read_search_tokens MATCH ? LIMIT 1", (expression,)).fetchall()
            except Exception as exc:
                raise ValueError("Invalid FTS5 expression") from exc
            where += " AND e.id IN(SELECT rowid FROM read_search_tokens WHERE read_search_tokens MATCH ?)"
            params.append(expression)
        return where, params, normalized, selected

    def _query_source(self, filters, selected):
        body = filters.get("body") or filters.get("search_body")
        if filters.get("full_text") or (body and len(body) >= 3 and "\x00" not in body):
            # A broad account/folder index can otherwise win over the much
            # smaller MATCH rowid set and decrypt every candidate body. SQLite
            # still uses INTEGER PRIMARY KEY lookups with NOT INDEXED.
            source = " FROM emails e NOT INDEXED"
            if filters.get("search") or filters.get("search_account"):
                source += " LEFT JOIN accounts a ON a.id=e.account_id"
            return source + " WHERE "
        return super()._query_source(filters, selected)

    def require_message_scope(self, email_id: int, *, account_ids=None) -> dict[str, Any]:
        """Authorize by metadata alone before any body, raw MIME or blob read."""
        row = self._get_conn().execute("SELECT id,account_id FROM emails WHERE id=?", (email_id,)).fetchone()
        if not row:
            raise KeyError("Email not found")
        allowed = _scope(account_ids)
        if allowed is not None and row[1] not in allowed:
            raise PermissionError("No access to this email's account")
        return {"id": row[0], "account_id": row[1]}

    def get_email_scoped(self, email_id: int, *, account_ids=None, include_content=True):
        self.require_message_scope(email_id, account_ids=account_ids)
        scope, values = _predicate(account_ids)
        columns = "e.*" if include_content else ",".join("e." + row[1] for row in self._get_conn().execute("PRAGMA table_info(emails)") if row[1] not in ("body", "html_body"))
        result = _rows(self._get_conn().execute("SELECT " + columns + " FROM emails e WHERE e.id=? AND " + scope, [email_id, *values]))
        return result[0] if result else None

    def get_attachments_scoped(self, email_id: int, *, account_ids=None, include_data=False):
        self.require_message_scope(email_id, account_ids=account_ids)
        scope, values = _predicate(account_ids)
        columns = "a.*" if include_data else "a.id,a.email_id,a.filename,a.content_type,a.content_id,a.size"
        return _rows(self._get_conn().execute("SELECT " + columns + " FROM attachments a JOIN emails e ON e.id=a.email_id WHERE e.id=? AND " + scope + " ORDER BY a.id", [email_id, *values]))

    def get_attachment_scoped(self, attachment_id: int, email_id: int, *, account_ids=None, start=None, end=None, max_bytes=None):
        self.require_message_scope(email_id, account_ids=account_ids)
        scope, values = _predicate(account_ids)
        conn = self._get_conn()
        rows = _rows(conn.execute("SELECT a.id,a.email_id,a.filename,a.content_type,a.content_id,length(a.data) AS size FROM attachments a JOIN emails e ON e.id=a.email_id WHERE a.id=? AND a.email_id=? AND " + scope, [attachment_id, email_id, *values]))
        if not rows:
            return None
        result = rows[0]
        size = result["size"] or 0
        if max_bytes is not None and size > max_bytes:
            raise ExportTooLarge("Attachment exceeds the permitted preview/export size")
        if start is None:
            start, end = 0, size - 1
        expression = "substr(a.data,?,?)"
        data = conn.execute("SELECT " + expression + " FROM attachments a JOIN emails e ON e.id=a.email_id WHERE a.id=? AND a.email_id=? AND " + scope, [start + 1, max(0, end - start + 1), attachment_id, email_id, *values]).fetchone()
        result["data"] = bytes(data[0] or b"") if data else b""
        return result

    def get_original_mime_scoped(self, email_id: int, *, account_ids=None):
        self.require_message_scope(email_id, account_ids=account_ids)
        scope, values = _predicate(account_ids)
        row = self._get_conn().execute("SELECT r.mime FROM email_original_mime r JOIN emails e ON e.id=r.email_id WHERE e.id=? AND " + scope, [email_id, *values]).fetchone()
        return bytes(row[0]) if row else None

    def original_mime_preview(self, email_id: int, *, account_ids=None):
        self.require_message_scope(email_id, account_ids=account_ids)
        scope, values = _predicate(account_ids)
        row = self._get_conn().execute("SELECT substr(r.mime,1,?),length(r.mime) FROM email_original_mime r JOIN emails e ON e.id=r.email_id WHERE e.id=? AND " + scope, [RAW_TEXT_BYTES, email_id, *values]).fetchone()
        return (bytes(row[0]), row[1]) if row else None

    def message_eml(self, email_id: int, *, account_ids=None) -> tuple[bytes, str]:
        with self._workspace_read_snapshot():
            original = self.get_original_mime_scoped(email_id, account_ids=account_ids)
            if original is not None:
                provenance = self.archive_mime_provenance(email_id) if hasattr(self, "archive_mime_provenance") else "original"
                return original, provenance
            message = self.get_email_scoped(email_id, account_ids=account_ids)
            attachments = self.get_attachments_scoped(email_id, account_ids=account_ids, include_data=True)
            return reconstruct_mime(message, attachments), "reconstructed"

    def _check_export_quota(self, conn, principal, additional=0):
        now = _now()
        own_count, own_bytes = conn.execute("SELECT COUNT(*),COALESCE(SUM(length(content)),0) FROM read_exports WHERE principal=? AND expires_at>?", (principal, now)).fetchone()
        total_bytes = conn.execute("SELECT COALESCE(SUM(length(content)),0) FROM read_exports WHERE expires_at>?", (now,)).fetchone()[0]
        if own_count >= 3 or own_bytes + additional > MAX_EXPORT_BYTES * 2 or total_bytes + additional > MAX_SPOOL_BYTES:
            raise ExportQuotaExceeded("Export capacity temporarily unavailable; wait for existing exports to expire")

    def create_read_export(self, *, initiator, account_ids=None, filters=None, message_ids=None,
                           format="mbox", max_items=MAX_EXPORT_MESSAGES) -> dict[str, Any]:
        if format not in {"mbox", "eml", "txt"} or not 1 <= max_items <= MAX_EXPORT_MESSAGES:
            raise ValueError("Invalid export format/bounds")
        principal = _principal(initiator)
        self._check_export_quota(self._get_conn(), principal)
        # Snapshot selection/size and all content reads share one transaction.
        # All selection checks precede body/raw/attachment retrieval.
        with self._workspace_read_snapshot():
            if message_ids is not None:
                if filters is not None or not isinstance(message_ids, list) or not message_ids or any(isinstance(x, bool) or not isinstance(x, int) or x < 1 for x in message_ids):
                    raise ValueError("Choose either message_ids or filters")
                ids = sorted(set(message_ids))
                if len(ids) > max_items:
                    raise ExportTooLarge("Export exceeds the message bound")
                for email_id in ids:
                    self.require_message_scope(email_id, account_ids=account_ids)
            else:
                result = self.query_messages(filters or {}, account_ids=account_ids, limit=max_items + 1)
                if result["count"] > max_items:
                    raise ExportTooLarge("Export exceeds the message bound; narrow the selection")
                ids = [item["id"] for item in result["items"]]
            if not ids:
                raise KeyError("No emails to export")
            scope, values = _predicate(account_ids)
            placeholders = ",".join("?" for _ in ids)
            # Blob length reads do not materialize a Python body/blob. MIME
            # base64 overhead and generous header allowance are included.
            size_rows = self._get_conn().execute("SELECT e.id,e.account_id,COALESCE(length(r.mime),16384 + COALESCE(length(CAST(e.body AS BLOB)),0)*2 + COALESCE(length(CAST(e.html_body AS BLOB)),0)*2 + COALESCE((SELECT SUM(length(a.data)*2+4096) FROM attachments a WHERE a.email_id=e.id),0)) FROM emails e LEFT JOIN email_original_mime r ON r.email_id=e.id WHERE e.id IN(" + placeholders + ") AND " + scope, [*ids, *values]).fetchall()
            if sum(row[2] for row in size_rows) > MAX_EXPORT_BYTES:
                raise ExportTooLarge("Export exceeds the 64 MiB byte bound; narrow the selection")
            selected_accounts = sorted({row[1] for row in size_rows})
            content = BoundedBuffer(MAX_EXPORT_BYTES)
            manifest = []
            if format in {"eml", "txt"}:
                with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as archive:
                    for index, email_id in enumerate(ids, 1):
                        message = self.get_email_scoped(email_id, account_ids=account_ids)
                        raw, provenance = self.message_eml(email_id, account_ids=account_ids)
                        prefix = f"{index:05d}_{_filename(message.get('subject'))}"
                        manifest.append({"id": email_id, "provenance": provenance, "filename": prefix + (".eml" if format == "eml" else ".txt"),
                                         "sha256": hashlib.sha256(raw).hexdigest(), "folder": message["folder"],
                                         "labels": self._parse_labels(message.get("labels")), "is_read": bool(message["is_read"]),
                                         "is_flagged": bool(message["is_flagged"])})
                        if format == "eml":
                            archive.writestr(prefix + ".eml", raw)
                        else:
                            archive.writestr(prefix + ".txt", f"Export provenance: {provenance}\nFrom: {message.get('sender') or ''}\nTo: {message.get('recipients') or ''}\nSubject: {message.get('subject') or ''}\n\n{message.get('body') or ''}")
                            for attachment in self.get_attachments_scoped(email_id, account_ids=account_ids, include_data=True):
                                archive.writestr(prefix + "_attachments/" + str(attachment["id"]) + "_" + _filename(attachment["filename"], "attachment"), attachment.get("data") or b"")
                    archive.writestr("ogygia-export.json", json.dumps({"messages": manifest, "legacy_messages": "MIME-aware reconstruction; originals were not retained"}, indent=2))
            else:
                for email_id in ids:
                    raw, provenance = self.message_eml(email_id, account_ids=account_ids)
                    manifest.append({"id": email_id, "provenance": provenance})
                    content.write(mbox_record(raw, provenance=provenance))
            data = content.getvalue()
        # The spool itself is encrypted by SQLCipher and expires. It is bound
        # to both issuing principal and the complete selected account scope.
        export_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        mime_type = "application/mbox" if format == "mbox" else "application/zip"
        filename = "ogygia-export." + ("mbox" if format == "mbox" else "zip")
        conn = self._get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM read_exports WHERE expires_at<=?", (now.isoformat(),))
            self._check_export_quota(conn, principal, len(data))
            conn.execute("INSERT INTO read_exports VALUES(?,?,?,?,?,?,?,?,?,?)", (export_id, principal, json.dumps(selected_accounts), format, mime_type, filename, json.dumps(manifest), data, now.isoformat(), (now + timedelta(minutes=15)).isoformat()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return self.get_read_export(export_id, initiator=initiator, account_ids=account_ids)

    def get_read_export(self, export_id, *, initiator, account_ids=None, include_content=False):
        columns = "id,principal,account_scope,format,mime_type,filename,manifest,created_at,expires_at,length(content) AS size"
        rows = _rows(self._get_conn().execute("SELECT " + columns + " FROM read_exports WHERE id=? AND principal=? AND expires_at>?", (export_id, _principal(initiator), _now())))
        if not rows:
            raise KeyError("Export not found or expired")
        result = rows[0]
        allowed = _scope(account_ids)
        selected = json.loads(result.pop("account_scope"))
        if allowed is not None and not set(selected).issubset(allowed):
            raise PermissionError("Export includes an account outside the current scope")
        if include_content:
            row = self._get_conn().execute("SELECT content FROM read_exports WHERE id=? AND principal=? AND expires_at>?", (export_id, _principal(initiator), _now())).fetchone()
            if not row:
                raise KeyError("Export not found or expired")
            result["content"] = row[0]
        result.pop("principal")
        result["messages"] = json.loads(result.pop("manifest"))
        result["status"] = "ready"
        result["download_url"] = "/exports/" + export_id + "/download"
        return result


class BoundedBuffer(io.BytesIO):
    def __init__(self, maximum):
        super().__init__()
        self.maximum = maximum

    def write(self, data):
        if self.tell() + len(data) > self.maximum:
            raise ExportTooLarge("Export exceeds the 64 MiB byte bound")
        return super().write(data)


def reconstruct_mime(message: dict[str, Any], attachments: list[dict[str, Any]]) -> bytes:
    result = EmailMessage(policy=policy.SMTP)
    for source, header in (("sender", "From"), ("recipients", "To"), ("cc", "Cc"), ("subject", "Subject"), ("message_id", "Message-ID"), ("in_reply_to", "In-Reply-To"), ("references_", "References")):
        value = message.get(source)
        if value:
            result[header] = str(value).replace("\r", " ").replace("\n", " ")
    try:
        value = message.get("date") or message.get("received_date")
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        result["Date"] = format_datetime(date)
    except (AttributeError, TypeError, ValueError):
        pass
    result["X-Ogygia-MIME-Provenance"] = "reconstructed"
    result["X-Ogygia-Reconstruction-Reason"] = "Original MIME was not retained at import"
    result.set_content(message.get("body") or "", charset="utf-8")
    if message.get("html_body"):
        result.add_alternative(message["html_body"], subtype="html", charset="utf-8")
    html_part = result.get_payload()[-1] if result.is_multipart() and message.get("html_body") else None
    for attachment in attachments:
        content_type = str(attachment.get("content_type") or "application/octet-stream")
        pieces = content_type.split(";", 1)[0].split("/", 1)
        major, minor = pieces if len(pieces) == 2 and all(re.fullmatch(r"[\w.+-]+", p) for p in pieces) else ("application", "octet-stream")
        filename = str(attachment.get("filename") or "attachment").replace("\r", "_").replace("\n", "_")
        cid = attachment.get("content_id")
        content = bytes(attachment.get("data") or b"")
        if cid and html_part is not None:
            cid = "<" + str(cid).strip("<>").replace("\r", "").replace("\n", "") + ">"
            html_part.add_related(content, maintype=major, subtype=minor, cid=cid, filename=filename, disposition="inline")
        else:
            result.add_attachment(content, maintype=major, subtype=minor, filename=filename)
    return result.as_bytes()


def portable_mime(raw: bytes, provenance: str) -> bytes:
    """Carry reconstructed provenance in formats without a separate manifest.

    ZIP callers retain the exact stored bytes and use their manifest instead.
    Original MIME is never modified. A legacy reconstructed ZIP may have no
    marker header, so standalone EML/MBOX needs this conservative annotation.
    """
    if provenance != "reconstructed":
        return raw
    message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    if any(str(value).strip().lower() == "reconstructed" for value in message.get_all("X-Ogygia-MIME-Provenance", [])):
        return raw
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    return b"X-Ogygia-MIME-Provenance: reconstructed" + newline + raw


def mbox_record(raw: bytes, *, provenance: str = "original") -> bytes:
    raw = portable_mime(raw, provenance)
    message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    sender = parseaddr(str(message.get("From") or ""))[1] or "MAILER-DAEMON"
    sender = re.sub(r"[\s\r\n]", "_", sender)
    try:
        date = parsedate_to_datetime(str(message.get("Date")))
        if date.tzinfo:
            date = date.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        date = datetime(1970, 1, 1)
    envelope = f"From {sender} {date.strftime('%a %b %d %H:%M:%S %Y')}\n".encode("ascii", "replace")
    # mboxrd quotes both From and already quoted >From lines; unquoting one
    # level preserves message content and cannot create extra messages.
    normalized = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    escaped = re.sub(br"(?m)^(>*From )", br">\1", normalized)
    return envelope + escaped + (b"" if escaped.endswith(b"\n") else b"\n") + b"\n"


def _range(value: str | None, size: int) -> tuple[int, int, int]:
    if not value:
        return 0, max(-1, size - 1), 200
    if len(value) > 256:
        raise HTTPException(416, "Unsatisfiable byte range", headers={"Content-Range": f"bytes */{size}"})
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip())
    if not match or not any(match.groups()) or size == 0:
        raise HTTPException(416, "Unsatisfiable byte range", headers={"Content-Range": f"bytes */{size}"})
    first, last = match.groups()
    if not first:
        suffix = int(last)
        start, end = max(0, size - suffix), size - 1
        valid = suffix > 0
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
        valid = start < size and start <= end
    if not valid:
        raise HTTPException(416, "Unsatisfiable byte range", headers={"Content-Range": f"bytes */{size}"})
    return start, end, 206


def attachment_response(ctx: WorkspaceContext, request: Request, email_id: int, attachment_id: int, *, preview=False):
    with ctx.vault._workspace_read_snapshot():
        return _attachment_response(ctx, request, email_id, attachment_id, preview=preview)


def _attachment_response(ctx: WorkspaceContext, request: Request, email_id: int, attachment_id: int, *, preview=False):
    # Metadata authorization and parent binding happen before BLOB retrieval.
    ctx.vault.require_message_scope(email_id, account_ids=ctx.allowed_account_ids)
    attachments = ctx.vault.get_attachments_scoped(email_id, account_ids=ctx.allowed_account_ids)
    metadata = next((a for a in attachments if a["id"] == attachment_id), None)
    if metadata is None:
        raise HTTPException(404, "Attachment not found")
    # Use actual blob length; imported metadata may be inaccurate.
    scope, values = _predicate(ctx.allowed_account_ids)
    size = ctx.vault._get_conn().execute("SELECT length(a.data) FROM attachments a JOIN emails e ON e.id=a.email_id WHERE a.id=? AND e.id=? AND " + scope, [attachment_id, email_id, *values]).fetchone()[0] or 0
    start, end, status = _range(request.headers.get("range"), size)
    if preview:
        if size > MAX_PREVIEW_BYTES:
            raise HTTPException(413, "Attachment exceeds the 5 MiB preview bound")
        full = ctx.vault.get_attachment_scoped(attachment_id, email_id, account_ids=ctx.allowed_account_ids, max_bytes=MAX_PREVIEW_BYTES)
        from .remote_images import RemoteImageError, validate_raster_image
        try:
            image = validate_raster_image(full["data"])
        except RemoteImageError as exc:
            raise HTTPException(415, "Only validated raster images can be previewed") from exc
        content, media_type = image.content[start:end + 1], image.content_type
    else:
        attachment = ctx.vault.get_attachment_scoped(attachment_id, email_id, account_ids=ctx.allowed_account_ids, start=start, end=end)
        content, media_type = attachment["data"], "application/octet-stream"
    headers = {"Content-Disposition": _disposition(metadata.get("filename") or "attachment", preview),
               "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "Accept-Ranges": "bytes"}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return Response(content, status_code=status, media_type=media_type, headers=headers)


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["eml", "mbox", "txt"] = "mbox"
    filters: dict[str, Any] | None = None
    message_ids: list[int] | None = Field(default=None, min_length=1, max_length=MAX_EXPORT_MESSAGES)
    max_items: int = Field(default=MAX_EXPORT_MESSAGES, ge=1, le=MAX_EXPORT_MESSAGES)

    @model_validator(mode="after")
    def one_selector(self):
        if self.filters is not None and self.message_ids is not None:
            raise ValueError("Choose either filters or message_ids")
        return self


class ExportStatus(BaseModel):
    id: str
    format: str
    mime_type: str
    filename: str
    created_at: str
    expires_at: str
    size: int
    messages: list[dict[str, Any]]
    status: Literal["ready"]
    download_url: str


class SearchStatus(BaseModel):
    phase: Literal["ready", "building", "error"]
    total: int
    indexed: int
    remaining: int
    ready: bool
    error_code: str | None = None
    metadata_ready: bool
    metadata_phase: Literal["ready", "building", "error"]
    metadata_error_code: str | None = None


class RawMessage(BaseModel):
    raw_headers: str | None = None
    message_id: str | None = None
    in_reply_to: str | None = None
    references_: str | None = None
    uid: str
    folder: str
    date: str | None = None
    sender: str | None = None
    recipients: str | None = None
    cc: str | None = None
    size: int | None = None
    labels: str | None = None
    provenance: Literal["original", "reconstructed"]
    original_mime_available: bool
    raw_mime: str | None = None
    raw_mime_truncated: bool
    download_url: str


class FullTextRequest(QueryRequest):
    full_text: str = Field(min_length=1, max_length=2048)


def _read_call(operation: Callable, *args, **kwargs):
    try:
        return _call(operation, *args, **kwargs)
    except HTTPException as exc:
        if isinstance(exc.__cause__, SearchIndexPending):
            raise HTTPException(409, {"code": "search_index_building", "message": str(exc.__cause__)}) from exc
        if isinstance(exc.__cause__, ExportTooLarge):
            raise HTTPException(413, str(exc.__cause__)) from exc
        if isinstance(exc.__cause__, ExportQuotaExceeded):
            raise HTTPException(429, str(exc.__cause__), headers={"Retry-After": "900"}) from exc
        raise


def install_routes(app: FastAPI, context: Callable[[Request, str], WorkspaceContext]) -> None:
    # Replace these legacy handlers so their URL contracts gain scoped MIME,
    # bounds and range safety as well. The new raw JSON preserves old fields.
    replaced = {("/api/messages/{email_id}/raw", "GET"), ("/api/export", "GET"),
                ("/api/attachments/{attachment_id}", "GET"), ("/api/inline-images/{attachment_id}", "GET"),
                ("/agent/messages/{email_id}/attachments/{attachment_id}", "GET")}
    app.router.routes[:] = [route for route in app.router.routes if not any(route.path == path and method in getattr(route, "methods", set()) for path, method in replaced)]
    for prefix in ("/api", "/agent"):
        router = APIRouter(prefix=prefix, tags=["Mail content and export"], route_class=app.router.route_class)
        if prefix == "/agent":
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        @router.get("/search/status", response_model=SearchStatus)
        def search_status(request: Request, account_id: int | None = None):
            ctx = context(request, "read")
            if account_id is not None:
                ctx.validate_accounts({"account_id": account_id})
            selected = [account_id] if account_id is not None else ctx.allowed_account_ids
            return _read_call(ctx.vault.search_index_status, account_ids=selected)

        @router.post("/search/query", response_model=QueryResponse)
        def full_text_query(req: FullTextRequest, request: Request):
            ctx = context(request, "read")
            data = req.filters.model_dump(exclude_none=True)
            ctx.validate_accounts(data)
            data["full_text"] = req.full_text
            return _read_call(ctx.vault.query_messages, data, account_ids=ctx.allowed_account_ids,
                              limit=req.limit, cursor=req.cursor, offset=req.offset)

        @router.get("/messages/{email_id}/raw", response_model=RawMessage)
        def raw_message(email_id: int, request: Request):
            ctx = context(request, "read")
            with ctx.vault._workspace_read_snapshot():
                message = _read_call(ctx.vault.get_email_scoped, email_id, account_ids=ctx.allowed_account_ids, include_content=False)
                original = _read_call(ctx.vault.original_mime_preview, email_id, account_ids=ctx.allowed_account_ids)
            result = {key: message.get(key) for key in ("raw_headers", "message_id", "in_reply_to", "references_", "uid", "folder", "date", "sender", "recipients", "cc", "size", "labels")}
            provenance = ctx.vault.archive_mime_provenance(email_id) if original is not None and hasattr(ctx.vault, "archive_mime_provenance") else "original" if original is not None else "reconstructed"
            result.update({"provenance": provenance,
                           "original_mime_available": original is not None and provenance == "original",
                           "raw_mime": original[0].decode("utf-8", "replace") if original is not None else None,
                           "raw_mime_truncated": original is not None and original[1] > RAW_TEXT_BYTES,
                           "download_url": f"/messages/{email_id}/raw/download"})
            return result

        @router.get("/messages/{email_id}/raw/download", response_class=Response)
        def raw_download(email_id: int, request: Request):
            ctx = context(request, "read")
            raw, provenance = _read_call(ctx.vault.message_eml, email_id, account_ids=ctx.allowed_account_ids)
            return Response(portable_mime(raw, provenance), media_type="message/rfc822", headers={"Content-Disposition": _disposition(f"message-{email_id}.eml"), "X-Ogygia-MIME-Provenance": provenance, "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

        @router.get("/messages/{email_id}/attachments/{attachment_id}", response_class=Response,
                    responses={206: {"description": "Single byte range", "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}, 416: {"description": "Unsatisfiable byte range"}})
        def download_attachment(email_id: int, attachment_id: int, request: Request):
            return _read_call(attachment_response, context(request, "read"), request, email_id, attachment_id)

        @router.get("/messages/{email_id}/attachments/{attachment_id}/preview", response_class=Response,
                    responses={206: {"description": "Single byte range"}, 415: {"description": "Unsupported active or non-raster content"}, 416: {"description": "Unsatisfiable byte range"}})
        def preview_attachment(email_id: int, attachment_id: int, request: Request):
            return _read_call(attachment_response, context(request, "read"), request, email_id, attachment_id, preview=True)

        @router.post("/exports", response_model=ExportStatus)
        def create_export(req: ExportRequest, request: Request):
            ctx = context(request, "read")
            ctx.validate_accounts(req.filters or {})
            return _read_call(ctx.vault.create_read_export, initiator=ctx.initiator,
                              account_ids=ctx.allowed_account_ids, **req.model_dump())

        @router.get("/exports/{export_id}", response_model=ExportStatus)
        def export_status(export_id: str, request: Request):
            ctx = context(request, "read")
            return _read_call(ctx.vault.get_read_export, export_id, initiator=ctx.initiator, account_ids=ctx.allowed_account_ids)

        @router.get("/exports/{export_id}/download", response_class=Response)
        def export_download(export_id: str, request: Request):
            ctx = context(request, "read")
            data = _read_call(ctx.vault.get_read_export, export_id, initiator=ctx.initiator, account_ids=ctx.allowed_account_ids, include_content=True)
            return Response(data["content"], media_type=data["mime_type"], headers={"Content-Disposition": _disposition(data["filename"]), "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

        @router.get("/export", response_class=Response)
        def legacy_export(request: Request, folder: str = "INBOX", account_id: int | None = None, format: str = "mbox"):
            ctx = context(request, "read")
            filters = {"folder": folder}
            if account_id is not None:
                filters["account_id"] = account_id
            ctx.validate_accounts(filters)
            result = _read_call(ctx.vault.create_read_export, initiator=ctx.initiator, account_ids=ctx.allowed_account_ids, filters=filters, format=format)
            data = _read_call(ctx.vault.get_read_export, result["id"], initiator=ctx.initiator, account_ids=ctx.allowed_account_ids, include_content=True)
            return Response(data["content"], media_type=data["mime_type"], headers={"Content-Disposition": _disposition(data["filename"]), "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

        if prefix == "/api":
            @router.get("/attachments/{attachment_id}", response_class=Response)
            def legacy_attachment(attachment_id: int, request: Request):
                ctx = context(request, "read")
                # Owner compatibility URL; the scoped, parent-bound URL is
                # used by new clients and is the sole agent download URL.
                metadata = ctx.vault.get_attachment(attachment_id)
                if metadata is None:
                    raise HTTPException(404, "Attachment not found")
                return _read_call(attachment_response, ctx, request, metadata["email_id"], attachment_id)

            @router.get("/inline-images/{attachment_id}", response_class=Response)
            def legacy_inline_image(attachment_id: int, request: Request):
                ctx = context(request, "read")
                metadata = ctx.vault.get_attachment(attachment_id)
                if metadata is None:
                    raise HTTPException(404, "Inline image not found")
                return _read_call(attachment_response, ctx, request, metadata["email_id"], attachment_id, preview=True)

        app.include_router(router)
