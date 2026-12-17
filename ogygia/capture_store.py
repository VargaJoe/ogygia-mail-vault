"""Bounded SMTP test mailboxes and envelopes stored in the encrypted vault.

Capture events are submissions, not Internet message identities. Every accepted
DATA receives a fresh UID even when its bytes and Message-ID are identical.
The byte quota measures retained original MIME bytes, rather than file size.
"""
from __future__ import annotations

import ipaddress
import json
import secrets
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesHeaderParser
from typing import Any

from .vault_runtime import vault_runtime


SCHEMA = """
CREATE TABLE IF NOT EXISTS capture_mailboxes (
 account_id INTEGER PRIMARY KEY, name TEXT NOT NULL, host TEXT NOT NULL,
 port INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
 allow_network INTEGER NOT NULL DEFAULT 0, max_message_bytes INTEGER NOT NULL,
 max_messages INTEGER NOT NULL, max_bytes INTEGER NOT NULL,
 retention_hours INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
 username TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capture_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL,
 email_id INTEGER NOT NULL UNIQUE, run_id TEXT, mail_from TEXT NOT NULL,
 received_at TEXT NOT NULL, size INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_capture_event_mailbox ON capture_events(account_id,id);
CREATE INDEX IF NOT EXISTS idx_capture_event_run ON capture_events(account_id,run_id,id);
CREATE INDEX IF NOT EXISTS idx_capture_event_age ON capture_events(account_id,received_at,id);
CREATE TABLE IF NOT EXISTS capture_recipients (
 event_id INTEGER NOT NULL, position INTEGER NOT NULL, recipient TEXT NOT NULL,
 PRIMARY KEY(event_id,position)
);
CREATE INDEX IF NOT EXISTS idx_capture_recipient ON capture_recipients(recipient COLLATE NOCASE,event_id);
CREATE TRIGGER IF NOT EXISTS capture_email_delete AFTER DELETE ON emails BEGIN
 DELETE FROM capture_recipients WHERE event_id IN(SELECT id FROM capture_events WHERE email_id=OLD.id);
 DELETE FROM capture_events WHERE email_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS capture_account_delete AFTER DELETE ON accounts BEGIN
 DELETE FROM capture_recipients WHERE event_id IN(SELECT id FROM capture_events WHERE account_id=OLD.id);
 DELETE FROM capture_events WHERE account_id=OLD.id;
 DELETE FROM capture_mailboxes WHERE account_id=OLD.id;
END;
"""

_DEFAULTS = {"name": "Capture", "host": "127.0.0.1", "port": 1025,
             "enabled": False, "allow_network": False,
             "max_message_bytes": 10 * 1024**2, "max_messages": 500,
             "max_bytes": 100 * 1024**2, "retention_hours": 168}
_LIMITS = {"port": (1024, 65535), "max_message_bytes": (1024, 100 * 1024**2),
           "max_messages": (1, 10000), "max_bytes": (1024, 10 * 1024**3),
           "retention_hours": (1, 8760)}
_PRUNE_BATCH = 500
_EVENT_FIELDS = """id,account_id,email_id,run_id,mail_from,received_at,size,
 (SELECT json_group_array(recipient) FROM
  (SELECT recipient FROM capture_recipients WHERE event_id=capture_events.id ORDER BY position)) AS rcpt_to"""


