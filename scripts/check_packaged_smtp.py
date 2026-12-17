"""Exercise real SMTP capture and relay in the actual Windows portable EXE.

Run with the standard library only:
  python scripts/check_packaged_smtp.py --executable .build/RUN/dist/Ogygia/Ogygia.exe

Every run creates a fresh .build/packaged-smtp-* directory containing only
synthetic MIME, encrypted test vaults, isolated runtime logs and a credential-free
report. The EXE runs its embedded HTTP server in desktop smoke mode, without GUI
interaction. No source application modules, production accounts or SMTP peers
are used. The only SMTP destination is this process's ephemeral loopback sink.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import secrets
import smtplib
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from package_provenance import package_tree


REPO = Path(__file__).resolve().parents[1]
RECIPIENTS = ["allowed@qa.example.test", "skipped@elsewhere.test", "blind@qa.example.test"]
RELEASED = [RECIPIENTS[0], RECIPIENTS[2]]
FIXED = "fixed@qa.example.test"
SENDER = "relay@example.test"
ENVELOPE_FROM = "original-envelope@example.test"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j7b8AAAAASUVORK5CYII=")
ATTACHMENT = b"Disposable packaged SMTP attachment.\n\x00\xff"


class SmokeFailure(RuntimeError):
    """An authored diagnostic safe to include in the public run report."""


def require(condition, message):
    if not condition:
        raise SmokeFailure(message)


def digest(content):
    return hashlib.sha256(content).hexdigest()


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        raise SmokeFailure("Unexpected HTTP redirect; this harness permits only its owned loopback server")


class Client:
    def __init__(self, url):
        require(re.fullmatch(r"http://127\.0\.0\.1:\d+", url), "Expected an owned loopback HTTP URL")
        self.url = url
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            urllib.request.ProxyHandler({}), NoRedirects())

    def request(self, method, path, data=None, *, expected=200):
        require(path.startswith("/") and not path.startswith("//"), "Expected a local API path")
        headers = {}
        if data is not None:
            data = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=15)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            require(response.status == expected,
                    f"{method} {path} returned {response.status}; expected {expected}")
            if "application/json" in response.headers.get("Content-Type", ""):
                return json.loads(body)
            return body


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


class SMTPSink:
    """Small real SMTP peer accepting only this run's synthetic recipients.

    Unlike the application-side capture server this sink needs neither AUTH nor
    TLS. Outgoing settings explicitly select the product's loopback-only mode.
    AUTH arguments are never recorded, even if an unexpected client sends one.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._messages = []
        self.errors = []
        sink = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(10)
                require(self.client_address[0] == "127.0.0.1", "SMTP sink received a non-loopback connection")

                def reply(text):
                    self.wfile.write((text + "\r\n").encode("ascii"))
                    self.wfile.flush()

                sender, recipients = None, []
                try:
                    reply("220 localhost synthetic packaged SMTP sink")
                    while True:
                        line = self.rfile.readline(65537)
                        if not line:
                            return
                        require(len(line) <= 65536, "SMTP sink command too long")
                        command, _, argument = line.decode("ascii").rstrip("\r\n").partition(" ")
                        command = command.upper()
                        if command in {"EHLO", "HELO"}:
                            reply("250 localhost")
                        elif command == "NOOP":
                            reply("250 OK")
                        elif command == "RSET":
                            sender, recipients = None, []
                            reply("250 OK")
                        elif command in {"MAIL", "RCPT"}:
                            match = re.fullmatch(r"(?:FROM|TO):\s*<([^>]*)>(?:\s+.*)?", argument, re.I)
                            if not match:
                                reply("501 Invalid synthetic envelope")
                            elif command == "MAIL":
                                sender, recipients = match.group(1), []
                                reply("250 OK" if sender == SENDER else "550 Unapproved synthetic sender")
                            elif sender != SENDER or match.group(1) not in {*RELEASED, FIXED}:
                                reply("550 Unapproved synthetic recipient")
                            else:
                                recipients.append(match.group(1))
                                reply("250 OK")
                        elif command == "DATA":
                            if sender != SENDER or not recipients:
                                reply("503 Approved envelope required")
                                continue
                            reply("354 Send synthetic MIME")
                            chunks, length = [], 0
                            while True:
                                part = self.rfile.readline(65537)
                                if not part:
                                    return
                                if part == b".\r\n":
                                    break
                                length += len(part)
                                require(length < 2 * 1024**2, "SMTP sink synthetic MIME limit exceeded")
                                chunks.append(part[1:] if part.startswith(b"..") else part)
                            with sink._lock:
                                sink._messages.append({"mail_from": sender, "recipients": list(recipients),
                                                       "raw": b"".join(chunks)})
                            sender, recipients = None, []
                            reply("250 Synthetic MIME accepted")
                        elif command == "QUIT":
                            reply("221 Bye")
                            return
                        else:
                            reply("502 Unsupported synthetic sink command")
                except (ConnectionError, TimeoutError, OSError):
                    pass
                except Exception as error:
                    with sink._lock:
                        sink.errors.append(type(error).__name__)

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": .05}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def messages(self):
        with self._lock:
            return list(self._messages)

    def wait_count(self, count, *, timeout=15):
        deadline = time.monotonic() + timeout
        while len(self.messages()) < count and time.monotonic() < deadline:
            time.sleep(.05)
        require(len(self.messages()) == count, "Unexpected number of real SMTP sink deliveries")
        require(not self.errors, "The real SMTP sink encountered a protocol error")

    def quiet(self, count):
        # Observe a bounded interval as well as the durable event/outbox state.
        deadline = time.monotonic() + .8
        while time.monotonic() < deadline:
            self.wait_count(count, timeout=0)
            time.sleep(.05)


