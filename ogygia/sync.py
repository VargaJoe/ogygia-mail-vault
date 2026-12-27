"""
ogygia.sync - IMAP email synchronisation.

Connects to a remote IMAP server (SSL/TLS), downloads new messages
incrementally (UID-based dedup), and stores them in the encrypted
OgygiaStorage vault.

Now supports multi-account — each ``sync()`` call targets a single
``account_id`` whose IMAP credentials live inside the vault.
"""

from __future__ import annotations

import base64
import email
import email.header
import email.policy
import email.utils
import imaplib
import logging
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ogygia.mail_oauth import Credential, OAuthError, OAuthUnavailable, imap_auth
from ogygia.storage import OgygiaStorage

logger = logging.getLogger(__name__)

SyncProgressCallback = Callable[[dict[str, Any]], None]


class SyncStopped(Exception):
    """A cooperative stop, observed between bounded IMAP operations."""


class ProviderError(RuntimeError):
    """Stable public diagnostics; never include a server response or credentials."""
    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "retryable": self.retryable}


def provider_error(exc: BaseException) -> ProviderError:
    if isinstance(exc, ProviderError):
        return exc
    if isinstance(exc, OAuthUnavailable):
        return ProviderError("provider_network", str(exc), True)
    if isinstance(exc, OAuthError):
        return ProviderError("provider_auth", str(exc))
    cause = exc
    while cause.__cause__ is not None:
        cause = cause.__cause__
    if isinstance(cause, ssl.SSLError):
        return ProviderError("provider_tls", "The provider TLS connection could not be verified.")
    if isinstance(cause, (TimeoutError, socket.timeout, ConnectionError, OSError, imaplib.IMAP4.abort)):
        return ProviderError("provider_network", "The provider connection was interrupted. Retry safely.", True)
    if isinstance(cause, imaplib.IMAP4.error):
        return ProviderError("provider_rejected", "The provider rejected the requested operation.")
    return ProviderError("provider_operation", "The provider operation could not be completed.")


def remote_write_enabled(storage: OgygiaStorage, account_id: int) -> bool:
    conn = storage._get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS account_remote_policy (account_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0)")
    row = conn.execute("SELECT enabled FROM account_remote_policy WHERE account_id=?", (account_id,)).fetchone()
    return bool(row and row[0])

_CHARSET_ALIASES = {
    "unknown-8bit": "utf-8",
    "x-unknown": "utf-8",
}


# ---------------------------------------------------------------------------
# Sync engine
# ---------------------------------------------------------------------------