class CaptureConflict(ValueError):
    def __init__(self, revision: int):
        super().__init__("Capture mailbox settings changed. Reload and try again.")
        self.revision = revision


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, maximum: int, *, empty: bool = False) -> str:
    if (not isinstance(value, str) or len(value) > maximum
            or (not empty and not value.strip())
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise ValueError(f"Invalid {name} (maximum {maximum} characters; no controls).")
    return value


def _settings(data: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) - _DEFAULTS.keys():
        raise ValueError("Unknown SMTP capture settings.")
    result = {key: (current or _DEFAULTS)[key] for key in _DEFAULTS}
    result.update(data)
    result["name"] = _text(result["name"], "name", 100).strip()
    host = _text(result["host"], "host", 100).strip()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("Capture host must be a literal IP address.") from None
    for key in ("enabled", "allow_network"):
        if not isinstance(result[key], bool):
            raise ValueError(f"{key} must be boolean.")
    if not address.is_loopback and not result["allow_network"]:
        raise ValueError("Network capture requires explicit allow_network.")
    result["host"] = str(address)
    for key, (minimum, maximum) in _LIMITS.items():
        value = result[key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}.")
    return result


def _dict(cursor, row):
    return dict(zip((column[0] for column in cursor.description), row))


class CaptureStorageMixin:
    def _init_capture_schema(self, conn) -> None:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        if "source_kind" not in columns:
            conn.execute("ALTER TABLE accounts ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'imap'")
        conn.executescript(SCHEMA)
        conn.commit()

    @contextmanager
    def _capture_transaction(self):
        # Shared by handles as well as threads: authenticate snapshots, quotas,
        # rotation and cleanup all use the same gate as the live SMTP service.
        with vault_runtime.gate("capture-store:" + vault_runtime.path(self)):
            conn = self._get_conn()
            # Legacy pysqlcipher3 implicitly commits around SAVEPOINT/RELEASE
            # in its default DB-API transaction mode. Capture owns an explicit
            # transaction, including relay savepoints, so temporarily disable
            # only that driver's implicit transaction management. Refuse an
            # existing transaction before any PRAGMA or mode change can commit
            # caller work; other vault operations retain their usual mode.
            if getattr(conn, "in_transaction", False):
                raise RuntimeError("SMTP capture cannot join an existing transaction.")
            previous_isolation = conn.isolation_level
            conn.isolation_level = None
            try:
                if not conn.execute("PRAGMA cipher_version").fetchone():
                    raise ValueError("SMTP capture requires SQLCipher-encrypted storage.")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            finally:
                conn.isolation_level = previous_isolation

    @staticmethod
    def _capture_mailbox(conn, mailbox_id: int) -> dict[str, Any]:
        cur = conn.execute("SELECT * FROM capture_mailboxes WHERE account_id=?", (mailbox_id,))
        row = cur.fetchone()
        if row is None:
            raise KeyError("SMTP capture mailbox not found.")
        item = _dict(cur, row)
        item["id"] = item["account_id"]
        item["enabled"] = bool(item["enabled"])
        item["allow_network"] = bool(item["allow_network"])
        return item

    def capture_create(self, data: dict[str, Any]) -> dict[str, Any]:
        settings = _settings(data)
        with self._capture_transaction() as conn:
            if conn.execute("SELECT COUNT(*) FROM capture_mailboxes").fetchone()[0] >= 32:
                raise ValueError("A vault supports at most 32 SMTP capture mailboxes.")
            now = _now()
            cur = conn.execute("""INSERT INTO accounts
                (name,imap_host,imap_user,imap_pass,enabled,created_at,source_kind)
                VALUES(?,'','','',0,?,'smtp_capture')""", ("SMTP test: " + settings["name"], now))
            mailbox_id = int(cur.lastrowid)
            password = secrets.token_urlsafe(32)
            conn.execute("""INSERT INTO capture_mailboxes(account_id,name,host,port,enabled,
                allow_network,max_message_bytes,max_messages,max_bytes,retention_hours,
                revision,username,password,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)""",
                (mailbox_id, settings["name"], settings["host"], settings["port"],
                 int(settings["enabled"]), int(settings["allow_network"]),
                 settings["max_message_bytes"], settings["max_messages"], settings["max_bytes"],
                 settings["retention_hours"], f"capture-{mailbox_id}-{secrets.token_hex(6)}", password, now, now))
            conn.execute("INSERT INTO folders(account_id,name,imap_name) VALUES(?,'INBOX','INBOX')", (mailbox_id,))
            result = self._capture_mailbox(conn, mailbox_id)
        return result  # Password is revealed once, after the transaction commits.

    def capture_get(self, mailbox_id: int, private: bool = False) -> dict[str, Any]:
        result = self._capture_mailbox(self._get_conn(), mailbox_id)
        if not private:
            result.pop("password")
        return result

    def capture_list(self) -> list[dict[str, Any]]:
        conn = self._get_conn()
        return [self.capture_get(row[0]) for row in conn.execute("SELECT account_id FROM capture_mailboxes ORDER BY account_id")]

    def capture_update(self, mailbox_id: int, data: dict[str, Any], rotate: bool = False) -> dict[str, Any]:
        with self._capture_transaction() as conn:
            current = self._capture_mailbox(conn, mailbox_id)
            data = dict(data)
            expected_revision = data.pop("revision", None)
            if expected_revision is not None and (type(expected_revision) is not int or expected_revision != current["revision"]):
                raise CaptureConflict(current["revision"])
            settings = _settings(data, current)
            password = secrets.token_urlsafe(32) if rotate else current["password"]
            conn.execute("""UPDATE capture_mailboxes SET name=?,host=?,port=?,enabled=?,
                allow_network=?,max_message_bytes=?,max_messages=?,max_bytes=?,retention_hours=?,
                revision=revision+1,password=?,updated_at=? WHERE account_id=?""",
                (settings["name"], settings["host"], settings["port"], int(settings["enabled"]),
                 int(settings["allow_network"]), settings["max_message_bytes"], settings["max_messages"],
                 settings["max_bytes"], settings["retention_hours"], password, _now(), mailbox_id))
            conn.execute("UPDATE accounts SET name=? WHERE id=? AND source_kind='smtp_capture'",
                         ("SMTP test: " + settings["name"], mailbox_id))
            result = self._capture_mailbox(conn, mailbox_id)
            if not rotate:
                result.pop("password")
        return result

    @staticmethod
    def _capture_event(conn, event_id: int) -> dict[str, Any]:
        cur = conn.execute("SELECT " + _EVENT_FIELDS + " FROM capture_events WHERE id=?", (event_id,))
        row = cur.fetchone()
        if row is None:
            raise KeyError("Capture event not found.")
        result = _dict(cur, row)
        result["rcpt_to"] = json.loads(result["rcpt_to"])
        return result

    def capture_accept(self, mailbox_id: int, raw: bytes, mail_from: str,
                       rcpt_to: list[str], *, expected_revision: int) -> dict[str, Any]:
        from .sync import SyncEngine

        if not isinstance(raw, bytes):
            raise ValueError("Captured original MIME must be bytes.")
        _text(mail_from, "envelope sender", 320, empty=True)
        if not isinstance(rcpt_to, list) or not 1 <= len(rcpt_to) <= 100:
            raise ValueError("Capture requires 1 to 100 envelope recipients.")
        for recipient in rcpt_to:
            _text(recipient, "envelope recipient", 320)
        # Parse only after checking the configured size, inside the same atomic
        # revision/quota boundary as the write. No plaintext spool is involved.
        with self._capture_transaction() as conn:
            mailbox = self._capture_mailbox(conn, mailbox_id)
            if not mailbox["enabled"]:
                raise ValueError("SMTP capture mailbox is disabled.")
            if type(expected_revision) is not int or mailbox["revision"] != expected_revision:
                raise ValueError("SMTP capture configuration changed; authenticate again.")
            if not raw or len(raw) > mailbox["max_message_bytes"]:
                raise ValueError("SMTP capture message exceeds the configured size limit.")
            headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
            run_headers = headers.get_all("X-Ogygia-Test-Run", [])
            if len(run_headers) > 1:
                raise ValueError("Use a single X-Ogygia-Test-Run header.")
            run_id = _text(str(run_headers[0]), "test run ID", 128) if run_headers else None
            self._capture_prune(conn, mailbox_id, mailbox)
            count, size = conn.execute("SELECT COUNT(*),COALESCE(SUM(size),0) FROM capture_events WHERE account_id=?", (mailbox_id,)).fetchone()
            if count >= mailbox["max_messages"] or size + len(raw) > mailbox["max_bytes"]:
                raise ValueError("SMTP capture quota is full; clean up retained messages.")
            received_at = _now()
            parsed = SyncEngine._parse_message(raw, "capture:" + uuid.uuid4().hex, "INBOX", mailbox_id)
            parsed["email"]["received_date"] = received_at
            conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,'INBOX','INBOX')", (mailbox_id,))
            email_id = self.store_email(parsed["email"], _commit=False)
            if not email_id:
                raise ValueError("Unable to store captured message.")
            for attachment in parsed["attachments"]:
                self.store_attachment(email_id, attachment, _commit=False)
            cur = conn.execute("""INSERT INTO capture_events(account_id,email_id,run_id,mail_from,received_at,size)
                VALUES(?,?,?,?,?,?)""", (mailbox_id, email_id, run_id, mail_from, received_at, len(raw)))
            event_id = int(cur.lastrowid)
            conn.executemany("INSERT INTO capture_recipients(event_id,position,recipient) VALUES(?,?,?)",
                             ((event_id, position, recipient) for position, recipient in enumerate(rcpt_to)))
            result = self._capture_event(conn, event_id)
            # Reception and its relay decision commit together before SMTP ACK.
            # The background worker performs external delivery independently.
            self._relay_capture(conn, result, raw)
        return result

    def capture_query(self, mailbox_id: int, run_id: str | None = None,
                      recipient: str | None = None, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        conn = self._get_conn()
        self._capture_mailbox(conn, mailbox_id)
        if type(after_id) is not int or after_id < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Use a nonnegative event cursor and a limit from 1 to 1000.")
        clauses, values = ["account_id=?", "id>?"], [mailbox_id, after_id]
        if run_id is not None:
            clauses.append("run_id=?")
            values.append(_text(run_id, "test run ID", 128))
        if recipient is not None:
            clauses.append("EXISTS(SELECT 1 FROM capture_recipients r WHERE r.event_id=capture_events.id AND r.recipient=? COLLATE NOCASE)")
            values.append(_text(recipient, "envelope recipient", 320))
        values.append(limit)
        cursor = conn.execute("SELECT " + _EVENT_FIELDS + " FROM capture_events WHERE " + " AND ".join(clauses) + " ORDER BY id LIMIT ?", values)
        result = [_dict(cursor, row) for row in cursor.fetchall()]
        for event in result:
            event["rcpt_to"] = json.loads(event["rcpt_to"])
        return result

    def capture_envelope(self, email_id: int) -> dict[str, Any] | None:
        conn = self._get_conn()
        cursor = conn.execute("SELECT " + _EVENT_FIELDS + " FROM capture_events WHERE email_id=?", (email_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        result = _dict(cursor, row)
        result["rcpt_to"] = json.loads(result["rcpt_to"])
        return result

    def _capture_delete(self, conn, email_ids: list[int]) -> None:
        # Match local purge bookkeeping without its preview, tombstone or commit.
        # Existing delete triggers clear raw MIME, FTS, threads and capture rows,
        # and publish the ordinary workspace deletion events atomically.
        for email_id in email_ids:
            row = conn.execute("SELECT account_id,folder,is_deleted,is_read,labels FROM emails WHERE id=?", (email_id,)).fetchone()
            if row is None:
                continue
            conn.execute("DELETE FROM read_exports WHERE EXISTS(SELECT 1 FROM json_each(read_exports.manifest) WHERE json_extract(value,'$.id')=?)", (email_id,))
            if not row[2]:
                self._adjust_folder_counts(conn, row[0], row[1], -1, -int(not row[3]))
                self._adjust_label_usage(conn, row[0], self._parse_labels(row[4]), -1)
            conn.execute("DELETE FROM email_labels WHERE email_id=?", (email_id,))
            conn.execute("DELETE FROM attachments WHERE email_id=?", (email_id,))
            conn.execute("DELETE FROM emails WHERE id=?", (email_id,))

    def _capture_prune(self, conn, mailbox_id: int, mailbox: dict[str, Any]) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=mailbox["retention_hours"])).isoformat()
        rows = conn.execute("SELECT email_id FROM capture_events WHERE account_id=? AND received_at<? ORDER BY received_at,id LIMIT ?",
                            (mailbox_id, cutoff, _PRUNE_BATCH)).fetchall()
        self._capture_delete(conn, [row[0] for row in rows])
        return len(rows)

    def capture_prune(self, mailbox_id: int) -> int:
        """Delete at most 500 age-expired events; never evict retained mail."""
        with self._capture_transaction() as conn:
            mailbox = self._capture_mailbox(conn, mailbox_id)
            count = self._capture_prune(conn, mailbox_id, mailbox)
        return count

    def capture_cleanup(self, mailbox_id: int, run_id: str | None = None) -> int:
        if run_id is not None:
            _text(run_id, "test run ID", 128)
        with self._capture_transaction() as conn:
            self._capture_mailbox(conn, mailbox_id)
            where, values = "account_id=?", [mailbox_id]
            if run_id is not None:
                where += " AND run_id=?"
                values.append(run_id)
            rows = conn.execute("SELECT email_id FROM capture_events WHERE " + where, values).fetchall()
            self._capture_delete(conn, [row[0] for row in rows])
        return len(rows)
