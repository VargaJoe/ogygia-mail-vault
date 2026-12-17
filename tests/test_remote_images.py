from __future__ import annotations

import asyncio
import sqlite3
import socket
import threading
import tempfile
import unittest
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi import Response

from ogygia import server
from ogygia.remote_images import (
    RemoteImage,
    RemoteImageError,
    TrackingImageError,
    _public_addresses,
    fetch_remote_image,
)
from ogygia.storage import OgygiaStorage
from ogygia.sync import SyncEngine


def _png(width: int, height: int) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
    )


class RemoteImageFetchTests(unittest.TestCase):
    def _serve(self, body: bytes, content_type: str = "image/png"):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        upstream = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        return upstream, thread

    def test_fetches_raster_through_pinned_resolved_address(self) -> None:
        upstream, thread = self._serve(_png(320, 200))
        try:
            with patch("ogygia.remote_images._public_addresses", return_value=["127.0.0.1"]):
                image = fetch_remote_image(
                    f"http://images.example.test:{upstream.server_port}/newsletter.png"
                )
        finally:
            upstream.shutdown()
            thread.join(timeout=2)
            upstream.server_close()

        self.assertEqual(image.content_type, "image/png")
        self.assertEqual(image.content, _png(320, 200))

    def test_blocks_tiny_tracking_pixel_after_download(self) -> None:
        upstream, thread = self._serve(_png(1, 1))
        try:
            with (
                patch("ogygia.remote_images._public_addresses", return_value=["127.0.0.1"]),
                self.assertRaisesRegex(TrackingImageError, "tracking pixel"),
            ):
                fetch_remote_image(f"http://pixel.example.test:{upstream.server_port}/open.png")
        finally:
            upstream.shutdown()
            thread.join(timeout=2)
            upstream.server_close()

    def test_rejects_private_and_loopback_destinations(self) -> None:
        answer = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))
        with (
            patch("ogygia.remote_images.socket.getaddrinfo", return_value=[answer]),
            self.assertRaisesRegex(RemoteImageError, "non-public"),
        ):
            _public_addresses("internal.example.test", 80)

    def test_rejects_mislabeled_non_image_content(self) -> None:
        upstream, thread = self._serve(b"<html>not an image</html>")
        try:
            with (
                patch("ogygia.remote_images._public_addresses", return_value=["127.0.0.1"]),
                self.assertRaisesRegex(RemoteImageError, "not a supported raster image"),
            ):
                fetch_remote_image(f"http://images.example.test:{upstream.server_port}/fake.png")
        finally:
            upstream.shutdown()
            thread.join(timeout=2)
            upstream.server_close()


class RemoteImageApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token = server._current_session_id.set("image-session")
        fake_vault = type(
            "FakeVault",
            (),
            {
                "is_open": True,
                "vault_path": "image-test.cbox",
                "get_attachment": lambda _self, attachment_id: {
                    "id": attachment_id,
                    "content_type": "image/png",
                },
                "get_attachment_data": lambda _self, _attachment_id: _png(80, 60),
            },
        )()
        server._vault_sessions["image-session"] = fake_vault

    def tearDown(self) -> None:
        server._vault_sessions.pop("image-session", None)
        server._current_session_id.reset(self.token)

    def test_endpoint_returns_no_store_raster_response(self) -> None:
        image = RemoteImage(content=_png(100, 80), content_type="image/png")
        with patch("ogygia.remote_images.fetch_remote_image", return_value=image):
            response = asyncio.run(
                server.load_remote_image(
                    server.RemoteImageRequest(url="https://images.example.test/news.png")
                )
            )

        self.assertIsInstance(response, Response)
        self.assertEqual(response.body, image.content)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")

    def test_inline_endpoint_sniffs_and_returns_stored_raster(self) -> None:
        response = server.get_inline_image(7)

        self.assertEqual(response.body, _png(80, 60))
        self.assertEqual(response.media_type, "image/png")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")


class InlineImageStorageTests(unittest.TestCase):
    def test_v13_migration_adds_content_id_and_is_idempotent(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE TABLE attachments (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE vault_meta (key TEXT PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO vault_meta VALUES ('schema_version', '13')")
        try:
            OgygiaStorage._migrate_v13_to_v14(None, connection)
            OgygiaStorage._migrate_v13_to_v14(None, connection)
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(attachments)")
            }
            version = connection.execute(
                "SELECT value FROM vault_meta WHERE key = 'schema_version'"
            ).fetchone()[0]
        finally:
            connection.close()

        self.assertIn("content_id", columns)
        self.assertEqual(version, "14")

    def test_parser_retains_filename_less_inline_content_id(self) -> None:
        message = EmailMessage()
        message["Subject"] = "CID fixture"
        message["From"] = "fixture@example.test"
        message["To"] = "reader@example.test"
        message["Message-ID"] = "<cid-fixture@example.test>"
        message.set_content("Inline image fixture")
        message.add_alternative('<img src="cid:inline_image_1">', subtype="html")
        html_part = message.get_payload()[1]
        html_part.add_related(
            _png(120, 90),
            maintype="image",
            subtype="png",
            cid="<inline_image_1>",
            disposition="inline",
        )

        parsed = SyncEngine._parse_message(message.as_bytes(), "42", "INBOX", 1)

        self.assertEqual(len(parsed["attachments"]), 1)
        attachment = parsed["attachments"][0]
        self.assertEqual(attachment["content_id"], "inline_image_1")
        self.assertEqual(attachment["filename"], "inline_image_1")
        self.assertEqual(attachment["content_type"], "image/png")

    def test_new_vault_persists_attachment_content_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            vault = OgygiaStorage(Path(temporary_dir) / "cid.cbox")
            vault.open("integration-password")
            try:
                email_id = vault.store_email(
                    {
                        "account_id": 0,
                        "uid": "cid-1",
                        "folder": "INBOX",
                        "received_date": "2026-09-01T16:31:00",
                    }
                )
                vault.store_attachment(
                    email_id,
                    {
                        "filename": "inline.png",
                        "content_type": "image/png",
                        "content_id": "inline_image_1",
                        "size": len(_png(120, 90)),
                        "data": _png(120, 90),
                    },
                )
                attachments = vault.get_attachments(email_id)
            finally:
                vault.stop_search_index()
                vault.close()

        self.assertEqual(attachments[0]["content_id"], "inline_image_1")


if __name__ == "__main__":
    unittest.main()