class SyncEngine:
    """Downloads emails from IMAP and stores them in the vault.

    One engine instance is tied to a single vault (``OgygiaStorage``).
    Call ``sync(account_id)`` to pull mail for a specific account
    using the IMAP credentials stored in the vault.
    """

    def __init__(
        self,
        storage: OgygiaStorage,
        progress_callback: SyncProgressCallback | None = None,
        stop_event: threading.Event | None = None,
        io_timeout: float = 30,
        allow_remote_write: bool = True,
        delegated: bool = False,
        max_retries: int = 2,
    ) -> None:
        self.storage = storage
        self._imap: imaplib.IMAP4_SSL | imaplib.IMAP4 | None = None
        self._progress_callback = progress_callback
        self._stop_event = stop_event
        self._io_timeout = max(1, min(float(io_timeout), 120))
        self._allow_remote_write = allow_remote_write
        self._delegated = delegated
        self._max_retries = max(0, min(int(max_retries), 3))
        self._counts = {"scanned": 0, "downloaded_messages": 0, "committed": 0}

    def _check_stop(self) -> None:
        if self._stop_event is not None and self._stop_event.is_set():
            raise SyncStopped("Sync stopped. Already stored messages are preserved.")
        authority = getattr(self, "_authority_check", None)
        if authority is not None:
            authority()

    def _report_progress(self, phase: str, **details: Any) -> None:
        """Publish best-effort sync progress without affecting mail delivery."""
        if self._progress_callback is None:
            return
        try:
            self._progress_callback({"phase": phase, **self._counts, **details})
        except Exception:
            logger.warning("Sync progress callback failed.")

    # ------------------------------------------------------------------
    # Connection helpers
    # ------------------------------------------------------------------

    def _connect(self, account: dict[str, Any]) -> None:
        """Open an IMAP connection for *account*."""
        if account.get("source_kind") == "smtp_capture":
            raise ValueError("Capture mailboxes have no IMAP provider.")
        host = str(account["imap_host"]).strip()
        port = account["imap_port"]
        user = str(account["imap_user"]).strip()
        password = str(account["imap_pass"]).rstrip("\r\n")
        use_ssl = bool(account.get("use_ssl", 1))

        logger.info("Connecting to %s:%d …", host, port)

        try:
            oauth = Credential.for_account(self.storage, account) if account.get("oauth_provider") else None
            if oauth:
                access = oauth.access()
                self._check_stop()
            if use_ssl:
                self._imap = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(),
                                               timeout=self._io_timeout)
            else:
                self._imap = imaplib.IMAP4(host, port, timeout=self._io_timeout)
        except SyncStopped:
            raise
        except Exception as exc:
            raise provider_error(exc) from exc

        self._check_stop()
        try:
            if oauth:
                imap_auth(self._imap, user, access)
            else:
                self._imap.login(user, password)
            # Some servers advertise additional capabilities only after login.
            try:
                capability_status, capability_data = self._imap.capability()
                if capability_status == "OK" and capability_data:
                    values = [part.upper() for row in capability_data if isinstance(row, bytes)
                              for part in row.decode("ascii", errors="ignore").split()]
                    if values:
                        self._imap.capabilities = tuple(values)
            except (AttributeError, imaplib.IMAP4.error, TypeError, ValueError):
                pass
            logger.info("IMAP login completed for account %s", account.get("id"))
        except Exception as exc:
            logger.error("IMAP login failed for account %s", account.get("id"))
            if isinstance(exc, imaplib.IMAP4.error) and not isinstance(exc, imaplib.IMAP4.abort):
                raise ProviderError("provider_auth", "The provider rejected the account credentials.") from exc
            raise provider_error(exc) from exc

    def _retry_pause(self, attempt: int, context: dict[str, Any], error: ProviderError) -> None:
        delay = min(2.0, 0.5 * 2 ** attempt)
        self._report_progress("retrying", **context, error_code=error.code,
                              error=str(error), retryable=True, retry_attempt=attempt + 1,
                              retry_limit=self._max_retries, retry_delay_seconds=delay)
        if self._stop_event is not None:
            if self._stop_event.wait(delay):
                self._check_stop()
        else:
            time.sleep(delay)

    def _connect_retry(self, account: dict[str, Any], context: dict[str, Any]) -> None:
        for attempt in range(self._max_retries + 1):
            self._check_stop()
            try:
                self._connect(account)
                return
            except SyncStopped:
                self._disconnect()
                raise
            except Exception as exc:
                self._disconnect()
                error = provider_error(exc)
                if not error.retryable or attempt == self._max_retries:
                    raise error from exc
                self._retry_pause(attempt, context, error)

    def _discover_retry(self, account: dict[str, Any], context: dict[str, Any], *, strict=False):
        for attempt in range(self._max_retries + 1):
            self._check_stop()
            try:
                return self._discover_mailbox_roles(account["id"], strict=strict)
            except Exception as exc:
                error = provider_error(exc)
                if not error.retryable or attempt == self._max_retries:
                    raise error from exc
                self._disconnect()
                self._retry_pause(attempt, context, error)
                self._connect_retry(account, context)

    def _disconnect(self) -> None:
        """Close the current IMAP connection."""
        if self._imap:
            # CLOSE silently expunges every \Deleted message in a read/write
            # mailbox. LOGOUT releases the connection without that side effect.
            try:
                self._imap.logout()
            except Exception:
                pass
            self._imap = None
            logger.info("IMAP disconnected.")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def sync(
        self,
        account_id: int,
        folders: list[str] | None = None,
        *,
        _account_index: int = 1,
        _account_total: int = 1,
    ) -> dict[str, int]:
        """Synchronise messages for *account_id* into the vault.

        The number of messages to fetch is read from the account's
        ``max_messages`` setting (default 200, 0 = all).

        Returns ``{folder_name: new_message_count}``.
        """
        account = self.storage.get_account(account_id)
        if account is None:
            raise ValueError(f"Account {account_id} not found in vault.")
        if account.get("source_kind") == "smtp_capture":
            raise ValueError("Capture mailboxes cannot sync with an IMAP provider.")

        max_messages = int(account.get("max_messages", 200))
        account = dict(account)
        if (account.get("sync_mark_read") or account.get("sync_archive")) and not (
                self._allow_remote_write and (not self._delegated or remote_write_enabled(self.storage, account_id))):
            account["sync_mark_read"] = account["sync_archive"] = False
            self._report_progress("remote_write_warning", account_id=account_id,
                                  warning_code="remote_write_required",
                                  warning="Imported mail is preserved. Remote post-import changes require remote_write and the owner's account opt-in.")

        if folders is None:
            # Use account's configured sync_folders, default to INBOX
            configured = str(account.get("sync_folders", "")).strip()
            if configured:
                folders = [f.strip() for f in configured.split(",") if f.strip()]
            else:
                folders = ["INBOX"]

        progress_context = {
            "account_id": account_id,
            "account_name": str(account.get("name") or account.get("imap_user") or account_id),
            "account_index": _account_index,
            "account_total": _account_total,
            "folder_total": len(folders),
        }

        try:
            self._check_stop()
            self._report_progress("connecting", **progress_context)
            self._connect_retry(account, progress_context)
            self._discover_retry(account, progress_context)
            results: dict[str, int] = {}

            for folder_index, folder in enumerate(folders, start=1):
                self._check_stop()
                try:
                    context = {**progress_context, "folder": folder, "folder_index": folder_index}
                    committed_before = self._counts["committed"]
                    for attempt in range(self._max_retries + 1):
                        try:
                            self._sync_folder(folder, max_messages, account, progress_context=context)
                            break
                        except SyncStopped:
                            raise
                        except Exception as exc:
                            error = provider_error(exc)
                            if not error.retryable or attempt == self._max_retries:
                                raise error from exc
                            self._disconnect()
                            self._retry_pause(attempt, context, error)
                            self._connect_retry(account, context)
                    count = self._counts["committed"] - committed_before
                    results[folder] = count
                except SyncStopped:
                    raise
                except Exception as exc:
                    error = provider_error(exc)
                    logger.error("Error syncing folder (%s).", error.code)
                    self._report_progress(
                        "folder_error",
                        **progress_context,
                        folder=folder,
                        folder_index=folder_index,
                        error=str(error), error_code=error.code, retryable=error.retryable,
                    )
                    results[folder] = 0

            self._report_progress(
                "account_complete",
                **progress_context,
                downloaded=sum(results.values()),
            )
            return results
        finally:
            self._disconnect()

    def sync_all_accounts(
        self,
        folders: list[str] | None = None,
        account_ids: set[int] | None = None,
    ) -> dict[int, dict[str, int]]:
        """Sync every enabled account. Returns ``{account_id: results}``."""
        all_results: dict[int, dict[str, int]] = {}
        accounts = [
            acct
            for acct in self.storage.list_accounts()
            if acct.get("enabled", 1)
            and acct.get("source_kind") != "smtp_capture"
            and (account_ids is None or acct["id"] in account_ids)
        ]
        for account_index, acct in enumerate(accounts, start=1):
            self._check_stop()
            try:
                all_results[acct["id"]] = self.sync(
                    acct["id"],
                    folders,
                    _account_index=account_index,
                    _account_total=len(accounts),
                )
            except SyncStopped:
                raise
            except Exception as exc:
                error = provider_error(exc)
                logger.error("Sync failed for account %s (%s).", acct["id"], error.code)
                self._report_progress(
                    "account_error",
                    account_id=acct["id"],
                    account_name=str(
                        acct.get("name") or acct.get("imap_user") or acct["id"]
                    ),
                    account_index=account_index,
                    account_total=len(accounts),
                    folder_total=0,
                    error=str(error), error_code=error.code, retryable=error.retryable,
                )
                all_results[acct["id"]] = {}
        return all_results

    def list_remote_folders(self, account_id: int) -> list[str]:
        """List folders available on the IMAP server for *account_id*."""
        account = self.storage.get_account(account_id)
        if account is None:
            raise ValueError(f"Account {account_id} not found in vault.")
        if account.get("source_kind") == "smtp_capture":
            raise ValueError("Capture mailboxes have no IMAP provider folders.")
        try:
            self._connect_retry(account, {"account_id": account_id})
            return [row["name"] for row in self._discover_retry(account, {"account_id": account_id}, strict=True)]
        except Exception as exc:
            raise provider_error(exc) from exc
        finally:
            self._disconnect()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _sync_folder(
        self,
        folder: str,
        max_messages: int,
        account: dict[str, Any],
        progress_context: dict[str, Any] | None = None,
    ) -> int:
        """Download new messages from a single IMAP folder."""
        assert self._imap is not None
        self._check_stop()
        account_id: int = account["id"]
        is_gmail = "gmail.com" in account.get("imap_host", "").lower()
        progress_context = progress_context or {
            "account_id": account_id,
            "account_name": str(account.get("name") or account.get("imap_user") or account_id),
            "account_index": 1,
            "account_total": 1,
            "folder": folder,
            "folder_index": 1,
            "folder_total": 1,
        }

        # Open readonly to avoid side-effects; re-open read-write only
        # when post-sync actions (mark_read / archive) are enabled.
        self._report_progress("selecting", **progress_context)
        needs_write = bool(account.get("sync_mark_read") or account.get("sync_archive"))
        status, select_data = self._imap.select(_mailbox_arg(folder), readonly=not needs_write)
        if status != "OK":
            raise ProviderError("provider_folder", "The selected provider mailbox is unavailable.")

        uidvalidity = self._selected_uidvalidity()
        identity = self.storage.bind_mailbox_identity(account_id, folder, uidvalidity)
        progress_context = {**progress_context, **identity}
        if identity["identity_reset"]:
            warning = (
                "Mailbox identity reset: UIDVALIDITY changed from "
                f"{identity['previous_uidvalidity']} to {uidvalidity}. "
                "Existing vault messages are preserved; messages in the new "
                "mailbox identity will be downloaded separately."
            )
            logger.warning("Account %s mailbox %s: %s", account_id, folder, warning)
            self._report_progress(
                "mailbox_identity_reset", **progress_context,
                warning_code="uidvalidity_changed", warning=warning,
            )

        mailbox_message_count: int | None = None
        if select_data and select_data[0] is not None:
            try:
                raw_count = select_data[0]
                if isinstance(raw_count, bytes):
                    raw_count = raw_count.decode("ascii")
                mailbox_message_count = int(raw_count)
            except (TypeError, ValueError, UnicodeDecodeError):
                logger.warning(
                    "Could not parse message count for folder '%s': %r",
                    folder,
                    select_data[0],
                )

        self._report_progress(
            "scanning",
            **progress_context,
            mailbox_messages=mailbox_message_count,
            scan_limit=max_messages,
        )
        remote_uids = self._select_uids_for_sync(
            max_messages,
            mailbox_message_count=mailbox_message_count,
        )
        self._counts["scanned"] += len(remote_uids)
        if not remote_uids:
            self.storage.upsert_folder(folder, folder, account_id)
            self.storage.update_folder_sync(folder, account_id)
            self._report_progress(
                "folder_complete",
                **progress_context,
                message_index=0,
                message_total=0,
                downloaded=0,
                failed=0,
            )
            return 0

        sync_keys = {
            uid: self.storage.mailbox_sync_uid(folder, uid, identity) for uid in remote_uids
        }
        candidate_uids = list(sync_keys.values())
        local_uids = self.storage.existing_uids(candidate_uids, account_id)
        missing_uids = [
            uid for uid in remote_uids if sync_keys[uid] not in local_uids
        ]
        if not missing_uids:
            self.storage.upsert_folder(folder, folder, account_id)
            self.storage.update_folder_sync(folder, account_id)
            logger.info("Folder '%s': no new message(s) downloaded.", folder)
            self._report_progress(
                "folder_complete",
                **progress_context,
                message_index=0,
                message_total=0,
                remote_messages=len(remote_uids),
                downloaded=0,
                failed=0,
            )
            return 0

        new_count = 0
        failed_count = 0
        synced_uids: list[str] = []  # for post-sync actions
        originally_deleted: set[str] = set()

        self._report_progress(
            "downloading",
            **progress_context,
            message_index=0,
            message_total=len(missing_uids),
            remote_messages=len(remote_uids),
            downloaded=0,
            failed=0,
        )

        for message_index, uid in enumerate(missing_uids, start=1):
            self._check_stop()
            # Fetch the body only for UIDs that are not already stored locally.
            status, msg_data = self._imap.uid("fetch", uid, "(BODY.PEEK[] FLAGS)")
            if status != "OK" or not msg_data or not msg_data[0]:
                failed_count += 1
                self._report_progress(
                    "downloading",
                    **progress_context,
                    message_index=message_index,
                    message_total=len(missing_uids),
                    remote_messages=len(remote_uids),
                    downloaded=new_count,
                    failed=failed_count,
                )
                continue

            composite_uid = sync_keys[uid]
            raw_bytes = (
                msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
            )
            if not isinstance(raw_bytes, bytes):
                failed_count += 1
                self._report_progress(
                    "downloading",
                    **progress_context,
                    message_index=message_index,
                    message_total=len(missing_uids),
                    remote_messages=len(remote_uids),
                    downloaded=new_count,
                    failed=failed_count,
                )
                continue

            self._counts["downloaded_messages"] += 1

            # Fetch Gmail labels if available
            gmail_labels: str = ""
            if is_gmail:
                try:
                    ls, ldata = self._imap.uid("fetch", uid, "(X-GM-LABELS)")
                    if ls == "OK" and ldata:
                        raw_lbl = ldata[0]
                        if isinstance(raw_lbl, bytes):
                            gmail_labels = self._extract_gmail_labels(raw_lbl)
                except Exception:
                    pass

            try:
                parsed = self._parse_message(
                    raw_bytes, composite_uid, folder, account_id,
                    gmail_labels=gmail_labels,
                )
                flags = self._message_flags(msg_data)
                parsed["email"]["is_read"] = "\\seen" in flags
                parsed["email"]["is_flagged"] = "\\flagged" in flags
                self._check_stop()
                self._report_progress("committing", **progress_context,
                                      message_index=message_index, message_total=len(missing_uids),
                                      downloaded=new_count, failed=failed_count)
                email_id = self.storage.store_synced_message(parsed)
                if email_id is None:
                    continue
                # Apply auto-sort filters
                try:
                    self.storage.apply_filters(email_id, account_id)
                except Exception as fexc:
                    logger.warning("Filter error for email %d (%s).", email_id, type(fexc).__name__)
                new_count += 1
                self._counts["committed"] += 1
                synced_uids.append(uid)
                if "\\deleted" in flags:
                    originally_deleted.add(uid)
            except SyncStopped:
                raise
            except Exception as exc:
                logger.error("Failed to parse/store message UID %s (%s).", uid, type(exc).__name__)
                failed_count += 1

            self._report_progress(
                "downloading",
                **progress_context,
                message_index=message_index,
                message_total=len(missing_uids),
                remote_messages=len(remote_uids),
                downloaded=new_count,
                failed=failed_count,
            )

        # ---- Post-sync server actions (only for newly synced msgs) ----
        if synced_uids:
            self._report_progress(
                "post_processing",
                **progress_context,
                message_index=len(missing_uids),
                message_total=len(missing_uids),
                remote_messages=len(remote_uids),
                downloaded=new_count,
                failed=failed_count,
            )
            self._post_sync_actions(
                synced_uids, account, folder, uidvalidity, progress_context,
                originally_deleted,
            )

        # Update folder metadata
        self.storage.upsert_folder(folder, folder, account_id)
        self.storage.update_folder_sync(folder, account_id)

        logger.info("Folder '%s': %d new message(s) downloaded.", folder, new_count)
        self._report_progress(
            "folder_complete",
            **progress_context,
            message_index=len(missing_uids),
            message_total=len(missing_uids),
            remote_messages=len(remote_uids),
            downloaded=new_count,
            failed=failed_count,
        )
        return new_count

    def _selected_uidvalidity(self) -> int:
        """Read SELECT's response code; missing identity must never dedup legacy mail."""
        assert self._imap is not None
        _code, data = self._imap.response("UIDVALIDITY")
        if not data or len(data) != 1 or not isinstance(data[0], bytes):
            raise ProviderError("provider_identity", "The provider mailbox UIDVALIDITY identity could not be verified.")
        raw = data[0].strip()
        if not raw.isdigit() or not 0 < int(raw) <= 0xFFFFFFFF:
            raise ProviderError("provider_identity", "The provider mailbox UIDVALIDITY identity could not be verified.")
        return int(raw)

    def _verify_source_identity(self, folder: str, uidvalidity: int) -> None:
        """Re-select the exact source and validate a fresh UIDVALIDITY response.

        imaplib.response consumes the response code. SELECT (unlike CLOSE) does
        not expunge another message's existing Deleted flag.
        """
        assert self._imap is not None
        status, _ = self._imap.select(_mailbox_arg(folder), readonly=False)
        if status != "OK" or self._selected_uidvalidity() != uidvalidity:
            raise ProviderError("provider_identity", "The source mailbox identity changed or could not be verified.")

    def _select_uids_for_sync(
        self,
        max_messages: int,
        mailbox_message_count: int | None = None,
    ) -> list[str]:
        """Pick remote UIDs to inspect, preferring the latest messages when limited.

        A positive limit fetches UID metadata only for the last N message sequence
        numbers.  This avoids transferring and sorting the entire mailbox UID list.
        Unlimited sync (0) deliberately performs a full UID search.
        """
        assert self._imap is not None

        try:
            if max_messages > 0 and mailbox_message_count is not None:
                if mailbox_message_count <= 0:
                    return []
                first_sequence = max(1, mailbox_message_count - max_messages + 1)
                status, fetch_data = self._imap.fetch(
                    f"{first_sequence}:*",
                    "(UID)",
                )
                if status != "OK":
                    raise RuntimeError(
                        f"IMAP UID window fetch returned {status}."
                    )

                uids: list[str] = []
                for item in fetch_data or []:
                    raw_item = item[0] if isinstance(item, tuple) else item
                    if not isinstance(raw_item, bytes):
                        continue
                    uids.extend(
                        match.group(1).decode("ascii")
                        for match in re.finditer(
                            rb"\bUID\s+(\d+)\b",
                            raw_item,
                            flags=re.IGNORECASE,
                        )
                    )
                if not uids:
                    raise RuntimeError("IMAP UID window fetch returned no UIDs.")
                return sorted(set(uids), key=int)[-max_messages:]

            status, uid_data = self._imap.uid("search", None, "ALL")
            if status != "OK":
                raise RuntimeError(f"IMAP UID search returned {status}.")
            if not uid_data or not uid_data[0]:
                return []
            uids = [uid.decode() for uid in uid_data[0].split() if uid]
            uids.sort(key=lambda value: int(value))
            return uids[-max_messages:] if max_messages > 0 else uids
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError("IMAP UID selection failed.") from exc

    def _post_sync_actions(
        self, uids: list[str], account: dict[str, Any], folder: str,
        uidvalidity: int, progress_context: dict[str, Any],
        originally_deleted: set[str] | None = None,
    ) -> None:
        """Execute optional server-side actions after storing new emails.

        - ``sync_mark_read``: set \\Seen flag on server
        - ``sync_archive``: targeted MOVE or confirmed COPY + UID EXPUNGE
        """
        if not self._imap:
            return

        def write_allowed(flag):
            self._check_stop()
            current = self.storage.get_account(account["id"])
            return bool(self._allow_remote_write and current and current.get("source_kind") != "smtp_capture" and current.get(flag) and
                        all(current.get(key) == account.get(key) for key in
                            ("imap_host", "imap_port", "imap_user", "use_ssl")) and
                        (not self._delegated or remote_write_enabled(self.storage, account["id"])))

        if account.get("sync_mark_read"):
            logger.info("Marking %d messages as read on server …", len(uids))
            for uid in uids:
                self._check_stop()
                if not write_allowed("sync_mark_read"):
                    break
                try:
                    self._verify_source_identity(folder, uidvalidity)
                    if not write_allowed("sync_mark_read"):
                        return
                    status, _ = self._imap.uid("store", uid, "+FLAGS", "\\Seen")
                    if status != "OK":
                        raise RuntimeError("IMAP STORE was rejected.")
                except Exception as exc:
                    logger.warning("Failed to mark uid %s as read (%s).", uid, provider_error(exc).code)
                    self._report_progress("post_action_warning", **progress_context,
                                          warning_code="mark_read_failed",
                                          warning="Remote mark-read failed; vault message is preserved.")

        if account.get("sync_archive"):
            getter = getattr(self.storage, "get_mailbox_role", None)
            role = getter(account["id"], "archive") if getter else None
            if not role and getter and "gmail.com" in str(account.get("imap_host", "")).lower():
                role = getter(account["id"], "all")
            # Resolve the mailbox string; retain support for role-record adapters.
            archive = role.get("mailbox") if isinstance(role, dict) else role
            if not archive or archive == folder:
                self._report_progress("post_action_warning", **progress_context,
                                      warning_code="archive_destination_missing",
                                      warning="No separate archive destination is configured; source messages are preserved.")
                return
            capabilities = {str(value.decode() if isinstance(value, bytes) else value).upper()
                            for value in getattr(self._imap, "capabilities", ())}
            if not capabilities.intersection({"MOVE", "UIDPLUS"}):
                self._report_progress("post_action_warning", **progress_context,
                                      warning_code="safe_archive_unsupported",
                                      warning="Server lacks safe targeted archive support; source messages are preserved.")
                return
            for uid in uids:
                self._check_stop()
                if not write_allowed("sync_archive"):
                    break
                try:
                    self._verify_source_identity(folder, uidvalidity)
                    if not write_allowed("sync_archive"):
                        return
                    target = '"' + _encode_imap_utf7(str(archive)).replace('\\', '\\\\').replace('"', '\\"') + '"'
                    if "MOVE" in capabilities:
                        status, _ = self._imap.uid("MOVE", uid, target)
                        if status != "OK":
                            raise RuntimeError("IMAP UID MOVE was rejected.")
                    else:
                        status, copied = self._imap.uid("COPY", uid, target)
                        # Require COPYUID acknowledgement before setting \Deleted.
                        copy_response = self._imap.response("COPYUID")[1]
                        confirmed = any(self._copyuid_confirms(item, uid)
                                        for item in [*(copied or []), *(copy_response or [])]
                                        if isinstance(item, bytes))
                        if status != "OK" or not confirmed:
                            raise RuntimeError("IMAP COPY did not confirm the copied UID.")
                        if not write_allowed("sync_archive"):
                            return
                        self._verify_source_identity(folder, uidvalidity)
                        if not write_allowed("sync_archive"):
                            return
                        status, _ = self._imap.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                        if status != "OK":
                            raise RuntimeError("IMAP UID STORE was rejected.")
                        if not write_allowed("sync_archive"):
                            return
                        try:
                            status, _ = self._imap.uid("EXPUNGE", uid)
                            if status != "OK":
                                raise RuntimeError("IMAP UID EXPUNGE was rejected.")
                        except Exception:
                            # Both a rejection and a transport/server exception may
                            # leave our Deleted flag behind. Never apply cleanup UIDs
                            # to a rebuilt mailbox or undo a preexisting Deleted flag.
                            if uid not in (originally_deleted or set()):
                                try:
                                    self._verify_source_identity(folder, uidvalidity)
                                    if not write_allowed("sync_archive"):
                                        return
                                    self._imap.uid("STORE", uid, "-FLAGS.SILENT", "(\\Deleted)")
                                except Exception as cleanup_exc:
                                    logger.warning("Archive flag cleanup unavailable (%s).", type(cleanup_exc).__name__)
                            raise
                    audit = getattr(self.storage, "append_event", None)
                    if audit:
                        audit("sync_archive", account_id=account["id"],
                              payload={"folder": folder, "destination": archive, "count": 1})
                except SyncStopped:
                    raise
                except Exception as exc:
                    logger.warning("Failed to archive uid %s (%s).", uid, provider_error(exc).code)
                    self._report_progress("post_action_warning", **progress_context,
                                          warning_code="archive_failed",
                                          warning="Safe archive failed; the stored vault message and source are preserved where possible.")

    @staticmethod
    def _copyuid_confirms(data: bytes, source_uid: str) -> bool:
        match = re.search(rb"\bCOPYUID\s+(\d+)\s+([0-9:,]+)\s+([0-9:,]+)\b", data)
        match = match or re.fullmatch(rb"\s*(\d+)\s+([0-9:,]+)\s+([0-9:,]+)\s*", data)
        if not match or not 0 < int(match.group(1)) <= 0xFFFFFFFF:
            return False
        source, destination = (part.decode("ascii") for part in match.groups()[1:])
        if source not in {source_uid, f"{source_uid}:{source_uid}"}:
            return False
        parts = destination.split(":")
        return (len(parts) in {1, 2} and all(part.isdecimal() for part in parts)
                and all(part == parts[0] for part in parts)
                and 0 < int(parts[0]) <= 0xFFFFFFFF)

    @staticmethod
    def _message_flags(data: list[Any]) -> set[str]:
        result: set[str] = set()
        for item in data:
            header = item[0] if isinstance(item, tuple) else item
            if isinstance(header, bytes):
                match = re.search(rb"\bFLAGS\s*\(([^)]*)\)", header, re.IGNORECASE)
                if match:
                    result.update(part.decode("ascii", errors="ignore").lower() for part in match.group(1).split())
        return result

    def _discover_mailbox_roles(self, account_id: int, *, strict: bool = False) -> list[dict[str, Any]]:
        """Resolve advertised SPECIAL-USE first, retaining explicit user mappings."""
        assert self._imap is not None
        advertised = {"\\sent": "sent", "\\drafts": "drafts", "\\trash": "trash",
                      "\\junk": "spam", "\\archive": "archive", "\\all": "all"}
        fallback = {"inbox": "inbox", "sent": "sent", "sent items": "sent",
                    "drafts": "drafts", "trash": "trash", "deleted items": "trash",
                    "spam": "spam", "junk": "spam", "junk e-mail": "spam",
                    "archive": "archive", "archives": "archive", "all mail": "all"}
        rows: list[dict[str, Any]] = []
        try:
            status, data = self._imap.list()
            if status != "OK":
                if strict:
                    raise ProviderError("provider_folder", "The provider mailbox listing is unavailable.")
                return rows
            for item in data or []:
                if not isinstance(item, bytes):
                    continue
                match = re.match(rb'\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+("(?:[^"\\]|\\.)*"|.+)$', item)
                if not match:
                    continue
                raw_name = match.group(2).decode("utf-8", errors="replace").strip()
                if raw_name.startswith('"') and raw_name.endswith('"'):
                    raw_name = re.sub(r"\\(.)", r"\1", raw_name[1:-1])
                name = _decode_imap_utf7(raw_name)
                flags = {part.decode("ascii", errors="ignore").lower() for part in match.group(1).split()}
                role = next((advertised[flag] for flag in flags if flag in advertised), None)
                source = "special_use" if role else "fallback"
                role = role or fallback.get(name.replace("[Gmail]/", "").lower())
                rows.append({"name": name, "role": role, "source": source if role else None})
            setter = getattr(self.storage, "set_mailbox_role", None)
            getter = getattr(self.storage, "get_mailbox_role", None)
            if setter and getter:
                role_rows = getattr(self.storage, "list_mailbox_roles", lambda _account_id: [])(account_id)
                configured = {(row["role"], row["source"]): row for row in role_rows}
                # Fallback mappings never replace advertised or manually configured roles.
                for row in sorted(rows, key=lambda item: item["source"] != "special_use"):
                    if row["role"]:
                        current = getter(account_id, row["role"])
                        current_source = current.get("source") if isinstance(current, dict) else None
                        if (row["role"], "user") in configured or current_source == "user":
                            continue
                        if ((row["role"], "special_use") in configured or current_source == "special_use") and row["source"] == "fallback":
                            continue
                        setter(account_id, row["role"], row["name"], source=row["source"])
                        configured[(row["role"], row["source"])] = row
        except (AttributeError, imaplib.IMAP4.error) as exc:
            # Servers without LIST extensions can use persisted user mappings.
            if strict or isinstance(exc, imaplib.IMAP4.abort):
                raise provider_error(exc) from exc
        return rows

    @staticmethod
    def _extract_gmail_labels(data: bytes) -> str:
        """Parse X-GM-LABELS response into a comma-separated user-label string.

        Gmail system labels (\\Inbox, \\Sent, \\Starred, \\Important, etc.) are
        backslash-prefixed and intentionally excluded — they duplicate folder/flag
        information already stored elsewhere.
        """
        # e.g. b'1 (X-GM-LABELS ("MyLabel" "Work/ProjectA" "\\Inbox") UID 12)'
        match = re.search(rb"X-GM-LABELS\s+\(([^)]*)\)", data, re.IGNORECASE)
        if not match:
            return ""
        raw = match.group(1).decode("utf-8", errors="replace")
        labels: list[str] = []
        for part in re.findall(r'"((?:[^"\\]|\\.)*)"|([^\s()"]+)', raw):
            lbl = (part[0] or part[1]).replace('\\\\', '\\').strip()
            # Skip system labels (begin with backslash) and empty strings
            if not lbl or lbl.startswith('\\'):
                continue
            labels.append(_decode_imap_utf7(lbl))
        return ",".join(labels)

    @staticmethod
    def _extract_raw_headers(raw: bytes) -> str:
        """Return the header section of an RFC 822 message as a string."""
        sep = b"\r\n\r\n"
        idx = raw.find(sep)
        if idx < 0:
            sep = b"\n\n"
            idx = raw.find(sep)
        header_bytes = raw[:idx] if idx >= 0 else raw[:4096]
        return header_bytes.decode("utf-8", errors="replace")

    @staticmethod
    def _extract_uid(data: Any) -> str | None:
        if isinstance(data, bytes):
            match = re.search(rb"UID\s+(\d+)", data)
            if match:
                return match.group(1).decode()
        return None

    @staticmethod
    def _parse_message(
        raw: bytes, uid: str, folder: str, account_id: int,
        gmail_labels: str = "",
    ) -> dict[str, Any]:
        """Parse a raw RFC822 message into a structured dict."""
        msg = email.message_from_bytes(raw)

        subject = _decode_header(msg.get("Subject", ""))
        sender = _decode_header(msg.get("From", ""))
        recipients = _decode_header(msg.get("To", ""))
        cc = _decode_header(msg.get("Cc", ""))
        message_id = msg.get("Message-ID", "")
        in_reply_to = msg.get("In-Reply-To", "")
        references = msg.get("References", "")

        date_str = msg.get("Date", "")
        try:
            date_tuple = email.utils.parsedate_to_datetime(date_str)
            date_iso = date_tuple.isoformat()
        except Exception:
            date_iso = datetime.utcnow().isoformat()

        body_plain = ""
        body_html = ""
        attachments: list[dict[str, Any]] = []

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                disposition = str(part.get("Content-Disposition", ""))
                filename = part.get_filename()
                content_id = str(part.get("Content-ID", "")).strip().strip("<>").strip() or None
                is_inline_image = bool(content_id and content_type.startswith("image/"))

                if "attachment" in disposition.lower() or filename or is_inline_image:
                    att_data = part.get_payload(decode=True) or b""
                    attachments.append(
                        {
                            "filename": _decode_header(
                                filename or content_id or "attachment"
                            ),
                            "content_type": content_type,
                            "content_id": content_id,
                            "size": len(att_data),
                            "data": att_data,
                        }
                    )
                elif content_type == "text/plain" and not body_plain:
                    payload = part.get_payload(decode=True)
                    if payload:
                        charset = part.get_content_charset() or "utf-8"
                        body_plain = _decode_bytes(payload, charset)
                elif content_type == "text/html" and not body_html:
                    payload = part.get_payload(decode=True)
                    if payload:
                        charset = part.get_content_charset() or "utf-8"
                        body_html = _decode_bytes(payload, charset)
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                text = _decode_bytes(payload, charset)
                if msg.get_content_type() == "text/html":
                    body_html = text
                else:
                    body_plain = text

        return {
            "email": {
                "account_id": account_id,
                "uid": uid,
                "folder": folder,
                "subject": subject,
                "sender": sender,
                "recipients": recipients,
                "cc": cc,
                "date": date_iso,
                "body": body_plain,
                "html_body": body_html,
                "received_date": datetime.utcnow().isoformat(),
                "is_read": False,
                "is_flagged": False,
                "has_attachments": len(attachments) > 0,
                "message_id": message_id,
                "in_reply_to": in_reply_to,
                "references_": references,
                "size": len(raw),
                "labels": gmail_labels,
                "raw_headers": SyncEngine._extract_raw_headers(raw),
                "raw_mime": raw,
            },
            "attachments": attachments,
        }