class PackagedRuntime:
    def __init__(self, executable, root):
        self.executable, self.root = executable, root
        self.process = None
        self.pids = []

    def start(self):
        require(self.process is None, "Owned runtime already started")
        env = {key: value for key, value in os.environ.items() if not key.startswith("OGYGIA_")}
        env.update({"OGYGIA_DESKTOP_SMOKE_TEST": "1", "OGYGIA_DESKTOP_SMOKE_HOLD_SECONDS": "120",
                    "OGYGIA_SESSION_TTL": "120", "OGYGIA_VAULT_DIR": str(self.root / "vaults"),
                    "OGYGIA_LOG_DIR": str(self.root / "logs"),
                    "OGYGIA_SERVICE_IDENTITY": str(self.root / "service" / "identity.json"),
                    "LOCALAPPDATA": str(self.root / "profile"), "APPDATA": str(self.root / "profile"),
                    "TEMP": str(self.root / "temp"), "TMP": str(self.root / "temp")})
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        log_path = self.root / "logs" / "ogygia.log"
        offset = log_path.stat().st_size if log_path.exists() else 0
        self.process = subprocess.Popen([str(self.executable)], cwd=self.root / "runtime", env=env,
            startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pids.append(self.process.pid)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            require(self.process.poll() is None, "Packaged EXE exited before external checks; inspect isolated logs")
            if log_path.exists():
                with log_path.open("rb") as stream:
                    stream.seek(offset)
                    log = stream.read().decode("utf-8", errors="replace")
                match = re.search(r"Opening desktop window at (http://127\.0\.0\.1:\d+);", log)
                if match:
                    return Client(match.group(1))
            time.sleep(.1)
        raise SmokeFailure("Packaged embedded HTTP server did not become ready within 25 seconds")

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                # Retained Popen handle identifies exactly this run's child.
                self.process.terminate()
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=10)
            self.process = None


def fixture(root, label):
    run = "packaged-" + uuid.uuid4().hex
    message = EmailMessage(policy=policy.SMTP)
    for name, value in {"From": "Original author <author@example.test>", "To": RECIPIENTS[0],
                        "Cc": RECIPIENTS[1], "Bcc": "hidden-header@example.test",
                        "Reply-To": "reply@example.test", "Return-Path": "<stale-return@example.test>",
                        "Subject": "Packaged SMTP Árvíztűrő / " + label,
                        "Message-ID": "<" + run + "@example.test>", "X-Ogygia-Test-Run": run}.items():
        message[name] = value
    message.set_content("Synthetic packaged encrypted body sentinel. Unicode: árvíztűrő. " + label + "\n.Dot-stuffed line.\n")
    message.add_alternative('<html><body><h2>Packaged rich SMTP</h2><img alt="inline fixture" src="cid:packaged-pixel"></body></html>', subtype="html")
    message.get_payload()[1].add_related(PNG, maintype="image", subtype="png", cid="<packaged-pixel>",
                                        filename="inline.png", disposition="inline")
    message.add_attachment(ATTACHMENT, maintype="application", subtype="octet-stream", filename="fixture.bin")
    raw = message.as_bytes()
    (root / (label + "-sent.eml")).write_bytes(raw)
    return {"label": label, "run_id": run, "raw": raw, "sha256": digest(raw), "subject": str(message["Subject"])}


