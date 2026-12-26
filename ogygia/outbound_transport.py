"""Bounded MIME composition and one-shot SMTP/Sent-folder operations.

The caller owns durable state. ``before_data`` and ``before_append`` must commit
that state before returning; an interrupted DATA/APPEND is never retried here.
Provider response text, credentials, and message contents are never returned.
"""

from __future__ import annotations

import base64
import html
import imaplib
import ipaddress
import math
import queue
import re
import smtplib
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.utils import formatdate
from html.parser import HTMLParser
from typing import Any

from .mail_oauth import PROVIDERS, OAuthError, OAuthUnavailable, imap_auth, sasl

MAX_RECIPIENTS = 100
MAX_BODY_BYTES = 1024 * 1024
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_MIME_BYTES = 20 * 1024 * 1024
OPERATION_TIMEOUT = 90.0
_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*\Z")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_MESSAGE_ID = re.compile(r"<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+>\Z")
_CONTENT_TYPE = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+\Z")


def _text(value: Any, code: str, limit: int, *, multiline: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(code)
    if any((ord(c) < 32 and not (multiline and c in "\r\n\t")) or ord(c) == 127 for c in value):
        raise ValueError(code)
    if len(value.encode("utf-8")) > limit:
        raise ValueError(code)
    return value


def parse_addresses(value: list[str] | str) -> list[str]:
    """Canonical header mailboxes; Unicode display names and IDNA domains only.

    ASCII dot-atom local parts are intentional: SMTPUTF8, groups, quoted local
    parts, obsolete routes, and forgiving partial parsing are unsupported.
    """
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or len(values) > MAX_RECIPIENTS:
        raise ValueError("invalid_recipients")
    result: list[str] = []
    total = 0
    for raw in values:
        raw = _text(raw, "invalid_address", 16384)
        total += len(raw.encode("utf-8"))
        if total > 32768 or not raw.strip():
            raise ValueError("invalid_address")
        try:
            header = policy.default.header_factory("To", raw)
            if header.defects or any(group.display_name is not None for group in header.groups):
                raise ValueError("invalid_address")
            addresses = header.addresses
            if not addresses:
                raise ValueError("invalid_address")
            for address in addresses:
                local = address.username
                domain = address.domain.encode("idna").decode("ascii").lower()
                if len(local) > 64 or not _LOCAL.fullmatch(local) or len(domain) > 253:
                    raise ValueError("invalid_address")
                if not domain or any(not _LABEL.fullmatch(label) for label in domain.split(".")):
                    raise ValueError("invalid_address")
                if len(local) + len(domain) + 1 > 254:
                    raise ValueError("invalid_address")
                name = _text(address.display_name, "invalid_address", 512)
                canonical = str(Address(display_name=name, username=local, domain=domain))
                if canonical not in result:
                    result.append(canonical)
                if len(result) > MAX_RECIPIENTS:
                    raise ValueError("invalid_recipients")
        except (ValueError, UnicodeError, AttributeError, IndexError):
            raise ValueError("invalid_address") from None
    return result


def envelope_addresses(value: list[str] | str) -> list[str]:
    """Return validated ASCII envelope addresses, with display names removed."""
    result: list[str] = []
    for canonical in parse_addresses(value):
        mailbox = policy.default.header_factory("To", canonical).addresses[0].addr_spec
        if mailbox not in result:
            result.append(mailbox)
    return result


class _SafeHTML(HTMLParser):
    allowed = {"p", "br", "blockquote", "strong", "em", "b", "i", "ul", "ol", "li", "pre", "code"}
    blocked = {"script", "style", "iframe", "object", "embed", "svg", "math", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.block_depth = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self.blocked:
            self.block_depth += 1
        elif not self.block_depth and tag in self.allowed:
            self.parts.append(f"<{tag}>")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.blocked and self.block_depth:
            self.block_depth -= 1
        elif not self.block_depth and tag in self.allowed and tag != "br":
            self.parts.append(f"</{tag}>")

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        if not self.block_depth and tag in self.allowed:
            self.parts.append(f"<{tag}>" if tag == "br" else f"<{tag}></{tag}>")

    def handle_data(self, data: str) -> None:
        if not self.block_depth:
            self.parts.append(html.escape(data, quote=False))


def sanitize_html(value: str) -> str:
    parser = _SafeHTML()
    parser.feed(value)
    parser.close()
    return "".join(parser.parts)


def _message_id(value: Any) -> str:
    value = _text(value, "invalid_message_id", 254)
    if not _MESSAGE_ID.fullmatch(value):
        raise ValueError("invalid_message_id")
    return value


def normalize_message(message: dict) -> dict:
    """Validate the reusable draft fields without creating transport state."""
    if not isinstance(message, dict):
        raise ValueError("invalid_message")
    result = {key: parse_addresses(message.get(key, [])) for key in ("to", "cc", "bcc")}
    if sum(len(result[key]) for key in ("to", "cc", "bcc")) > MAX_RECIPIENTS:
        raise ValueError("invalid_recipients")
    result["subject"] = _text(message.get("subject", ""), "invalid_subject", 998)
    body = _text(message.get("body", ""), "invalid_body", MAX_BODY_BYTES, multiline=True)
    markup = _text(message.get("html_body") or "", "invalid_body", MAX_BODY_BYTES, multiline=True)
    if len(body.encode("utf-8")) + len(markup.encode("utf-8")) > MAX_BODY_BYTES:
        raise ValueError("invalid_body")
    result["body"] = body
    result["html_body"] = sanitize_html(markup) if markup else ""
    if message.get("in_reply_to"):
        result["in_reply_to"] = _message_id(message["in_reply_to"])
    else:
        result["in_reply_to"] = ""
    references = message.get("references") or []
    if isinstance(references, str):
        references = _text(references, "invalid_references", 8192).split()
    if not isinstance(references, list) or len(references) > 50:
        raise ValueError("invalid_references")
    result["references"] = list(dict.fromkeys(_message_id(item) for item in references))
    return result


def build_mime(message: dict, identity: dict, attachments: list[dict], message_id: str) -> bytes:
    """Build one immutable SMTP-policy message. Bcc exists only in the envelope."""
    draft = normalize_message(message)
    if not envelope_addresses([*draft["to"], *draft["cc"], *draft["bcc"]]):
        raise ValueError("invalid_recipients")
    sender = envelope_addresses(identity.get("address", ""))
    if len(sender) != 1:
        raise ValueError("invalid_identity")
    name = _text(identity.get("name") or "", "invalid_identity", 512)
    if not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS:
        raise ValueError("invalid_attachments")
    prepared = []
    total = 0
    for attachment in attachments:
        if not isinstance(attachment, dict):
            raise ValueError("invalid_attachment")
        filename = _text(attachment.get("filename"), "invalid_filename", 1024)
        if not filename or len(filename) > 255 or filename in {".", ".."} or any(c in filename for c in "/\\:"):
            raise ValueError("invalid_filename")
        content_type = _text(attachment.get("content_type") or "application/octet-stream", "invalid_content_type", 127)
        if not _CONTENT_TYPE.fullmatch(content_type):
            raise ValueError("invalid_content_type")
        data = attachment.get("data")
        if not isinstance(data, bytes) or len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError("invalid_attachment")
        total += len(data)
        if total > MAX_TOTAL_ATTACHMENT_BYTES:
            raise ValueError("invalid_attachments")
        prepared.append((filename, content_type, data))
    result = EmailMessage(policy=policy.SMTP)
    result["From"] = str(Address(display_name=name, addr_spec=sender[0]))
    for key in ("to", "cc"):
        if draft[key]:
            result[key.title()] = ", ".join(draft[key])
    result["Subject"] = draft["subject"]
    result["Date"] = formatdate(localtime=False)
    result["Message-ID"] = _message_id(message_id)
    if draft["in_reply_to"]:
        result["In-Reply-To"] = draft["in_reply_to"]
    if draft["references"]:
        result["References"] = " ".join(draft["references"])
    result.set_content(draft["body"], charset="utf-8", cte="quoted-printable")
    if draft["html_body"]:
        result.add_alternative(draft["html_body"], subtype="html", charset="utf-8", cte="quoted-printable")
    for filename, content_type, data in prepared:
        major, minor = content_type.lower().split("/", 1)
        result.add_attachment(data, maintype=major, subtype=minor, filename=filename)
    wire = result.as_bytes()
    if len(wire) > MAX_MIME_BYTES:
        raise ValueError("invalid_message_size")
    return wire


def _host(value: Any) -> str:
    value = _text(value, "invalid_host", 253).strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    try:
        value = value.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("invalid_host") from None
    if not value or any(not _LABEL.fullmatch(label) for label in value.split(".")):
        raise ValueError("invalid_host")
    return value


def _timeout(value: Any) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError("invalid_timeout") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid_timeout")
    return min(value, 30.0)


def _port(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError("invalid_port")
    return value


def _context(context: ssl.SSLContext | None) -> ssl.SSLContext:
    context = context or ssl.create_default_context()
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError("unverified_tls_context")
    return context


def _remaining(deadline: float, command_timeout: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("outbound_operation_deadline")
    return min(command_timeout, remaining)


def _connect_socket(host: str, port: int, deadline: float, timeout: float,
                    source_address: tuple | None = None) -> socket.socket:
    """Bound DNS as well as connection attempts; late DNS does no remote writes."""
    try:
        address = ipaddress.ip_address(host)
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        target = (host, port, 0, 0) if address.version == 6 else (host, port)
        addresses = [(family, socket.SOCK_STREAM, 0, "", target)]
    except ValueError:
        results: queue.Queue = queue.Queue(maxsize=1)

        def resolve() -> None:
            try:
                results.put((True, socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)))
            except Exception as exc:
                results.put((False, exc))

        threading.Thread(target=resolve, daemon=True, name="ogygia-outbound-dns").start()
        try:
            ok, answer = results.get(timeout=_remaining(deadline, timeout))
        except queue.Empty:
            raise TimeoutError("outbound_dns_deadline") from None
        if not ok:
            raise answer
        addresses = answer[:16]
    failure: OSError | None = None
    for family, kind, protocol, _, target in addresses:
        connection = socket.socket(family, kind, protocol)
        try:
            connection.settimeout(_remaining(deadline, timeout))
            if source_address is not None:
                connection.bind(source_address)
            connection.connect(target)
            return connection
        except OSError as exc:
            failure = exc
            connection.close()
    raise failure or OSError("outbound_dns_no_addresses")


class _DeadlineReader:
    """Recheck the total budget between socket reads, including slow lines."""

    def __init__(self, stream: Any, connection: socket.socket, deadline: float, timeout: float):
        self.stream, self.connection = stream, connection
        self.deadline, self.timeout = deadline, timeout
        self.pending = b""
        self.remaining_bytes = 1024 * 1024

    def _chunk(self, size: int) -> bytes:
        self.connection.settimeout(_remaining(self.deadline, self.timeout))
        if self.remaining_bytes <= 0:
            raise ValueError("provider_response_limit")
        chunk = self.stream.read1(min(size, self.remaining_bytes + 1))
        self.remaining_bytes -= len(chunk)
        if self.remaining_bytes < 0:
            raise ValueError("provider_response_limit")
        return chunk

    def readline(self, limit: int = -1) -> bytes:
        while True:
            newline = self.pending.find(b"\n")
            end = newline + 1 if newline >= 0 else len(self.pending)
            if limit >= 0:
                end = min(end, limit)
            if newline >= 0 or (limit >= 0 and len(self.pending) >= limit):
                result, self.pending = self.pending[:end], self.pending[end:]
                return result
            chunk = self._chunk(4096 if limit < 0 else min(4096, limit - len(self.pending)))
            if not chunk:
                result, self.pending = self.pending, b""
                return result
            self.pending += chunk

    def read(self, size: int) -> bytes:
        # Reject malicious IMAP literal declarations before allocating or
        # waiting for a provider to supply an unbounded response.
        if size < 0 or size > self.remaining_bytes + len(self.pending):
            raise ValueError("provider_response_limit")
        result, self.pending = self.pending[:size], self.pending[size:]
        chunks = [result]
        count = len(result)
        while count < size:
            chunk = self._chunk(min(65536, size - count))
            if not chunk:
                break
            chunks.append(chunk)
            count += len(chunk)
        return b"".join(chunks)

    def close(self) -> None:
        self.stream.close()


class _DeadlineContext:
    def __init__(self, context: ssl.SSLContext, deadline: float, timeout: float):
        self.context, self.deadline, self.timeout = context, deadline, timeout

    def wrap_socket(self, connection: socket.socket, **kwargs: Any) -> ssl.SSLSocket:
        try:
            connection.settimeout(_remaining(self.deadline, self.timeout))
            return self.context.wrap_socket(connection, **kwargs)
        except Exception:
            connection.close()
            raise


class _SMTPDeadline:
    def __init__(self, *args: Any, deadline: float, command_timeout: float, **kwargs: Any):
        self.deadline, self.command_timeout = deadline, command_timeout
        super().__init__(*args, **kwargs)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return _connect_socket(host, port, self.deadline, self.command_timeout, self.source_address)

    def getreply(self) -> tuple[int, bytes]:
        if self.sock is not None:
            self.sock.settimeout(_remaining(self.deadline, self.command_timeout))
            if self.file is None:
                self.file = _DeadlineReader(self.sock.makefile("rb"), self.sock, self.deadline, self.command_timeout)
        return super().getreply()

    def send(self, data: Any) -> None:
        if self.sock is not None:
            self.sock.settimeout(_remaining(self.deadline, self.command_timeout))
        return super().send(data)


class _BoundedSMTP(_SMTPDeadline, smtplib.SMTP):
    pass


class _BoundedSMTPSSL(_SMTPDeadline, smtplib.SMTP_SSL):
    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        connection = _connect_socket(host, port, self.deadline, self.command_timeout, self.source_address)
        return _DeadlineContext(self.context, self.deadline, self.command_timeout).wrap_socket(
            connection, server_hostname=self._host)


class _IMAPDeadline:
    def __init__(self, *args: Any, deadline: float, command_timeout: float, **kwargs: Any):
        self.deadline, self.command_timeout = deadline, command_timeout
        super().__init__(*args, **kwargs)

    def _create_socket(self, timeout: float) -> socket.socket:
        sys.audit("imaplib.open", self, self.host, self.port)
        return _connect_socket(self.host, self.port, self.deadline, self.command_timeout)

    def _reader(self) -> _DeadlineReader:
        if not isinstance(self.file, _DeadlineReader):
            self.file = _DeadlineReader(self.file, self.sock, self.deadline, self.command_timeout)
        return self.file

    def readline(self) -> bytes:
        self._reader()
        return super().readline()

    def read(self, size: int) -> bytes:
        return self._reader().read(size)

    def send(self, data: bytes) -> None:
        self.sock.settimeout(_remaining(self.deadline, self.command_timeout))
        return super().send(data)


class _BoundedIMAP(_IMAPDeadline, imaplib.IMAP4):
    pass


class _BoundedIMAPSSL(_IMAPDeadline, imaplib.IMAP4_SSL):
    def _create_socket(self, timeout: float) -> socket.socket:
        sys.audit("imaplib.open", self, self.host, self.port)
        connection = _connect_socket(self.host, self.port, self.deadline, self.command_timeout)
        return _DeadlineContext(self.ssl_context, self.deadline, self.command_timeout).wrap_socket(
            connection, server_hostname=self.host)


def _loopback_host(host: str) -> str:
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("invalid_loopback_host")
    # Never let an overridden localhost DNS/hosts entry turn the sink remote.
    return "127.0.0.1" if host == "localhost" else host


def _wire(mime: bytes) -> bytes:
    if not isinstance(mime, bytes) or not mime or len(mime) > MAX_MIME_BYTES:
        raise ValueError("invalid_mime")
    headers = BytesHeaderParser(policy=policy.default).parsebytes(mime)
    if headers.get_all("Bcc") or headers.get_all("Resent-Bcc"):
        raise ValueError("invalid_mime")
    return mime


def _result(status: str, accepted: list | None = None, refused: dict | None = None,
            error_code: str | None = None, retryable: bool = False, **extra: Any) -> dict:
    return {"status": status, "accepted": accepted or [], "refused": refused or {},
            "error_code": error_code, "retryable": retryable, **extra}


def _smtp_error(exc: Exception) -> tuple[str, bool]:
    if isinstance(exc, ssl.SSLError):
        return "smtp_tls", False
    if isinstance(exc, OAuthUnavailable):
        return "smtp_network", True
    if isinstance(exc, OAuthError):
        return "smtp_auth", False
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "smtp_auth", 400 <= exc.smtp_code < 500
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return "smtp_not_supported", False
    if isinstance(exc, smtplib.SMTPResponseException):
        return "smtp_rejected", 400 <= exc.smtp_code < 500
    if isinstance(exc, smtplib.SMTPException) and not isinstance(exc, smtplib.SMTPServerDisconnected):
        return "smtp_operation", False
    if isinstance(exc, (OSError, socket.timeout, smtplib.SMTPServerDisconnected)):
        return "smtp_network", True
    return "smtp_operation", False


class SMTPTransport:
    def __init__(self, settings: dict, tls_context: ssl.SSLContext | None = None) -> None:
        self.host = _host(settings.get("host"))
        self.port = _port(settings.get("port"))
        self.tls = settings.get("tls", "ssl")
        self.auth = settings.get("auth", "none")
        self.timeout = _timeout(settings.get("timeout", 30))
        if self.tls not in {"ssl", "starttls", "loopback"} or self.auth not in {"none", "password", "imap"}:
            raise ValueError("invalid_smtp_settings")
        if self.tls == "loopback":
            self.host = _loopback_host(self.host)
            if self.auth != "none":
                raise ValueError("invalid_loopback_auth")
            self.context = None
        else:
            self.context = _context(tls_context)
        self.oauth = settings.get("oauth") if self.auth == "imap" else None
        self.username = ""
        self.password = ""
        if self.auth != "none":
            self.username = _text(settings.get("username"), "invalid_smtp_auth", 512)
            self.password = _text(settings.get("password"), "invalid_smtp_auth", 8192)
            if self.oauth:
                self.oauth.check_smtp(self.host, self.port, self.tls)
                if self.username != self.oauth.user:
                    raise ValueError("invalid_smtp_auth")
            elif not self.username or not self.password:
                raise ValueError("invalid_smtp_auth")

    def _open(self, deadline: float) -> smtplib.SMTP:
        smtp = None
        try:
            if self.tls == "ssl":
                smtp = _BoundedSMTPSSL(self.host, self.port, timeout=self.timeout, context=self.context,
                                       local_hostname="ogygia.local", deadline=deadline, command_timeout=self.timeout)
            else:
                smtp = _BoundedSMTP(self.host, self.port, timeout=self.timeout,
                                    local_hostname="ogygia.local", deadline=deadline, command_timeout=self.timeout)
            smtp.ehlo_or_helo_if_needed()
            if self.tls == "starttls":
                smtp.starttls(context=_DeadlineContext(self.context, deadline, self.timeout))
                smtp.ehlo_or_helo_if_needed()
            if self.oauth:
                if "XOAUTH2" not in smtp.esmtp_features.get("auth", "").upper().split():
                    raise smtplib.SMTPNotSupportedError("XOAUTH2 unavailable")
                code, _ = smtp.auth("XOAUTH2", sasl(self.username, self.oauth.access()))
                if code != 235:
                    raise smtplib.SMTPAuthenticationError(code, b"OAuth rejected")
            elif self.auth != "none":
                smtp.login(self.username, self.password)
            return smtp
        except Exception:
            if smtp is not None:
                smtp.close()
            raise

    def test_connection(self) -> dict:
        smtp = None
        deadline = time.monotonic() + OPERATION_TIMEOUT
        try:
            smtp = self._open(deadline)
            code, _ = smtp.noop()
            if code != 250:
                return _result("failed", error_code="smtp_rejected", retryable=400 <= code < 500)
            return _result("connected")
        except Exception as exc:
            code, retryable = _smtp_error(exc)
            return _result("failed", error_code=code, retryable=retryable)
        finally:
            if smtp is not None:
                smtp.close()

    def submit(self, mime: bytes, sender: str, recipients: list[str],
               before_data: Callable[[list[str], dict[str, int]], Any] | None = None) -> dict:
        smtp = None
        accepted: list[str] = []
        refused: dict[str, int] = {}
        data_started = False
        deadline = time.monotonic() + OPERATION_TIMEOUT
        try:
            _wire(mime)
            senders = envelope_addresses(sender)
            targets = envelope_addresses(recipients)
            if len(senders) != 1 or not targets:
                raise ValueError("invalid_envelope")
            smtp = self._open(deadline)
            code, _ = smtp.mail(senders[0])
            if code != 250:
                return _result("failed", error_code="smtp_sender_rejected", retryable=400 <= code < 500)
            for address in targets:
                code, _ = smtp.rcpt(address)
                if code in (250, 251):
                    accepted.append(address)
                else:
                    refused[address] = code
                    if code == 421:
                        return _result("failed", accepted, refused, "smtp_network", True)
            if not accepted:
                return _result("failed", accepted, refused, "smtp_recipients_rejected",
                               any(400 <= code < 500 for code in refused.values()))
            if before_data is not None:
                try:
                    if before_data(list(accepted), dict(refused)) is False:
                        return _result("failed", accepted, refused, "submission_aborted")
                except Exception:
                    return _result("failed", accepted, refused, "submission_state_failed")
            _remaining(deadline, self.timeout)
            data_started = True
            code, _ = smtp.data(mime)
            if code == 250:
                return _result("accepted", accepted, refused)
            if 400 <= code < 600:
                return _result("failed", accepted, refused, "smtp_data_rejected", 400 <= code < 500)
            return _result("delivery_unknown", accepted, refused, "smtp_delivery_unknown")
        except smtplib.SMTPDataError as exc:
            if 400 <= exc.smtp_code < 600:
                return _result("failed", accepted, refused, "smtp_data_rejected", 400 <= exc.smtp_code < 500)
            return _result("delivery_unknown", accepted, refused, "smtp_delivery_unknown")
        except ssl.SSLError:
            if data_started:
                return _result("delivery_unknown", accepted, refused, "smtp_delivery_unknown")
            return _result("failed", accepted, refused, "smtp_tls")
        except OAuthError as exc:
            if data_started:
                return _result("delivery_unknown", accepted, refused, "smtp_delivery_unknown")
            code, retryable = _smtp_error(exc)
            return _result("failed", accepted, refused, code, retryable)
        except ValueError:
            if data_started:
                return _result("delivery_unknown", accepted, refused, "smtp_delivery_unknown")
            return _result("failed", accepted, refused, "invalid_message")
        except Exception as exc:
            if data_started:
                return _result("delivery_unknown", accepted, refused, "smtp_delivery_unknown")
            code, retryable = _smtp_error(exc)
            return _result("failed", accepted, refused, code, retryable)
        finally:
            if smtp is not None:
                smtp.close()


def _mailbox_arg(value: str) -> str:
    # IMAP4 modified UTF-7, with unconditional quoting to avoid command syntax.
    parts: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            encoded = base64.b64encode("".join(pending).encode("utf-16-be")).decode("ascii")
            parts.append("&" + encoded.rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for character in value:
        if " " <= character <= "~":
            flush()
            parts.append("&-" if character == "&" else character)
        else:
            pending.append(character)
    flush()
    return '"' + "".join(parts).replace("\\", "\\\\").replace('"', '\\"') + '"'


def file_sent(account: dict, settings: dict, mime: bytes, message_id: str,
              before_append: Callable[[], Any] | None = None, *,
              tls_context: ssl.SSLContext | None = None) -> dict:
    """File the accepted message once, first searching the explicit Sent folder.

    Retrying an uncertain APPEND performs this search again. SMTP is never used
    by filing; a failed/uncertain copy must not change accepted delivery state.
    """
    imap = None
    append_started = False
    phase = "connect"
    deadline = time.monotonic() + OPERATION_TIMEOUT
    try:
        if not settings.get("sent_enabled"):
            return {"status": "failed", "error_code": "sent_disabled", "retryable": False}
        folder = _text(settings.get("sent_folder"), "invalid_sent_folder", 1024)
        if not folder:
            raise ValueError("invalid_sent_folder")
        host = _host(account.get("imap_host"))
        port = _port(account.get("imap_port", 993))
        timeout = _timeout(settings.get("timeout", 30))
        mode = settings.get("sent_tls") or ("ssl" if account.get("use_ssl", True) else "starttls")
        if mode not in {"ssl", "starttls", "loopback"}:
            raise ValueError("invalid_sent_tls")
        _wire(mime)
        message_id = _message_id(message_id)
        user = _text(account.get("imap_user"), "invalid_imap_auth", 512)
        password = _text(account.get("imap_pass"), "invalid_imap_auth", 8192)
        oauth = account.get("oauth")
        if oauth:
            if mode != "ssl" or port != 993 or host != PROVIDERS[oauth.provider].imap or user != oauth.user:
                raise ValueError("invalid_imap_auth")
        elif not user or not password:
            raise ValueError("invalid_imap_auth")
        if mode == "loopback":
            host = _loopback_host(host)
            imap = _BoundedIMAP(host, port, timeout=timeout, deadline=deadline, command_timeout=timeout)
        elif mode == "ssl":
            imap = _BoundedIMAPSSL(host, port, ssl_context=_context(tls_context), timeout=timeout,
                                  deadline=deadline, command_timeout=timeout)
        else:
            imap = _BoundedIMAP(host, port, timeout=timeout, deadline=deadline, command_timeout=timeout)
            if "STARTTLS" not in imap.capabilities:
                return {"status": "failed", "error_code": "imap_tls_required", "retryable": False}
            imap.starttls(ssl_context=_DeadlineContext(_context(tls_context), deadline, timeout))
        phase = "auth"
        if oauth:
            imap_auth(imap, user, oauth.access())
        else:
            imap.login(user, password)
        phase = "folder"
        status, _ = imap.select(_mailbox_arg(folder), readonly=True)
        if status != "OK":
            return {"status": "failed", "error_code": "imap_folder", "retryable": False}
        phase = "search"
        status, matches = imap.uid("SEARCH", None, "HEADER", "Message-ID", '"' + message_id + '"')
        if status != "OK":
            return {"status": "failed", "error_code": "imap_search", "retryable": True}
        if any(isinstance(row, bytes) and row.strip() for row in matches or []):
            return {"status": "filed", "error_code": None, "retryable": False, "deduplicated": True}
        if before_append is not None:
            try:
                if before_append() is False:
                    return {"status": "failed", "error_code": "filing_aborted", "retryable": False}
            except Exception:
                return {"status": "failed", "error_code": "filing_state_failed", "retryable": False}
        phase = "append"
        _remaining(deadline, timeout)
        append_started = True
        status, _ = imap.append(_mailbox_arg(folder), r"\Seen", None, mime)
        if status != "OK":
            return {"status": "failed", "error_code": "imap_append_rejected", "retryable": True}
        return {"status": "filed", "error_code": None, "retryable": False, "deduplicated": False}
    except ssl.SSLError:
        if append_started:
            return {"status": "filing_unknown", "error_code": "imap_filing_unknown", "retryable": False}
        return {"status": "failed", "error_code": "imap_tls", "retryable": False}
    except OAuthError as exc:
        if append_started:
            return {"status": "filing_unknown", "error_code": "imap_filing_unknown", "retryable": False}
        transient = isinstance(exc, OAuthUnavailable)
        return {"status": "failed", "error_code": "imap_network" if transient else "imap_auth",
                "retryable": transient}
    except ValueError:
        if append_started:
            return {"status": "filing_unknown", "error_code": "imap_filing_unknown", "retryable": False}
        return {"status": "failed", "error_code": "invalid_sent_settings", "retryable": False}
    except imaplib.IMAP4.error as exc:
        if append_started and isinstance(exc, imaplib.IMAP4.abort):
            return {"status": "filing_unknown", "error_code": "imap_filing_unknown", "retryable": False}
        if isinstance(exc, imaplib.IMAP4.abort):
            return {"status": "failed", "error_code": "imap_network", "retryable": True}
        return {"status": "failed", "error_code": "imap_" + ("append_rejected" if phase == "append" else phase), "retryable": False}
    except Exception:
        if append_started:
            return {"status": "filing_unknown", "error_code": "imap_filing_unknown", "retryable": False}
        return {"status": "failed", "error_code": "imap_network", "retryable": True}
    finally:
        if imap is not None:
            # No LOGOUT round trip may mask an already acknowledged APPEND.
            try:
                imap.shutdown()
            except Exception:
                pass
