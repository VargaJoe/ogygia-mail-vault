"""Short-lived desktop OAuth grants. Only an authenticated owner can redeem one."""
from __future__ import annotations

import base64
import hashlib
import imaplib
import secrets
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from .mail_oauth import PROVIDERS, OAuthError, bind, client_id, exchange, imap_auth, validate_account
from .vault_runtime import vault_runtime

_lock = threading.Lock()
_pending = {}


class CallbackServer(TCPServer):
    """Interrupt incomplete requests on cancellation, including slow headers."""
    active = None

    def finish_request(self, request, client_address):
        self.active = request
        try:
            if not self.flow.stop.is_set():
                super().finish_request(request, client_address)
        finally:
            self.active = None

    def interrupt(self):
        active = self.active
        if active is not None:
            try:
                active.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle_error(self, request, client_address):
        # A browser can leave mid-response. Keep callback data out of tracebacks.
        pass


class Callback(BaseHTTPRequestHandler):
    timeout = 2

    def log_message(self, *args):
        # The request line contains a single-use authorization code.
        pass

    def do_GET(self):
        flow = self.server.flow
        uri = urlsplit(self.path)
        query = parse_qs(uri.query)
        if (self.headers.get("Host") != urlsplit(flow.redirect).netloc or uri.path != "/"
                or query.get("state") != [flow.state] or flow.code is not None
                or time.monotonic() >= flow.deadline):
            self.send_error(400)
            return
        codes = query.get("code", [])
        flow.code = codes[0] if len(codes) == 1 and "error" not in query else ""
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(b"Return to Ogygia Mail Vault to finish signing in. You may close this tab.")


class Flow:
    def __init__(self, account, provider):
        validate_account(account, provider)
        self.provider = provider
        self.app_id = client_id(provider)
        self.account = {k: account[k] for k in ("id", "auth_revision", "imap_user", "imap_host",
                                                "imap_port", "use_ssl", "oauth_provider")}
        self.state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(64)
        self.identity = secrets.token_urlsafe(24)
        self.deadline = time.monotonic() + 300
        self.code = None
        self.stop = threading.Event()
        self.redeeming = False
        self.listener = CallbackServer(("127.0.0.1", 0), Callback)
        self.listener.timeout = 0.25
        self.listener.flow = self
        host = "127.0.0.1" if provider == "gmail" else "localhost"
        self.redirect = f"http://{host}:{self.listener.socket.getsockname()[1]}/"
        self.thread = threading.Thread(target=self.listen, name="ogygia-oauth", daemon=True)

    def start_url(self):
        spec = PROVIDERS[self.provider]
        digest = hashlib.sha256(self.verifier.encode("ascii")).digest()
        params = dict(client_id=self.app_id, response_type="code", scope=spec.scope,
                      state=self.state, redirect_uri=self.redirect, code_challenge_method="S256",
                      code_challenge=base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="))
        if self.provider == "gmail":
            params.update(access_type="offline", prompt="consent")
        return spec.authorize + "?" + urlencode(params)

    def listen(self):
        try:
            with self.listener:
                while not self.stop.is_set() and self.code is None and time.monotonic() < self.deadline:
                    self.listener.handle_request()
            self.stop.wait(max(0, self.deadline - time.monotonic()))
        finally:
            self.listener.flow = None
            with _lock:
                for key, flow in list(_pending.items()):
                    if flow is self and not self.redeeming:
                        del _pending[key]


def cancel(session=None, identity=None):
    with _lock:
        if identity is not None and (session not in _pending or _pending[session].identity != identity):
            return
        flows = [_pending.pop(key) for key in list(_pending) if session is None or session == key]
    for flow in flows:
        flow.stop.set()
        flow.listener.interrupt()
        flow.thread.join()


def start(session, account, provider):
    cancel(session)
    with _lock:
        if len(_pending) >= 16 or session in _pending:
            raise OAuthError("Another sign-in is pending. Try again later.")
        try:
            flow = Flow(account, provider)
        except OSError:
            raise OAuthError("Could not start the local sign-in callback.") from None
        try:
            flow.thread.start()
        except RuntimeError:
            flow.listener.server_close()
            raise OAuthError("Could not start the local sign-in callback.") from None
        _pending[session] = flow
        return {"url": flow.start_url(), "flow": flow.identity}


def _verify(flow, access):
    # A provider may authorize a different browser account. Verify mailbox access
    # before discarding the existing credential, without selecting any folders.
    try:
        with imaplib.IMAP4_SSL(PROVIDERS[flow.provider].imap, 993, timeout=10,
                               ssl_context=ssl.create_default_context()) as imap:
            imap_auth(imap, flow.account["imap_user"], access)
    except (OSError, imaplib.IMAP4.error):
        raise OAuthError("Could not verify the selected mailbox. Check the user and IMAP access.") from None


def finish(session, vault, account_id, identity, current_vault):
    with _lock:
        flow = _pending.get(session)
        if (not flow or flow.identity != identity or flow.account["id"] != account_id
                or time.monotonic() >= flow.deadline):
            raise OAuthError("Sign-in expired. Start again.")
        if flow.code is None:
            return {"status": "waiting"}
        if flow.redeeming:
            raise OAuthError("Sign-in is already being completed.")
        # Keep a cancellable reservation until the credential change commits.
        flow.redeeming = True
        flow.stop.set()
    try:
        flow.thread.join()
        if not flow.code:
            raise OAuthError("Sign-in was declined.")
        tokens = exchange(flow.provider, flow.app_id, grant_type="authorization_code",
                          code=flow.code, code_verifier=flow.verifier, redirect_uri=flow.redirect)
        _check_current(session, flow)
        _verify(flow, tokens[0])
        with vault_runtime.gate("session:" + session):
            if current_vault() is not vault:
                raise OAuthError("Vault session changed.")
            from .local_sync_api import mutation_guard
            with mutation_guard(vault):
                _check_current(session, flow)
                bind(vault, flow.account, flow.provider, flow.app_id, tokens)
        return {"status": "connected", "provider": flow.provider}
    finally:
        with _lock:
            if _pending.get(session) is flow:
                del _pending[session]


def _check_current(session, flow):
    with _lock:
        if _pending.get(session) is not flow or time.monotonic() >= flow.deadline:
            raise OAuthError("Sign-in expired or was cancelled.")
