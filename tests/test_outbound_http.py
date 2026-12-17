"""ASGI ingress limits reject slow/oversized/concurrent body work before routes."""
import asyncio
import unittest
from unittest.mock import patch

from ogygia.outbound_http import OutboundHTTPMiddleware


class OutboundIngressTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, messages, **limits):
        received, sent, calls = iter(messages), [], []

        async def receive():
            return next(received)

        async def route(scope, receive, send):
            calls.append(await receive())
            await send({"type": "http.response.start", "status": 200, "headers": []})

        app = OutboundHTTPMiddleware(route)
        with patch.multiple("ogygia.outbound_http", **limits):
            await app({"type": "http", "path": "/api/outbound/submissions"}, receive, self.sender(sent))
        return calls, sent

    @staticmethod
    def sender(items):
        async def send(message):
            items.append(message)
        return send

    async def test_fragmented_body_is_one_bounded_private_request(self):
        calls, sent = await self.exercise([{"type": "http.request", "body": b"{", "more_body": True},
            {"type": "http.request", "body": b"}", "more_body": False}], MAX_BODY=2)
        self.assertEqual(calls[0]["body"], b"{}")
        self.assertIn((b"cache-control", b"no-store"), sent[0]["headers"])

    async def test_oversized_body_rejected_before_route(self):
        calls, sent = await self.exercise([{"type": "http.request", "body": b"secret", "more_body": False}], MAX_BODY=3)
        self.assertEqual(calls, [])
        self.assertEqual(sent[0]["status"], 413)
        self.assertNotIn(b"secret", sent[1]["body"])

    async def test_slow_and_concurrent_ingress_release_capacity_health_bypasses(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls, first, second, health = [], [], [], []

        async def slow():
            started.set()
            await release.wait()
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def route(scope, receive, send):
            calls.append(scope["path"])
            await send({"type": "http.response.start", "status": 200, "headers": []})

        app = OutboundHTTPMiddleware(route)
        scope = {"type": "http", "path": "/agent/outbound/submissions"}
        with patch.multiple("ogygia.outbound_http", READ_TIMEOUT=.04, MAX_BUFFERED_REQUESTS=1):
            task = asyncio.create_task(app(scope, slow, self.sender(first)))
            await started.wait()
            await app(scope, slow, self.sender(second))
            await app({"type": "http", "path": "/health"}, slow, self.sender(health))
            await task
        self.assertEqual(second[0]["status"], 503)
        self.assertEqual(health[0]["status"], 200)
        self.assertEqual(first[0]["status"], 408)
        self.assertEqual(calls, ["/health"])
        self.assertEqual(app.buffering, 0)
