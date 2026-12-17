"""Recipient matching and surgical header edits for captured MIME.

The body starts immediately after the first empty header line. It is never
parsed or serialized here, so nested MIME, CID references, HTML and attachments
retain their exact bytes.
"""
from __future__ import annotations

import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser

from .outbound_transport import envelope_addresses


def single_address(value: str) -> str:
    addresses = envelope_addresses(value)
    if len(addresses) != 1:
        raise ValueError("Use a single recipient address.")
    return addresses[0]


def recipient_rules(values: list[str]) -> list[str]:
    """Normalize exact addresses, exact domains, and explicit allow-all."""
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("Use at most 100 recipient rules.")
    result = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("Invalid recipient rule.")
        value = value.strip()
        if value == "*":
            normalized = value
        elif value.startswith("*@"):
            # Address validation supplies strict IDNA and DNS-label validation.
            normalized = "*@" + single_address("rule@" + value[2:]).rsplit("@", 1)[1]
        else:
            if "*" in value:
                raise ValueError("Use exact addresses, *@domain, or * recipient rules.")
            normalized = single_address(value)
        if normalized.casefold() not in {item.casefold() for item in result}:
            result.append(normalized)
    return result


def allowed_recipient(address: str, rules: list[str]) -> bool:
    address = single_address(address).casefold()
    domain = address.rsplit("@", 1)[1]
    return any(rule == "*" or rule.casefold() == address
               or rule.startswith("*@") and rule[2:].casefold() == domain
               for rule in rules)


def select_recipients(values: list[str], rules: list[str]) -> tuple[list[str], list[str]]:
    """Return allowed and skipped envelope recipients in original order."""
    selected, skipped, seen = [], [], set()
    for value in values:
        address = single_address(value)
        if address.casefold() in seen:
            continue
        seen.add(address.casefold())
        (selected if allowed_recipient(address, rules) else skipped).append(address)
    return selected, skipped


def split_mime(raw: bytes) -> tuple[bytes, bytes, bytes]:
    if not isinstance(raw, bytes):
        raise ValueError("Captured original MIME must be bytes.")
    boundary = re.search(br"\r?\n\r?\n", raw)
    if boundary is None:
        raise ValueError("Captured MIME has no header/body separator.")
    return raw[:boundary.start()], raw[boundary.end():], b"\r\n" if boundary.group().startswith(b"\r") else b"\n"


def rewrite_headers(raw: bytes, replacements: dict[str, str | None], *, remove: set[str] | None = None) -> bytes:
    """Replace named top-level headers while keeping all MIME body bytes."""
    head, body, newline = split_mime(raw)
    parsed = BytesHeaderParser(policy=policy.default).parsebytes(head + newline * 2)
    if parsed.defects:
        raise ValueError("Captured MIME headers are malformed.")
    names = {name.casefold() for name in replacements} | {name.casefold() for name in remove or set()}
    groups = []
    for line in head.splitlines(keepends=True):
        if line.startswith((b" ", b"\t")):
            if not groups:
                raise ValueError("Captured MIME headers are malformed.")
            groups[-1] += line
        else:
            if b":" not in line:
                raise ValueError("Captured MIME headers are malformed.")
            groups.append(line)
    kept = [group.rstrip(b"\r\n") for group in groups
            if group.split(b":", 1)[0].decode("ascii", "strict").casefold() not in names]
    additions = EmailMessage(policy=policy.SMTP)
    for name, value in replacements.items():
        if value is not None:
            additions[name] = value
    appended = additions.as_bytes().split(b"\r\n\r\n", 1)[0].rstrip(b"\r\n")
    if appended:
        kept.append(appended.replace(b"\r\n", newline))
    return newline.join(kept) + newline * 2 + body
