"""Real encrypted archive roundtrips, request authorization and restart jobs."""
from __future__ import annotations

import hashlib
import io
import json
import stat
import tempfile
import threading
import time
import tracemalloc
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ogygia.archive_transfer import CHUNK_BYTES, MAX_MESSAGE_BYTES, advance_pending, install_routes
from ogygia.local_read import ExportTooLarge, mbox_record
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from ogygia.workspace_api import WorkspaceContext


def mime(number=0, *, reconstructed=False):
    msg = EmailMessage(policy=policy.SMTP)
    msg["Subject"] = f"Árvíztűrő {number}"
    msg["From"] = "sender@example.test"
    msg["To"] = "visible@example.test"
    msg["Bcc"] = "hidden@example.test"
    msg["Message-ID"] = "<same-message-id@example.test>"
    msg["In-Reply-To"] = "<parent@example.test>"
    msg["References"] = "<root@example.test> <parent@example.test>"
    if reconstructed:
        msg["X-Ogygia-MIME-Provenance"] = "reconstructed"
    msg.set_content(f"Private archive sentinel text {number}\nFrom body line\n>From quoted line\n")
    msg.add_alternative('<p>Unicode ő <img src="cid:inline"></p>', subtype="html")
    msg.get_payload()[-1].add_related(b"\x89PNG\x00\xff" + bytes(range(256)), maintype="image", subtype="png", cid="<inline>", filename="../inline.png")
    msg.add_attachment(bytes(range(256)) * 4, maintype="application", subtype="octet-stream", filename="../../payload.bin")
    return msg.as_bytes()


def eml_zip(messages, *, extra=None, manifest=None):
    content = io.BytesIO()
    rows = []
    with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, (raw, provenance) in enumerate(messages, 1):
            name = f"{index:05d}_message.eml"
            archive.writestr(name, raw)
            rows.append({"id": index, "provenance": provenance})
        if extra:
            archive.writestr(*extra)
        archive.writestr("ogygia-export.json", json.dumps({"messages": rows if manifest is None else manifest}))
    return content.getvalue()


