"""Privacy-preserving remote image fetches for rendered email messages."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit


MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
ALLOWED_IMAGE_TYPES = {
    "image/avif",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
}


class RemoteImageError(ValueError):
    """A remote image was unsafe, invalid, or could not be fetched."""


class TrackingImageError(RemoteImageError):
    """A remote image matched a conservative tracking-pixel heuristic."""


@dataclass(frozen=True)
class RemoteImage:
    content: bytes
    content_type: str


def _public_addresses(hostname: str, port: int) -> list[str]:
    """Resolve a host once and retain only globally routable addresses."""
    try:
        literal = ipaddress.ip_address(hostname)
        addresses = [str(literal)]
    except ValueError:
        try:
            answers = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise RemoteImageError("The image host could not be resolved.") from exc
        addresses = list(dict.fromkeys(answer[4][0] for answer in answers))

    public = []
    for address in addresses:
        try:
            if ipaddress.ip_address(address).is_global:
                public.append(address)
        except ValueError:
            continue
    if not public:
        raise RemoteImageError("Private or non-public image hosts are blocked.")
    return public


def _validated_target(url: str) -> tuple[str, str, int, str]:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RemoteImageError("Remote images must use an HTTP or HTTPS URL.")
    if parsed.username or parsed.password:
        raise RemoteImageError("Credentials are not allowed in remote image URLs.")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise RemoteImageError("The remote image URL has an invalid port.") from exc
    path = parsed.path or "/"
    if parsed.query:
        path += f"?{parsed.query}"
    return parsed.scheme, parsed.hostname, port, path


def _connect(hostname: str, port: int, scheme: str, timeout: float) -> socket.socket:
    last_error: Exception | None = None
    for address in _public_addresses(hostname, port):
        candidate = None
        try:
            candidate = socket.create_connection((address, port), timeout=timeout)
            if scheme == "https":
                candidate = ssl.create_default_context().wrap_socket(
                    candidate,
                    server_hostname=hostname,
                )
            return candidate
        except (OSError, ssl.SSLError) as exc:
            last_error = exc
            if candidate is not None:
                candidate.close()
    raise RemoteImageError("The remote image host could not be reached.") from last_error


def _sniff_image_type(content: bytes) -> str | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if len(content) >= 12 and content[4:8] == b"ftyp" and content[8:12] in {
        b"avif", b"avis"
    }:
        return "image/avif"
    return None


def _raster_dimensions(content: bytes, content_type: str) -> tuple[int, int] | None:
    if content_type == "image/png" and len(content) >= 24:
        return int.from_bytes(content[16:20], "big"), int.from_bytes(content[20:24], "big")
    if content_type == "image/gif" and len(content) >= 10:
        return int.from_bytes(content[6:8], "little"), int.from_bytes(content[8:10], "little")
    if content_type != "image/jpeg":
        return None

    offset = 2
    while offset + 9 < len(content):
        if content[offset] != 0xFF:
            offset += 1
            continue
        marker = content[offset + 1]
        offset += 2
        if marker in {0xD8, 0xD9}:
            continue
        if offset + 2 > len(content):
            return None
        segment_length = int.from_bytes(content[offset:offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(content):
            return None
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            if segment_length >= 7:
                height = int.from_bytes(content[offset + 3:offset + 5], "big")
                width = int.from_bytes(content[offset + 5:offset + 7], "big")
                return width, height
            return None
        offset += segment_length
    return None


def _is_tiny_tracking_pixel(content: bytes, content_type: str) -> bool:
    dimensions = _raster_dimensions(content, content_type)
    return bool(dimensions and dimensions[0] <= 2 and dimensions[1] <= 2)


def validate_raster_image(content: bytes, *, block_tiny: bool = False) -> RemoteImage:
    """Return a sniffed safe raster image or reject unsupported active formats."""
    content_type = _sniff_image_type(content)
    if content_type is None:
        raise RemoteImageError("The resource is not a supported raster image.")
    if block_tiny and _is_tiny_tracking_pixel(content, content_type):
        raise TrackingImageError("A tiny tracking pixel was blocked.")
    return RemoteImage(content=content, content_type=content_type)


def fetch_remote_image(
    url: str,
    *,
    timeout: float = 10,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> RemoteImage:
    """Fetch one raster image without cookies, referrers, or private-network access."""
    current_url = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        scheme, hostname, port, path = _validated_target(current_url)
        sock = _connect(hostname, port, scheme, timeout)
        connection = http.client.HTTPConnection(hostname, port, timeout=timeout)
        connection.sock = sock
        default_port = 443 if scheme == "https" else 80
        host_header = f"[{hostname}]" if ":" in hostname else hostname
        if port != default_port:
            host_header = f"{host_header}:{port}"
        try:
            connection.request(
                "GET",
                path,
                headers={
                    "Host": host_header,
                    "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif",
                    "Accept-Encoding": "identity",
                    "User-Agent": "Ogygia-Remote-Image/1.0",
                },
            )
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location:
                    raise RemoteImageError("The image redirect has no destination.")
                if redirect_count >= MAX_REDIRECTS:
                    raise RemoteImageError("The image redirected too many times.")
                current_url = urljoin(current_url, location)
                continue
            if response.status < 200 or response.status >= 300:
                raise RemoteImageError(f"The image server returned HTTP {response.status}.")

            declared_length = response.getheader("Content-Length")
            if declared_length:
                try:
                    if int(declared_length) > max_bytes:
                        raise RemoteImageError("The remote image is larger than 5 MB.")
                except ValueError:
                    pass
            content = response.read(max_bytes + 1)
            if len(content) > max_bytes:
                raise RemoteImageError("The remote image is larger than 5 MB.")
            content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].lower()
            if content_type not in ALLOWED_IMAGE_TYPES:
                raise RemoteImageError("The remote resource is not a supported raster image.")
            return validate_raster_image(content, block_tiny=True)
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            raise RemoteImageError("The remote image request failed.") from exc
        finally:
            connection.close()
    raise RemoteImageError("The image redirected too many times.")
