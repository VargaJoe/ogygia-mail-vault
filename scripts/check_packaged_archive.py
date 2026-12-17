"""Exercise archive HTTP flows in the actual Windows portable executable.

Run with the standard library only:
  python scripts/check_packaged_archive.py --executable .build/RUN/dist/Ogygia/Ogygia.exe

Each run preserves disposable synthetic fixtures, encrypted vaults, logs and a
credential-free report under a fresh .build/packaged-archive-* directory. This
checks served UI bytes and real HTTP behavior, not WebView clicks or Android.
"""
from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import io
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from package_provenance import package_tree
from email import policy
from email.message import EmailMessage


REPO = Path(__file__).resolve().parents[1]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def digest(content):
    return hashlib.sha256(content).hexdigest()


class Client:
    def __init__(self, url, token=None):
        self.url = url
        self.token = token
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            urllib.request.ProxyHandler({}),
        )

    def request(self, method, path, data=None, content_type=None, expected=200):
        headers = {}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode()
            content_type = "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            response = self.opener.open(req, timeout=30)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            body = response.read()
            require(response.status == expected,
                    f"{method} {path} returned {response.status}; expected {expected}")
            if "application/json" in response.headers.get("Content-Type", ""):
                return json.loads(body)
            return body


def fixture(number):
    message = EmailMessage(policy=policy.SMTP)
    message["Subject"] = f"Packaged archive smoke Árvíztűrő {number}"
    message["From"] = "sender@example.test"
    message["To"] = "recipient@example.test"
    message["Message-ID"] = f"<packaged-{number}@example.test>"
    message.set_content(f"Synthetic packaged archive fixture {number}\nFrom body line\n")
    message.add_attachment(bytes(range(256)), maintype="application",
                           subtype="octet-stream", filename="fixture.bin")
    return message.as_bytes()


def advance(client, prefix, kind, job):
    for _ in range(12):
        if job["status"] not in {"previewing", "importing", "exporting"}:
            return job
        job = client.request("POST", f"{prefix}/archive/{kind}/{job['id']}/advance", {"batch_size": 10})
    raise RuntimeError("Archive job did not finish within bounded advances")


def import_eml(client, prefix, account, raw, *, duplicate=False):
    path = prefix + "/archive/imports"
    job = client.request("POST", path, {"format": "eml", "filename": "fixture.eml",
        "bytes": len(raw), "sha256": digest(raw), "account_id": account, "folder": "Imported"})
    path += "/" + job["id"]
    # Two chunks and an identical retry exercise the actual resumable HTTP path.
    split = len(raw) // 2
    client.request("PUT", path + "/chunks?offset=0", raw[:split], "application/octet-stream")
    client.request("PUT", path + "/chunks?offset=0", raw[:split], "application/octet-stream")
    client.request("PUT", path + f"/chunks?offset={split}", raw[split:], "application/octet-stream")
    job = advance(client, prefix, "imports", client.request("POST", path + "/preview"))
    require(job["status"] == "ready" and job["sha256"] == digest(raw), "Import preview/hash failed")
    require(job["duplicates"] == int(duplicate) and job["new"] == int(not duplicate), "Unexpected dedup preview")
    job = advance(client, prefix, "imports", client.request("POST", path + "/commit"))
    require(job["status"] == "completed" and job["imported"] == int(not duplicate), "Import commit failed")
    return job


def export_eml(client, prefix, expected_raw, output):
    job = client.request("POST", prefix + "/archive/exports", {"filters": {"all_folders": True}})
    job = advance(client, prefix, "exports", job)
    require(job["status"] == "completed", "Archive export failed")
    found = []
    for part in job["parts"]:
        content = client.request("GET", prefix + part["download_url"])
        require(digest(content) == part["sha256"], "Export part SHA256 mismatch")
        (output / part["filename"]).write_bytes(content)
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            manifest = json.loads(archive.read("ogygia-export.json"))
            for item in manifest["messages"]:
                raw = archive.read(item["filename"])
                require(digest(raw) == item["sha256"], "Export MIME SHA256 mismatch")
                require(item["provenance"] == "original", "Original MIME provenance was lost")
                found.append(raw)
    require(sorted(found) == sorted(expected_raw), "Exported MIME differs from imported originals")


