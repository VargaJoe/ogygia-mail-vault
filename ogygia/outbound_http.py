"""Bounded in-memory outbound JSON ingress and private validation responses."""
import asyncio
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from starlette.responses import JSONResponse
from starlette._utils import get_route_path

MAX_BODY = 18 * 1024**2
READ_TIMEOUT = 30
MAX_BUFFERED_REQUESTS = 8


class OutboundHTTPMiddleware:
    def __init__(self, app):
        self.app = app
        self.buffering = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or "/outbound/" not in get_route_path(scope):
            return await self.app(scope, receive, send)
        async def reject(status, code, message):
            response = JSONResponse({"detail": {"code": code, "message": message}}, status_code=status,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
        # No await between checking and reserving: this counter belongs to the
        # ASGI event loop. Reject excess ingress without an unbounded waiter list.
        if self.buffering >= MAX_BUFFERED_REQUESTS:
            return await reject(503, "outbound_ingress_busy", "Outbound upload capacity is busy. Retry later.")
        self.buffering += 1
        try:
            return await self._buffered(scope, receive, send)
        finally:
            self.buffering -= 1

    async def _buffered(self, scope, receive, send):
        async def reject(status, code, message):
            response = JSONResponse({"detail": {"code": code, "message": message}}, status_code=status,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
        body = bytearray()
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > MAX_BODY:
                        return await reject(413, "outbound_body_limit", "Outbound request exceeds the upload limit.")
                    body.extend(chunk)
                    if not message.get("more_body"):
                        break
        except TimeoutError:
            return await reject(408, "outbound_read_timeout", "Outbound upload timed out. Retry later.")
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


async def private_validation(request, exc):
    if "/outbound/" not in get_route_path(request.scope):
        return await request_validation_exception_handler(request, exc)
    # Pydantic's default error includes the input, which may contain a password,
    # Bcc, or a large attachment. Never echo this data in validation errors.
    return JSONResponse({"detail": {"code": "invalid_outbound_request", "message": "Check outbound fields, sizes and the selected revision."}}, status_code=422,
                        headers={"Cache-Control": "no-store"})


def install(app):
    app.add_middleware(OutboundHTTPMiddleware)
    app.add_exception_handler(RequestValidationError, private_validation)