def available_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def submit(box, message):
    deadline = time.monotonic() + 15
    while True:
        try:
            with smtplib.SMTP("127.0.0.1", box["port"], timeout=5) as smtp:
                smtp.ehlo()
                smtp.login(box["username"], box["password"])
                require(smtp.sendmail(ENVELOPE_FROM, RECIPIENTS, message["raw"]) == {},
                        "Shared SMTP capture rejected synthetic recipients")
            return
        except (OSError, smtplib.SMTPConnectError):
            if time.monotonic() >= deadline:
                raise SmokeFailure("Owned shared SMTP listener did not become available") from None
            time.sleep(.1)


def events(client, box, message=None, *, timeout=0):
    path = f"/api/capture/mailboxes/{box['id']}/messages"
    if message is not None:
        path += "?" + urllib.parse.urlencode({"run_id": message["run_id"], "timeout": timeout})
    return client.request("GET", path)["items"]


def inspect_capture(client, root, box, other, message):
    found = events(client, box, message, timeout=5)
    require(len(found) == 1, "Expected exactly one correlated capture in its selected account")
    require(not events(client, other, message), "Shared-port SMTP authentication crossed account boundaries")
    event = found[0]
    require(event["mail_from"] == ENVELOPE_FROM and event["rcpt_to"] == RECIPIENTS,
            "Original SMTP envelope was not retained exactly")
    mid = event["email_id"]
    raw = client.request("GET", f"/api/messages/{mid}/raw/download")
    require(raw == message["raw"], "Captured original MIME download differs from the SMTP submission")
    (root / (message["label"] + "-captured.eml")).write_bytes(raw)
    detail = client.request("GET", f"/api/messages/{mid}")
    # The existing parser joins RFC2047 fragments with spaces, so a mixed
    # ASCII/encoded-word subject can acquire additional display whitespace.
    # Original wire headers remain covered by strict MIME byte parity above.
    require(" ".join(detail["subject"].split()) == " ".join(message["subject"].split()),
            "Captured decoded Unicode subject differs beyond header whitespace")
    require("Packaged rich SMTP" in detail["html_body"], "Captured rich HTML content is missing")
    require(detail["capture_envelope"]["mail_from"] == ENVELOPE_FROM
            and detail["capture_envelope"]["rcpt_to"] == RECIPIENTS, "Message detail lost the original SMTP envelope")
    attachments = detail["attachments"]
    require(len(attachments) == 2, "Captured MIME attachment count differs")
    binary = next((item for item in attachments if item["filename"] == "fixture.bin"), None)
    inline = next((item for item in attachments if (item.get("content_id") or "").strip("<>") == "packaged-pixel"), None)
    require(binary is not None and inline is not None, "Attachment or inline CID metadata is missing")
    require(client.request("GET", f"/api/attachments/{binary['id']}") == ATTACHMENT,
            "Captured binary attachment bytes differ")
    require(client.request("GET", f"/api/inline-images/{inline['id']}") == PNG,
            "Validated HTTP inline CID bytes differ")
    return event


def save_policy(client, box, *, mode=None, automatic=None):
    path = f"/api/capture/mailboxes/{box['id']}/relay"
    current = client.request("GET", path)
    fields = ("enabled", "automatic", "mode", "destinations", "allowed_recipients", "sender_id", "revision")
    body = {key: current[key] for key in fields}
    if mode is not None:
        body.update(enabled=True, automatic=False, mode=mode, destinations=[FIXED] if mode == "fixed" else [],
                    allowed_recipients=["*@qa.example.test"] if mode == "original" else [], sender_id="primary")
    if automatic is not None:
        body["automatic"] = automatic
    return client.request("PUT", path, body)


def wait_job(client, identity):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        job = client.request("GET", "/api/outbound/outbox/" + identity)
        if job["status"] in {"accepted", "failed", "cancelled", "uncertain", "partial"}:
            require(job["status"] == "accepted", "Real relay outbox job did not reach SMTP acceptance")
            return job
        time.sleep(.05)
    raise SmokeFailure("Real relay outbox job did not finish within 15 seconds")