# ---------------------------------------------------------------------------
# Header decoding helper
# ---------------------------------------------------------------------------


def _decode_header(value: str | email.header.Header | None) -> str:
    if not value:
        return ""
    # Unfold text before decode_header strips continuation indentation. For
    # raw non-ASCII headers the parser returns a Header holding byte chunks.
    fold = r"\r?\n(?=[ \t])"
    if isinstance(value, str):
        value = re.sub(fold, "", value)
    parts: list[str] = []
    chunks = email.header.decode_header(value)
    for fragment, charset in chunks:
        if isinstance(fragment, bytes):
            parts.append(_decode_bytes(fragment, charset))
        else:
            parts.append(fragment)
    # decode_header already discards whitespace between adjacent encoded words.
    decoded = "".join(parts)
    if isinstance(value, email.header.Header):
        decoded = re.sub(fold, "", decoded)
        # compat32 returns a single opaque byte chunk for mixed UTF-8/2047
        # fields. Parse that original text as unstructured display text only.
        if len(chunks) == 1 and chunks[0][1] == "unknown-8bit" and "=?" in decoded:
            return str(email.policy.default.header_factory("Subject", decoded))
    return decoded


def _decode_bytes(data: bytes, charset: str | None) -> str:
    normalized = _normalize_charset(charset)
    try:
        text = data.decode(normalized, errors="replace")
    except (LookupError, UnicodeError):
        text = data.decode("utf-8", errors="replace")
    return _fix_mojibake(text)


