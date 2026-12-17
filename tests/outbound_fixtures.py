"""Disposable SMTP/IMAP peers with per-test localhost certificates."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import socket
import socketserver
import ssl
import tempfile
import threading
import time
from pathlib import Path

def write_test_certificate(certificate: Path, private_key: Path) -> None:
    """Create an ephemeral key in the caller's temporary test directory."""
    executable = shutil.which("openssl")
    if not executable and os.name == "nt":
        git = shutil.which("git")
        if git:
            for parent in Path(git).resolve().parents:
                bundled = parent / "usr" / "bin" / "openssl.exe"
                if bundled.is_file():
                    executable = str(bundled)
                    break
    if not executable:
        raise RuntimeError("The TLS tests require OpenSSL 1.1.1 or later on PATH or Git for Windows.")
    subprocess.run([
        executable, "req", "-x509", "-nodes", "-newkey", "ec",
        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-keyout", str(private_key), "-out", str(certificate),
    ], check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


class SocketSink:
    def __init__(self, tls="loopback"):
        self.tls = tls
        self.commands = []
        self.messages = []
        self.errors = []
        self.upgraded_connections = []
        self._directory = tempfile.TemporaryDirectory(prefix="ogygia-outbound-test-")
        certificate = Path(self._directory.name) / "public-test-certificate.pem"
        private_key = Path(self._directory.name) / "public-test-private-key.pem"
        write_test_certificate(certificate, private_key)
        self.server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_context.load_cert_chain(str(certificate), str(private_key))
        self.client_context = ssl.create_default_context(cafile=str(certificate))
        sink = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                connection = self.request
                connection.settimeout(3)
                try:
                    if sink.tls == "ssl":
                        connection = sink.server_context.wrap_socket(connection, server_side=True)
                    sink.handle(connection)
                except (ConnectionError, OSError, ssl.SSLError):
                    # Untrusted-certificate tests deliberately close the handshake.
                    pass
                except Exception as exc:
                    sink.errors.append(type(exc).__name__)
                finally:
                    connection.close()

        self.server = _TCPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        for connection in self.upgraded_connections:
            connection.close()
        self._directory.cleanup()

    @staticmethod
    def send(connection, data):
        connection.sendall(data if isinstance(data, bytes) else data.encode("ascii"))


class SMTPSink(SocketSink):
    def __init__(self, *, tls="loopback", advertise_starttls=True, auth_code=235,
                 mail_code=250, rcpt_codes=None, data_code=250, pre_data_code=354,
                 disconnect=None, noop_code=250, delays=None):
        super().__init__(tls)
        self.advertise_starttls = advertise_starttls
        self.auth_code = auth_code
        self.mail_code = mail_code
        self.rcpt_codes = rcpt_codes or {}
        self.data_code = data_code
        self.pre_data_code = pre_data_code
        self.disconnect = disconnect
        self.noop_code = noop_code
        self.authenticated = False
        self.delays = delays or {}

    def settings(self, **overrides):
        return {"host": "localhost", "port": self.port, "tls": self.tls,
                "auth": "none", "timeout": 2, **overrides}

    def handle(self, connection):
        stream = connection.makefile("rb")
        self.send(connection, "220 public disposable Ogygia test sink\r\n")
        while True:
            line = stream.readline(65536)
            if not line:
                return
            text = line.decode("ascii").rstrip("\r\n")
            command, _, argument = text.partition(" ")
            command = command.upper()
            # Authentication bytes are intentionally not captured in fixtures.
            self.commands.append((command, "" if command == "AUTH" else argument))
            if command in self.delays:
                time.sleep(self.delays[command])
            if self.disconnect == command.lower():
                return
            if command == "EHLO":
                extensions = ["localhost", "AUTH PLAIN"]
                if self.advertise_starttls:
                    extensions.append("STARTTLS")
                self.send(connection, "".join("250" + (" " if i == len(extensions)-1 else "-") + ext + "\r\n"
                                              for i, ext in enumerate(extensions)))
            elif command == "HELO":
                self.send(connection, "250 hello\r\n")
            elif command == "STARTTLS":
                self.send(connection, "220 ready\r\n")
                stream.close()
                connection = self.server_context.wrap_socket(connection, server_side=True)
                self.upgraded_connections.append(connection)
                stream = connection.makefile("rb")
            elif command == "AUTH":
                self.authenticated = self.auth_code == 235
                self.send(connection, f"{self.auth_code} private-provider-password-hint\r\n")
            elif command == "NOOP":
                self.send(connection, f"{self.noop_code} private-provider-diagnostic\r\n")
            elif command == "MAIL":
                self.send(connection, f"{self.mail_code} private-provider-mail-diagnostic\r\n")
            elif command == "RCPT":
                address = re.search(r"<([^>]*)>", argument).group(1)
                code = self.rcpt_codes.get(address, 250)
                self.send(connection, f"{code} private-provider-recipient-diagnostic\r\n")
            elif command == "DATA":
                self.send(connection, f"{self.pre_data_code} private-provider-data-diagnostic\r\n")
                if self.pre_data_code != 354:
                    continue
                if self.disconnect == "during_data":
                    # No final acknowledgement; the sender cannot infer acceptance.
                    connection.shutdown(socket.SHUT_RDWR)
                    return
                chunks = []
                while True:
                    part = stream.readline(65536)
                    if not part:
                        return
                    if part == b".\r\n":
                        break
                    chunks.append(part[1:] if part.startswith(b"..") else part)
                self.messages.append(b"".join(chunks))
                if self.disconnect == "after_data":
                    return
                self.send(connection, f"{self.data_code} private-provider-message-diagnostic\r\n")
            elif command == "QUIT":
                self.send(connection, "221 bye\r\n")
                return
            else:
                self.send(connection, "500 unexpected command\r\n")


class IMAPSink(SocketSink):
    def __init__(self, *, tls="loopback", login_ok=True, select_ok=True,
                 search_ok=True, append_ok=True, disconnect_after_append=False, delays=None,
                 advertise_starttls=True):
        super().__init__(tls)
        self.login_ok = login_ok
        self.select_ok = select_ok
        self.search_ok = search_ok
        self.append_ok = append_ok
        self.disconnect_after_append = disconnect_after_append
        self.delays = delays or {}
        self.advertise_starttls = advertise_starttls

    def account(self, **overrides):
        return {"imap_host": "localhost", "imap_port": self.port,
                "imap_user": "disposable-test-user", "imap_pass": "public-test-password",
                "use_ssl": self.tls == "ssl", **overrides}

    def settings(self, **overrides):
        return {"sent_enabled": True, "sent_folder": "Sent Messages",
                "sent_tls": self.tls, "timeout": 2, **overrides}

    def handle(self, connection):
        stream = connection.makefile("rb")
        self.send(connection, "* OK disposable IMAP fixture\r\n")
        while True:
            line = stream.readline(65536)
            if not line:
                return
            tag, command, *rest = line.decode("ascii").rstrip("\r\n").split(" ", 2)
            command = command.upper()
            argument = rest[0] if rest else ""
            self.commands.append((command, "" if command == "LOGIN" else argument))
            if command in self.delays:
                time.sleep(self.delays[command])
            if command == "CAPABILITY":
                tls = " STARTTLS" if self.advertise_starttls else ""
                self.send(connection, f"* CAPABILITY IMAP4rev1{tls}\r\n{tag} OK capabilities\r\n")
            elif command == "STARTTLS":
                self.send(connection, f"{tag} OK ready\r\n")
                stream.close()
                connection = self.server_context.wrap_socket(connection, server_side=True)
                self.upgraded_connections.append(connection)
                stream = connection.makefile("rb")
            elif command == "LOGIN":
                self.send(connection, f"{tag} {'OK' if self.login_ok else 'NO'} private-imap-auth-diagnostic\r\n")
            elif command in {"SELECT", "EXAMINE"}:
                if self.select_ok:
                    self.send(connection, f"* {len(self.messages)} EXISTS\r\n{tag} OK selected\r\n")
                else:
                    self.send(connection, f"{tag} NO private-imap-folder-diagnostic\r\n")
            elif command == "UID":
                if self.search_ok:
                    target = re.search(r'"(<[^>]+>)"', argument).group(1).encode("ascii")
                    matches = [str(i+1) for i, message in enumerate(self.messages)
                               if b"Message-ID: " + target + b"\r\n" in message]
                    self.send(connection, f"* SEARCH {' '.join(matches)}\r\n{tag} OK searched\r\n")
                else:
                    self.send(connection, f"{tag} NO private-imap-search-diagnostic\r\n")
            elif command == "APPEND":
                size = int(re.search(r"\{(\d+)\}$", argument).group(1))
                self.send(connection, "+ send literal\r\n")
                message = stream.read(size)
                if len(message) != size:
                    return
                if stream.read(2) != b"\r\n":
                    raise AssertionError("missing literal terminator")
                if self.append_ok:
                    self.messages.append(message)
                if self.disconnect_after_append:
                    # Retain the copy while losing the tagged APPEND acknowledgement.
                    self.disconnect_after_append = False
                    return
                self.send(connection, f"{tag} {'OK' if self.append_ok else 'NO'} private-imap-append-diagnostic\r\n")
            elif command == "LOGOUT":
                self.send(connection, f"* BYE bye\r\n{tag} OK logged out\r\n")
                return
            else:
                self.send(connection, f"{tag} BAD unexpected command\r\n")
