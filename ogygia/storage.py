"""
ogygia.storage - Encrypted email storage using SQLCipher.

Provides the OgygiaStorage class that manages a single encrypted
.cbox file (SQLCipher-encrypted SQLite database) for storing emails,
similar to how KeePass manages a .kdbx password vault.

Thread-safety: each public method acquires a thread-local connection
so the storage can be shared safely across threads (e.g. background sync).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlcipher3 import dbapi2 as sqlcipher

from .workspace_store import WorkspaceStorageMixin
from .outbound_store import OutboundStorageMixin
from .capture_store import CaptureStorageMixin
from .relay import RelayStorageMixin
from .local_read import LocalReadStorageMixin
from .archive_transfer import ArchiveStorageMixin
from .local_write import LocalWriteStorageMixin
from .vault_runtime import VaultMaintenanceBusy, serialized_keyring_access, serialized_vault_open
from .permissions import effective_slot

logger = logging.getLogger(__name__)


def _check_engine(cipher_version: str, sqlite_version: str) -> None:
    cipher = tuple(map(int, cipher_version.split()[0].split(".")))
    sqlite = tuple(map(int, sqlite_version.split(".")))
    if cipher < (4, 22, 0) or sqlite < (3, 51, 3):
        raise RuntimeError(
            f"Unsupported SQLCipher {cipher_version} / SQLite {sqlite_version}. "
            "Install the sqlcipher3 wheel pinned in requirements.txt."
        )


# Probe once before accessing any vault. An unsupported build must not open
# encrypted storage through a different adapter or a plaintext fallback.
with closing(sqlcipher.connect(":memory:")) as _probe:
    _cipher_row = _probe.execute("PRAGMA cipher_version").fetchone()
    if not _cipher_row:
        raise RuntimeError("The installed sqlcipher3 binding lacks SQLCipher support.")
    _check_engine(_cipher_row[0], sqlcipher.sqlite_version)

_HAS_SQLCIPHER = True

# ---------------------------------------------------------------------------
# SQL schema  (v2 – adds accounts table, account_id FK on emails & folders)
# ---------------------------------------------------------------------------
_SCHEMA_VERSION = 22

_CREATE_MAILBOX_IDENTITIES_TABLE = """
CREATE TABLE IF NOT EXISTS mailbox_identities (
    account_id INTEGER NOT NULL,
    mailbox TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    legacy_uidvalidity INTEGER NOT NULL,
    previous_uidvalidity INTEGER,
    reset_at TEXT,
    PRIMARY KEY (account_id, mailbox)
);
"""


def _decode_imap_utf7(s: str) -> str:
    """Decode an IMAP modified UTF-7 string (RFC 3501) to Unicode."""
    result: list[str] = []
    i = 0
    while i < len(s):
        if s[i] == "&":
            j = s.find("-", i + 1)
            if j == -1:
                result.append(s[i:])
                break
            b64 = s[i + 1 : j]
            if b64 == "":
                result.append("&")
            else:
                padded = b64.replace(",", "/") + "=" * (-len(b64) % 4)
                try:
                    decoded = base64.b64decode(padded).decode("utf-16-be")
                    result.append(decoded)
                except Exception:
                    result.append(s[i : j + 1])
            i = j + 1
        else:
            result.append(s[i])
            i += 1
    return "".join(result)

_CREATE_ACCOUNTS_TABLE = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    imap_host     TEXT    NOT NULL,
    imap_port     INTEGER NOT NULL DEFAULT 993,
    imap_user     TEXT    NOT NULL,
    imap_pass     TEXT    NOT NULL DEFAULT '',
    use_ssl       INTEGER NOT NULL DEFAULT 1,
    sync_mark_read   INTEGER NOT NULL DEFAULT 0,
    sync_archive     INTEGER NOT NULL DEFAULT 0,
    max_messages     INTEGER NOT NULL DEFAULT 200,
    enabled       INTEGER NOT NULL DEFAULT 1,
    sort_order    INTEGER NOT NULL DEFAULT 0,
    sync_folders  TEXT    NOT NULL DEFAULT '',
    source_kind   TEXT    NOT NULL DEFAULT 'imap',
    created_at    TEXT    NOT NULL
);
"""

_CREATE_EMAILS_TABLE = """
CREATE TABLE IF NOT EXISTS emails (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id      INTEGER NOT NULL DEFAULT 0,
    uid             TEXT    NOT NULL,
    folder          TEXT    NOT NULL DEFAULT 'INBOX',
    subject         TEXT,
    sender          TEXT,
    recipients      TEXT,
    cc              TEXT,
    date            TEXT,
    body            TEXT,
    html_body       TEXT,
    received_date   TEXT    NOT NULL,
    is_read         INTEGER NOT NULL DEFAULT 0,
    is_flagged      INTEGER NOT NULL DEFAULT 0,
    has_attachments INTEGER NOT NULL DEFAULT 0,
    message_id      TEXT,
    in_reply_to     TEXT,
    references_     TEXT,
    size            INTEGER DEFAULT 0,
    is_deleted      INTEGER NOT NULL DEFAULT 0,
    labels          TEXT,
    raw_headers     TEXT,
    UNIQUE(account_id, uid)
);
"""

_CREATE_ATTACHMENTS_TABLE = """
CREATE TABLE IF NOT EXISTS attachments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email_id      INTEGER NOT NULL,
    filename      TEXT    NOT NULL,
    content_type  TEXT,
    content_id    TEXT,
    size          INTEGER DEFAULT 0,
    data          BLOB,
    FOREIGN KEY (email_id) REFERENCES emails(id) ON DELETE CASCADE
);
"""

_CREATE_FOLDERS_TABLE = """
CREATE TABLE IF NOT EXISTS folders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    INTEGER NOT NULL DEFAULT 0,
    name          TEXT    NOT NULL,
    imap_name     TEXT,
    message_count INTEGER DEFAULT 0,
    unread_count  INTEGER NOT NULL DEFAULT 0,
    last_sync     TEXT,
    UNIQUE(account_id, name)
);
"""

_CREATE_LABEL_USAGE_TABLE = """
CREATE TABLE IF NOT EXISTS label_usage (
    account_id    INTEGER NOT NULL DEFAULT 0,
    label         TEXT    NOT NULL,
    usage_count   INTEGER NOT NULL DEFAULT 0,
    UNIQUE(account_id, label)
);
"""

_CREATE_EMAIL_LABELS_TABLE = """
CREATE TABLE IF NOT EXISTS email_labels (
    email_id      INTEGER NOT NULL,
    account_id    INTEGER NOT NULL DEFAULT 0,
    label         TEXT    NOT NULL,
    UNIQUE(email_id, label),
    FOREIGN KEY (email_id) REFERENCES emails(id) ON DELETE CASCADE
);
"""

_CREATE_META_TABLE = """
CREATE TABLE IF NOT EXISTS vault_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

_CREATE_FILTERS_TABLE = """
CREATE TABLE IF NOT EXISTS filters (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    INTEGER NOT NULL DEFAULT 0,
    name          TEXT    NOT NULL,
    criteria      TEXT    NOT NULL,
    action        TEXT    NOT NULL,
    action_value  TEXT,
    enabled       INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT    NOT NULL
);
"""

_CREATE_API_KEYS_TABLE = """
CREATE TABLE IF NOT EXISTS api_keys (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    key_hash      TEXT    NOT NULL UNIQUE,
    prefix        TEXT    NOT NULL,
    permissions   TEXT    NOT NULL DEFAULT 'read',
    account_ids   TEXT    NOT NULL DEFAULT '',
    revoked       INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL,
    last_used     TEXT
);
"""

_CREATE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_emails_uid       ON emails(account_id, uid);
CREATE INDEX IF NOT EXISTS idx_emails_folder    ON emails(account_id, folder);
CREATE INDEX IF NOT EXISTS idx_emails_date      ON emails(received_date);
CREATE INDEX IF NOT EXISTS idx_emails_folder_deleted_date ON emails(account_id, folder, is_deleted, received_date);
CREATE INDEX IF NOT EXISTS idx_emails_deleted_date ON emails(is_deleted, received_date);
CREATE INDEX IF NOT EXISTS idx_emails_global_newest_first ON emails(
    folder,
    is_deleted,
    COALESCE(date, received_date) DESC,
    id DESC
);
CREATE INDEX IF NOT EXISTS idx_emails_newest_first ON emails(
    account_id,
    folder,
    is_deleted,
    COALESCE(date, received_date) DESC,
    id DESC
);
CREATE INDEX IF NOT EXISTS idx_email_labels_label_email ON email_labels(label, email_id);
CREATE INDEX IF NOT EXISTS idx_email_labels_account_label ON email_labels(account_id, label);
CREATE INDEX IF NOT EXISTS idx_emails_msgid     ON emails(message_id);
CREATE INDEX IF NOT EXISTS idx_emails_deleted   ON emails(is_deleted);
CREATE INDEX IF NOT EXISTS idx_attach_email     ON attachments(email_id);
CREATE INDEX IF NOT EXISTS idx_apikeys_hash     ON api_keys(key_hash);
CREATE INDEX IF NOT EXISTS idx_label_usage_account_label ON label_usage(account_id, label);
"""


class StorageError(Exception):
    """Base exception for storage errors."""


class StorageBusyError(StorageError, VaultMaintenanceBusy):
    """A valid vault could not acquire an exclusive journal transition."""


class VaultLockedError(StorageError):
    """Raised when attempting to access a locked vault."""


class InvalidPasswordError(StorageError):
    """Raised when the master password is incorrect."""


# ---------------------------------------------------------------------------
# VaultKeyring – manages the .cbox.keys sidecar for API-key-based vault access
# ---------------------------------------------------------------------------


