"""Disposable SQLCipher HTTP and real loopback SMTP/IMAP browser fixture.

Credentials are written only to a fresh ignored .build run directory. This
fixture never opens a configured vault or connects to a production provider.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from email import policy
from email.parser import BytesParser
from pathlib import Path

from fastapi import Body, HTTPException, Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--port", type=int, default=8782)
    args = parser.parse_args()
    directory = Path(args.directory).resolve()
    if not directory.is_relative_to((ROOT / ".build").resolve()):
        raise SystemExit("Fixture directory must be inside the ignored .build directory.")
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.glob("*.cbox")):
        raise SystemExit("Use a fresh disposable directory.")
    os.environ["OGYGIA_VAULT_DIR"] = str(directory)
    os.environ["OGYGIA_SERVICE_IDENTITY"] = str(directory / ".ogygia-service" / "identity.json")
    os.environ["OGYGIA_DESKTOP_MODE"] = "0"
    from ogygia import server
    from ogygia.client_settings import ClientProfileStore, ClientSettingsError
    from ogygia.storage import OgygiaStorage
    from ogygia.key_admin import GrantRequest, create_managed
    from ogygia.permissions import PERMISSIONS
    from ogygia.workspace_api import WorkspaceContext
    from tests.outbound_fixtures import SMTPSink, IMAPSink

    with SMTPSink() as smtp, IMAPSink() as imap:
        vault = OgygiaStorage(directory / "outbound.cbox")
        vault.open("fixture-owner-password")
        account_ids = []
        messages = []
        for index, name in enumerate(("Allowed", "Foreign"), 1):
            account_id = vault.add_account({"name": name, **imap.account(imap_user=f"sender{index}@example.test")})
            account_ids.append(account_id)
            vault.outbound_save_settings(account_id, {**smtp.settings(timeout=15), **imap.settings(timeout=15), "identities": [
                {"id": "primary", "address": f"sender{index}@example.test", "name": name, "signature": f"Fixture signature {index}"},
                {"id": "alias", "address": f"alias{index}@example.test", "name": name + " alias", "signature": "Fixture alias signature"},
            ]})
            mid = vault.store_email({"account_id": account_id, "uid": "INBOX/1", "folder": "INBOX", "subject": name + " fixture source",
                "body": "Fixture incoming plain quote\nSecond fixture line", "html_body": "<p>Fixture incoming plain quote</p><script>throw Error('unsafe')</script>",
                "sender": "Fixture Source <source@example.test>", "recipients": f"sender{index}@example.test, peer@example.test", "cc": "copy@example.test",
                "received_date": "2026-10-10T10:00:00", "is_read": False, "message_id": f"<outbound-source-{index}@example.test>",
                "references_": "<fixture-parent@example.test>"})
            aid = vault.store_attachment(mid, {"filename": "fixture-source.txt", "content_type": "text/plain", "data": b"fixture source attachment", "size": 25})
            messages.append({"id": mid, "account_id": account_id, "attachment_id": aid})
            vault.upsert_folder("INBOX", account_id=account_id)
        keys = {}
        for name, grants, sender_scope in [
            ("read", ["read"], ""), ("draft", ["draft"], ""), ("send", ["send"], ""),
            ("compose", ["read", "draft", "send"], f"{account_ids[0]}:primary"),
            ("read_send", ["read", "send"], f"{account_ids[0]}:primary"),
            ("manager", ["manage_accounts"], ""), ("foreign_sender", ["read", "draft", "send"], f"{account_ids[0]}:alias"),
        ]:
            created = create_managed(WorkspaceContext(vault, None, {"type": "owner", "id": "outbound-fixture"}, set(PERMISSIONS)),
                GrantRequest(name=name, permissions=grants, account_ids=[account_ids[0]], sender_ids=sender_scope.split(",") if sender_scope else None))
            keys[name] = {"id": created["id"], "secret": created["key"]}
        for name, grants, scope in [
            ("import", ["import"], [account_ids[0]]),
            ("archive", ["read", "import"], account_ids),
            ("backup", ["backup"], None),
            ("restore", ["restore"], None),
        ]:
            created = create_managed(WorkspaceContext(vault, None, {"type": "owner", "id": "outbound-fixture"}, set(PERMISSIONS)),
                GrantRequest(name=name, permissions=grants, account_ids=scope))
            keys[name] = {"id": created["id"], "secret": created["key"]}
        from ogygia.services import background_services
        background_services.configure(directory)
        background_services.enroll(vault)
        background_services.stop()
        vault.close()
        # Test-only scheduling barrier: accepted archive work remains unfinished
        # while the real browser exits, then resumes automatically without any
        # client request. Storage, authorization and batch implementations stay real.
        from ogygia import archive_transfer
        original_archive_dispatch = archive_transfer.advance_pending
        archive_resume_at = [0.0]

        def delayed_archive_dispatch(active_vault, **kwargs):
            if time.monotonic() < archive_resume_at[0]:
                return 0
            return original_archive_dispatch(active_vault, **kwargs)

        archive_transfer.advance_pending = delayed_archive_dispatch
        profile_store = ClientProfileStore(directory / "native-profile.json")

        def require_fixture(request):
            if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
                raise HTTPException(403, "Disposable fixture is loopback only.")

        @server.app.post("/fixture/archive-barrier")
        def archive_barrier(request: Request):
            require_fixture(request)
            archive_resume_at[0] = time.monotonic() + 10
            return {"resume_after_seconds": 10}

        @server.app.get("/fixture/identity")
        def fixture_identity():
            return {"fixture": directory.name}

        @server.app.get("/fixture/receipt")
        def fixture_receipt(request: Request):
            require_fixture(request)
            parsed = []
            for index, raw in enumerate(list(smtp.messages)):
                mail = BytesParser(policy=policy.default).parsebytes(raw)
                body = mail.get_body(preferencelist=("plain",))
                parsed.append({"index": index, "subject": str(mail["Subject"] or ""), "from": str(mail["From"] or ""),
                    "to": str(mail["To"] or ""), "cc": str(mail["Cc"] or ""), "bcc_header": "Bcc" in mail,
                    "message_id": str(mail["Message-ID"] or ""), "in_reply_to": str(mail["In-Reply-To"] or ""), "references": str(mail["References"] or ""),
                    "body": body.get_content() if body else "", "mime": raw.decode("utf-8", errors="replace"),
                    "attachments": [{"filename": part.get_filename(), "size": len(part.get_payload(decode=True) or b""),
                        "sha256": hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest()} for part in mail.iter_attachments()]})
            return {"smtp_transactions": len(parsed), "sent_copies": len(imap.messages), "messages": parsed,
                "envelope_commands": [{"command": command, "argument": argument} for command, argument in list(smtp.commands) if command in {"MAIL", "RCPT", "DATA"}],
                "smtp_errors": list(smtp.errors), "imap_errors": list(imap.errors)}

        @server.app.post("/fixture/mode")
        def fixture_mode(request: Request, values: dict = Body(...)):
            require_fixture(request)
            mode = values.get("mode")
            if mode not in {"normal", "reject_rcpt", "drop_after_data", "block_data", "filing_fail", "filing_unknown"}:
                raise HTTPException(400, "Unknown disposable fixture mode.")
            smtp.disconnect = "after_data" if mode == "drop_after_data" else None
            smtp.rcpt_codes = {"refused@example.test": 550} if mode == "reject_rcpt" else {}
            smtp.delays = {"DATA": 2.5} if mode == "block_data" else {}
            imap.append_ok = mode != "filing_fail"
            imap.disconnect_after_append = mode == "filing_unknown"
            return {"mode": mode}

        @server.app.get("/fixture/profile")
        def fixture_profile(request: Request):
            require_fixture(request)
            return profile_store.load()

        @server.app.post("/fixture/profile")
        def save_fixture_profile(request: Request, values: dict = Body(...)):
            require_fixture(request)
            if values.get("server_url") != f"http://127.0.0.1:{args.port}":
                raise HTTPException(400, "Profile must target this fixture.")
            try:
                return profile_store.save(values)
            except ClientSettingsError as exc:
                raise HTTPException(400, str(exc)) from exc

        @server.app.delete("/fixture/profile")
        def forget_fixture_profile(request: Request):
            require_fixture(request)
            profile_store.forget()
            return {"ok": True}

        (directory / "fixture.json").write_text(json.dumps({"accounts": account_ids, "messages": messages, "keys": keys,
            "password": "fixture-owner-password", "vault": "outbound.cbox", "smtp_port": smtp.port, "imap_port": imap.port}), encoding="utf-8")
        import uvicorn
        uvicorn.run(server.app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
