"""Bounded, memory-only archive ingress, including the desktop DNS relay.

No multipart parser or temporary upload file ever sees plaintext archives.
The same bound covers requests with missing or misleading Content-Length.
"""
import asyncio

from starlette._utils import get_route_path
from starlette.responses import JSONResponse

CHUNK_BYTES = 1024**2
CONTROL_BYTES = 64 * 1024
MAX_BUFFERED_REQUESTS = 8
READ_TIMEOUT = 30


class ArchiveHTTPMiddleware:
    def __init__(self, app):
        self.app = app
        self.buffering = 0

    async def __call__(self, scope, receive, send):
        path = get_route_path(scope) if scope["type"] == "http" else ""
        if "/archive/" not in path:
            return await self.app(scope, receive, send)

        async def reject(status, code):
            response = JSONResponse({"detail": {"code": code,
                "message": "Archive request exceeds capacity or timed out. Retry with a bounded chunk."}},
                status_code=status, headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)

        if self.buffering >= MAX_BUFFERED_REQUESTS:
            return await reject(503, "archive_ingress_busy")
        self.buffering += 1
        try:
            limit = CHUNK_BYTES if path.endswith("/chunks") and scope["method"] == "PUT" else CONTROL_BYTES
            body = bytearray()
            try:
                async with asyncio.timeout(READ_TIMEOUT):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if len(body) + len(chunk) > limit:
                            return await reject(413, "archive_body_limit")
                        body.extend(chunk)
                        if not message.get("more_body"):
                            break
            except TimeoutError:
                return await reject(408, "archive_read_timeout")

            delivered = False

            async def bounded_receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            async def private_send(message):
                if message["type"] == "http.response.start":
                    headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                    message = dict(message, headers=headers + [(b"cache-control", b"no-store")])
                await send(message)

            await self.app(scope, bounded_receive, private_send)
        finally:
            self.buffering -= 1


def install(app):
    app.add_middleware(ArchiveHTTPMiddleware)