class VaultKeyring:
    """Manages the ``.cbox.keys`` sidecar file beside a vault.

    The sidecar holds **key_slots** only — each slot seals the vault's
    master password with an X25519 public key (via NaCl SealedBox).
    The master password itself is never stored in plaintext; the sidecar
    is purely an API-key feature.  Deleting the sidecar invalidates all
    API keys but leaves the vault fully accessible with the master password.
    """

    def __init__(self, vault_path: Path) -> None:
        self.sidecar_path = vault_path.with_suffix(vault_path.suffix + ".keys")

    @property
    def exists(self) -> bool:
        return self.sidecar_path.is_file()

    @serialized_keyring_access
    def load(self) -> dict[str, Any]:
        with open(self.sidecar_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    @serialized_keyring_access
    def save(self, data: dict[str, Any]) -> None:
        import stat as _stat

        tmp = self.sidecar_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        tmp.replace(self.sidecar_path)
        try:
            self.sidecar_path.chmod(_stat.S_IRUSR | _stat.S_IWUSR)
        except OSError:
            pass

    def _ensure_sidecar(self) -> dict[str, Any]:
        """Load existing sidecar or create an empty one."""
        if self.exists:
            return self.load()
        data: dict[str, Any] = {"version": 1, "key_slots": []}
        self.save(data)
        return data

    # -- key slots --------------------------------------------------------

    @staticmethod
    def fingerprint_for_pubkey(pubkey_bytes: bytes) -> str:
        return hashlib.sha256(pubkey_bytes).hexdigest()[:16]

    def unseal_password_with_private_key(
        self, private_key_b64: str,
    ) -> tuple[str, dict[str, Any]]:
        """Unseal the master password using a base64-encoded X25519 private key.

        Returns ``(password, slot_metadata)``.
        Raises `InvalidPasswordError` if no matching non-revoked slot exists.
        """
        from nacl.public import PrivateKey, SealedBox

        private_key = PrivateKey(base64.b64decode(private_key_b64))
        fp = self.fingerprint_for_pubkey(bytes(private_key.public_key))

        data = self.load()
        for slot in data.get("key_slots", []):
            if slot.get("fingerprint") == fp and not slot.get("revoked", False):
                effective = effective_slot(data, int(slot["id"]))
                if effective is None:
                    raise InvalidPasswordError("Key or delegation ancestor is inactive.")
                password_bytes = SealedBox(private_key).decrypt(
                    base64.b64decode(slot["sealed_password"]),
                )
                return password_bytes.decode("utf-8"), effective

        raise InvalidPasswordError("No matching key slot or key is revoked.")

    @serialized_keyring_access
    def add_key_slot(
        self,
        password: str,
        name: str,
        permissions: str,
        account_ids: str,
    ) -> tuple[int, str]:
        """Create a new key slot.  Returns ``(slot_id, private_key_b64)``."""
        from nacl.public import PrivateKey, SealedBox

        private_key = PrivateKey.generate()
        pub_bytes = bytes(private_key.public_key)
        fp = self.fingerprint_for_pubkey(pub_bytes)
        sealed_password = SealedBox(private_key.public_key).encrypt(
            password.encode("utf-8"),
        )

        data = self._ensure_sidecar()
        slots = data.setdefault("key_slots", [])
        next_id = max(int(data.get("next_slot_id", 1)), max((s["id"] for s in slots), default=0) + 1)
        data["next_slot_id"] = next_id + 1
        slots.append({
            "id": next_id,
            "name": name,
            "fingerprint": fp,
            "pubkey": base64.b64encode(pub_bytes).decode(),
            "sealed_password": base64.b64encode(sealed_password).decode(),
            "permissions": permissions,
            "account_ids": account_ids,
            "created_at": datetime.utcnow().isoformat() + "Z",
            "revoked": False,
            "parent_id": None,
        })
        self.save(data)
        return next_id, base64.b64encode(bytes(private_key)).decode()

    @serialized_keyring_access
    def re_seal_all_slots(self, new_password: str) -> None:
        """Re-seal every non-revoked key slot with *new_password*.

        Called after a master-password change so existing API keys
        continue to work.
        """
        from nacl.public import PublicKey, SealedBox

        data = self.load()
        for slot in data.get("key_slots", []):
            if slot.get("revoked", False):
                continue
            pub = PublicKey(base64.b64decode(slot["pubkey"]))
            slot["sealed_password"] = base64.b64encode(
                SealedBox(pub).encrypt(new_password.encode("utf-8")),
            ).decode()
        for name in ("background_service", "local_background_service"):
            service = data.get(name)
            if service and service.get("pubkey"):
                service["sealed_password"] = base64.b64encode(
                    SealedBox(PublicKey(base64.b64decode(service["pubkey"]))).encrypt(new_password.encode("utf-8"))
                ).decode()
        # No secret: invalidates process-only service handles after rekey even
        # when there has never been a persistent service credential.
        data["password_generation"] = os.urandom(16).hex()
        self.save(data)

    @serialized_keyring_access
    def revoke_key_slot(self, key_id: int) -> None:
        data = self.load()
        for slot in data.get("key_slots", []):
            if slot["id"] == key_id:
                slot["revoked"] = True
                break
        self.save(data)

    @serialized_keyring_access
    def delete_key_slot(self, key_id: int) -> None:
        data = self.load()
        data["key_slots"] = [
            s for s in data.get("key_slots", []) if s["id"] != key_id
        ]
        self.save(data)

    def list_key_slots(self) -> list[dict[str, Any]]:
        data = self.load()
        return [
            {
                "id": s["id"],
                "name": s["name"],
                "fingerprint": s["fingerprint"],
                "permissions": s["permissions"],
                "account_ids": s.get("account_ids", ""),
                "sender_ids": s.get("sender_ids", ""),
                "created_at": s["created_at"],
                "revoked": s.get("revoked", False),
                "parent_id": s.get("parent_id"),
            }
            for s in data.get("key_slots", [])
        ]


class OgygiaStorage(RelayStorageMixin, CaptureStorageMixin, ArchiveStorageMixin, OutboundStorageMixin, LocalReadStorageMixin, LocalWriteStorageMixin, WorkspaceStorageMixin):
    """Encrypted email vault backed by a SQLCipher database.

    Thread-safe: every public method acquires its own connection through
    ``_get_conn()`` backed by ``threading.local()`` so each thread gets
    its own SQLite connection (required by SQLite).

    Usage::

        storage = OgygiaStorage("my_vault.cbox")
        storage.open("my-master-password")
        emails = storage.list_emails()
        storage.close()
    """

    def __init__(self, vault_path: str | os.PathLike[str]) -> None:
        self.vault_path = Path(vault_path)
        self._password: str | None = None
        self._keyring: VaultKeyring | None = None
        self._is_open = False
        self._local = threading.local()
        self._connections_lock = threading.RLock()
        self._connections: set[Any] = set()
        self._connection_generation = 0

    # ------------------------------------------------------------------
    # Thread-local connection management
    # ------------------------------------------------------------------

    def _get_conn(self) -> Any:
        """Return a thread-local SQLite/SQLCipher connection."""
        with self._connections_lock:
            if not self._is_open or self._password is None:
                raise VaultLockedError("Vault is locked. Call open() first.")
            conn = getattr(self._local, "conn", None)
            if conn is not None and getattr(self._local, "generation", -1) == self._connection_generation:
                return conn
            conn = self._open_raw(self._password)
            self._local.conn = conn
            self._local.generation = self._connection_generation
            return conn

    def release_thread_connection(self) -> None:
        """Release only this worker's connection when its thread exits."""
        with self._connections_lock:
            conn = getattr(self._local, "conn", None)
            self._local.conn = None
            if conn in self._connections:
                self._connections.remove(conn)
                conn.close()

    def _open_raw(self, password: str) -> Any:
        """Open a raw connection with a password string."""
        conn = sqlcipher.connect(str(self.vault_path), check_same_thread=False)
        cur = conn.cursor()
        cur.execute(f"PRAGMA key = '{_escape_pragma(password)}'")
        cur.execute("PRAGMA cipher_compatibility = 4")
        # Best-effort read-path tuning for faster first queries on larger vaults.
        try:
            cur.execute("PRAGMA temp_store = MEMORY")
            cur.execute("PRAGMA cache_size = -20000")
            cur.execute("PRAGMA mmap_size = 268435456")
        except Exception:
            pass
        try:
            cur.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except Exception as exc:
            # Some SQLCipher Windows builds report invalid ciphertext as a
            # MemoryError. Retire the raw connection before translating it.
            conn.close()
            if isinstance(exc, sqlcipher.OperationalError) and any(word in str(exc).lower() for word in ("busy", "locked")):
                raise StorageBusyError("Vault is busy. Retry after active vault work finishes.") from exc
            raise InvalidPasswordError("Wrong password or invalid encrypted vault.") from exc
        cur.execute("PRAGMA busy_timeout = 10000")
        try:
            self._enable_wal(conn)
        except Exception:
            conn.close()
            raise
        # PRAGMA optimize can run ANALYZE and wait for an active index writer.
        # Opening a request connection must not perform that maintenance.
        with self._connections_lock:
            self._connections.add(conn)
        return conn

    def _enable_wal(self, conn: Any) -> None:
        # Persistent WAL keeps readers available while the metadata CREATE
        # spills encrypted pages. Change mode before migrations/workers, and
        # never silently fall back to rollback journaling on a busy vault.
        conn.execute("PRAGMA busy_timeout=1000")
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        except sqlcipher.OperationalError as exc:
            if any(word in str(exc).lower() for word in ("busy", "locked")):
                raise StorageBusyError("Vault is busy. Retry after active vault work finishes.") from exc
            raise StorageError("Unable to enable concurrent encrypted vault reads.") from exc
        finally:
            conn.execute("PRAGMA busy_timeout=10000")
        if str(mode).lower() != "wal":
            raise StorageBusyError("Vault is busy. Retry after active vault work finishes.")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @serialized_vault_open
    def open(self, password: str) -> None:
        """Open (or create) the encrypted vault with *password*.

        The master password is used directly as the SQLCipher key via
        ``PRAGMA key``.  The ``.cbox.keys`` sidecar is NOT involved
        when opening with the master password.
        """
        vault_parent = self.vault_path.parent
        try:
            vault_parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            raise StorageError(
                f"Failed to prepare vault directory '{vault_parent}': {exc}"
            ) from exc

        is_new = not self.vault_path.exists() or self.vault_path.stat().st_size == 0

        try:
            conn = self._open_raw(password)
            self._local.conn = conn
            self._local.generation = self._connection_generation
            self._password = password
            self._keyring = VaultKeyring(self.vault_path)
            self._is_open = True
            if is_new:
                self._init_schema(conn)
                logger.info(
                    "Vault %s created.", self.vault_path.name,
                )
            else:
                self._maybe_migrate(conn)
                logger.info(
                    "Vault %s opened.", self.vault_path.name,
                )
            self.start_search_index()
        except (InvalidPasswordError, StorageError):
            self.close()
            raise
        except Exception as exc:
            self.close()
            msg = str(exc).lower()
            if "encrypt" in msg or "not a database" in msg:
                raise InvalidPasswordError(
                    "Wrong password or the file is not a valid vault."
                ) from exc
            if "unable to open database file" in msg:
                vault_parent = self.vault_path.parent
                logger.error(
                    "Failed to open vault database file. path=%s, parent=%s, "
                    "parent_exists=%s, parent_writable=%s",
                    self.vault_path,
                    vault_parent,
                    vault_parent.exists(),
                    os.access(vault_parent, os.W_OK),
                    exc_info=exc,
                )
                raise StorageError(
                    "Failed to open vault: unable to open database file. "
                    "Please verify that the vault path exists and is writable."
                ) from exc
            raise StorageError(f"Failed to open vault: {exc}") from exc

    @serialized_vault_open
    def open_with_private_key(self, private_key_b64: str) -> dict[str, Any]:
        """Open the vault using a base64-encoded X25519 private key.

        The private key is used to unseal the master password from the
        ``.cbox.keys`` sidecar, which is then used to open the vault
        via ``PRAGMA key`` — exactly the same as ``open(password)``.

        Returns the key-slot metadata dict (permissions, account_ids …).
        """
        keyring = VaultKeyring(self.vault_path)
        if not keyring.exists:
            raise StorageError(
                "No sidecar file found. Cannot open with private key."
            )

        try:
            password, slot_meta = keyring.unseal_password_with_private_key(
                private_key_b64
            )
        except Exception as exc:
            raise InvalidPasswordError(
                "Invalid private key or key revoked."
            ) from exc

        try:
            conn = self._open_raw(password)
            self._local.conn = conn
            self._local.generation = self._connection_generation
            self._password = password
            self._keyring = keyring
            self._is_open = True
            self._maybe_migrate(conn)
            self.start_search_index()
            logger.info(
                "Vault %s opened via API key (fingerprint=%s).",
                self.vault_path.name,
                slot_meta.get("fingerprint"),
            )
            return slot_meta
        except StorageError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise StorageError(f"Failed to open vault: {exc}") from exc

    def close(self) -> None:
        """Close this handle's connections; independent index work continues."""
        # Search indexing owns an independent handle. Maintenance/rekey callers
        # explicitly stop the path-wide worker before changing vault files.
        with self._connections_lock:
            self._is_open = False
            self._password = None
            self._keyring = None
            self._connection_generation += 1
            connections = list(self._connections)
            self._connections.clear()
            self._local.conn = None
        for conn in connections:
            try:
                conn.close()
            except Exception:
                pass
        logger.info("Vault closed.")

    def change_password(self, current_password: str, new_password: str) -> None:
        self._require_open()
        if self._password is not None and current_password != self._password:
            raise InvalidPasswordError("Current master password is incorrect.")
        if _HAS_SQLCIPHER:
            self.stop_search_index()
            conn = self._get_conn()
            conn.cursor().execute(
                f"PRAGMA rekey = '{_escape_pragma(new_password)}'"
            )
            self._password = new_password
            # Idle worker threads must reopen with the new page key. The API
            # maintenance guard excludes concurrent requests before rekey.
            with self._connections_lock:
                self._connection_generation += 1
                stale = self._connections - {conn}
                self._connections = {conn}
                self._local.generation = self._connection_generation
                for old_conn in stale:
                    old_conn.close()
            # Re-seal API key slots so existing keys still work
            if self._keyring and self._keyring.exists:
                self._keyring.re_seal_all_slots(new_password)
            logger.info("Master password changed.")
            self.start_search_index()
        else:
            raise StorageError("Password change requires SQLCipher support.")

    @property
    def is_open(self) -> bool:
        return self._is_open

    def __enter__(self) -> "OgygiaStorage":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Account CRUD
    # ------------------------------------------------------------------

    def add_account(self, data: dict[str, Any]) -> int:
        """Create a new IMAP account. Returns the new account id."""
        self._require_open()
        mailbox_roles = self._validated_mailbox_roles(data.get("mailbox_roles"))
        conn = self._get_conn()
        cur = conn.cursor()
        imap_host = str(data["imap_host"]).strip()
        imap_user = str(data["imap_user"]).strip()
        imap_pass = str(data.get("imap_pass", "")).rstrip("\r\n")
        display_name = str(data.get("name", imap_user)).strip() or imap_user
        cur.execute(
            """
            INSERT INTO accounts
                (name, imap_host, imap_port, imap_user, imap_pass,
                 use_ssl, sync_mark_read, sync_archive, max_messages, enabled,
                 sync_folders, idle_enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                display_name,
                imap_host,
                data.get("imap_port", 993),
                imap_user,
                imap_pass,
                int(data.get("use_ssl", True)),
                int(data.get("sync_mark_read", False)),
                int(data.get("sync_archive", False)),
                data.get("max_messages", 200),
                int(data.get("enabled", True)),
                str(data.get("sync_folders", "")),
                int(data.get("idle_enabled", False)),
                datetime.utcnow().isoformat(),
            ),
        )
        account_id = cur.lastrowid

        # Seed default folders for this account
        for folder in ("INBOX", "Sent", "Drafts", "Trash", "Spam"):
            conn.execute(
                "INSERT OR IGNORE INTO folders (account_id, name, imap_name) VALUES (?, ?, ?)",
                (account_id, folder, folder),
            )
        self._save_user_mailbox_roles(conn, account_id, mailbox_roles)
        conn.commit()
        return account_id  # type: ignore[return-value]

    def update_account(self, account_id: int, data: dict[str, Any]) -> None:
        self._require_open()
        mailbox_roles = self._validated_mailbox_roles(data.get("mailbox_roles"))
        conn = self._get_conn()
        fields = []
        values: list[Any] = []
        allowed = (
            "name", "imap_host", "imap_port", "imap_user", "imap_pass",
            "use_ssl", "sync_mark_read", "sync_archive", "max_messages", "enabled",
            "sort_order", "sync_folders", "idle_enabled",
        )
        bool_fields = ("use_ssl", "sync_mark_read", "sync_archive", "enabled", "idle_enabled")
        for key in allowed:
            if key in data:
                fields.append(f"{key} = ?")
                val = data[key]
                if key in ("name", "imap_host", "imap_user") and isinstance(val, str):
                    val = val.strip()
                if key == "imap_pass" and isinstance(val, str):
                    val = val.rstrip("\r\n")
                if key in bool_fields:
                    val = int(val)
                values.append(val)
        if not fields and not mailbox_roles:
            return
        if fields:
            if "imap_pass" in data:
                fields.append("auth_revision = auth_revision + 1")
            # Check and update in one statement, even during concurrent sign-in.
            guard = []
            for key in ("imap_host", "imap_port", "imap_user", "use_ssl", "imap_pass"):
                if key in data:
                    guard.append(f"{key} = ?")
                    values.append(data[key])
            condition = " AND ".join(guard) or "1"
            values.append(account_id)
            changed = conn.execute(
                f"UPDATE accounts SET {', '.join(fields)} WHERE "
                f"(oauth_provider = '' OR ({condition})) AND id = ?", values
            )
            if not changed.rowcount:
                conn.rollback()
                raise ValueError("Check the account and disconnect OAuth before changing its credentials.")
        self._save_user_mailbox_roles(conn, account_id, mailbox_roles)
        conn.commit()

    def delete_account(self, account_id: int) -> None:
        self._require_open()
        conn = self._get_conn()
        conn.execute("DELETE FROM label_usage WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM email_labels WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM attachments WHERE email_id IN (SELECT id FROM emails WHERE account_id=?)", (account_id,))
        conn.execute("DELETE FROM emails WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM folders WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM mailbox_identities WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM mailbox_roles WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM mail_oauth WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        conn.commit()

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM accounts WHERE id = ?", (account_id,))
        row = cur.fetchone()
        if not row:
            return None
        account = _row_to_dict(cur, row)
        account["mailbox_roles"] = self._user_mailbox_roles(account_id)
        return account

    def list_accounts(self) -> list[dict[str, Any]]:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM accounts ORDER BY sort_order, id")
        accounts = [_row_to_dict(cur, row) for row in cur.fetchall()]
        for account in accounts:
            account["mailbox_roles"] = self._user_mailbox_roles(account["id"])
        return accounts

    def reorder_accounts(self, account_ids: list[int]) -> None:
        """Set sort_order for accounts based on the given ID order."""
        self._require_open()
        conn = self._get_conn()
        for idx, aid in enumerate(account_ids):
            conn.execute(
                "UPDATE accounts SET sort_order = ? WHERE id = ?",
                (idx, aid),
            )
        conn.commit()

    # ------------------------------------------------------------------
    # Email CRUD
    # ------------------------------------------------------------------

    def store_email(self, email_data: dict[str, Any], *, _commit: bool = True) -> int:
        """Insert a single email. Returns the new row ``id``."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        folder = str(email_data.get("folder", "INBOX"))
        account_id = int(email_data.get("account_id", 0))
        if conn.execute("SELECT 1 FROM source_uid_tombstones WHERE account_id=? AND uid=?", (account_id, email_data["uid"])).fetchone():
            return 0
        labels = self._parse_labels(str(email_data.get("labels", "")))
        if _commit:
            self.upsert_folder(folder, folder, account_id)
        cur.execute(
            """
            INSERT OR IGNORE INTO emails
                (account_id, uid, folder, subject, sender, recipients, cc, date,
                 body, html_body, received_date, is_read, is_flagged,
                 has_attachments, message_id, in_reply_to, references_, size,
                 labels, raw_headers)
            VALUES
                (:account_id, :uid, :folder, :subject, :sender, :recipients,
                 :cc, :date, :body, :html_body, :received_date, :is_read,
                 :is_flagged, :has_attachments, :message_id, :in_reply_to,
                 :references_, :size, :labels, :raw_headers)
            """,
            _email_params(email_data),
        )
        inserted = cur.rowcount == 1
        if inserted:
            email_id = int(cur.lastrowid)
            self._store_raw_mime(conn, email_id, email_data.get("raw_mime"))
            self._index_thread_tokens(
                conn, email_id, account_id, email_data.get("message_id", ""),
                email_data.get("in_reply_to", ""), email_data.get("references_", ""),
            )
            unread_delta = 0 if int(email_data.get("is_read", False)) else 1
            self._adjust_folder_counts(
                conn,
                account_id=account_id,
                folder=folder,
                message_delta=1,
                unread_delta=unread_delta,
            )
            self._replace_email_labels(
                conn,
                email_id=email_id,
                account_id=account_id,
                old_labels=[],
                new_labels=labels,
                is_deleted=False,
            )
        if _commit:
            conn.commit()
        if inserted:
            return email_id
        existing = conn.execute("SELECT id FROM emails WHERE account_id=? AND uid=?", (account_id, email_data["uid"])).fetchone()
        return int(existing[0])

    def store_synced_message(self, parsed: dict[str, Any]) -> int | None:
        """Commit body, attachments and dedup key together, or roll them all back.

        A retry must never overwrite an existing email or append its attachments.
        The per-vault sync slot serializes callers of this method.
        """
        data = parsed["email"]
        self.upsert_folder(data["folder"], data["folder"], data["account_id"])
        conn = self._get_conn()
        with conn:
            if self.has_uid(data["uid"], data["account_id"]):
                return None
            email_id = self.store_email(data, _commit=False)
            if not email_id:
                return None
            for attachment in parsed.get("attachments", []):
                self.store_attachment(email_id, attachment, _commit=False)
        return email_id

    def store_attachment(
        self, email_id: int, attachment: dict[str, Any], *, _commit: bool = True
    ) -> int:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO attachments (email_id, filename, content_type, content_id, size, data)
            VALUES (:email_id, :filename, :content_type, :content_id, :size, :data)
            """,
            {
                "email_id": email_id,
                "filename": attachment.get("filename", "unknown"),
                "content_type": attachment.get("content_type", "application/octet-stream"),
                "content_id": attachment.get("content_id"),
                "size": attachment.get("size", 0),
                "data": attachment.get("data", b""),
            },
        )
        conn.execute("UPDATE emails SET has_attachments = 1 WHERE id = ?", (email_id,))
        if _commit:
            conn.commit()
        return cur.lastrowid  # type: ignore[return-value]

    def get_email(self, email_id: int) -> dict[str, Any] | None:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT e.id, e.account_id, e.uid, e.folder, e.subject, e.sender,
                   e.recipients, e.cc, e.date, e.body, e.html_body,
                   e.received_date, e.is_read, e.is_flagged,
                    e.has_attachments AS has_attachments,
                   e.message_id, e.in_reply_to, e.references_, e.size,
                   e.labels, e.raw_headers, e.is_deleted
                   , e.workspace_revision
            FROM emails e
            WHERE e.id = ?
            """,
            (email_id,),
        )
        row = cur.fetchone()
        return _row_to_dict(cur, row) if row else None

    def list_emails(
        self,
        folder: str = "INBOX",
        account_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
        sort: str = "date_desc",
        search: str | None = None,
        search_body: str | None = None,
        label: str | None = None,
        all_folders: bool = False,
        include_deleted: bool = False,
        search_from: str | None = None,
        search_subject: str | None = None,
        search_account: str | None = None,
        search_date: str | None = None,
        search_to: str | None = None,
        has_attachment: bool = False,
    ) -> list[dict[str, Any]]:
        """Compatibility list using the common workspace query/count policy."""
        filters = {key: value for key, value in locals().items()
                   if key not in ("self", "limit", "offset") and value is not None}
        if not has_attachment:
            filters.pop("has_attachment", None)
        if label:
            filters.pop("folder", None)
        return self.query_messages(filters, limit=limit, offset=offset)["items"]

    def get_attachments(self, email_id: int) -> list[dict[str, Any]]:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT id, email_id, filename, content_type, content_id, size "
            "FROM attachments WHERE email_id = ?",
            (email_id,),
        )
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def get_attachment_data(self, attachment_id: int) -> bytes | None:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT data FROM attachments WHERE id = ?", (attachment_id,))
        row = cur.fetchone()
        return row[0] if row else None

    def get_attachment(self, attachment_id: int) -> dict[str, Any] | None:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT id, email_id, filename, content_type, content_id, size FROM attachments WHERE id = ?",
            (attachment_id,),
        )
        row = cur.fetchone()
        return _row_to_dict(cur, row) if row else None

    def get_emails_for_export(
        self,
        folder: str = "INBOX",
        account_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return full email data (with body) for export."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        query = "SELECT * FROM emails WHERE folder = ? AND is_deleted = 0"
        params: list[Any] = [folder]
        if account_id is not None:
            query += " AND account_id = ?"
            params.append(account_id)
        query += " ORDER BY COALESCE(date, received_date) ASC"
        cur.execute(query, params)
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def get_attachments_for_email(self, email_id: int) -> list[dict[str, Any]]:
        """Return full attachment data (with blob) for export."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM attachments WHERE email_id = ?", (email_id,))
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def mark_read(self, email_id: int, is_read: bool = True) -> None:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, folder, is_deleted, is_read FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if row and not row[2] and bool(row[3]) != bool(is_read):
            self._adjust_folder_counts(
                conn,
                account_id=row[0],
                folder=row[1],
                unread_delta=-1 if is_read else 1,
            )
        conn.execute("UPDATE emails SET is_read = ? WHERE id = ?", (int(is_read), email_id))
        conn.commit()

    def mark_flagged(self, email_id: int, is_flagged: bool = True) -> None:
        self._require_open()
        conn = self._get_conn()
        conn.execute(
            "UPDATE emails SET is_flagged = ? WHERE id = ?",
            (int(is_flagged), email_id),
        )
        conn.commit()

    def delete_email(self, email_id: int) -> None:
        """Move email to Trash folder (UID retained so it won't re-sync)."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, folder, is_deleted, is_read, labels FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if not row or (row[1] == "Trash" and not row[2]):
            return
        account_id = row[0]
        if row and not row[2]:
            self._adjust_folder_counts(
                conn,
                account_id=account_id,
                folder=row[1],
                message_delta=-1,
                unread_delta=-1 if not row[3] else 0,
            )
        conn.execute(
            "UPDATE emails SET folder = 'Trash', is_deleted = 0 WHERE id = ?",
            (email_id,),
        )
        conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,'Trash','Trash')", (account_id,))
        if row[2]:
            self._adjust_label_usage(conn, account_id, self._parse_labels(row[4]), 1)
        self._adjust_folder_counts(conn, account_id=account_id, folder='Trash', message_delta=1, unread_delta=0 if row and row[3] else 1)
        conn.commit()

    def purge_email(self, email_id: int) -> None:
        """Hard-delete an email permanently (UID forgotten – will re-sync)."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, folder, is_deleted, is_read, labels FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if row and not row[2]:
            self._adjust_folder_counts(
                conn,
                account_id=row[0],
                folder=row[1],
                message_delta=-1,
                unread_delta=-1 if not row[3] else 0,
            )
            self._adjust_label_usage(
                conn,
                account_id=row[0],
                labels=self._parse_labels(row[4] or ""),
                delta=-1,
            )
        conn.execute("DELETE FROM email_labels WHERE email_id = ?", (email_id,))
        conn.execute("DELETE FROM attachments WHERE email_id = ?", (email_id,))
        conn.execute("DELETE FROM emails WHERE id = ?", (email_id,))
        conn.commit()

    def phantom_email(self, email_id: int) -> None:
        """Strip body/attachments but keep UID so the email won't re-sync.

        The email becomes a lightweight 'phantom' record: metadata remains
        (sender, subject, date) for reference, but body, html_body, and
        raw_headers are cleared and attachments are deleted to free space.
        """
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, folder, is_deleted, is_read, labels FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if row and not row[2]:
            self._adjust_folder_counts(
                conn,
                account_id=row[0],
                folder=row[1],
                message_delta=-1,
                unread_delta=-1 if not row[3] else 0,
            )
            self._adjust_label_usage(
                conn,
                account_id=row[0],
                labels=self._parse_labels(row[4] or ""),
                delta=-1,
            )
        conn.execute("DELETE FROM attachments WHERE email_id = ?", (email_id,))
        conn.execute(
            "UPDATE emails SET body = '', html_body = '', raw_headers = '', "
            "has_attachments = 0, is_deleted = 1 WHERE id = ?",
            (email_id,),
        )
        conn.execute("DELETE FROM email_original_mime WHERE email_id=?", (email_id,))
        conn.commit()

    def phantom_folder(
        self,
        folder: str,
        account_id: int | None = None,
    ) -> int:
        """Phantom-delete all emails in a folder. Returns count affected."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        query = "SELECT id FROM emails WHERE folder = ? AND is_deleted = 0"
        params: list[Any] = [folder]
        if account_id is not None:
            query += " AND account_id = ?"
            params.append(account_id)
        cur.execute(query, params)
        ids = [row[0] for row in cur.fetchall()]
        for eid in ids:
            self.phantom_email(eid)
        return len(ids)

    def list_phantom_emails(
        self, account_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Return phantom (removed) emails that keep synced status."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        query = """
            SELECT e.id, e.account_id, e.uid, e.folder, e.subject, e.sender,
                   e.date, e.received_date, e.is_read, e.is_flagged, e.labels,
                   a.name AS account_name
            FROM emails e
            LEFT JOIN accounts a ON a.id = e.account_id
            WHERE e.is_deleted = 1 AND e.body = '' AND e.html_body = ''
        """
        params: list[Any] = []
        if account_id is not None:
            query += " AND e.account_id = ?"
            params.append(account_id)
        query += " ORDER BY e.date DESC"
        cur.execute(query, params)
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def restore_email(self, email_id: int) -> None:
        """Restore a soft-deleted email."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, folder, is_deleted, is_read, labels FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if row and row[2]:
            self._adjust_folder_counts(
                conn,
                account_id=row[0],
                folder=row[1],
                message_delta=1,
                unread_delta=0 if row[3] else 1,
            )
            self._adjust_label_usage(
                conn,
                account_id=row[0],
                labels=self._parse_labels(row[4] or ""),
                delta=1,
            )
        conn.execute("UPDATE emails SET is_deleted = 0 WHERE id = ?", (email_id,))
        conn.commit()

    def reset_deleted_emails(self, account_id: int | None = None) -> int:
        """Purge all soft-deleted emails so they will be re-synced.

        Returns number of rows removed.
        """
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        if account_id is not None:
            conn.execute("DELETE FROM attachments WHERE email_id IN (SELECT id FROM emails WHERE is_deleted=1 AND account_id=?)", (account_id,))
            conn.execute(
                "DELETE FROM email_labels WHERE email_id IN (SELECT id FROM emails WHERE is_deleted = 1 AND account_id = ?)",
                (account_id,),
            )
            cur.execute(
                "DELETE FROM emails WHERE is_deleted = 1 AND account_id = ?",
                (account_id,),
            )
        else:
            conn.execute("DELETE FROM attachments WHERE email_id IN (SELECT id FROM emails WHERE is_deleted=1)")
            conn.execute(
                "DELETE FROM email_labels WHERE email_id IN (SELECT id FROM emails WHERE is_deleted = 1)",
            )
            cur.execute("DELETE FROM emails WHERE is_deleted = 1")
        conn.commit()
        return cur.rowcount

    def move_email(self, email_id: int, new_folder: str) -> None:
        """Move an email to a different local folder."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, folder, is_deleted, is_read FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if row and not row[2] and row[1] != new_folder:
            self._adjust_folder_counts(
                conn,
                account_id=row[0],
                folder=row[1],
                message_delta=-1,
                unread_delta=-1 if not row[3] else 0,
            )
            conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,?,?)", (row[0], new_folder, new_folder))
            self._adjust_folder_counts(
                conn,
                account_id=row[0],
                folder=new_folder,
                message_delta=1,
                unread_delta=0 if row[3] else 1,
            )
        conn.execute("UPDATE emails SET folder = ? WHERE id = ?", (new_folder, email_id))
        conn.commit()

    def mark_spam(self, email_id: int) -> None:
        """Move email to Spam folder."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, folder, is_deleted, is_read, labels FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if not row or (row[1] == "Spam" and not row[2]):
            return
        account_id = row[0]
        if row and not row[2] and row[1] != 'Spam':
            self._adjust_folder_counts(
                conn,
                account_id=account_id,
                folder=row[1],
                message_delta=-1,
                unread_delta=-1 if not row[3] else 0,
            )
            conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,'Spam','Spam')", (account_id,))
            self._adjust_folder_counts(
                conn,
                account_id=account_id,
                folder='Spam',
                message_delta=1,
                unread_delta=0 if row[3] else 1,
            )
        elif row[2]:
            conn.execute("INSERT OR IGNORE INTO folders(account_id,name,imap_name) VALUES(?,'Spam','Spam')", (account_id,))
            self._adjust_folder_counts(conn, account_id, "Spam", 1, 0 if row[3] else 1)
            self._adjust_label_usage(conn, account_id, self._parse_labels(row[4]), 1)
        conn.execute("UPDATE emails SET folder = 'Spam', is_deleted = 0 WHERE id = ?", (email_id,))
        conn.commit()

    def add_label(self, email_id: int, label: str) -> None:
        """Append a custom label to an email."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT labels FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if not row:
            return
        existing = [l.strip() for l in (row[0] or '').split(',') if l.strip()]
        if label not in existing:
            existing.append(label)
            conn.execute(
                "UPDATE emails SET labels = ? WHERE id = ?",
                (','.join(existing), email_id),
            )
            cur.execute("SELECT account_id, is_deleted FROM emails WHERE id = ?", (email_id,))
            email_row = cur.fetchone()
            if email_row:
                self._replace_email_labels(
                    conn,
                    email_id=email_id,
                    account_id=email_row[0],
                    old_labels=[l.strip() for l in (row[0] or '').split(',') if l.strip()],
                    new_labels=existing,
                    is_deleted=bool(email_row[1]),
                )
            conn.commit()

    def remove_label(self, email_id: int, label: str) -> None:
        """Remove a label from an email."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT labels FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if not row:
            return
        old_labels = [l.strip() for l in (row[0] or '').split(',') if l.strip()]
        existing = [l for l in old_labels if l != label]
        conn.execute(
            "UPDATE emails SET labels = ? WHERE id = ?",
            (','.join(existing), email_id),
        )
        cur.execute("SELECT account_id, is_deleted FROM emails WHERE id = ?", (email_id,))
        email_row = cur.fetchone()
        if email_row:
            self._replace_email_labels(
                conn,
                email_id=email_id,
                account_id=email_row[0],
                old_labels=old_labels,
                new_labels=existing,
                is_deleted=bool(email_row[1]),
            )
        conn.commit()

    def set_labels(self, email_id: int, labels: list[str]) -> None:
        """Replace the labels on an email with a unique, normalized list."""
        self._require_open()
        cleaned: list[str] = []
        seen: set[str] = set()
        for label in labels:
            value = str(label).strip()
            if not value or value in seen:
                continue
            seen.add(value)
            cleaned.append(value)
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT account_id, labels, is_deleted FROM emails WHERE id = ?", (email_id,))
        old_row = cur.fetchone()
        conn.execute(
            "UPDATE emails SET labels = ? WHERE id = ?",
            (','.join(cleaned), email_id),
        )
        if old_row:
            old_labels = self._parse_labels(old_row[1] or "")
            self._replace_email_labels(
                conn,
                email_id=email_id,
                account_id=old_row[0],
                old_labels=old_labels,
                new_labels=cleaned,
                is_deleted=bool(old_row[2]),
            )
        conn.commit()

    def purge_folder(
        self,
        folder: str,
        account_id: int | None = None,
        older_than_days: int | None = None,
    ) -> int:
        """Hard-delete all emails in *folder* (e.g. Trash, Spam).

        Optionally restrict to emails older than *older_than_days* days.
        Returns number of rows removed.
        """
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        query = "SELECT id, account_id, folder, is_read, labels, is_deleted FROM emails WHERE folder = ?"
        params: list[Any] = [folder]
        if account_id is not None:
            query += " AND account_id = ?"
            params.append(account_id)
        cutoff = None
        if older_than_days is not None:
            from datetime import timedelta  # noqa: PLC0415
            cutoff = (datetime.utcnow() - timedelta(days=older_than_days)).isoformat()
            query += " AND received_date < ?"
            params.append(cutoff)
        cur.execute(query, params)
        rows = cur.fetchall()
        ids = [row[0] for row in rows]
        for row in rows:
            if row[5]:
                continue
            self._adjust_folder_counts(
                conn,
                account_id=row[1],
                folder=row[2],
                message_delta=-1,
                unread_delta=-1 if not row[3] else 0,
            )
            self._adjust_label_usage(
                conn,
                account_id=row[1],
                labels=self._parse_labels(row[4] or ""),
                delta=-1,
            )
        if ids:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM email_labels WHERE email_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM attachments WHERE email_id IN ({placeholders})", ids)
        delete_query = "DELETE FROM emails WHERE folder = ?"
        delete_params: list[Any] = [folder]
        if account_id is not None:
            delete_query += " AND account_id = ?"
            delete_params.append(account_id)
        if older_than_days is not None:
            delete_query += " AND received_date < ?"
            delete_params.append(cutoff)
        cur.execute(delete_query, delete_params)
        conn.commit()
        return cur.rowcount

    def email_count(
        self,
        folder: str = "INBOX",
        account_id: int | None = None,
        label: str | None = None,
        all_folders: bool = False,
        include_deleted: bool = False,
        search: str | None = None,
        search_body: str | None = None,
        search_from: str | None = None,
        search_subject: str | None = None,
        search_account: str | None = None,
        search_date: str | None = None,
        search_to: str | None = None,
        has_attachment: bool = False,
    ) -> int:
        """Compatibility count using exactly the list query predicates."""
        filters = {key: value for key, value in locals().items()
                   if key != "self" and value is not None}
        if not has_attachment:
            filters.pop("has_attachment", None)
        if label:
            filters.pop("folder", None)
        return self.count_messages(filters)

    def has_uid(self, uid: str, account_id: int = 0) -> bool:
        """Check whether a message with this UID already exists (including soft-deleted).

        Intentionally includes is_deleted=1 rows so that soft-deleted emails
        are not re-downloaded on the next sync.
        """
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM emails WHERE uid=? AND account_id=? UNION ALL SELECT 1 FROM source_uid_tombstones WHERE uid=? AND account_id=? LIMIT 1",
            (uid, account_id, uid, account_id),
        )
        return cur.fetchone() is not None

    def list_uids(self, folder: str, account_id: int = 0) -> list[str]:
        """Return all stored message UIDs for a folder/account pair."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT uid FROM emails WHERE folder = ? AND account_id = ?",
            (folder, account_id),
        )
        return [row[0] for row in cur.fetchall()]

    def existing_uids(self, uids: list[str], account_id: int = 0) -> set[str]:
        """Return candidate sync UIDs already known for an account.

        The composite UID contains the source IMAP folder.  Looking it up
        directly is intentional: a local filter, move, Trash action, or phantom
        record may change ``emails.folder`` without changing that source UID.
        """
        self._require_open()
        if not uids:
            return set()

        conn = self._get_conn()
        distinct_uids = list(dict.fromkeys(uids))
        existing: set[str] = set()
        # Stay below SQLite's commonly configured host-parameter limit.
        for offset in range(0, len(distinct_uids), 500):
            chunk = distinct_uids[offset : offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = conn.execute(
                "SELECT uid FROM emails WHERE account_id = ? "
                f"AND uid IN ({placeholders})",
                (account_id, *chunk),
            )
            existing.update(str(row[0]) for row in cur.fetchall())
            tombstones = conn.execute("SELECT uid FROM source_uid_tombstones WHERE account_id=? "
                                     f"AND uid IN ({placeholders})", (account_id, *chunk))
            existing.update(str(row[0]) for row in tombstones.fetchall())
        return existing

    def bind_mailbox_identity(
        self, account_id: int, mailbox: str, uidvalidity: int
    ) -> dict[str, Any]:
        """Adopt legacy keys once and persist SELECT identity before downloading.

        The first validity owns existing mailbox/UID keys, including moved,
        deleted and phantom emails. Subsequent validities use encoded keys.
        No email is rewritten or deleted. Binding is atomic and retry-safe.
        """
        self._require_open()
        if not 0 < uidvalidity <= 0xFFFFFFFF:
            raise ValueError("UIDVALIDITY must be a nonzero unsigned 32-bit integer.")
        conn = self._get_conn()
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO mailbox_identities "
                "(account_id, mailbox, uidvalidity, legacy_uidvalidity) VALUES (?, ?, ?, ?)",
                (account_id, mailbox, uidvalidity, uidvalidity),
            )
            row = conn.execute(
                "SELECT uidvalidity, legacy_uidvalidity FROM mailbox_identities "
                "WHERE account_id = ? AND mailbox = ?",
                (account_id, mailbox),
            ).fetchone()
            previous, legacy = int(row[0]), int(row[1])
            changed = previous != uidvalidity
            if changed:
                conn.execute(
                    "UPDATE mailbox_identities SET uidvalidity = ?, "
                    "previous_uidvalidity = ?, reset_at = ? "
                    "WHERE account_id = ? AND mailbox = ?",
                    (uidvalidity, previous, datetime.utcnow().isoformat(), account_id, mailbox),
                )
        return {
            "uidvalidity": uidvalidity,
            "legacy_uidvalidity": legacy,
            "previous_uidvalidity": previous if changed else None,
            "identity_reset": changed,
        }

    @staticmethod
    def mailbox_sync_uid(mailbox: str, uid: str, identity: dict[str, Any]) -> str:
        """Encode an opaque vault key; raw numeric UIDs alone go to IMAP.

        JSON encoding avoids collisions for mailboxes containing delimiters.
        Encoded keys never end in /numeric-UID, so cannot collide with legacy keys.
        """
        if identity["uidvalidity"] == identity["legacy_uidvalidity"]:
            return f"{mailbox}/{uid}"
        return "imap:" + json.dumps(
            [mailbox, identity["uidvalidity"], uid], ensure_ascii=True, separators=(",", ":")
        )

    def list_labels(self, account_id: int | None = None) -> list[str]:
        """Return all distinct labels used across emails in the vault."""
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        if account_id is not None:
            cur.execute(
                "SELECT label FROM label_usage WHERE account_id = ? AND usage_count > 0 ORDER BY label",
                (account_id,),
            )
            return [row[0] for row in cur.fetchall()]
        else:
            cur.execute(
                "SELECT DISTINCT label FROM label_usage WHERE usage_count > 0 ORDER BY label"
            )
            return [row[0] for row in cur.fetchall()]

    def get_thread(
        self, message_id: str, account_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Return the complete reference-connected thread, retaining UID rows."""
        self._require_open()
        return self.get_thread_by_message_id(message_id, account_id)

    # ------------------------------------------------------------------
    # Filter CRUD
    # ------------------------------------------------------------------

    def add_filter(self, data: dict[str, Any]) -> int:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO filters
                (account_id, name, criteria, action, action_value, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.get("account_id", 0),
                data["name"],
                data["criteria"],
                data["action"],
                data.get("action_value", ""),
                int(data.get("enabled", True)),
                datetime.utcnow().isoformat(),
            ),
        )
        conn.commit()
        return cur.lastrowid  # type: ignore[return-value]

    def list_filters(self, account_id: int | None = None) -> list[dict[str, Any]]:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        if account_id is not None:
            cur.execute(
                "SELECT * FROM filters WHERE account_id = ? ORDER BY id",
                (account_id,),
            )
        else:
            cur.execute("SELECT * FROM filters ORDER BY account_id, id")
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def update_filter(self, filter_id: int, data: dict[str, Any]) -> None:
        self._require_open()
        conn = self._get_conn()
        fields, values = [], []
        for key in ("name", "criteria", "action", "action_value", "enabled"):
            if key in data:
                fields.append(f"{key} = ?")
                values.append(int(data[key]) if key == "enabled" else data[key])
        if not fields:
            return
        values.append(filter_id)
        conn.execute(f"UPDATE filters SET {', '.join(fields)} WHERE id = ?", values)
        conn.commit()

    def delete_filter(self, filter_id: int) -> None:
        self._require_open()
        conn = self._get_conn()
        conn.execute("DELETE FROM filters WHERE id = ?", (filter_id,))
        conn.commit()

    def apply_filters(self, email_id: int, account_id: int) -> None:
        """Run enabled filters against a freshly stored email."""
        self._require_open()
        filters = self.list_filters(account_id)
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM emails WHERE id = ?", (email_id,))
        row = cur.fetchone()
        if not row:
            return
        em = _row_to_dict(cur, row)
        for f in filters:
            if not f.get("enabled", 1):
                continue
            if not _matches_filter_criteria(em, f["criteria"]):
                continue
            action = f["action"]
            value = f.get("action_value", "") or ""
            if action == "move":
                self.move_email(email_id, value)
                self.upsert_folder(value, value, account_id)
            elif action == "label":
                self.add_label(email_id, value)
            elif action == "mark_read":
                self.mark_read(email_id, True)
            elif action == "mark_flagged":
                self.mark_flagged(email_id, True)
            # Later rules evaluate the cumulative state, including added labels.
            em = self.get_email(email_id) or em

    # ------------------------------------------------------------------
    # Folder helpers
    # ------------------------------------------------------------------

    def list_folders(self, account_id: int | None = None) -> list[dict[str, Any]]:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        if account_id is not None:
            cur.execute(
                "SELECT * FROM folders WHERE account_id = ? ORDER BY name",
                (account_id,),
            )
            folders = [_row_to_dict(cur, row) for row in cur.fetchall()]
        else:
            cur.execute(
                """SELECT name, SUM(message_count) as message_count,
                          SUM(unread_count) as unread_count,
                          MAX(last_sync) as last_sync
                   FROM folders GROUP BY name ORDER BY name"""
            )
            folders = [_row_to_dict(cur, row) for row in cur.fetchall()]
        return folders

    def upsert_folder(
        self, name: str, imap_name: str | None = None, account_id: int = 0
    ) -> None:
        self._require_open()
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO folders (account_id, name, imap_name) VALUES (?, ?, ?)
            ON CONFLICT(account_id, name) DO UPDATE SET imap_name = excluded.imap_name
            """,
            (account_id, name, imap_name or name),
        )
        conn.commit()

    def update_folder_sync(
        self, name: str, account_id: int = 0
    ) -> None:
        self._require_open()
        conn = self._get_conn()
        now = datetime.utcnow().isoformat()
        conn.execute(
            "UPDATE folders SET last_sync = ? WHERE name = ? AND account_id = ?",
            (now, name, account_id),
        )
        conn.commit()

    @staticmethod
    def _parse_labels(raw_labels: str | None) -> list[str]:
        labels: list[str] = []
        for lbl in (raw_labels or "").split(","):
            value = lbl.strip()
            if not value or value.startswith('\\') or value.startswith('/'):
                continue
            if value not in labels:
                labels.append(value)
        return labels

    def _adjust_folder_counts(
        self,
        conn: Any,
        account_id: int,
        folder: str,
        message_delta: int = 0,
        unread_delta: int = 0,
    ) -> None:
        conn.execute(
            """
            UPDATE folders
            SET message_count = MAX(COALESCE(message_count, 0) + ?, 0),
                unread_count = MAX(COALESCE(unread_count, 0) + ?, 0)
            WHERE account_id = ? AND name = ?
            """,
            (message_delta, unread_delta, account_id, folder),
        )

    def _adjust_label_usage(
        self,
        conn: Any,
        account_id: int,
        labels: list[str],
        delta: int,
    ) -> None:
        if not labels:
            return
        for label in labels:
            conn.execute(
                """
                INSERT INTO label_usage (account_id, label, usage_count)
                VALUES (?, ?, ?)
                ON CONFLICT(account_id, label)
                DO UPDATE SET usage_count = MAX(usage_count + excluded.usage_count, 0)
                """,
                (account_id, label, delta),
            )
        conn.execute("DELETE FROM label_usage WHERE usage_count <= 0")

    def _replace_email_labels(
        self,
        conn: Any,
        email_id: int,
        account_id: int,
        old_labels: list[str],
        new_labels: list[str],
        is_deleted: bool,
    ) -> None:
        old_set = set(old_labels)
        new_set = set(new_labels)
        removed = [label for label in old_set - new_set]
        added = [label for label in new_set - old_set]

        conn.execute("DELETE FROM email_labels WHERE email_id = ?", (email_id,))
        if new_labels:
            conn.executemany(
                "INSERT OR IGNORE INTO email_labels (email_id, account_id, label) VALUES (?, ?, ?)",
                [(email_id, account_id, label) for label in new_labels],
            )

        if is_deleted:
            return
        if removed:
            self._adjust_label_usage(conn, account_id=account_id, labels=removed, delta=-1)
        if added:
            self._adjust_label_usage(conn, account_id=account_id, labels=added, delta=1)

    # ------------------------------------------------------------------
    # Metadata helpers
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        self._require_open()
        conn = self._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT value FROM vault_meta WHERE key = ?", (key,))
        row = cur.fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._require_open()
        conn = self._get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.commit()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _require_open(self) -> None:
        if not self._is_open:
            raise VaultLockedError("Vault is locked. Call open() first.")

    def _init_schema(self, conn: Any) -> None:
        """Create tables and indexes for a brand-new vault."""
        cur = conn.cursor()
        cur.executescript(
            _CREATE_ACCOUNTS_TABLE
            + _CREATE_EMAILS_TABLE
            + _CREATE_ATTACHMENTS_TABLE
            + _CREATE_FOLDERS_TABLE
            + _CREATE_LABEL_USAGE_TABLE
            + _CREATE_EMAIL_LABELS_TABLE
            + _CREATE_META_TABLE
            + _CREATE_FILTERS_TABLE
            + _CREATE_API_KEYS_TABLE
            + _CREATE_MAILBOX_IDENTITIES_TABLE
            + _CREATE_INDEXES
        )
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', ?)",
            (str(_SCHEMA_VERSION),),
        )
        conn.commit()
        self._init_workspace_schema(conn)
        self._init_local_write_schema(conn)
        self._init_local_read_schema(conn)
        self._init_archive_schema(conn)
        self._init_outbound_schema(conn)
        self._init_capture_schema(conn)
        self._init_relay_schema(conn)
        self._init_provider_schema(conn)
        conn.execute("UPDATE vault_meta SET value=? WHERE key='schema_version'", (str(_SCHEMA_VERSION),))
        conn.commit()
        logger.info("Schema v%d initialised.", _SCHEMA_VERSION)

    @staticmethod
    def _init_provider_schema(conn: Any) -> None:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        for name, definition in (("idle_enabled", "INTEGER NOT NULL DEFAULT 0"),
                                 ("oauth_provider", "TEXT NOT NULL DEFAULT ''"),
                                 ("auth_revision", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {name} {definition}")
        # Keep bearer credentials outside account projections, including SELECT *.
        conn.execute("""CREATE TABLE IF NOT EXISTS mail_oauth (
            account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
            client_id TEXT NOT NULL, access_token TEXT NOT NULL, refresh_token TEXT NOT NULL,
            expires_at INTEGER NOT NULL)""")

    def _maybe_migrate(self, conn: Any) -> None:
        """Run migrations if the vault schema is older than current."""
        cur = conn.cursor()
        cur.execute("SELECT value FROM vault_meta WHERE key = 'schema_version'")
        row = cur.fetchone()
        version = int(row[0]) if row else 1
        if version > _SCHEMA_VERSION:
            raise StorageError("Vault schema is newer than this server supports.")
        if version == _SCHEMA_VERSION:
            return

        if version < 2:
            logger.info("Migrating schema v%d → v%d …", version, _SCHEMA_VERSION)
            self._migrate_v1_to_v2(conn)
            version = 2
        if version < 3:
            logger.info("Migrating schema v%d → v%d …", version, _SCHEMA_VERSION)
            self._migrate_v2_to_v3(conn)
            version = 3
        if version < 4:
            logger.info("Migrating schema v%d → v4 …", version)
            self._migrate_v3_to_v4(conn)
            version = 4
        if version < 5:
            logger.info("Migrating schema v%d → v5 …", version)
            self._migrate_v4_to_v5(conn)
            version = 5
        if version < 6:
            logger.info("Migrating schema v%d → v6 …", version)
            self._migrate_v5_to_v6(conn)
            version = 6
        if version < 7:
            logger.info("Migrating schema v%d → v7 …", version)
            self._migrate_v6_to_v7(conn)
            version = 7
        if version < 8:
            logger.info("Migrating schema v%d → v8 …", version)
            self._migrate_v7_to_v8(conn)
            version = 8
        if version < 9:
            logger.info("Migrating schema v%d → v9 …", version)
            self._migrate_v8_to_v9(conn)
            version = 9
        if version < 10:
            logger.info("Migrating schema v%d → v10 …", version)
            self._migrate_v9_to_v10(conn)
            version = 10
        if version < 11:
            logger.info("Migrating schema v%d → v11 …", version)
            self._migrate_v10_to_v11(conn)
            version = 11
        if version < 12:
            logger.info("Migrating schema v%d → v12 …", version)
            self._migrate_v11_to_v12(conn)
            version = 12
        if version < 13:
            logger.info("Migrating schema v%d → v13 …", version)
            self._migrate_v12_to_v13(conn)
            version = 13
        if version < 14:
            logger.info("Migrating schema v%d → v14 …", version)
            self._migrate_v13_to_v14(conn)
            version = 14
        if version < 15:
            self._migrate_v14_to_v15(conn)
        if version <= 16:
            self._init_workspace_schema(conn, backfill=version < 16)
        self._init_local_write_schema(conn)
        self._init_local_read_schema(conn)
        self._init_archive_schema(conn)
        self._init_outbound_schema(conn)
        self._init_capture_schema(conn)
        self._init_relay_schema(conn)
        self._init_provider_schema(conn)
        conn.execute("UPDATE vault_meta SET value=? WHERE key='schema_version'", (str(_SCHEMA_VERSION),))
        conn.commit()

    def _migrate_v1_to_v2(self, conn: Any) -> None:
        """Add accounts table and account_id column to emails & folders."""
        cur = conn.cursor()
        cur.executescript(_CREATE_ACCOUNTS_TABLE)

        try:
            cur.execute("ALTER TABLE emails ADD COLUMN account_id INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass

        try:
            cur.execute("ALTER TABLE folders ADD COLUMN account_id INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass

        try:
            cur.execute("DROP INDEX IF EXISTS sqlite_autoindex_folders_1")
        except Exception:
            pass
        try:
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_folders_acct_name "
                "ON folders(account_id, name)"
            )
        except Exception:
            pass

        try:
            cur.executescript(_CREATE_INDEXES)
        except Exception:
            pass

        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', ?)",
            ("2",),
        )
        conn.commit()
        logger.info("Migration to v2 complete.")

    def _migrate_v2_to_v3(self, conn: Any) -> None:
        """Add max_messages column to accounts."""
        try:
            conn.execute("ALTER TABLE accounts ADD COLUMN max_messages INTEGER NOT NULL DEFAULT 200")
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '3')",
        )
        conn.commit()
        logger.info("Migration to v3 complete.")

    def _migrate_v3_to_v4(self, conn: Any) -> None:
        """Add is_deleted, labels, raw_headers to emails; add filters table."""
        for col, definition in [
            ("is_deleted", "INTEGER NOT NULL DEFAULT 0"),
            ("labels", "TEXT"),
            ("raw_headers", "TEXT"),
        ]:
            try:
                conn.execute(f"ALTER TABLE emails ADD COLUMN {col} {definition}")
            except Exception:
                pass
        try:
            conn.executescript(_CREATE_FILTERS_TABLE)
        except Exception:
            pass
        try:
            conn.executescript(_CREATE_INDEXES)
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '4')",
        )
        conn.commit()
        logger.info("Migration to v4 complete.")

    def _migrate_v4_to_v5(self, conn: Any) -> None:
        """Add sort_order column to accounts."""
        try:
            conn.execute("ALTER TABLE accounts ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '5')",
        )
        conn.commit()
        logger.info("Migration to v5 complete.")

    def _migrate_v5_to_v6(self, conn: Any) -> None:
        """Add sync_folders column to accounts."""
        try:
            conn.execute("ALTER TABLE accounts ADD COLUMN sync_folders TEXT NOT NULL DEFAULT ''")
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '6')",
        )
        conn.commit()
        logger.info("Migration to v6 complete.")

    def _migrate_v6_to_v7(self, conn: Any) -> None:
        """Add api_keys table."""
        try:
            conn.executescript(_CREATE_API_KEYS_TABLE)
        except Exception:
            pass
        try:
            conn.executescript(_CREATE_INDEXES)
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '7')",
        )
        conn.commit()
        logger.info("Migration to v7 complete.")

    def _migrate_v7_to_v8(self, conn: Any) -> None:
        """Add list-performance indexes and normalize attachment flags."""
        try:
            conn.executescript(_CREATE_INDEXES)
        except Exception:
            pass
        try:
            conn.execute(
                """
                UPDATE emails
                SET has_attachments = 1
                WHERE has_attachments = 0
                  AND EXISTS (SELECT 1 FROM attachments a WHERE a.email_id = emails.id)
                """,
            )
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '8')",
        )
        conn.commit()
        logger.info("Migration to v8 complete.")

    def _migrate_v8_to_v9(self, conn: Any) -> None:
        """Add newest-first ordering index for mailbox list views."""
        try:
            conn.executescript(_CREATE_INDEXES)
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '9')",
        )
        conn.commit()
        logger.info("Migration to v9 complete.")

    def _migrate_v9_to_v10(self, conn: Any) -> None:
        """Add stored folder unread counts and label usage backfill."""
        cur = conn.cursor()
        try:
            cur.executescript(_CREATE_LABEL_USAGE_TABLE)
        except Exception:
            pass
        try:
            cur.executescript(
                "ALTER TABLE folders ADD COLUMN unread_count INTEGER NOT NULL DEFAULT 0;"
            )
        except Exception:
            pass

        cur.execute("UPDATE folders SET message_count = 0, unread_count = 0")
        cur.execute("DELETE FROM label_usage")

        folder_totals: dict[tuple[int, str], list[int]] = {}
        label_totals: dict[tuple[int, str], int] = {}
        cur.execute(
            "SELECT account_id, folder, is_read, labels FROM emails WHERE is_deleted = 0"
        )
        for account_id, folder, is_read, labels in cur.fetchall():
            key = (int(account_id), str(folder))
            bucket = folder_totals.setdefault(key, [0, 0])
            bucket[0] += 1
            if not is_read:
                bucket[1] += 1
            for label in self._parse_labels(labels or ""):
                label_key = (int(account_id), label)
                label_totals[label_key] = label_totals.get(label_key, 0) + 1

        for (account_id, folder), (message_count, unread_count) in folder_totals.items():
            cur.execute(
                """
                UPDATE folders
                SET message_count = ?, unread_count = ?
                WHERE account_id = ? AND name = ?
                """,
                (message_count, unread_count, account_id, folder),
            )

        for (account_id, label), usage_count in label_totals.items():
            cur.execute(
                "INSERT INTO label_usage (account_id, label, usage_count) VALUES (?, ?, ?)",
                (account_id, label, usage_count),
            )

        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '10')",
        )
        conn.commit()
        logger.info("Migration to v10 complete.")

    def _migrate_v10_to_v11(self, conn: Any) -> None:
        """Add a folder-based newest-first index for all-accounts views."""
        try:
            conn.executescript(_CREATE_INDEXES)
        except Exception:
            pass
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '11')",
        )
        conn.commit()
        logger.info("Migration to v11 complete.")

    def _migrate_v11_to_v12(self, conn: Any) -> None:
        """Add a normalized email-label mapping table for fast label filtering."""
        cur = conn.cursor()
        try:
            cur.executescript(_CREATE_EMAIL_LABELS_TABLE)
        except Exception:
            pass
        try:
            cur.executescript(_CREATE_INDEXES)
        except Exception:
            pass

        cur.execute("DELETE FROM email_labels")
        cur.execute("SELECT id, account_id, labels FROM emails WHERE labels IS NOT NULL AND labels != ''")
        for email_id, account_id, labels in cur.fetchall():
            label_rows = [
                (int(email_id), int(account_id), label)
                for label in self._parse_labels(labels or "")
            ]
            if label_rows:
                cur.executemany(
                    "INSERT OR IGNORE INTO email_labels (email_id, account_id, label) VALUES (?, ?, ?)",
                    label_rows,
                )

        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '12')",
        )
        conn.commit()
        logger.info("Migration to v12 complete.")

    def _migrate_v12_to_v13(self, conn: Any) -> None:
        """Decode IMAP modified UTF-7 encoded label names stored in earlier syncs."""
        cur = conn.cursor()

        def _needs_decode(s: str) -> bool:
            return "&" in s and "-" in s

        # --- emails.labels (comma-separated) ---
        cur.execute("SELECT id, labels FROM emails WHERE labels IS NOT NULL AND labels != ''")
        for email_id, labels_csv in cur.fetchall():
            parts = [l.strip() for l in labels_csv.split(",") if l.strip()]
            decoded_parts = [_decode_imap_utf7(p) if _needs_decode(p) else p for p in parts]
            if decoded_parts != parts:
                cur.execute(
                    "UPDATE emails SET labels = ? WHERE id = ?",
                    (",".join(decoded_parts), email_id),
                )

        # --- email_labels.label ---
        cur.execute("SELECT DISTINCT label FROM email_labels")
        for (label,) in cur.fetchall():
            if _needs_decode(label):
                decoded = _decode_imap_utf7(label)
                cur.execute(
                    "UPDATE email_labels SET label = ? WHERE label = ?",
                    (decoded, label),
                )

        # --- label_usage.label ---
        cur.execute("SELECT account_id, label FROM label_usage")
        for account_id, label in cur.fetchall():
            if _needs_decode(label):
                decoded = _decode_imap_utf7(label)
                cur.execute(
                    "UPDATE label_usage SET label = ? WHERE account_id = ? AND label = ?",
                    (decoded, account_id, label),
                )

        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '13')",
        )
        conn.commit()
        logger.info("Migration to v13 complete: IMAP UTF-7 labels decoded.")

    def _migrate_v13_to_v14(self, conn: Any) -> None:
        """Retain MIME Content-ID values so cid: inline images can render."""
        columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(attachments)").fetchall()
        }
        if "content_id" not in columns:
            conn.execute("ALTER TABLE attachments ADD COLUMN content_id TEXT")
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '14')",
        )
        conn.commit()
        logger.info("Migration to v14 complete: attachment Content-ID added.")

    def _migrate_v14_to_v15(self, conn: Any) -> None:
        """Add mailbox identity state without touching legacy email keys."""
        with conn:
            conn.execute(_CREATE_MAILBOX_IDENTITIES_TABLE)
            conn.execute(
                "INSERT OR REPLACE INTO vault_meta (key, value) "
                "VALUES ('schema_version', '15')"
            )

    # ------------------------------------------------------------------
    # API Key management (via sidecar keyring)
    # ------------------------------------------------------------------

    def add_api_key(self, data: dict[str, Any]) -> tuple[int, str]:
        """Create an API key via the keyring sidecar.

        Returns ``(slot_id, private_key_b64)``.
        The private key is returned only once.
        """
        self._require_open()
        if not self._keyring or not self._password:
            raise StorageError("Vault must be open with master password to create API keys.")
        slot_id, private_key_b64 = self._keyring.add_key_slot(
            self._password,
            str(data.get("name", "API Key")),
            str(data.get("permissions", "read")),
            str(data.get("account_ids", "")),
        )
        return slot_id, private_key_b64

    def list_api_keys(self) -> list[dict[str, Any]]:
        """List API key slots from the sidecar (no secrets exposed)."""
        if not self._keyring or not self._keyring.exists:
            return []
        return self._keyring.list_key_slots()

    def verify_api_key(self, raw_key: str) -> dict[str, Any] | None:
        """Verify a private key against the sidecar.

        Returns slot metadata if valid, else ``None``.
        """
        if not self._keyring or not self._keyring.exists:
            return None
        try:
            _password, slot = self._keyring.unseal_password_with_private_key(raw_key)
            return slot
        except Exception:
            return None

    def revoke_api_key(self, key_id: int) -> None:
        """Soft-revoke an API key (marks slot as revoked in sidecar)."""
        self._require_open()
        if not self._keyring:
            raise StorageError("Vault keyring not available.")
        self._keyring.revoke_key_slot(key_id)

    def delete_api_key(self, key_id: int) -> None:
        """Permanently delete an API key slot from the sidecar."""
        self._require_open()
        if not self._keyring:
            raise StorageError("Vault keyring not available.")
        self._keyring.delete_key_slot(key_id)


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _escape_pragma(value: str) -> str:
    return value.replace("'", "''")


def _row_to_dict(cursor: Any, row: tuple[Any, ...]) -> dict[str, Any]:
    columns = [desc[0] for desc in cursor.description]
    return dict(zip(columns, row))


def _email_params(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "account_id": data.get("account_id", 0),
        "uid": data["uid"],
        "folder": data.get("folder", "INBOX"),
        "subject": data.get("subject", ""),
        "sender": data.get("sender", ""),
        "recipients": data.get("recipients", ""),
        "cc": data.get("cc", ""),
        "date": data.get("date", ""),
        "body": data.get("body", ""),
        "html_body": data.get("html_body", ""),
        "received_date": data.get("received_date", datetime.utcnow().isoformat()),
        "is_read": int(data.get("is_read", False)),
        "is_flagged": int(data.get("is_flagged", False)),
        "has_attachments": int(data.get("has_attachments", False)),
        "message_id": data.get("message_id", ""),
        "in_reply_to": data.get("in_reply_to", ""),
        "references_": data.get("references_", ""),
        "size": data.get("size", 0),
        "labels": data.get("labels", ""),
        "raw_headers": data.get("raw_headers", ""),
    }


def _matches_filter_criteria(email: dict[str, Any], criteria: str) -> bool:
    """Evaluate a JSON-encoded filter criteria dict against an email.

    Criteria format (JSON)::

        {"field": "sender", "op": "contains", "value": "@example.com"}
        {"field": "subject", "op": "starts_with", "value": "[SPAM]"}

    Supported fields: sender, recipients, subject, body, labels.
    Supported ops: contains, not_contains, starts_with, ends_with, equals.
    """
    import json

    try:
        rule = json.loads(criteria)
    except Exception:
        return False

    field = rule.get("field", "subject")
    op = rule.get("op", "contains")
    value = str(rule.get("value", "")).lower()
    target = str(email.get(field) or "").lower()

    if op == "contains":
        return value in target
    if op == "not_contains":
        return value not in target
    if op == "starts_with":
        return target.startswith(value)
    if op == "ends_with":
        return target.endswith(value)
    if op == "equals":
        return target == value
    return False
