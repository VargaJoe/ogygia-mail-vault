#!/usr/bin/env python3
"""Real shared-SMTP -> SQLCipher -> owner UI -> outbox -> loopback SMTP acceptance.

Run with .build/workspace-venv/Scripts/python.exe. Generated credentials, MIME,
screenshots and process logs stay in one ignored, disposable .build directory.
No personal vault, profile, service identity, fixed port or real recipient is used.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import smtplib
import subprocess
import sys
import time
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from scripts.check_capture_browser import available_port, save_json
from background_service_fixtures import ServerProcess
from outbound_fixtures import SMTPSink
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER


class BrowserServerProcess(ServerProcess):
    def start(self):
        # The lifecycle unit fixture deliberately expires an idle owner after
        # two seconds. Reading rich mail and taking screenshots needs longer;
        # this acceptance still verifies explicit logout at every boundary.
        popen = subprocess.Popen
        def launch(command, **options):
            assert options["env"]["OGYGIA_VAULT_DIR"] == str(self.directory)
            options["env"] = dict(options["env"], OGYGIA_SESSION_TTL="120")
            return popen(command, **options)
        with patch("background_service_fixtures.subprocess.Popen", side_effect=launch):
            super().start()


def browser(directory, phase, node, environment):
    with (directory / f"{phase}.out.log").open("wb") as output, (directory / f"{phase}.err.log").open("wb") as errors:
        process = subprocess.Popen([node, str(ROOT / "scripts/unified_smtp_browser_smoke.cjs"),
                                    str(directory), phase], cwd=ROOT, env=environment,
                                   stdout=output, stderr=errors,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            code = process.wait(timeout=240)
        except subprocess.TimeoutExpired:
            if os.name == "nt" and process.poll() is None:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                process.kill()
            process.wait(timeout=20)
            raise AssertionError(f"Owned browser {phase} timed out; inspect private phase logs.") from None
    if code:
        raise AssertionError(f"Owned browser {phase} failed; inspect private phase logs.")
    result = json.loads((directory / f"{phase}-receipt.json").read_text(encoding="utf-8"))
    assert result["browser"]["exited"] and result["browser"]["disconnected"]
    return result


def rich_message(directory, fixture, label):
    run = fixture["run_prefix"] + "-" + label.lower()
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "Original author <original-author@example.test>"
    message["To"] = fixture["allowed_recipient"]
    message["Cc"] = fixture["skipped_recipient"]
    if label != "Cold restart":
        message["Reply-To"] = "Earlier reply address <earlier-reply@example.test>"
    message["Return-Path"] = "<stale-return@example.test>"
    if label == "Fixed QA":
        message["Bcc"] = "original-hidden-header@example.test"
    message["Subject"] = "Unified SMTP acceptance / " + label
    message["Message-ID"] = "<" + run + "@example.test>"
    message["X-Ogygia-Test-Run"] = run
    text = "Rich capture and relay keep the original MIME body. Unicode: árvíztűrő. " + label
    message.set_content(text)
    message.add_alternative('<html><body><h2>Unified SMTP rich content</h2><p>' + text +
                            '</p><img src="cid:unified-pixel" alt="inline fixture">'
                            '<script>window.__UNIFIED_UNSAFE=true</script>'
                            '<img src="https://example.invalid/unified-tracker" onerror="window.__UNIFIED_UNSAFE=true">'
                            '</body></html>', subtype="html")
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j7b8AAAAASUVORK5CYII=")
    message.get_payload()[1].add_related(png, maintype="image", subtype="png", cid="<unified-pixel>", filename="inline-fixture.png", disposition="inline")
    attachment = b"Disposable unified SMTP attachment.\n\x00\xff"
    message.add_attachment(attachment, maintype="application", subtype="octet-stream", filename="unified-fixture.bin")
    raw = message.as_bytes()
    (directory / (label.lower() + "-sent.eml")).write_bytes(raw)
    return {"label": label, "run_id": run, "subject": str(message["Subject"]), "body_text": text,
            "raw_file": label.lower() + "-sent.eml", "sha256": hashlib.sha256(raw).hexdigest(),
            "attachment_sha256": hashlib.sha256(attachment).hexdigest(),
            "mail_from": "original-envelope@example.test", "recipients": fixture["original_recipients"],
            "headers": {key: str(message[key]) if message[key] is not None else ""
                        for key in ("From", "To", "Cc", "Reply-To", "Subject", "Message-ID")}}


def submit(directory, fixture, runtime, message):
    # AUTH/SMTP failures are retained only in the run's private failure file.
    deadline = time.monotonic() + 20
    while True:
        try:
            with smtplib.SMTP("127.0.0.1", fixture["smtp_port"], timeout=10) as client:
                client.ehlo()
                client.login(runtime["username"], runtime["password"])
                refused = client.sendmail(message["mail_from"], message["recipients"],
                                          (directory / message["raw_file"]).read_bytes())
            assert refused == {}
            return
        except (OSError, smtplib.SMTPConnectError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(.1)


def mime_parts(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    return [(part.get_content_type(), part.get_content_disposition(), part.get_filename(),
             str(part.get("Content-ID", "")), hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest())
            for part in message.walk() if not part.is_multipart()]


def verify_sink(directory, sink, receipt, fixture):
    expected = receipt["manual"]["deliveries"] + receipt.get("auto", {}).get("deliveries", []) + receipt["cold"]["deliveries"]
    deadline = time.monotonic() + 15
    while len(sink.messages) < len(expected) and time.monotonic() < deadline:
        time.sleep(.1)
    assert len(sink.messages) == len(expected), "Exactly the UI-confirmed deliveries must reach the sink."
    assert not sink.errors
    envelopes, current = [], None
    for command, argument in sink.commands:
        if command == "MAIL":
            current = {"mail_from": re.search(r"<([^>]*)>", argument).group(1), "recipients": []}
        elif command == "RCPT" and current is not None:
            current["recipients"].append(re.search(r"<([^>]*)>", argument).group(1))
        elif command == "DATA" and current is not None:
            envelopes.append(current)
            current = None
    assert len(envelopes) == len(expected)
    checks = []
    for index, (delivery, raw, envelope) in enumerate(zip(expected, sink.messages, envelopes), 1):
        source = next(item for item in fixture["messages"] if item["run_id"] == delivery["run_id"])
        original = (directory / source["raw_file"]).read_bytes()
        preview = delivery["preview"]
        assert envelope["mail_from"] == preview["from_address"]
        assert envelope["recipients"] == preview["recipients"]
        assert all(address.endswith(".test") for address in envelope["recipients"])
        assert raw.split(b"\r\n\r\n", 1)[1] == original.split(b"\r\n\r\n", 1)[1], "MIME body bytes changed in relay."
        assert mime_parts(raw) == mime_parts(original)
        parsed = BytesParser(policy=policy.default).parsebytes(raw)
        assert str(parsed["From"]) == source["headers"]["From"]
        assert str(parsed["Message-ID"]) == source["headers"]["Message-ID"]
        assert (str(parsed["Reply-To"]) if parsed["Reply-To"] is not None else "") == source["headers"]["Reply-To"]
        assert str(parsed["Subject"]) == source["headers"]["Subject"]
        assert not parsed.get_all("Bcc")
        assert not parsed.get_all("Return-Path")
        assert str(parsed["To"]) == source["headers"]["To"]
        assert str(parsed["Cc"]) == source["headers"]["Cc"]
        (directory / f"sink-{index}.eml").write_bytes(raw)
        checks.append({"run_id": source["run_id"], "job_id": delivery["job_id"], "mode": preview["mode"],
                       "envelope": envelope, "sha256": hashlib.sha256(raw).hexdigest(),
                       "body_bytes_unchanged": True, "decoded_mime_parts_unchanged": True})
    receipt["sink_deliveries"] = checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default=shutil.which("node"))
    parser.add_argument("--channel", default=os.environ.get("PLAYWRIGHT_CHANNEL", "msedge"))
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--automatic", action="store_true", help="Also verify explicitly approved future-only automatic forwarding and disable/re-enable behavior.")
    args = parser.parse_args()
    if not _HAS_SQLCIPHER or not args.node:
        raise SystemExit("The workspace SQLCipher Python environment and Node.js are required.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    directory = ROOT / ".build" / f"unified-smtp-browser-{stamp}-{secrets.token_hex(3)}"
    directory.mkdir(parents=True)
    (directory / "tmp").mkdir()
    print(f"Disposable unified SMTP evidence: {directory}", flush=True)
    receipt = {"status": "failed", "directory": str(directory), "checks": [], "automatic_tested": args.automatic,
               "owner_session_ttl_seconds": 120,
               "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()}
    receipt["working_tree_dirty"] = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True))
    receipt["source_diff_sha256"] = hashlib.sha256(subprocess.check_output(["git", "diff", "--binary"], cwd=ROOT, stderr=subprocess.DEVNULL)).hexdigest()
    receipt["scripts_sha256"] = {name: hashlib.sha256((ROOT / "scripts" / name).read_bytes()).hexdigest()
                                 for name in ("check_unified_smtp_browser.py", "unified_smtp_browser_smoke.cjs")}
    if not args.skip_build:
        subprocess.run([sys.executable, str(ROOT / "build.py")], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    fixture = {"vault": "unified-smtp-browser.cbox", "password": secrets.token_urlsafe(32),
               "smtp_port": available_port(), "run_prefix": "unified-" + secrets.token_hex(7), "automatic": args.automatic,
               "project_names": ["Unified acceptance / original", "Unified acceptance / fixed QA"],
               "sender_address": "relay-sender@example.test", "sender_id": "acceptance",
               "allowed_recipient": "allowed-user@qa.example.test", "skipped_recipient": "visible-skipped@example.test",
               "blind_recipient": "blind@qa.example.test", "fixed_destination": "fixed-qa@example.test"}
    fixture["original_recipients"] = [fixture["allowed_recipient"], fixture["skipped_recipient"], fixture["blind_recipient"]]
    fixture["messages"] = [rich_message(directory, fixture, label) for label in ("Original", "Fixed QA", "Cold restart", "Automatic", "Automatic disabled")]
    vault = OgygiaStorage(directory / fixture["vault"])
    try:
        vault.open(fixture["password"])
    finally:
        vault.stop_search_index()
        vault.close()
    environment = dict(os.environ, PLAYWRIGHT_CHANNEL=args.channel, TEMP=str(directory / "tmp"), TMP=str(directory / "tmp"))
    server = BrowserServerProcess(directory)
    previous = {key: os.environ.get(key) for key in ("OGYGIA_CAPTURE_TLS_CERT", "OGYGIA_CAPTURE_TLS_KEY", "TEMP", "TMP")}
    os.environ.update(OGYGIA_CAPTURE_TLS_CERT="", OGYGIA_CAPTURE_TLS_KEY="", TEMP=str(directory / "tmp"), TMP=str(directory / "tmp"))
    try:
        with SMTPSink(tls="loopback", advertise_starttls=False) as sink:
            fixture["sink_port"] = sink.port
            server.start()
            fixture["server"] = str(server.client.base_url).rstrip("/")
            save_json(directory / "fixture.json", fixture)
            receipt["setup"] = browser(directory, "setup", args.node, environment)
            assert server.client.get("/api/status?include_sync=false").json()["locked"]
            runtimes = json.loads((directory / "runtime-private.json").read_text(encoding="utf-8"))["projects"]
            for runtime, message in zip(runtimes, fixture["messages"][:2]):
                submit(directory, fixture, runtime, message)
            time.sleep(.5)
            assert sink.messages == [], "Manual policies must not deliver merely because SMTP capture succeeded."
            receipt["checks"].append("Both shared-port projects captured while owner signed out and complete owned browser process exited; manual relay did not send automatically")
            receipt["manual"] = browser(directory, "manual", args.node, environment)
            phases = ["setup", "manual"]
            if args.automatic:
                submit(directory, fixture, runtimes[0], fixture["messages"][3])
                deadline = time.monotonic() + 20
                while len(sink.messages) < 3 and time.monotonic() < deadline:
                    time.sleep(.1)
                assert len(sink.messages) == 3, "Future automatic capture must deliver without any browser/owner session."
                receipt["auto"] = browser(directory, "auto", args.node, environment)
                phases.append("auto")
                submit(directory, fixture, runtimes[0], fixture["messages"][4])
                time.sleep(1)
                assert len(sink.messages) == 3, "Automatic off must retain the next capture without SMTP delivery."
                receipt["reenable"] = browser(directory, "reenable", args.node, environment)
                phases.append("reenable")
                assert len(sink.messages) == 3, "Re-enabling automatic forwarding must not backfill held historical captures."
                receipt["checks"].append("Explicit UI automatic switch forwarded only new captures after full browser exit; off retained new mail and re-enable did not backfill history")
            old_pid = server.process.pid
            assert server.client.get("/api/status?include_sync=false").json()["locked"]
            server.stop()
            server.start()
            assert server.process.pid != old_pid
            assert server.client.get("/api/status?include_sync=false").json()["locked"]
            fixture["server"] = str(server.client.base_url).rstrip("/")
            save_json(directory / "fixture.json", fixture)
            submit(directory, fixture, runtimes[0], fixture["messages"][2])
            if args.automatic:
                deadline = time.monotonic() + 20
                while len(sink.messages) < 4 and time.monotonic() < deadline:
                    time.sleep(.1)
                assert len(sink.messages) == 4, "Cold-restarted service must automatically relay the new capture before browser login."
            receipt["cold"] = browser(directory, "cold", args.node, environment)
            phases.append("cold")
            receipt["checks"].append("Cold HTTP/background process restart restored shared SMTP authority before owner login; fresh browser verified the captured message and accepted relay")
            assert len({receipt[phase]["browser"]["pid"] for phase in phases}) == len(phases)
            verify_sink(directory, sink, receipt, fixture)
            server.stop()
            vault = OgygiaStorage(directory / fixture["vault"])
            try:
                vault.open(fixture["password"])
                assert vault._get_conn().execute("PRAGMA cipher_version").fetchone()[0]
                for index, runtime in enumerate(runtimes):
                    events = vault.capture_query(runtime["id"])
                    assert len(events) == ((4 if args.automatic else 2) if index == 0 else 1)
                    expected_messages = [fixture["messages"][index]]
                    if index == 0:
                        expected_messages += [fixture["messages"][2]]
                        if args.automatic:
                            expected_messages += fixture["messages"][3:5]
                    for message in expected_messages:
                        event = next(item for item in events if item["run_id"] == message["run_id"])
                        original = vault.get_original_mime_scoped(event["email_id"])
                        assert hashlib.sha256(original).hexdigest() == message["sha256"]
                        assert event["mail_from"] == message["mail_from"] and event["rcpt_to"] == message["recipients"]
            finally:
                vault.stop_search_index()
                vault.close()
            receipt["checks"].append("SQLCipher project isolation and exact original EML/envelopes retained; real relay sink preserved all MIME body bytes and decoded parts")
            receipt["status"] = "passed"
    except Exception as error:
        receipt["error_type"] = type(error).__name__
        (directory / "failure.txt").write_text(str(error), encoding="utf-8")
        raise
    finally:
        try:
            server.stop()
            receipt["server_stopped"] = True
        finally:
            save_json(directory / "unified-smtp-browser-receipt.json", receipt)
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    print(f"PASS: {directory / 'unified-smtp-browser-receipt.json'}", flush=True)


if __name__ == "__main__":
    main()
