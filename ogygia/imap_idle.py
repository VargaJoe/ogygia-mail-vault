"""Read-only INBOX notification connections for background sync."""
from __future__ import annotations

import socket
import threading
import time
from contextlib import suppress

from ogygia.sync import SyncEngine


_RENEW_SECONDS = 25 * 60  # RFC 2177 recommends ending IDLE before 29 minutes.
_RETRY_SECONDS = 5
_CONNECTION_FIELDS = (
    "imap_host", "imap_port", "imap_user", "use_ssl", "oauth_provider", "auth_revision",
)


def idle_accounts(vault):
    """Avoid loading credentials and mailbox roles on each scheduler tick."""
    rows = vault._get_conn().execute(
        "SELECT id, " + ", ".join(_CONNECTION_FIELDS) + " FROM accounts "
        "WHERE enabled = 1 AND idle_enabled = 1 AND source_kind != 'smtp_capture'"
    )
    return {row[0]: tuple(row[1:]) for row in rows}


def idle_configuration(account):
    """Track connection changes without retaining passwords or tokens."""
    if (not account or not account.get("enabled", 1) or not account.get("idle_enabled")
            or account.get("source_kind") == "smtp_capture"):
        return None
    return tuple(account.get(field) for field in _CONNECTION_FIELDS)


class IdleWatcher(threading.Thread):
    """One listener per opted-in account. Only the scheduler can launch jobs."""

    def __init__(self, service, account_id, configuration, connection_lease):
        super().__init__(name=f"ogygia-idle-{account_id}", daemon=True)
        self.service = service
        self.account_id = account_id
        self.configuration = configuration
        self.connection_lease = connection_lease
        self.state = "connecting"
        self.pending = threading.Event()
        self.stopped = threading.Event()
        self.next_dispatch = 0.0
        self._scan_delay = _RETRY_SECONDS
        self._engine = None

    def scan_finished(self, retry):
        """Requeue transient failures without waiting for another EXISTS."""
        if retry and not self.stopped.is_set():
            self.next_dispatch = time.monotonic() + self._scan_delay
            self._scan_delay = min(300, self._scan_delay * 2)
            self.pending.set()
        else:
            self._scan_delay = _RETRY_SECONDS

    def stop(self):
        self.stopped.set()
        # Wake a blocked read without closing imaplib's buffered file from
        # another thread. Only the listener itself disposes of the stream.
        client = getattr(self._engine, "_imap", None)
        if client is not None:
            with suppress(OSError, AttributeError):
                client.sock.shutdown(socket.SHUT_RDWR)

    def _connect(self):
        # Keep the credentials and vault lease local to the handshake.
        with self.connection_lease(self) as account:
            if account is None:
                return
            self._engine = SyncEngine(self.service[1], stop_event=self.stopped,
                                      io_timeout=10, allow_remote_write=False)
            self._engine._connect(account)

    def run(self):
        delay = _RETRY_SECONDS
        while not self.stopped.is_set():
            self.state = "connecting"
            started = time.monotonic()
            try:
                self._connect()
                if self.stopped.is_set():
                    return
                client = self._engine._imap
                if "IDLE" not in client.capabilities:
                    self.state = "unsupported"
                    return
                if client.select("INBOX", readonly=True)[0] != "OK":
                    raise OSError("INBOX unavailable")
                self._listen(client)
                delay = _RETRY_SECONDS
            except Exception:
                # Provider replies and authentication details are private.
                self.state = "retrying"
            finally:
                client = getattr(self._engine, "_imap", None)
                if client is not None:
                    with suppress(Exception):
                        client.shutdown()
                self._engine = None
            if self.state == "retrying":
                if time.monotonic() - started >= 60:
                    delay = _RETRY_SECONDS
                self.stopped.wait(delay)
                delay = min(300, delay * 2)

    def _listen(self, client):
        # Python 3.10–3.13 lack IMAP4.idle(). Use imaplib's response parser
        # so buffered TLS reads, unsolicited literals and tags stay in sync.
        tag = client._new_tag()
        client.send(tag + b" IDLE\r\n")
        client.untagged_responses.clear()
        deadline = None
        while not self.stopped.is_set():
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                client.sock.settimeout(remaining)
            try:
                response = client._get_response()
            except TimeoutError:
                if deadline is None:
                    raise
                break
            if client.tagged_commands[tag] is not None or "BYE" in client.untagged_responses:
                raise OSError("IDLE ended unexpectedly")
            if response is None:
                if deadline is not None:
                    raise OSError("Unexpected IDLE continuation")
                deadline = time.monotonic() + _RENEW_SECONDS
                self.pending.set()  # Cover arrivals before the continuation and during reconnect.
                self.state = "listening"
            elif deadline is not None and "EXISTS" in client.untagged_responses:
                self.pending.set()
            client.untagged_responses.clear()
        if not self.stopped.is_set():
            # A timed-out buffered reader cannot be reused. Renew with a
            # fresh authenticated connection, including fresh OAuth access.
            client.sock.settimeout(10)
            client.send(b"DONE\r\n")
