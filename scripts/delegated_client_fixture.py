"""Disposable SQLCipher HTTP server for the delegated-client browser smoke.

Writes fixture credentials only to the supplied ignored directory. Never opens
the configured production vault directory or contacts a real email provider.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

from fastapi import Body, HTTPException, Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--port", type=int, default=8772)
    args = parser.parse_args()
    directory = Path(args.directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.glob("*.cbox")):
        raise SystemExit("Use a fresh disposable directory.")
    os.environ["OGYGIA_VAULT_DIR"] = str(directory)
    from ogygia import server
    from ogygia.client_settings import ClientProfileStore, ClientSettingsError
    from ogygia.permissions import PERMISSIONS
    from ogygia.storage import OgygiaStorage
    from ogygia.sync import SyncEngine

    # Provider tests have their own deterministic fixture adapters; this server
    # deliberately refuses network provider calls.
    def refuse_provider(*args, **kwargs):
        raise RuntimeError("Disposable browser fixture has no provider.")
    SyncEngine._connect = refuse_provider
    vault = OgygiaStorage(directory / "client.cbox")
    vault.open("fixture-owner-password")
    account_ids = [vault.add_account({"name": name, "imap_host": "imap.example.test",
                                    "imap_user": name.lower() + "@example.test"})
                   for name in ("Allowed", "Foreign")]
    messages = []
    for account_id, name in zip(account_ids, ("Allowed", "Foreign")):
        for index in range(6):
            mid = vault.store_email({"account_id": account_id, "uid": f"INBOX/{index}",
                "folder": "INBOX", "subject": f"{name} fixture {index}", "body": f"{name} fixture body",
                "html_body": "<p>Fixture body</p><img src=\"cid:fixture-image\">",
                "sender": "fixture@example.test", "recipients": "reader@example.test",
                "received_date": "2026-10-07T10:00:00", "is_read": False,
                "labels": "Fixture", "message_id": f"<{index}@example.test>",
                "references_": "<0@example.test>" if index else ""})
            aid = vault.store_attachment(mid, {"filename": "fixture.png", "content_type": "image/png",
                "content_id": "fixture-image", "data": base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2l9sAAAAASUVORK5CYII="), "size": 68})
            messages.append({"id": mid, "account_id": account_id, "attachment_id": aid})
        vault.upsert_folder("INBOX", account_id=account_id)
    keys = {}
    grants = {"read": ["read"], "reader_writer": ["read", "write"],
              "scoped_all": list(PERMISSIONS), "whole_all": list(PERMISSIONS),
              "rotate_read": ["read"], "narrow_read": ["read"]}
    grants.update({grant: [grant] for grant in PERMISSIONS if grant != "read"})
    for name, permissions in grants.items():
        slot, secret = vault.add_api_key({"name": name, "permissions": ",".join(permissions),
                                         "account_ids": "" if name in ("whole_all", "backup", "restore", "narrow_read") else str(account_ids[0])})
        keys[name] = {"id": slot, "secret": secret}
    vault.close()
    @server.app.get("/fixture/identity")
    def fixture_identity():
        return {"fixture": directory.name}

    @server.app.get("/fixture/runtime")
    def fixture_runtime(request: Request):
        require_fixture_client(request)
        with server.vault_runtime.lock:
            return {"leases": sum(server.vault_runtime._leases.values()),
                    "opening": sum(server.vault_runtime._opening.values()),
                    "maintenance": len(server.vault_runtime._maintenance)}

    # Test-only bridge endpoints bind to loopback and persist only in this run.
    # They join production DPAPI storage to browser startup/reconnect behaviour.
    profile_store = ClientProfileStore(directory / "native-profile.json")

    def require_fixture_client(request: Request):
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(403, "Disposable fixture is localhost only.")

    @server.app.get("/fixture/profile")
    def load_fixture_profile(request: Request):
        require_fixture_client(request)
        return profile_store.load()

    @server.app.post("/fixture/profile")
    def save_fixture_profile(request: Request, values: dict = Body(...)):
        require_fixture_client(request)
        if values.get("server_url") != f"http://127.0.0.1:{args.port}":
            raise HTTPException(400, "Profile must target this disposable fixture.")
        try:
            return profile_store.save(values)
        except ClientSettingsError as exc:
            raise HTTPException(400, str(exc)) from exc

    @server.app.delete("/fixture/profile")
    def forget_fixture_profile(request: Request):
        require_fixture_client(request)
        profile_store.forget()
        return {"ok": True}
    (directory / "fixture.json").write_text(json.dumps({"accounts": account_ids, "messages": messages,
        "keys": keys, "password": "fixture-owner-password", "vault": "client.cbox"}), encoding="utf-8")
    import uvicorn
    uvicorn.run(server.app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