def multipart(backup, password):
    boundary = "ogygia-smoke-" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"backup_password\"\r\n\r\n{password}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"backup.zip\"\r\n"
            "Content-Type: application/zip\r\n\r\n").encode()
    return body + backup + f"\r\n--{boundary}--\r\n".encode(), "multipart/form-data; boundary=" + boundary


def exercise(url, root):
    owner = Client(url)
    ui = owner.request("GET", "/")
    require(ui == (REPO / "ogygia/static/index.html").read_bytes(), "Packaged frontend differs from current built UI")
    require(b"archiveImportPreview" in ui and b"archiveRestoreCommit" in ui, "Archive UI missing from package")
    css = owner.request("GET", "/static/app.css")
    require(css == (REPO / "ogygia/static/app.css").read_bytes(), "Packaged styles differ from source")
    password, backup_password, restored_password = (secrets.token_urlsafe(24) for _ in range(3))
    owner.request("POST", "/api/create", {"vault_path": "source.cbox", "password": password})
    accounts = [owner.request("POST", "/api/accounts", {"name": f"Fixture {i}",
        "imap_host": "offline.invalid", "imap_user": f"fixture{i}@example.test"})["account_id"] for i in (1, 2)]
    raw_a, raw_b = fixture(1), fixture(2)
    for number, raw in enumerate((raw_a, raw_b), 1):
        (root / f"fixture-{number}.eml").write_bytes(raw)
    import_eml(owner, "/api", accounts[0], raw_a)
    import_eml(owner, "/api", accounts[0], raw_a, duplicate=True)
    remote_login = Client(url).request("POST", "/api/client/unlock", {
        "vault_path": "source.cbox", "password": password, "client_name": "Packaged synthetic remote owner"})
    remote = Client(url, remote_login["access_token"])
    require(len(remote.request("GET", "/api/client/bootstrap")["accounts"]) == 2, "Remote owner bootstrap failed")
    import_eml(remote, "/api", accounts[1], raw_b)
    require(owner.request("GET", "/api/messages?all_folders=true")["total"] == 2, "Local owner message count failed")
    require(remote.request("GET", "/api/messages?all_folders=true")["total"] == 2, "Remote owner message count failed")
    for label, client in (("local", owner), ("remote", remote)):
        directory = root / (label + "-export")
        directory.mkdir()
        export_eml(client, "/api", [raw_a, raw_b], directory)
    key = owner.request("POST", "/api/api-keys", {"name": "Packaged scoped fixture", "permissions": "read,import",
        "account_ids": str(accounts[0])})
    agent = Client(url, key["key"])
    agent.request("GET", "/agent/client/bootstrap")
    agent.request("POST", "/agent/archive/imports", {"format": "eml", "filename": "denied.eml",
        "bytes": len(raw_b), "account_id": accounts[1], "folder": "Imported"}, expected=403)
    agent_dir = root / "agent-export"
    agent_dir.mkdir()
    export_eml(agent, "/agent", [raw_a], agent_dir)
    backup = remote.request("POST", "/api/backups", {"backup_password": backup_password}, expected=201)
    require(backup["encrypted"] and backup["status"] == "verified", "Encrypted backup was not verified")
    package = remote.request("GET", f"/api/backups/{backup['id']}/download")
    require(digest(package) == backup["sha256"], "Backup package SHA256 mismatch")
    (root / "encrypted-backup.zip").write_bytes(package)
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        require(not archive.read("vault.cbox").startswith(b"SQLite format 3"), "Backup vault is plaintext SQLite")
    body, content_type = multipart(package, backup_password)
    validated = remote.request("POST", "/api/restores/validate", body, content_type, expected=201)
    require(validated["status"] == "validated", "Restore validation failed")
    require(not (root / "vaults/restored.cbox").exists(), "Validation created a restore target before explicit commit")
    restored = remote.request("POST", f"/api/restores/{validated['id']}/commit", {
        "vault_name": "restored.cbox", "backup_password": backup_password, "new_password": restored_password})
    require(restored["status"] == "committed", "Explicit new-vault restore failed")
    restored_client = Client(url)
    restored_client.request("POST", "/api/unlock", {"vault_path": "restored.cbox", "password": restored_password})
    require(len(restored_client.request("GET", "/api/accounts")["accounts"]) == 2, "Restored accounts differ")
    require(restored_client.request("GET", "/api/messages?all_folders=true")["total"] == 2, "Restored message count differs")
    restored_dir = root / "restored-export"
    restored_dir.mkdir()
    export_eml(restored_client, "/api", [raw_a, raw_b], restored_dir)
    return {"checks": ["packaged UI byte parity", "cookie owner import/chunk retry/hash/dedup",
        "bearer remote owner import/list/export", "scoped agent export and account denial",
        "encrypted backup SHA256", "validate without target creation", "explicit new-vault restore",
        "restored accounts/count/original MIME byte parity"], "ui_sha256": digest(ui), "message_count": 2}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", required=True, type=Path)
    parser.add_argument("--output-root", type=Path)
    args = parser.parse_args()
    require(sys.platform == "win32", "This check requires the Windows portable executable")
    executable = args.executable.resolve(strict=True)
    require(executable.name.lower() == "ogygia.exe", "Expected a built Ogygia.exe")
    root = (args.output_root or REPO / ".build" / ("packaged-archive-" + uuid.uuid4().hex)).resolve()
    require(root.is_relative_to(REPO / ".build"), "Output must be a fresh directory inside repository .build")
    root.mkdir(parents=True, exist_ok=False)
    for directory in ("vaults", "logs", "profile", "runtime", "temp"):
        (root / directory).mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("OGYGIA_")}
    env.update({"OGYGIA_DESKTOP_SMOKE_TEST": "1", "OGYGIA_DESKTOP_SMOKE_HOLD_SECONDS": "120",
        "OGYGIA_VAULT_DIR": str(root / "vaults"), "OGYGIA_LOG_DIR": str(root / "logs"),
        "LOCALAPPDATA": str(root / "profile"), "APPDATA": str(root / "profile"),
        "TEMP": str(root / "temp"), "TMP": str(root / "temp")})
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    report = {"passed": False, "executable": str(executable), "executable_sha256": digest(executable.read_bytes()),
              "output_root": str(root), "limits": "HTTP and served assets; no WebView interaction or physical Android"}
    report["package_tree"] = package_tree(executable.parent)
    process = None
    started = time.monotonic()
    try:
        process = subprocess.Popen([str(executable)], cwd=root / "runtime", env=env,
            startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        report["child_pid"] = process.pid
        log_path = root / "logs/ogygia.log"
        url = None
        for _ in range(200):
            require(process.poll() is None, "Packaged executable exited before external checks; rebuild with smoke hold support")
            log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            match = re.search(r"Opening desktop window at (http://127\.0\.0\.1:\d+);", log)
            if match:
                url = match.group(1)
                break
            time.sleep(0.1)
        require(url is not None, "Packaged embedded server did not become ready within 20 seconds")
        report.update(exercise(url, root))
        require(package_tree(executable.parent) == report["package_tree"], "Portable package changed during archive smoke")
        report["passed"] = True
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        if process is not None and process.poll() is None:
            # Popen retains the handle of exactly the process this run created;
            # no PID lookup, name matching or unrelated-process termination.
            process.terminate()
            process.wait(timeout=10)
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (root / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
