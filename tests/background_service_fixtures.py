"""Loopback peers and a real server process for service-lifecycle acceptance."""
from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from outbound_fixtures import SocketSink


class SyncIMAPSink(SocketSink):
    """A small wire-level mailbox, deliberately independent of SyncEngine."""
    def __init__(self):
        super().__init__(tls="loopback")
        self.mail_lock = threading.Lock()

    def add(self, raw):
        with self.mail_lock:
            self.messages.append(raw)

    def handle(self, connection):
        with connection.makefile("rb") as stream:
            self.send(connection, "* OK disposable service IMAP fixture\r\n")
            while line := stream.readline(65536):
                tag, command, *rest = line.decode("ascii").rstrip("\r\n").split(" ", 2)
                command = command.upper()
                argument = rest[0] if rest else ""
                self.commands.append((command, "" if command == "LOGIN" else argument))
                with self.mail_lock:
                    messages = list(self.messages)
                if command == "CAPABILITY":
                    self.send(connection, f"* CAPABILITY IMAP4rev1\r\n{tag} OK capabilities\r\n")
                elif command == "LOGIN":
                    self.send(connection, f"{tag} OK logged in\r\n")
                elif command == "LIST":
                    self.send(connection, f'* LIST (\\HasNoChildren) "/" "INBOX"\r\n{tag} OK listed\r\n')
                elif command in {"SELECT", "EXAMINE"}:
                    self.send(connection, f"* FLAGS (\\Seen \\Flagged)\r\n* {len(messages)} EXISTS\r\n* OK [UIDVALIDITY 700] stable fixture\r\n{tag} OK selected\r\n")
                elif command == "UID" and argument.upper().startswith("SEARCH "):
                    self.send(connection, f"* SEARCH {' '.join(str(n) for n in range(1, len(messages)+1))}\r\n{tag} OK searched\r\n")
                elif command == "UID" and argument.upper().startswith("FETCH "):
                    uid = int(argument.split()[1])
                    raw = messages[uid-1]
                    self.send(connection, f"* {uid} FETCH (UID {uid} FLAGS () BODY[] {{{len(raw)}}}\r\n")
                    self.send(connection, raw)
                    self.send(connection, f")\r\n{tag} OK fetched\r\n")
                elif command == "FETCH":
                    first = int(re.match(r"(\d+)", argument).group(1))
                    for uid in range(first, len(messages)+1):
                        self.send(connection, f"* {uid} FETCH (UID {uid})\r\n")
                    self.send(connection, f"{tag} OK fetched\r\n")
                elif command == "LOGOUT":
                    self.send(connection, f"* BYE bye\r\n{tag} OK logged out\r\n")
                    return
                else:
                    raise AssertionError(f"Unexpected fixture IMAP command: {command}")


class ServerProcess:
    def __init__(self, directory, *, desktop_mode=False):
        self.directory = Path(directory)
        self.desktop_mode = desktop_mode
        self.process = None
        self.log = None
        self.client = None
        self.runs = 0

    def start(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.runs += 1
        self.log_path = self.directory / f"server-{self.runs}.log"
        self.log = self.log_path.open("wb")
        env = dict(os.environ, OGYGIA_VAULT_DIR=str(self.directory), OGYGIA_SESSION_TTL="2",
                   OGYGIA_COOKIE_SECURE="0", OGYGIA_DESKTOP_MODE="1" if self.desktop_mode else "0", OGYGIA_INITIAL_VAULT="",
                   PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
        # This identity must be isolated even when the developer has configured
        # another deployment in their own environment.
        env["OGYGIA_SERVICE_IDENTITY"] = str(self.directory / ".ogygia-service" / "identity.json")
        launcher = (
            "import sys,threading,uvicorn;"
            "server=uvicorn.Server(uvicorn.Config('ogygia.server:app',host='127.0.0.1',port=int(sys.argv[1]),log_level='warning'));"
            "threading.Thread(target=lambda:(sys.stdin.readline(),setattr(server,'should_exit',True)),daemon=True).start();"
            "server.run()")
        self.process = subprocess.Popen(
            [sys.executable, "-u", "-c", launcher, str(port)], stdin=subprocess.PIPE,
            cwd=Path(__file__).resolve().parents[1], env=env, stdout=self.log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15)
        deadline = time.monotonic()+20
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError("Server exited during startup: " + self.log_path.read_text(errors="replace")[-3000:])
            try:
                if self.client.get("/api/status?include_sync=false").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(.1)
        raise AssertionError("Real HTTP server did not become ready: " + self.log_path.read_text(errors="replace")[-3000:])

    def stop(self):
        if self.client:
            self.client.close()
            self.client = None
        if self.process:
            # Request normal uvicorn shutdown, then create an entirely fresh
            # process on restart. stdin works on Windows without a visible
            # console or injecting OS-wide Ctrl+C events into other tasks.
            if self.process.poll() is None:
                self.process.stdin.write(b"stop\n")
                self.process.stdin.flush()
            try:
                self.process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=15)
                raise AssertionError("uvicorn did not shut down gracefully")
            finally:
                self.process.stdin.close()
            self.process = None
        if self.log:
            self.log.close()
            self.log = None
