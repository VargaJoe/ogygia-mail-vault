#!/usr/bin/env python3
"""Optional real SQLCipher/SMTP/Edge acceptance using disposable .build data.

Run with .build/workspace-venv/Scripts/python.exe scripts/check_capture_browser.py.
The generated vault password and SMTP credential remain in the ignored run folder.
No personal vault, browser profile, deployment identity or fixed port is used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import smtplib
import socket
import subprocess
import sys
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from background_service_fixtures import ServerProcess
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER


def save_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def available_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def run_browser(directory: Path, phase: str, node: str, env: dict) -> dict:
    with (directory / f"{phase}.out.log").open("wb") as output, (directory / f"{phase}.err.log").open("wb") as errors:
        process = subprocess.Popen([node, str(ROOT / "scripts" / "capture_browser_smoke.cjs"),
                                    str(directory), phase], cwd=ROOT, env=env,
                                   stdout=output, stderr=errors,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            code = process.wait(timeout=180)
        except subprocess.TimeoutExpired:
            # Terminate only this still-live owned launcher and its children.
            if os.name == "nt" and process.poll() is None:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                process.kill()
            process.wait(timeout=20)
            raise AssertionError(f"Browser {phase} timed out; see {directory / (phase + '.err.log')}") from None
    if code:
        raise AssertionError(f"Browser {phase} failed; see {directory / (phase + '.err.log')}")
    receipt = json.loads((directory / f"{phase}-receipt.json").read_text(encoding="utf-8"))
    assert receipt["browser"]["exited"] and receipt["browser"]["disconnected"]
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default=shutil.which("node"))
    parser.add_argument("--channel", default=os.environ.get("PLAYWRIGHT_CHANNEL", "msedge"))
    parser.add_argument("--skip-build", action="store_true")
    args = parser.parse_args()
    if not _HAS_SQLCIPHER:
        raise SystemExit("This acceptance requires the workspace SQLCipher environment.")
    if not args.node:
        raise SystemExit("Node.js is required for optional browser acceptance.")
    import aiosmtpd  # noqa: F401 - fail before launching any helper

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    directory = ROOT / ".build" / f"capture-browser-{stamp}-{secrets.token_hex(3)}"
    directory.mkdir(parents=True)
    (directory / "tmp").mkdir()
    print(f"Disposable browser evidence: {directory}", flush=True)
    if not args.skip_build:
        subprocess.run([sys.executable, str(ROOT / "build.py")], cwd=ROOT, check=True)
    password, smtp_port = secrets.token_urlsafe(32), available_port()
    vault_name = "capture-browser.cbox"
    vault = OgygiaStorage(directory / vault_name)
    try:
        vault.open(password)
        account = vault.add_account({"name": "Ordinary source isolation fixture", "imap_host": "127.0.0.1",
                                     "imap_port": 1, "imap_user": "ordinary@example.test", "enabled": False})
        normal_subject = "Ordinary source remains isolated"
        vault.store_email({"account_id": account, "uid": "browser-normal-1", "folder": "INBOX",
                           "subject": normal_subject, "sender": "normal@example.test",
                           "recipients": "ordinary@example.test", "body": "Independent ordinary source fixture.",
                           "date": datetime.now(timezone.utc).isoformat()})
    finally:
        vault.stop_search_index()
        vault.close()
    fixture = {"vault": vault_name, "password": password, "normal_account_id": account,
               "normal_subject": normal_subject, "smtp_port": smtp_port,
               "mailbox_name": "Browser acceptance / staging", "run_id": "after-close-" + secrets.token_hex(8),
               "after_close_subject": "Captured after the whole browser exited",
               "after_close_body": "Real SMTP delivery continued after sign-out and complete browser exit.",
               "visible_recipient": "visible@example.test", "bcc_recipient": "browser-bcc@example.test",
               "envelope_sender": "envelope-browser@example.test"}
    save_json(directory / "fixture.json", fixture)
    server = ServerProcess(directory)
    original_tls = {name: os.environ.get(name) for name in ("OGYGIA_CAPTURE_TLS_CERT", "OGYGIA_CAPTURE_TLS_KEY")}
    for name in original_tls:
        os.environ[name] = ""
    receipt = {"status": "failed", "directory": str(directory), "checks": []}
    try:
        server.start()
        fixture["server"] = str(server.client.base_url).rstrip("/")
        save_json(directory / "fixture.json", fixture)
        env = dict(os.environ, PLAYWRIGHT_CHANNEL=args.channel, TEMP=str(directory / "tmp"),
                   TMP=str(directory / "tmp"))
        phase1 = run_browser(directory, "phase1", args.node, env)
        receipt["phase1"] = phase1
        assert server.process.poll() is None
        assert server.client.get("/api/status?include_sync=false").json()["locked"] is True
        receipt["owner_signed_out_before_smtp"] = True
        runtime = json.loads((directory / "runtime-private.json").read_text(encoding="utf-8"))
        assert runtime["mailbox_id"] > 0 and runtime["smtp_password"]

        # This submission starts only after the entire owned UI browser exited
        # and owner logout has been observed by an independent HTTP client.
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = "mime-header@example.test"
        message["To"] = fixture["visible_recipient"]
        message["Subject"] = fixture["after_close_subject"]
        message["Message-ID"] = "<" + fixture["run_id"] + "@example.test>"
        message["X-Ogygia-Test-Run"] = fixture["run_id"]
        message.set_content(fixture["after_close_body"])
        message.add_alternative("<html><body><h2>Captured HTML acceptance</h2><p>" + fixture["after_close_body"] +
                                '</p><script>window.__CAPTURE_UNSAFE = true;</script>'
                                '<img src="https://example.invalid/capture-tracker.png" onerror="window.__CAPTURE_UNSAFE=true">'
                                "</body></html>", subtype="html")
        message.add_attachment(b"Disposable SMTP attachment bytes.\n", maintype="text", subtype="plain",
                               filename="capture-fixture.txt")
        raw = message.as_bytes()
        assert fixture["bcc_recipient"].encode() not in raw
        (directory / "after-close-sent.eml").write_bytes(raw)
        fixture["after_close_raw_sha256"] = hashlib.sha256(raw).hexdigest()
        save_json(directory / "fixture.json", fixture)
        sent_at = datetime.now(timezone.utc).isoformat()
        with smtplib.SMTP("127.0.0.1", smtp_port, timeout=15) as smtp:
            smtp.ehlo()
            smtp.login(runtime["smtp_username"], runtime["smtp_password"])
            refused = smtp.sendmail(fixture["envelope_sender"],
                                    [fixture["visible_recipient"], fixture["bcc_recipient"]], raw)
        assert refused == {}
        receipt["smtp_after_browser_exit"] = {"accepted": True, "sent_at": sent_at,
                                               "run_id": fixture["run_id"], "bytes": len(raw),
                                               "raw_sha256": fixture["after_close_raw_sha256"]}
        receipt["checks"].append("Actual SMTP accepted after owner sign-out and full owned browser-process exit")
        phase2 = run_browser(directory, "phase2", args.node, env)
        receipt["phase2"] = phase2
        assert phase2["browser"]["pid"] != phase1["browser"]["pid"]
        receipt["status"] = "passed"
        receipt["checks"].extend(["Fresh browser owner sign-in reads the after-close envelope, Bcc and safe HTML",
                                   "Original MIME download matches exact sent bytes; attachment downloaded",
                                   "Targeted run cleanup preserves self-test and ordinary-source mail",
                                   "Desktop and 390px mobile screenshot and horizontal-overflow checks"])
    except Exception as error:
        receipt["error_type"] = type(error).__name__
        # Error messages can contain Playwright assertions or fixture details;
        # only private logs get them, never the sanitized receipt or stdout.
        (directory / "failure.txt").write_text(str(error), encoding="utf-8")
        raise
    finally:
        try:
            server.stop()
            receipt["server_stopped"] = True
        finally:
            save_json(directory / "capture-browser-receipt.json", receipt)
            for name, value in original_tls.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
    print(f"PASS: {directory / 'capture-browser-receipt.json'}", flush=True)


if __name__ == "__main__":
    main()