@unittest.skipUnless(_HAS_SQLCIPHER, "Requires real SQLCipher")
class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "fixture.cbox"
        self.vault = OgygiaStorage(self.path)
        self.vault.open("disposable-archive-password")
        self.vault.stop_search_index()
        self.a = self.vault.add_account({"name": "A", "imap_host": "imap.example.test", "imap_user": "a"})
        self.b = self.vault.add_account({"name": "B", "imap_host": "imap.example.test", "imap_user": "b"})
        self.owner = {"type": "owner", "id": "owner-one"}
        self.kw = {"initiator": self.owner, "account_ids": {self.a, self.b}}
        self.allowed = {self.a}
        self.grants = {"import"}
        self.principal = {"type": "api_key", "id": "scoped-importer", "fingerprint": "fixture-fingerprint"}
        self.app = FastAPI()

        from ogygia.key_admin import validate_principal as real_validate_principal

        def fixture_validation(vault, initiator):
            if initiator.get("type") == "api_key":
                return {"permissions": set(self.grants), "account_ids": set(self.allowed), "sender_ids": None, "fingerprint": initiator.get("fingerprint")}
            return real_validate_principal(vault, initiator)

        self.validation_patch = patch("ogygia.archive_transfer.validate_principal", side_effect=fixture_validation)
        self.validation_patch.start()
        self.addCleanup(self.validation_patch.stop)

        def context(request, permission):
            if request.url.path.startswith("/agent"):
                if permission not in self.grants:
                    raise HTTPException(403, "Required permission missing")
                return WorkspaceContext(self.vault, self.allowed, self.principal, self.grants)
            return WorkspaceContext(self.vault, None, self.owner, {"read", "import"})

        install_routes(self.app, context)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.vault.stop_search_index()
        self.vault.close()
        self.tmp.cleanup()

    def upload(self, raw, format="eml", account=None, **kwargs):
        job = self.vault.create_archive_import(format=format, filename="fixture." + format, bytes=len(raw), account_id=account or self.a, **self.kw, **kwargs)
        for offset in range(0, len(raw), CHUNK_BYTES):
            job = self.vault.upload_archive_chunk(job["id"], offset, raw[offset:offset + CHUNK_BYTES], **self.kw)
        return job

    def preview(self, raw, format="eml", **kwargs):
        job = self.upload(raw, format, **kwargs)
        job = self.vault.preview_archive_import(job["id"], **self.kw)
        while job["status"] == "previewing":
            job = self.vault.advance_archive_import(job["id"], **self.kw)
        return job

    def commit(self, job):
        job = self.vault.commit_archive_import(job["id"], **self.kw)
        while job["status"] == "importing":
            job = self.vault.advance_archive_import(job["id"], **self.kw)
        return job

    def test_service_batches_survive_handle_restart_without_committing_preview(self):
        raw = eml_zip([(mime(n), "original") for n in range(3)])
        job = self.upload(raw, "eml-zip")
        self.vault.preview_archive_import(job["id"], **self.kw)
        self.vault.close()
        self.vault = OgygiaStorage(self.path)
        self.vault.open("disposable-archive-password")
        self.vault.stop_search_index()
        self.assertEqual(1, advance_pending(self.vault, batch_size=1))
        self.assertEqual(1, self.vault.get_archive_job(job["id"], **self.kw)["processed"])
        for _ in range(4):
            advance_pending(self.vault, batch_size=1)
        self.assertEqual("ready", self.vault.get_archive_job(job["id"], **self.kw)["status"])
        self.assertEqual(0, self.vault.email_count(folder="Imported"))
        self.assertEqual(0, advance_pending(self.vault))
        self.vault.commit_archive_import(job["id"], **self.kw)
        advance_pending(self.vault, batch_size=1)
        self.assertEqual(1, self.vault.email_count(folder="Imported"))
        self.vault.control_archive_job(job["id"], "cancel", **self.kw)
        self.assertEqual(0, advance_pending(self.vault))
        self.assertEqual(1, self.vault.email_count(folder="Imported"))
        self.vault.control_archive_job(job["id"], "retry", **self.kw)
        for _ in range(3):
            advance_pending(self.vault, batch_size=1)
        self.assertEqual("completed", self.vault.get_archive_job(job["id"], **self.kw)["status"])
        exported = self.vault.create_archive_export(initiator=self.owner)
        for _ in range(3):
            advance_pending(self.vault, batch_size=1)
        export = self.vault.get_archive_job(exported["id"], initiator=self.owner)
        self.assertEqual("completed", export["status"])
        self.assertEqual([1, 1, 1], [part["messages"] for part in export["parts"]])

    def test_service_revalidates_real_key_revocation_and_live_scope(self):
        self.validation_patch.stop()
        identity, _ = self.vault.add_api_key({"name": "Service fixture", "permissions": "import", "account_ids": str(self.a)})
        initiator = {"type": "api_key", "id": f"key_{identity}"}
        kw = {"initiator": initiator, "account_ids": {self.a}}
        raw = mime()
        job = self.vault.create_archive_import(format="eml", filename="service.eml", bytes=len(raw), account_id=self.a, **kw)
        self.vault.upload_archive_chunk(job["id"], 0, raw, **kw)
        self.vault.preview_archive_import(job["id"], **kw)
        advance_pending(self.vault)
        self.vault.commit_archive_import(job["id"], **kw)
        ring = self.vault._keyring
        data = ring.load()
        slot = next(slot for slot in data["key_slots"] if slot["id"] == identity)
        slot["account_ids"] = str(self.b)
        ring.save(data)
        self.assertEqual(0, advance_pending(self.vault))
        self.assertEqual(0, self.vault.email_count())
        slot["account_ids"] = str(self.a)
        slot["permissions"] = "read"
        ring.save(data)
        self.assertEqual(0, advance_pending(self.vault))
        slot["permissions"] = "import"
        slot["revoked"] = True
        ring.save(data)
        self.assertEqual(0, advance_pending(self.vault))
        self.assertEqual(0, self.vault.email_count())
        self.assertEqual("importing", self.vault._get_conn().execute("SELECT state FROM archive_jobs WHERE id=?", (job["id"],)).fetchone()[0])

    def test_eml_preview_no_mail_then_raw_attachment_and_provenance_roundtrip(self):
        raw = mime()
        job = self.preview(raw)
        self.assertEqual("ready", job["status"])
        self.assertEqual(0, self.vault._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0])
        job = self.commit(job)
        self.assertEqual(1, job["imported"])
        eid = self.vault._get_conn().execute("SELECT id FROM emails").fetchone()[0]
        self.assertEqual((raw, "original"), self.vault.message_eml(eid))
        stored = self.vault.get_email(eid)
        self.assertTrue(stored["uid"].startswith("archive:original:"))
        self.assertIn("Bcc: hidden@example.test", stored["raw_headers"])
        self.assertEqual("<parent@example.test>", stored["in_reply_to"])
        attachments = self.vault.get_attachments_scoped(eid, include_data=True)
        self.assertEqual(["inline.png", "payload.bin"], [a["filename"] for a in attachments])
        self.assertEqual(bytes(range(256)) * 4, bytes(attachments[-1]["data"]))
        self.assertEqual("inline", attachments[0]["content_id"])
        self.assertIsNone(self.vault._get_conn().execute("SELECT imap_name FROM folders WHERE account_id=? AND name='Imported'", (self.a,)).fetchone()[0])
        exported = self.vault.create_read_export(initiator=self.owner, message_ids=[eid], format="eml")
        content = self.vault.get_read_export(exported["id"], initiator=self.owner, include_content=True)["content"]
        imported = self.commit(self.preview(content, "eml-zip", account=self.b))
        other = self.vault._get_conn().execute("SELECT id FROM emails WHERE account_id=?", (self.b,)).fetchone()[0]
        self.assertEqual((raw, "original"), self.vault.message_eml(other))
        self.assertEqual(1, imported["imported"])

    def test_dedup_content_not_message_id_and_separate_accounts(self):
        first, second = mime(1), mime(2)
        job = self.commit(self.preview(eml_zip([(first, "original"), (first, "original"), (second, "original")]), "eml-zip"))
        self.assertEqual((2, 1, 2), (job["new"], job["duplicates"], job["imported"]))
        again = self.commit(self.preview(first))
        self.assertEqual((1, 0), (again["duplicates"], again["imported"]))
        other = self.commit(self.preview(first, account=self.b))
        self.assertEqual(1, other["imported"])
        self.assertEqual(3, self.vault._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0])

    def test_two_previewed_jobs_recheck_dedup_at_commit_and_preserve_local_metadata(self):
        raw = mime()
        package = eml_zip([(raw, "original")], manifest=[{"id": 999999, "provenance": "original", "labels": ["Research", "ő"], "is_read": True, "is_flagged": True}])
        first = self.preview(package, "eml-zip")
        second = self.preview(package, "eml-zip")
        self.assertEqual((1, 1), (first["new"], second["new"]))
        self.commit(first)
        second = self.commit(second)
        self.assertEqual((0, 1), (second["imported"], second["commit_duplicates"]))
        eid = self.vault._get_conn().execute("SELECT id FROM emails").fetchone()[0]
        message = self.vault.get_email(eid)
        self.assertEqual(("Research,ő", 1, 1), (message["labels"], message["is_read"], message["is_flagged"]))
        export = self.vault.create_read_export(initiator=self.owner, message_ids=[eid], format="eml")
        content = self.vault.get_read_export(export["id"], initiator=self.owner, include_content=True)["content"]
        self.commit(self.preview(content, "eml-zip", account=self.b))
        other = self.vault._get_conn().execute("SELECT id FROM emails WHERE account_id=?", (self.b,)).fetchone()[0]
        restored = self.vault.get_email(other)
        self.assertEqual(("Research,ő", 1, 1), (restored["labels"], restored["is_read"], restored["is_flagged"]))

    def test_legacy_zip_reconstructed_hint_without_mime_marker_remains_reconstructed(self):
        raw = mime()
        job = self.commit(self.preview(eml_zip([(raw, "reconstructed")]), "eml-zip"))
        self.assertEqual(1, job["reconstructed"])
        eid = self.vault._get_conn().execute("SELECT id FROM emails").fetchone()[0]
        self.assertEqual((raw, "reconstructed"), self.vault.message_eml(eid))

    def test_legacy_reconstructed_semantics_survive_standalone_eml_and_mbox(self):
        from ogygia.local_read import install_routes as install_read_routes

        raw = mime()
        self.commit(self.preview(eml_zip([(raw, "reconstructed")]), "eml-zip"))
        eid = self.vault._get_conn().execute("SELECT id FROM emails").fetchone()[0]
        zipped = self.vault.create_read_export(initiator=self.owner, message_ids=[eid], format="eml")
        zipped = self.vault.get_read_export(zipped["id"], initiator=self.owner, include_content=True)
        with zipfile.ZipFile(io.BytesIO(zipped["content"])) as archive:
            filename = next(name for name in archive.namelist() if name.endswith(".eml"))
            self.assertEqual(raw, archive.read(filename))
            self.assertEqual("reconstructed", json.loads(archive.read("ogygia-export.json"))["messages"][0]["provenance"])
        exported = self.vault.create_read_export(initiator=self.owner, message_ids=[eid], format="mbox")
        mbox = self.vault.get_read_export(exported["id"], initiator=self.owner, include_content=True)["content"]
        self.assertIn(b"X-Ogygia-MIME-Provenance: reconstructed\n", mbox)
        imported = self.commit(self.preview(mbox, "mbox", account=self.b))
        self.assertEqual((1, 1), (imported["imported"], imported["reconstructed"]))
        install_read_routes(self.app, lambda request, permission: WorkspaceContext(self.vault, None, self.owner, {"read"}))
        standalone = self.client.get(f"/api/messages/{eid}/raw/download")
        self.assertEqual(200, standalone.status_code)
        self.assertEqual("reconstructed", standalone.headers["X-Ogygia-MIME-Provenance"])
        self.assertTrue(standalone.content.endswith(raw))
        imported = self.commit(self.preview(standalone.content, account=self.b))
        self.assertEqual((1, 1), (imported["imported"], imported["reconstructed"]))

    def test_reconstructed_manifest_never_promoted_after_reexport(self):
        raw = mime(reconstructed=True)
        job = self.commit(self.preview(eml_zip([(raw, "reconstructed")]), "eml-zip"))
        self.assertEqual(1, job["reconstructed"])
        eid = self.vault._get_conn().execute("SELECT id FROM emails").fetchone()[0]
        self.assertEqual((raw, "reconstructed"), self.vault.message_eml(eid))
        result = self.client.get(f"/api/messages/{eid}/raw")
        # Archive-only fixture installs no unrelated raw message routes.
        self.assertEqual(404, result.status_code)
        exp = self.vault.create_archive_export(**self.kw)
        exp = self.vault.advance_archive_export(exp["id"], **self.kw)
        part = self.vault.get_archive_export_part(exp["id"], 0, **self.kw)
        with zipfile.ZipFile(io.BytesIO(part["content"])) as archive:
            manifest = json.loads(archive.read("ogygia-export.json"))
            self.assertEqual("reconstructed", manifest["messages"][0]["provenance"])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), manifest["messages"][0]["sha256"])

    def test_mboxrd_normalization_preserves_from_lines_and_attachments(self):
        raw = mime()
        job = self.commit(self.preview(mbox_record(raw), "mbox"))
        self.assertEqual("completed", job["status"])
        stored, provenance = self.vault.message_eml(self.vault._get_conn().execute("SELECT id FROM emails").fetchone()[0])
        self.assertEqual(raw.replace(b"\r\n", b"\n"), stored)
        parsed = BytesParser(policy=policy.default).parsebytes(stored)
        self.assertIn("\nFrom body line\n>From quoted line\n", parsed.get_body(preferencelist=("plain",)).get_content())
        self.assertEqual(bytes(range(256)) * 4, list(parsed.iter_attachments())[-1].get_payload(decode=True))
        self.assertEqual("original", provenance)

    def test_chunk_checkpoint_hash_mismatch_incomplete_and_restart(self):
        raw = mime()
        job = self.vault.create_archive_import(format="eml", filename="x.eml", bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(), account_id=self.a, **self.kw)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.vault.preview_archive_import(job["id"], **self.kw)
        half = len(raw) // 2
        self.vault.upload_archive_chunk(job["id"], 0, raw[:half], **self.kw)
        with self.assertRaisesRegex(ValueError, "differs"):
            self.vault.upload_archive_chunk(job["id"], 0, b"x" * half, **self.kw)
        self.vault.close()
        self.vault.open("disposable-archive-password")
        self.vault.stop_search_index()
        self.assertEqual(half, self.vault.get_archive_job(job["id"], **self.kw)["uploaded_bytes"])
        self.vault.upload_archive_chunk(job["id"], 0, raw[:half], **self.kw)
        self.vault.upload_archive_chunk(job["id"], half, raw[half:], **self.kw)
        self.vault.preview_archive_import(job["id"], **self.kw)
        job = self.vault.advance_archive_import(job["id"], **self.kw)
        self.assertEqual("ready", job["status"])

    def test_owner_restart_new_unlock_recovers_job_while_agent_identity_remains_isolated(self):
        raw = mime()
        job = self.vault.create_archive_import(format="eml", filename="x.eml", bytes=len(raw), account_id=self.a, **self.kw)
        half = len(raw) // 2
        self.vault.upload_archive_chunk(job["id"], 0, raw[:half], **self.kw)
        self.vault.close()
        self.vault.open("disposable-archive-password")
        self.vault.stop_search_index()
        other_unlock = {"initiator": {"type": "owner", "id": "new-browser-owner-unlock"}, "account_ids": {self.a, self.b}}
        self.assertEqual(half, self.vault.get_archive_job(job["id"], **other_unlock)["uploaded_bytes"])
        self.assertIn(job["id"], [j["id"] for j in self.vault.list_archive_jobs(**other_unlock)["jobs"]])
        with self.assertRaises(KeyError):
            self.vault.get_archive_job(job["id"], initiator={"type": "api_key", "id": "different-agent"})
        self.vault.upload_archive_chunk(job["id"], half, raw[half:], **other_unlock)
        self.vault.preview_archive_import(job["id"], **other_unlock)
        resumed = self.vault.advance_archive_import(job["id"], **other_unlock)
        self.assertEqual("ready", resumed["status"])
        self.vault.commit_archive_import(job["id"], **other_unlock)
        self.assertEqual(1, self.vault.advance_archive_import(job["id"], **other_unlock)["imported"])

    def test_real_key_rotation_between_initial_context_and_batch_gate_denies_commit(self):
        self.validation_patch.stop()  # Real server/keyring validation, no fake slots.
        from ogygia import server
        from ogygia.key_admin import revoke_managed
        from ogygia.vault_requests import VaultRequestRoute

        authenticated, rotated = threading.Event(), threading.Event()
        pause = {"armed": False}
        context_calls = []

        def context(request, permission):
            context_calls.append(request.url.path)
            ctx = server._workspace_context(request, permission)
            if pause["armed"]:
                pause["armed"] = False
                authenticated.set()
                if not rotated.wait(10):
                    raise AssertionError("Key rotation test did not release the initial authorization")
            return ctx

        app = FastAPI()
        app.router.route_class = VaultRequestRoute
        install_routes(app, context)
        client = TestClient(app)
        key_id, secret = self.vault.add_api_key({"name": "Archive race fixture", "permissions": "import", "account_ids": str(self.a)})
        headers = {"Authorization": "Bearer " + secret}
        raw = mime()
        try:
            with patch.object(server, "_VAULT_DIR", self.path.parent):
                response = client.post("/agent/archive/imports", json={"format": "eml", "filename": "x.eml", "bytes": len(raw), "account_id": self.a}, headers=headers)
                self.assertEqual(200, response.status_code, response.text)
                job_id = response.json()["id"]
                self.assertEqual(200, client.put(f"/agent/archive/imports/{job_id}/chunks?offset=0", content=raw, headers={**headers, "Content-Type": "application/octet-stream"}).status_code)
                self.assertEqual(200, client.post(f"/agent/archive/imports/{job_id}/preview", headers=headers).status_code)
                self.assertEqual("ready", client.post(f"/agent/archive/imports/{job_id}/advance", json={}, headers=headers).json()["status"])
                pause["armed"] = True
                calls_before_commit = len(context_calls)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(client.post, f"/agent/archive/imports/{job_id}/commit", headers=headers)
                    try:
                        self.assertTrue(authenticated.wait(10), "Commit did not reach initial authentication")
                        revoke_managed(WorkspaceContext(self.vault, None, self.owner, {"manage_keys"}), key_id, rotate=True)
                    finally:
                        rotated.set()
                    denied = pending.result(timeout=10)
                self.assertEqual(401, denied.status_code, denied.text)
                self.assertEqual(1, len(context_calls) - calls_before_commit, "Full server context must not be reacquired under the keyring gate")
                conn = self.vault._get_conn()
                self.assertEqual("ready", conn.execute("SELECT state FROM archive_jobs WHERE id=?", (job_id,)).fetchone()[0])
                self.assertEqual(0, conn.execute("SELECT count(*) FROM emails").fetchone()[0])
        finally:
            rotated.set()
            for cached_vault, _, _ in list(server._agent_vault_cache.values()):
                cached_vault.close()
            server._agent_vault_cache.clear()

    def test_real_concurrent_requests_preserve_agent_then_keyring_lock_order(self):
        self.validation_patch.stop()  # Exercise actual server authentication.
        from ogygia import server
        from ogygia.vault_requests import VaultRequestRoute
        from ogygia.vault_runtime import vault_runtime

        held, edges = threading.local(), []
        original_gate = vault_runtime.gate
        parallel = threading.Event()
        starts = threading.Barrier(2)

        @contextmanager
        def observed_gate(name):
            kind = name.split(":", 1)[0]
            stack = getattr(held, "stack", [])
            if kind == "agent" and "keyring" in stack:
                raise AssertionError("Agent authentication attempted while the keyring gate was owned")
            if parallel.is_set() and kind == "agent" and not stack:
                starts.wait(timeout=10)
            if stack:
                edges.append((stack[-1], kind))
            with original_gate(name):
                held.stack = [*stack, kind]
                try:
                    yield
                finally:
                    held.stack = stack

        app = FastAPI()
        app.router.route_class = VaultRequestRoute
        install_routes(app, server._workspace_context)
        client = TestClient(app)
        _, secret = self.vault.add_api_key({"name": "Archive ordering fixture", "permissions": "import", "account_ids": str(self.a)})
        headers = {"Authorization": "Bearer " + secret}
        raw = mime()
        try:
            with patch.object(server, "_VAULT_DIR", self.path.parent), patch.object(vault_runtime, "gate", side_effect=observed_gate):
                response = client.post("/agent/archive/imports", json={"format": "eml", "filename": "x.eml", "bytes": len(raw), "account_id": self.a}, headers=headers)
                self.assertEqual(200, response.status_code, response.text)
                job_id = response.json()["id"]
                self.assertEqual(200, client.put(f"/agent/archive/imports/{job_id}/chunks?offset=0", content=raw, headers={**headers, "Content-Type": "application/octet-stream"}).status_code)
                self.assertEqual(200, client.post(f"/agent/archive/imports/{job_id}/preview", headers=headers).status_code)
                self.assertEqual("ready", client.post(f"/agent/archive/imports/{job_id}/advance", json={}, headers=headers).json()["status"])
                self.assertEqual(200, client.post(f"/agent/archive/imports/{job_id}/commit", headers=headers).status_code)
                self.assertEqual("completed", client.post(f"/agent/archive/imports/{job_id}/advance", json={}, headers=headers).json()["status"])
                parallel.set()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    requests = [pool.submit(client.get, f"/agent/archive/imports/{job_id}", headers=headers) for _ in range(2)]
                    for result in requests:
                        self.assertEqual(200, result.result(timeout=15).status_code)
            self.assertIn(("agent", "keyring"), edges)
            self.assertNotIn(("keyring", "agent"), edges)
        finally:
            parallel.clear()
            for cached_vault, _, _ in list(server._agent_vault_cache.values()):
                cached_vault.close()
            server._agent_vault_cache.clear()

    def test_http_grant_scope_principal_and_live_narrowing(self):
        raw = mime()
        self.grants = {"read", "write", "sync"}
        payload = {"format": "eml", "filename": "x.eml", "bytes": len(raw), "account_id": self.a}
        self.assertEqual(403, self.client.post("/agent/archive/imports", json=payload).status_code)
        self.grants = {"import"}
        self.assertEqual(403, self.client.post("/agent/archive/imports", json={**payload, "account_id": self.b}).status_code)
        result = self.client.post("/agent/archive/imports", json=payload)
        self.assertEqual(200, result.status_code, result.text)
        job_id = result.json()["id"]
        result = self.client.put(f"/agent/archive/imports/{job_id}/chunks?offset=0", content=raw, headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(200, result.status_code, result.text)
        self.assertEqual(415, self.client.put(f"/agent/archive/imports/{job_id}/chunks?offset=0", content=raw).status_code)
        self.client.post(f"/agent/archive/imports/{job_id}/preview")
        self.client.post(f"/agent/archive/imports/{job_id}/advance", json={})
        self.principal = {"type": "api_key", "id": "foreign-principal", "fingerprint": "fixture-fingerprint"}
        self.assertEqual(404, self.client.get(f"/agent/archive/imports/{job_id}").status_code)
        self.principal = {"type": "api_key", "id": "scoped-importer", "fingerprint": "fixture-fingerprint"}
        self.allowed = set()
        self.assertEqual(403, self.client.post(f"/agent/archive/imports/{job_id}/commit").status_code)
        self.assertEqual([], self.client.get("/agent/archive/imports").json()["jobs"])
        self.allowed = {self.a}
        self.grants = set()
        self.assertEqual(403, self.client.get(f"/agent/archive/imports/{job_id}").status_code)
        self.assertEqual(0, self.vault._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0])

    def test_disabled_deleted_target_and_provider_folder_revalidate(self):
        job = self.preview(mime(), folder="INBOX")
        self.vault.upsert_folder("INBOX", "INBOX", self.a)
        with self.assertRaisesRegex(ValueError, "provider binding"):
            self.vault.commit_archive_import(job["id"], **self.kw)
        conn = self.vault._get_conn()
        conn.execute("UPDATE accounts SET enabled=0 WHERE id=?", (self.a,))
        conn.commit()
        with self.assertRaises(PermissionError):
            self.vault.get_archive_job(job["id"], **self.kw)
        conn.execute("DELETE FROM accounts WHERE id=?", (self.a,))
        conn.commit()
        with self.assertRaises(KeyError):
            self.vault.get_archive_job(job["id"], **self.kw)

    def test_non_object_zip_manifest_rejected_without_mail(self):
        for manifest in ([], None, "invalid", 7):
            with self.subTest(manifest=manifest):
                content = io.BytesIO()
                with zipfile.ZipFile(content, "w") as archive:
                    archive.writestr("00001_fixture.eml", mime())
                    archive.writestr("ogygia-export.json", json.dumps(manifest))
                job = self.upload(content.getvalue(), "eml-zip")
                with self.assertRaisesRegex(ValueError, "manifest"):
                    self.vault.preview_archive_import(job["id"], **self.kw)
                self.vault.control_archive_job(job["id"], "cancel", **self.kw)
                self.assertEqual(0, self.vault._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0])

    def test_cancel_retry_commit_idempotent_and_safe_drafts_name(self):
        raw = mime()
        job = self.preview(eml_zip([(raw, "original"), (mime(4), "original")]), "eml-zip", folder="Outbox")
        job = self.vault.commit_archive_import(job["id"], **self.kw)
        job = self.vault.advance_archive_import(job["id"], batch_size=1, **self.kw)
        self.assertEqual(("importing", 1), (job["status"], job["imported"]))
        job = self.vault.control_archive_job(job["id"], "cancel", **self.kw)
        self.vault.advance_archive_import(job["id"], **self.kw)
        self.assertEqual(1, self.vault._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0])
        self.vault.close()
        self.vault.open("disposable-archive-password")
        self.vault.stop_search_index()
        self.vault.control_archive_job(job["id"], "retry", **self.kw)
        job = self.vault.advance_archive_import(job["id"], **self.kw)
        self.assertEqual(("completed", 2), (job["status"], job["imported"]))
        self.vault.commit_archive_import(job["id"], **self.kw)
        self.vault.advance_archive_import(job["id"], **self.kw)
        conn = self.vault._get_conn()
        self.assertEqual(2, conn.execute("SELECT count(*) FROM emails").fetchone()[0])
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND (name LIKE 'outbound_%' OR name LIKE '%outbox%')")]
        for table in tables:
            self.assertEqual(0, conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0], table)

    def test_bad_containers_and_invalid_items_fail_without_mail(self):
        for raw in [b"not a zip", eml_zip([(mime(), "original")], extra=("../escape.eml", b"bad")), eml_zip([(mime(), "original")], manifest=[]), eml_zip([(mime(), "original")], extra=("unexpected.txt", b"bad"))]:
            with self.subTest(raw_len=len(raw)):
                job = self.upload(raw, "eml-zip")
                with self.assertRaises(ValueError):
                    self.vault.preview_archive_import(job["id"], **self.kw)
                self.vault.control_archive_job(job["id"], "cancel", **self.kw)
        # A MIME defect is a visible item error, not an executable preview.
        job = self.preview(b"no headers at all")
        self.assertEqual(("ready", 1, 0), (job["status"], job["invalid"], job["new"]))
        self.assertEqual(0, self.commit(job)["imported"])
        self.assertEqual(0, self.vault._get_conn().execute("SELECT count(*) FROM emails").fetchone()[0])

    def test_symlink_duplicate_members_oversized_zip_entry(self):
        info = zipfile.ZipInfo("00002_link.eml")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        for extra in [(info, b"00001_message.eml"), ("00001_message.eml", b"duplicate"), ("00002_large.eml", b"x" * (MAX_MESSAGE_BYTES + 1))]:
            job = self.upload(eml_zip([(mime(), "original")], extra=extra), "eml-zip")
            with self.assertRaises(ValueError):
                self.vault.preview_archive_import(job["id"], **self.kw)
            self.vault.control_archive_job(job["id"], "cancel", **self.kw)

    def test_malformed_mbox_job_failure_checkpoint_and_retry(self):
        job = self.upload(b"From invalid\nSubject: x\n\nbody\n", "mbox")
        self.vault.preview_archive_import(job["id"], **self.kw)
        job = self.vault.advance_archive_import(job["id"], **self.kw)
        self.assertEqual(("failed", 0, "archive_validation_failed"), (job["status"], job["processed"], job["error"]))
        self.vault.control_archive_job(job["id"], "retry", **self.kw)
        self.assertEqual("failed", self.vault.advance_archive_import(job["id"], **self.kw)["status"])

    def test_failed_preview_batch_rolls_back_items_bytes_and_cursor_to_prior_checkpoint(self):
        first, second = mbox_record(mime(1)), mbox_record(mime(2))
        raw = first + second + b"From invalid\nSubject: broken envelope\n\nbody\n"
        job = self.upload(raw, "mbox")
        self.vault.preview_archive_import(job["id"], **self.kw)
        checkpoint = self.vault.advance_archive_import(job["id"], batch_size=1, **self.kw)
        self.assertEqual(("previewing", 1, len(first)), (checkpoint["status"], checkpoint["processed"], checkpoint["cursor"]))
        failed = self.vault.advance_archive_import(job["id"], batch_size=2, **self.kw)
        self.assertEqual("failed", failed["status"])
        for field in ("processed", "cursor", "expanded_bytes", "new", "duplicates", "invalid"):
            self.assertEqual(checkpoint[field], failed[field], field)
        conn = self.vault._get_conn()
        self.assertEqual([(0,)], conn.execute("SELECT ordinal FROM archive_items WHERE job_id=? ORDER BY ordinal", (job["id"],)).fetchall())
        self.assertEqual(0, conn.execute("SELECT count(*) FROM emails").fetchone()[0])
        self.vault.control_archive_job(job["id"], "retry", **self.kw)
        retried = self.vault.advance_archive_import(job["id"], batch_size=2, **self.kw)
        self.assertEqual(("failed", 1, checkpoint["cursor"]), (retried["status"], retried["processed"], retried["cursor"]))
        self.assertEqual(1, conn.execute("SELECT count(*) FROM archive_items WHERE job_id=?", (job["id"],)).fetchone()[0])

    def test_header_flood_and_excessive_mime_nesting_are_visible_invalid_items(self):
        message = EmailMessage(policy=policy.SMTP)
        message.set_content("nested fixture")
        for _ in range(35):
            parent = EmailMessage(policy=policy.SMTP)
            parent["Subject"] = "Nested fixture"
            parent.make_mixed()
            parent.attach(message)
            message = parent
        for raw in (b"Subject: " + b"x" * (256 * 1024) + b"\r\n\r\nbody", message.as_bytes()):
            job = self.preview(raw)
            self.assertEqual(("ready", 1, 0), (job["status"], job["invalid"], job["new"]))
            self.assertEqual(0, self.commit(job)["imported"])

    def test_staging_encrypted_ttl_and_concurrent_job_quota(self):
        raw = mime()
        first = self.upload(raw)
        second = self.upload(raw)
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.upload(raw)
        self.vault.control_archive_job(second["id"], "cancel", **self.kw)
        conn = self.vault._get_conn()
        conn.execute("UPDATE archive_jobs SET expires_at='2000-01-01' WHERE id=?", (first["id"],))
        conn.commit()
        with self.assertRaises(KeyError):
            self.vault.get_archive_job(first["id"], **self.kw)
        self.upload(raw)
        self.assertEqual(0, conn.execute("SELECT count(*) FROM archive_chunks WHERE job_id=?", (first["id"],)).fetchone()[0])
        self.assertEqual([], list(Path(self.tmp.name).glob("*.eml")))
        for path in Path(self.tmp.name).iterdir():
            if path.is_file():
                self.assertNotIn(b"Private archive sentinel", path.read_bytes(), path.name)

    def test_more_than_1000_bounded_batches_export_parts_restart_and_hashes(self):
        count = 1007
        source = eml_zip([(mime(n), "original") for n in range(count)])
        started = time.monotonic()
        tracemalloc.start()
        job = self.upload(source, "eml-zip")
        self.vault.preview_archive_import(job["id"], **self.kw)
        previous = 0
        while True:
            job = self.vault.advance_archive_import(job["id"], **self.kw)
            self.assertLessEqual(job["processed"] - previous, 100)
            previous = job["processed"]
            self.assertIsNotNone(self.vault.query_messages({"all_folders": True}, limit=1))
            if job["status"] != "previewing":
                break
        self.assertEqual(("ready", count), (job["status"], job["new"]))
        job = self.commit(job)
        self.assertEqual(count, job["imported"])
        with self.assertRaises(ExportTooLarge):
            self.vault.create_read_export(initiator=self.owner, filters={"all_folders": True}, format="eml")
        export = self.vault.create_archive_export(**self.kw)
        export = self.vault.advance_archive_export(export["id"], **self.kw)
        self.assertEqual(100, export["processed"])
        self.vault.control_archive_job(export["id"], "cancel", kind="export", **self.kw)
        self.vault.close()
        self.vault.open("disposable-archive-password")
        self.vault.stop_search_index()
        self.vault.control_archive_job(export["id"], "retry", kind="export", **self.kw)
        while export["status"] != "completed":
            export = self.vault.advance_archive_export(export["id"], **self.kw)
        self.assertEqual(count, sum(p["messages"] for p in export["parts"]))
        self.assertGreater(len(export["parts"]), 10)
        for part in export["parts"]:
            data = self.vault.get_archive_export_part(export["id"], part["ordinal"], **self.kw)
            self.assertEqual(part["sha256"], hashlib.sha256(data["content"]).hexdigest())
            with zipfile.ZipFile(io.BytesIO(data["content"])) as archive:
                manifest = json.loads(archive.read("ogygia-export.json"))
                for item in manifest["messages"]:
                    raw = archive.read(item["filename"])
                    self.assertEqual(item["sha256"], hashlib.sha256(raw).hexdigest())
                    stored, _ = self.vault.message_eml(item["id"])
                    self.assertEqual(stored, raw)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(f"archive fixture: {count} messages, {len(source)} ZIP bytes, {job['expanded_bytes']} MIME bytes, {time.monotonic() - started:.2f}s, Python peak {peak} bytes")

    def test_export_part_live_scope_and_principal_download_guard(self):
        self.commit(self.preview(mime(), account=self.b))
        self.commit(self.preview(mime(9)))
        job = self.vault.create_archive_export(**self.kw)
        self.vault.advance_archive_export(job["id"], **self.kw)
        with self.assertRaises(PermissionError):
            self.vault.get_archive_export_part(job["id"], 0, initiator=self.owner, account_ids={self.a})
        with self.assertRaises(KeyError):
            self.vault.get_archive_export_part(job["id"], 0, initiator={"type": "api_key", "id": "other"})
        self.grants = {"read"}
        self.assertEqual(404, self.client.get(f"/agent/archive/exports/{job['id']}/parts/0/download").status_code)


if __name__ == "__main__":
    unittest.main()