def _normalize_charset(charset: str | None) -> str:
    if not charset:
        return "utf-8"
    key = charset.strip().lower()
    return _CHARSET_ALIASES.get(key, key)


def _fix_mojibake(text: str) -> str:
    """Attempt to repair common UTF-8→Latin-1/CP1252 mojibake.

    Example: "MegÃ©rdemelt" -> "Megérdemelt".
    Applied conservatively to avoid altering normal text.
    """
    if not text:
        return text

    markers = ("Ã", "Â", "Å")
    if not any(m in text for m in markers):
        return text

    try:
        repaired = text.encode("latin-1", errors="strict").decode("utf-8", errors="strict")
    except (UnicodeEncodeError, UnicodeDecodeError):
        try:
            repaired = text.encode("cp1252", errors="strict").decode("utf-8", errors="strict")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text

    original_score = _text_quality_score(text)
    repaired_score = _text_quality_score(repaired)
    return repaired if repaired_score > original_score else text


def _text_quality_score(text: str) -> int:
    """Higher score means likely better human-readable text."""
    penalty_tokens = ("Ã", "Â", "Å", "�")
    penalty = sum(text.count(tok) for tok in penalty_tokens)
    hungarian_bonus_chars = "áéíóöőúüűÁÉÍÓÖŐÚÜŰ"
    bonus = sum(text.count(ch) for ch in hungarian_bonus_chars)
    return bonus - penalty


def _decode_imap_utf7(s: str) -> str:
    """Decode an IMAP modified UTF-7 string (RFC 3501) to Unicode.

    IMAP modified UTF-7 uses ``&`` as the shift character (instead of ``+``),
    ``,`` instead of ``/`` in the base64 alphabet, and ``-`` to exit shift mode.
    ``&-`` is the literal ``&`` character.
    """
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


def _encode_imap_utf7(value: str) -> str:
    result: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            encoded = base64.b64encode("".join(pending).encode("utf-16-be")).decode("ascii")
            result.append("&" + encoded.rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for character in value:
        if " " <= character <= "~":
            flush()
            result.append("&-" if character == "&" else character)
        else:
            pending.append(character)
    flush()
    return "".join(result)


def _mailbox_arg(value: str) -> str:
    encoded = _encode_imap_utf7(value)
    if any(character in encoded for character in (' ', '"', '\\', '(', ')', '{', '%', '*')):
        return '"' + encoded.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return encoded