def release(client, box, event, mode):
    path = f"/api/capture/mailboxes/{box['id']}/messages/{event['id']}"
    preview = client.request("POST", path + "/relay-preview", {})
    require(preview["can_release"] and preview["mode"] == mode and preview["from_address"] == SENDER,
            "Manual relay preview did not authorize the expected sender/mode")
    require(preview["recipients"] == (RELEASED if mode == "original" else [FIXED]),
            "Manual relay preview selected unexpected recipients")
    require(preview["skipped_recipients"] == ([RECIPIENTS[1]] if mode == "original" else []),
            "Manual relay preview did not retain the original-recipient allowlist result")
    policy_value = client.request("GET", f"/api/capture/mailboxes/{box['id']}/relay")
    body = {"policy_revision": policy_value["revision"], "idempotency_key": "packaged-" + uuid.uuid4().hex}
    job = client.request("POST", path + "/relay", body, expected=202)
    result = wait_job(client, job["id"])
    replay = client.request("POST", path + "/relay", body, expected=202)
    require(replay["id"] == job["id"], "Manual relay idempotency produced a second job")
    return result


def mime_parts(raw):
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    return [(part.get_content_type(), part.get_content_disposition(), part.get_filename(),
             str(part.get("Content-ID", "")), digest(part.get_payload(decode=True) or b""))
            for part in parsed.walk() if not part.is_multipart()]


def verify_delivery(root, delivery, message, recipients):
    raw, original = delivery["raw"], message["raw"]
    require(delivery["mail_from"] == SENDER and delivery["recipients"] == recipients,
            "Real sink envelope differs from the authorized relay")
    require(raw.split(b"\r\n\r\n", 1)[1] == original.split(b"\r\n\r\n", 1)[1]
            and mime_parts(raw) == mime_parts(original), "Relaying changed original MIME body/decoded parts")
    parsed, source = (BytesParser(policy=policy.default).parsebytes(item) for item in (raw, original))
    for header in ("From", "To", "Cc", "Subject", "Message-ID", "Reply-To"):
        require(str(parsed[header]) == str(source[header]), "Relay changed a preserved original header")
    require(not parsed.get_all("Bcc") and not parsed.get_all("Return-Path"),
            "Relay retained stale Bcc or Return-Path headers")
    (root / (message["label"] + "-sink.eml")).write_bytes(raw)
    return {"label": message["label"], "captured_sha256": message["sha256"], "relayed_sha256": digest(raw),
            "mail_from": delivery["mail_from"], "recipients": recipients, "original_body_and_parts_unchanged": True}


