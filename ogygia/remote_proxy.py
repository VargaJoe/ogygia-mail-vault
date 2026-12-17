"""Desktop-only HTTP relay with an explicitly selected DNS resolver.

Browser and WebView fetch APIs cannot select a DNS server per request.  The
portable desktop app therefore relays remote-mode requests through its local
loopback FastAPI process when the user opts into a custom resolver.
"""

from __future__ import annotations

import http.client
import ipaddress
import secrets
import socket
import ssl
import struct
import time
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit


@dataclass
class ProxyTarget:
    server_url: str
    dns_server: str
    created_at: float


def validate_dns_server(value: str) -> str:
    """Return a canonical IP address; hostnames and ports are not accepted."""
    raw = value.strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError as exc:
        raise ValueError("Custom DNS server must be an IPv4 or IPv6 address.") from exc


def validate_server_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Remote server must be a valid HTTP or HTTPS URL.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Remote server URL cannot contain credentials, a query, or a fragment.")
    path = parsed.path.rstrip("/")
    if path.lower().endswith(("/api", "/agent")):
        path = path.rsplit("/", 1)[0]
    port = f":{parsed.port}" if parsed.port is not None else ""
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return f"{parsed.scheme}://{host}{port}{path}"


def _skip_dns_name(packet: bytes, offset: int) -> int:
    while True:
        if offset >= len(packet):
            raise OSError("Malformed DNS response.")
        length = packet[offset]
        if length == 0:
            return offset + 1
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(packet):
                raise OSError("Malformed DNS compression pointer.")
            return offset + 2
        offset += 1 + length


def _dns_query(hostname: str, dns_server: str, record_type: int) -> list[str]:
    transaction_id = secrets.randbelow(65536)
    labels = hostname.rstrip(".").split(".")
    question_name = b"".join(bytes([len(label.encode("idna"))]) + label.encode("idna") for label in labels) + b"\0"
    packet = struct.pack("!HHHHHH", transaction_id, 0x0100, 1, 0, 0, 0) + question_name + struct.pack("!HH", record_type, 1)
    dns_ip = ipaddress.ip_address(dns_server)
    family = socket.AF_INET6 if dns_ip.version == 6 else socket.AF_INET
    destination = (dns_server, 53, 0, 0) if family == socket.AF_INET6 else (dns_server, 53)
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(4)
        sock.sendto(packet, destination)
        response, _ = sock.recvfrom(4096)
    if len(response) < 12:
        raise OSError("Short DNS response.")
    response_id, flags, questions, answers, _, _ = struct.unpack("!HHHHHH", response[:12])
    if response_id != transaction_id or flags & 0x000F:
        raise OSError("The custom DNS server could not resolve the remote host.")
    offset = 12
    for _ in range(questions):
        offset = _skip_dns_name(response, offset) + 4
    addresses: list[str] = []
    for _ in range(answers):
        offset = _skip_dns_name(response, offset)
        if offset + 10 > len(response):
            raise OSError("Malformed DNS answer.")
        answer_type, answer_class, _, data_length = struct.unpack("!HHIH", response[offset:offset + 10])
        offset += 10
        data = response[offset:offset + data_length]
        offset += data_length
        if answer_class == 1 and answer_type == 1 and data_length == 4:
            addresses.append(socket.inet_ntop(socket.AF_INET, data))
        elif answer_class == 1 and answer_type == 28 and data_length == 16:
            addresses.append(socket.inet_ntop(socket.AF_INET6, data))
    return addresses


def resolve_with_dns(hostname: str, dns_server: str) -> list[str]:
    """Resolve A/AAAA records using only the selected DNS server."""
    try:
        return [str(ipaddress.ip_address(hostname))]
    except ValueError:
        pass
    addresses: list[str] = []
    errors: list[Exception] = []
    for record_type in (1, 28):
        try:
            addresses.extend(_dns_query(hostname, dns_server, record_type))
        except (OSError, TimeoutError) as exc:
            errors.append(exc)
    if not addresses:
        detail = str(errors[0]) if errors else "no address records returned"
        raise OSError(f"Custom DNS lookup failed for {hostname}: {detail}")
    return addresses


def relay_request(
    target: ProxyTarget,
    method: str,
    upstream_path: str,
    query: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float = 60,
    *,
    api_namespace: str = "api",
) -> tuple[int, dict[str, str], bytes]:
    """Perform one upstream request while preserving TLS SNI and Host."""
    if api_namespace not in {"api", "agent"}:
        raise ValueError("Remote relay namespace must be api or agent.")
    decoded_path = upstream_path
    for _ in range(8):
        decoded_path = unquote(decoded_path)
    if (decoded_path != unquote(decoded_path) or not decoded_path or decoded_path.startswith("/")
            or any(part in {".", ".."} for part in decoded_path.split("/"))
            or any(char in decoded_path for char in "\\?#")
            or any(ord(char) < 32 or ord(char) == 127 for char in decoded_path)):
        raise ValueError("Remote relay path must remain inside the selected API namespace.")
    parsed = urlsplit(target.server_url)
    hostname = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = resolve_with_dns(hostname, target.dns_server)
    last_error: Exception | None = None
    sock = None
    for address in addresses:
        candidate = None
        try:
            candidate = socket.create_connection((address, port), timeout=timeout)
            if parsed.scheme == "https":
                candidate = ssl.create_default_context().wrap_socket(
                    candidate,
                    server_hostname=hostname,
                )
            sock = candidate
            break
        except (OSError, ssl.SSLError) as exc:
            last_error = exc
            if candidate is not None:
                candidate.close()
    if sock is None:
        raise OSError(f"Could not connect to {hostname} through custom DNS: {last_error}")

    connection = http.client.HTTPConnection(hostname, port, timeout=timeout)
    connection.sock = sock
    base_path = parsed.path.rstrip("/")
    path = f"{base_path}/{api_namespace}/{upstream_path}"
    if query:
        path += f"?{query}"
    forwarded = {
        key: value for key, value in headers.items()
        if key.lower() not in {"host", "cookie", "origin", "referer", "connection", "content-length", "accept-encoding"}
    }
    default_port = 443 if parsed.scheme == "https" else 80
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    forwarded["Host"] = host_header if port == default_port else f"{host_header}:{port}"
    forwarded["Accept-Encoding"] = "identity"
    try:
        # Once request transmission begins, never retry on another resolved
        # address: the upstream may have committed a non-idempotent mutation
        # before its response failed.
        connection.request(method, path, body=body or None, headers=forwarded)
        response = connection.getresponse()
        response_body = response.read()
        excluded = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade", "content-length", "set-cookie", "access-control-allow-origin", "access-control-allow-credentials"}
        response_headers = {key: value for key, value in response.getheaders() if key.lower() not in excluded}
        return response.status, response_headers, response_body
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        raise OSError(f"Remote request failed after connecting to {hostname}: {exc}") from exc
    finally:
        connection.close()
