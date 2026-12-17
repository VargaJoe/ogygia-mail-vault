import unittest

from ogygia.archive_http import ArchiveHTTPMiddleware, CHUNK_BYTES, CONTROL_BYTES


class ArchiveIngressTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, path, chunks, method="PUT", root_path=""):
        sent, observed = [], []

        async def app(scope, receive, send):
            observed.append((await receive())["body"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        queue = [{"type": "http.request", "body": c, "more_body": i < len(chunks)-1}
                 for i, c in enumerate(chunks)]

        async def receive():
            return queue.pop(0)

        async def send(message):
            sent.append(message)

        middleware = ArchiveHTTPMiddleware(app)
        await middleware({"type": "http", "path": path, "root_path": root_path, "method": method}, receive, send)
        self.assertEqual(middleware.buffering, 0)
        return sent, observed

    async def test_chunked_ingress_never_dispatches_oversized_plaintext(self):
        for path in ("/agent/archive/imports/a/chunks", "/api/desktop/remote-proxy/id/agent/archive/imports/a/chunks"):
            with self.subTest(path=path):
                sent, observed = await self.request(path, [b"x" * CHUNK_BYTES, b"y"])
                self.assertEqual(sent[0]["status"], 413)
                self.assertEqual(observed, [])

    async def test_small_control_limit_and_root_path(self):
        sent, observed = await self.request("/mounted/agent/archive/imports", [b"x" * (CONTROL_BYTES + 1)], "POST", "/mounted")
        self.assertEqual(sent[0]["status"], 413)
        self.assertEqual(observed, [])

    async def test_valid_binary_chunk_unchanged_and_private(self):
        sent, observed = await self.request("/agent/archive/imports/a/chunks", [b"\x00\xff", b"\r\n"])
        self.assertEqual(observed, [b"\x00\xff\r\n"])
        self.assertIn((b"cache-control", b"no-store"), sent[0]["headers"])