def exercise(runtime, root, report):
    client = runtime.start()
    require(client.request("GET", "/api/status?include_sync=false")["locked"], "Fresh packaged runtime is not locked")
    require(client.request("GET", "/api/vaults")["vaults"] == [], "Fresh runtime unexpectedly contains an existing vault")
    password, vault_name = secrets.token_urlsafe(32), "packaged-smtp.cbox"
    client.request("POST", "/api/create", {"vault_path": vault_name, "password": password})
    services = client.request("PUT", "/api/services", {"enabled": True})
    require(services["enabled"] and services["running"] and services["authentication"] == "deployment-key",
            "Explicit isolated local background-service authorization failed")
    port = available_port()
    boxes = [client.request("POST", "/api/capture/mailboxes", {
        "name": "Packaged SMTP " + str(number), "host": "127.0.0.1", "port": port,
        "enabled": True, "allow_network": False}, expected=201) for number in (1, 2)]
    require(boxes[0]["username"] != boxes[1]["username"] and boxes[0]["password"] != boxes[1]["password"],
            "Shared-port capture accounts did not receive distinct AUTH credentials")
    for box in boxes:
        require(box["status"]["state"] == "running" and box["port"] == port and not box["allow_network"],
                "Shared loopback receive settings are not running")
    with smtplib.SMTP("127.0.0.1", port, timeout=5) as smtp:
        try:
            smtp.login(boxes[0]["username"], boxes[1]["password"])
        except smtplib.SMTPAuthenticationError as error:
            require(error.smtp_code == 535, "Mixed capture AUTH credentials failed unexpectedly")
        else:
            raise SmokeFailure("Shared SMTP endpoint accepted mixed account credentials")
    labels = ("original", "fixed", "historical", "automatic", "disabled", "cold")
    messages = {label: fixture(root, label) for label in labels}
    report["fixture_sha256"] = {label: item["sha256"] for label, item in messages.items()}
    report["checks"].append("Fresh encrypted vault; explicit isolated service identity; two shared-port accounts with distinct AUTH and mixed-credential rejection")
    with SMTPSink() as sink:
        for box, mode in zip(boxes, ("original", "fixed")):
            path = f"/api/outbound/accounts/{box['id']}/smtp"
            settings = {"host": "127.0.0.1", "port": sink.port, "tls": "loopback", "auth": "none", "timeout": 3,
                        "identities": [{"id": "primary", "address": SENDER, "name": "Synthetic relay", "signature": ""}],
                        "sent_enabled": False, "sent_tls": "loopback"}
            saved = client.request("PUT", path, settings)
            require(saved["host"] == "127.0.0.1" and saved["port"] == sink.port and saved["tls"] == "loopback",
                    "Outgoing account settings did not retain the owned sink")
            require(client.request("POST", path + "/test", {})["status"] == "connected",
                    "Packaged outgoing SMTP no-send connection test failed")
            saved_policy = save_policy(client, box, mode=mode)
            require(saved_policy["enabled"] and not saved_policy["automatic"], "Manual relay policy did not remain automatic-off")
        sink.quiet(0)
        for box, label in zip(boxes, ("original", "fixed")):
            submit(box, messages[label])
        captured = [inspect_capture(client, root, box, boxes[1-index], messages[label])
                    for index, (box, label) in enumerate(zip(boxes, ("original", "fixed")))]
        sink.quiet(0)
        for index, (box, event, mode) in enumerate(zip(boxes, captured, ("original", "fixed")), 1):
            release(client, box, event, mode)
            sink.wait_count(index)
        report["checks"].append("Packaged HTTP original MIME/envelope, HTML, CID and attachment byte parity; original/fixed manual relay preview, acceptance and idempotency")
        # A capture held before enable must never be backfilled by that edit.
        submit(boxes[0], messages["historical"])
        held = inspect_capture(client, root, boxes[0], boxes[1], messages["historical"])
        require(not (held.get("relay") or {}).get("job_id"), "Automatic-off capture unexpectedly acquired an outbox job")
        save_policy(client, boxes[0], automatic=True)
        sink.quiet(2)
        require(not (events(client, boxes[0], messages["historical"])[0].get("relay") or {}).get("job_id"),
                "Enabling automatic forwarding backfilled historical capture")
        client.request("POST", "/api/lock")
        require(client.request("GET", "/api/status?include_sync=false")["locked"], "Explicit owner lock failed")
        submit(boxes[0], messages["automatic"])
        sink.wait_count(3)
        client.request("POST", "/api/unlock", {"vault_path": vault_name, "password": password})
        automatic = inspect_capture(client, root, boxes[0], boxes[1], messages["automatic"])
        require((automatic.get("relay") or {}).get("job_id"), "Future automatic capture lacks a real outbox job")
        require(wait_job(client, automatic["relay"]["job_id"])["relay"]["automatic"], "Automatic delivery was not recorded as automatic")
        save_policy(client, boxes[0], automatic=False)
        submit(boxes[0], messages["disabled"])
        disabled = inspect_capture(client, root, boxes[0], boxes[1], messages["disabled"])
        require(not (disabled.get("relay") or {}).get("job_id"), "Automatic-off capture was queued for delivery")
        sink.quiet(3)
        save_policy(client, boxes[0], automatic=True)
        sink.quiet(3)
        report["checks"].append("Future-only automatic relay while owner locked; off retains new capture; enable/re-enable does not backfill history")
        # Restart the actual frozen process; its owned local identity must restore
        # SMTP authority before any owner unlock or API message access.
        client.request("POST", "/api/lock")
        runtime.stop()
        client = runtime.start()
        require(client.request("GET", "/api/status?include_sync=false")["locked"], "Cold runtime unexpectedly has an owner session")
        submit(boxes[0], messages["cold"])
        sink.wait_count(4)
        client.request("POST", "/api/unlock", {"vault_path": vault_name, "password": password})
        cold = inspect_capture(client, root, boxes[0], boxes[1], messages["cold"])
        require((cold.get("relay") or {}).get("job_id"), "Cold-start automatic capture lacks an outbox job")
        wait_job(client, cold["relay"]["job_id"])
        for label in ("historical", "disabled"):
            require(not (events(client, boxes[0], messages[label])[0].get("relay") or {}).get("job_id"),
                    "Cold restart or re-enable backfilled held historical capture")
        require(len(events(client, boxes[0])) == 5 and len(events(client, boxes[1])) == 1,
                "Reopened encrypted vault lost capture count or account isolation")
        for index, (box, label) in enumerate(zip(boxes, ("original", "fixed"))):
            inspect_capture(client, root, box, boxes[1-index], messages[label])
        sink.quiet(4)
        report["deliveries"] = [verify_delivery(root, delivery, messages[label], recipients)
            for delivery, label, recipients in zip(sink.messages(), ("original", "fixed", "automatic", "cold"),
                                                   (RELEASED, [FIXED], RELEASED, RELEASED))]
        report["checks"].append("Actual EXE cold restart restored capture/automatic relay before owner unlock; authenticated reopen retained six exact original captures")
        report["checks"].append("Exactly four real loopback deliveries; authorized SMTP envelopes, preserved original headers/MIME body/CID/attachments and removed stale Bcc/Return-Path")
        client.request("POST", "/api/lock")
    runtime.stop()
    vault_path = root / "vaults" / vault_name
    vault_bytes = vault_path.read_bytes()
    require(vault_bytes and not vault_bytes.startswith(b"SQLite format 3\x00"), "Packaged vault is plaintext SQLite")
    for path in (vault_path, Path(str(vault_path) + "-wal")):
        if path.exists():
            data = path.read_bytes()
            for sentinel in (b"Synthetic packaged encrypted body sentinel", password.encode(),
                             boxes[0]["password"].encode(), boxes[1]["password"].encode()):
                require(sentinel not in data, "Encrypted database/WAL contains a plaintext fixture secret/body")
    database = sqlite3.connect(vault_path.as_uri() + "?mode=ro", uri=True)
    try:
        try:
            database.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.DatabaseError:
            pass
        else:
            raise SmokeFailure("Standard SQLite could read the supposed encrypted packaged vault")
    finally:
        database.close()
    report["vault_sha256"] = file_digest(vault_path)
    report["message_count"] = 6
    report["checks"].append("Encrypted database/WAL lack plaintext fixture body/passwords; standard SQLite cannot read vault; authenticated packaged reopen succeeded")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", required=True, type=Path)
    parser.add_argument("--output-root", type=Path)
    args = parser.parse_args()
    require(sys.platform == "win32", "This check requires the Windows portable executable")
    executable = args.executable.resolve(strict=True)
    require(executable.name.lower() == "ogygia.exe", "Expected a built Ogygia.exe")
    root = (args.output_root or REPO / ".build" / ("packaged-smtp-" + uuid.uuid4().hex)).resolve()
    require(root.is_relative_to((REPO / ".build").resolve()), "Output must be a fresh directory inside repository .build")
    root.mkdir(parents=True, exist_ok=False)
    for directory in ("vaults", "logs", "profile", "runtime", "temp", "service"):
        (root / directory).mkdir()
    report = {"passed": False, "executable": str(executable), "executable_sha256": file_digest(executable),
              "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
              "working_tree_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO)),
              "harness_sha256": file_digest(Path(__file__)), "output_root": str(root), "checks": [],
              "limits": "Actual frozen EXE, embedded HTTP and loopback SMTP; no GUI/WebView or physical device interaction"}
    runtime, started = PackagedRuntime(executable, root), time.monotonic()
    try:
        report["package_tree"] = package_tree(executable.parent)
        exercise(runtime, root, report)
        require(package_tree(executable.parent) == report["package_tree"], "Portable package changed during SMTP smoke")
        report["passed"] = True
    except Exception as error:
        # Provider responses, credentials and API payloads never reach stdout,
        # exception traces or the shareable receipt, even for failed AUTH.
        report["error_type"] = type(error).__name__
        report["error"] = str(error) if isinstance(error, SmokeFailure) else "Unexpected harness/runtime error; inspect isolated runtime logs"
    finally:
        runtime.stop()
        report["child_pids"] = runtime.pids
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (root / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
