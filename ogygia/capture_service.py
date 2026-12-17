"""Optional, capture-only SMTP listeners owned by background service authority.

No message bytes leave this module except into SQLCipher. SMTP success is sent
only after the encrypted transaction returns. Every MAIL/DATA rechecks the exact
service registration and mailbox revision; logout is never a revocation.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import smtplib
import socket
import ssl
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import EmailMessage
from email import policy
from types import MappingProxyType

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, AuthResult, LoginPassword

from .vault_runtime import vault_runtime

logger = logging.getLogger(__name__)


class _SuppressSMTPProtocolLog(logging.Filter):
    def filter(self, record):
        return False


# aiosmtpd writes envelope commands at INFO and complete DATA lines at DEBUG.
# Its exception text can also contain client data. Never propagate those shared
# protocol records into the plaintext desktop/server logs; this module reports
# only its own authored status messages and exception types.
logging.getLogger("mail.log").addFilter(_SuppressSMTPProtocolLog())

MAX_LISTENERS = 32
MAX_CONNECTIONS = 32


def _tls_context():
    cert = os.getenv("OGYGIA_CAPTURE_TLS_CERT")
    key = os.getenv("OGYGIA_CAPTURE_TLS_KEY")
    if not cert and not key:
        return None
    if not cert or not key:
        raise ValueError("Configure both capture TLS certificate and key.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


@dataclass(frozen=True)
class _CaptureSelection:
    """One authenticated authority/revision, without retaining its credential."""
    mailbox_id: int
    revision: int
    max_message_bytes: int
    operation: Callable

    def current(self, vault):
        config = vault.capture_get(self.mailbox_id)
        if not config["enabled"] or config["revision"] != self.revision:
            raise PermissionError("Capture mailbox settings changed.")
        return config


@dataclass(frozen=True)
class _CaptureRoute:
    key: tuple
    config: Mapping
    operation: Callable

    def select(self):
        return _CaptureSelection(self.config["id"], self.config["revision"],
                                 self.config["max_message_bytes"], self.operation)


class CaptureHandler:
    def __init__(self, routes):
        self.replace_routes(routes)

    def replace_routes(self, routes):
        # A controller survives individual mailbox changes. Each AUTH sees one
        # complete catalog; already authenticated sessions retain their own
        # exact operation/revision and never switch to a replacement route.
        self.routes = tuple(routes)

    def authenticate(self, server, session, envelope, mechanism, auth_data):
        selected = None
        if isinstance(auth_data, LoginPassword):
            matches = [route for route in self.routes
                       if (hmac.compare_digest(auth_data.login, route.config["username"].encode())
                           & hmac.compare_digest(auth_data.password, route.config["password"].encode()))]
            # Historical capture-N usernames and copied vaults can collide.
            # Never choose a vault by discovery order, or fall back to another
            # authority after a matching registration fails live validation.
            if len(matches) == 1:
                candidate = matches[0].select()
                try:
                    candidate.operation(candidate.current)
                    selected = candidate
                except Exception:
                    pass
        valid = selected is not None
        if valid:
            session.capture_selection = selected
            # SIZE and streaming DATA bounds belong to this authenticated
            # mailbox, even when another mailbox on the endpoint is larger.
            server.data_size_limit = selected.max_message_bytes
        # Do not retain or log password/auth_data on the SMTP session.
        return AuthResult(success=valid, handled=False, auth_data=None,
                          message=None if valid else "535 5.7.8 Invalid capture credential")

    async def handle_MAIL(self, server, session, envelope, address, mail_options):
        selected = getattr(session, "capture_selection", None)
        try:
            if selected is None:
                raise PermissionError("Capture authentication is required.")
            await asyncio.to_thread(selected.operation, selected.current)
        except Exception:
            return "451 4.7.0 Capture service unavailable"
        envelope.mail_from = address
        envelope.mail_options.extend(mail_options)
        return "250 2.1.0 Sender accepted for capture"

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if len(envelope.rcpt_tos) >= 100:
            return "452 4.5.3 Too many recipients"
        if len(address) > 320:
            return "553 5.1.3 Recipient too long"
        # Every original recipient is captured locally, regardless of any
        # separate delivery policy applied after the encrypted acceptance.
        envelope.rcpt_tos.append(address)
        envelope.rcpt_options.extend(rcpt_options)
        return "250 2.1.5 Recipient accepted for capture"

    async def handle_DATA(self, server, session, envelope):
        selected = getattr(session, "capture_selection", None)
        def commit(vault):
            selected.current(vault)
            return vault.capture_accept(selected.mailbox_id, envelope.original_content,
                                        envelope.mail_from, list(envelope.rcpt_tos),
                                        expected_revision=selected.revision)
        try:
            if selected is None:
                raise PermissionError("Capture authentication is required.")
            event = await asyncio.to_thread(selected.operation, commit)
        except PermissionError:
            return "451 4.7.0 Capture authority revoked"
        except (ValueError, KeyError):
            return "452 4.3.1 Capture limit or configuration rejected the message"
        except Exception as exc:
            # SQL errors can contain user data. Publish only the exception type.
            logger.warning("SMTP capture commit failed (%s)", type(exc).__name__)
            return "451 4.3.0 Encrypted storage unavailable; message not accepted"
        return f"250 2.0.0 Captured event {event['id']}"


class CaptureSMTP(SMTP):
    """Bound concurrent message buffers across all listeners in this process."""
    def connection_made(self, transport):
        # STARTTLS reuses this protocol and invokes connection_made again for
        # its upgraded transport. It is still the same admitted TCP socket.
        if self._capture_slot:
            return super().connection_made(transport)
        self._capture_slot = self._capture_manager.acquire_connection()
        if not self._capture_slot:
            transport.write(b"421 4.3.2 Capture connection limit reached\r\n")
            transport.close()
            return
        super().connection_made(transport)

    def connection_lost(self, exc):
        if self._capture_slot:
            self._capture_slot = False
            try:
                super().connection_lost(exc)
            finally:
                self._capture_manager.release_connection()


class CaptureController(Controller):
    def __init__(self, manager, *args, **kwargs):
        self.manager = manager
        super().__init__(*args, **kwargs)

    def factory(self):
        settings = dict(self.SMTP_kwargs)
        settings["data_size_limit"] = max((route.config["max_message_bytes"]
                                           for route in self.handler.routes),
                                          default=settings["data_size_limit"])
        smtp = CaptureSMTP(self.handler, **settings)
        smtp._capture_manager = self.manager
        smtp._capture_slot = False
        return smtp

    def _trigger_server(self):
        # aiosmtpd probes the bind address. Windows cannot connect to a
        # wildcard destination, although the listener itself bound correctly.
        if self.hostname not in {"0.0.0.0", "::"}:
            return super()._trigger_server()
        host = "::1" if self.hostname == "::" else "127.0.0.1"
        with socket.create_connection((host, self.port), timeout=1) as probe:
            probe.recv(1024)


class CaptureService:
    def __init__(self):
        self._control = threading.RLock()
        self._connections_lock = threading.Lock()
        self._connections = 0
        self._listeners = {}
        self._routes = {}
        self._errors = {}
        self._retry_at = {}
        self._prune_at = {}

    def acquire_connection(self):
        with self._connections_lock:
            if self._connections >= MAX_CONNECTIONS:
                return False
            self._connections += 1
            return True

    def release_connection(self):
        with self._connections_lock:
            self._connections -= 1

    @staticmethod
    def key(vault, mailbox_id):
        return vault_runtime.path(vault), int(mailbox_id)

    @staticmethod
    def endpoint(config):
        return config["host"], config["port"]

    def tick(self, services):
        """Called outside service/dispatch locks; joins never hold those locks."""
        # Serialize discovery with application as well as controller shutdown.
        # Otherwise a delayed old snapshot could replace a newer revision or
        # recreate a listener after service shutdown completed.
        with self._control:
            self._tick_locked(services)

    def _tick_locked(self, services):
        desired = {}
        for vault, operation in services.capture_registrations():
            try:
                configs = operation(lambda handle: [handle.capture_get(m["id"], private=True)
                                                     for m in handle.capture_list()])
            except Exception:
                continue
            for config in configs:
                if config["enabled"]:
                    key = self.key(vault, config["id"])
                    desired[key] = _CaptureRoute(key, MappingProxyType(dict(config)), operation)
        grouped = {}
        for route in desired.values():
            grouped.setdefault(self.endpoint(route.config), []).append(route)
        self._routes = desired
        transport = (os.getenv("OGYGIA_CAPTURE_TLS_CERT"), os.getenv("OGYGIA_CAPTURE_TLS_KEY"))
        for endpoint, entry in list(self._listeners.items()):
            routes = grouped.get(endpoint, ())
            if not routes or entry["transport"] != transport:
                entry["handler"].replace_routes(())
                entry["controller"].stop(no_assert=True)
                del self._listeners[endpoint]
            else:
                entry["handler"].replace_routes(routes)
        for endpoint in list(self._retry_at):
            if endpoint not in grouped:
                self._errors.pop(endpoint, None)
                self._retry_at.pop(endpoint, None)
        for key in list(self._prune_at):
            if key not in desired:
                self._prune_at.pop(key, None)
        now = time.monotonic()
        # The bound applies to sockets, not mailboxes sharing those sockets.
        # Existing listeners are cheap; only one bind/start attempt per tick.
        attempted = False
        for endpoint, routes in grouped.items():
            if endpoint not in self._listeners and now >= self._retry_at.get(endpoint, 0) and not attempted:
                attempted = True
                self._start(endpoint, routes, transport)
            if endpoint in self._listeners:
                for route in routes:
                    if now >= self._prune_at.get(route.key, 0):
                        self._prune_at[route.key] = now + 60
                        try:
                            route.operation(lambda handle: handle.capture_prune(route.config["id"]))
                        except Exception as exc:
                            logger.warning("SMTP capture retention deferred (%s)", type(exc).__name__)

    def _start(self, endpoint, routes, transport):
        self._retry_at[endpoint] = time.monotonic() + 5
        if len(self._listeners) >= MAX_LISTENERS:
            self._errors[endpoint] = {"state": "listener_limit", "message": "Process capture listener limit reached (32)."}
            return
        try:
            tls = _tls_context()
            network = not ipaddress.ip_address(endpoint[0]).is_loopback
            if network and (not all(route.config.get("allow_network") for route in routes) or tls is None):
                raise ValueError("Network capture requires explicit opt-in and deployment STARTTLS.")
        except Exception:
            self._errors[endpoint] = {"state": "tls_unavailable", "message": "Configure capture STARTTLS certificate and key before network reception."}
            return
        handler = CaptureHandler(routes)
        controller = CaptureController(self, handler, hostname=endpoint[0], port=endpoint[1],
            ready_timeout=2, data_size_limit=max(route.config["max_message_bytes"] for route in routes), decode_data=False,
            enable_SMTPUTF8=True, auth_required=True, auth_require_tls=network,
            authenticator=handler.authenticate, tls_context=tls, require_starttls=network,
            timeout=30, command_call_limit=1000, ident="Ogygia capture-only SMTP")
        try:
            controller.start()
        except Exception:
            controller.stop(no_assert=True)
            self._errors[endpoint] = {"state": "port_unavailable", "message": "Capture bind failed; check the host and port for conflicts."}
            return
        self._listeners[endpoint] = {"controller": controller, "handler": handler, "transport": transport}
        self._errors.pop(endpoint, None)

    def reconcile(self, vault):
        from .services import background_services
        # Configuration edits should retry immediately, including fixing a port.
        with self._control:
            for route in self._routes.values():
                if route.key[0] == vault_runtime.path(vault):
                    self._retry_at[self.endpoint(route.config)] = 0
        self.tick(background_services)

    def status(self, vault, mailbox_id):
        config = vault.capture_get(mailbox_id)
        if not config["enabled"]:
            return {"state": "disabled", "message": "SMTP capture is disabled."}
        key = self.key(vault, mailbox_id)
        from .services import background_services
        if not background_services.status(vault)["running"]:
            return {"state": "service_unavailable", "message": "Background service authority is unavailable. Enable it or unlock this local app."}
        with self._control:
            endpoint = self.endpoint(config)
            entry = self._listeners.get(endpoint)
            routes = entry["handler"].routes if entry else ()
            selected = next((route for route in routes
                             if route.key == key and route.config["revision"] == config["revision"]), None)
            if selected:
                if sum(route.config["username"] == selected.config["username"]
                       and route.config["password"] == selected.config["password"] for route in routes) != 1:
                    return {"state": "credential_conflict", "message": "Capture credentials match multiple mailboxes on this SMTP endpoint. Rotate this mailbox credential."}
                return {"state": "running", "message": "Receiving test mail on the Ogygia host."}
            return self._errors.get(endpoint, {"state": "starting", "message": "Capture listener is starting."})

    def self_test(self, vault, mailbox_id):
        self.reconcile(vault)
        config = vault.capture_get(mailbox_id, private=True)
        state = self.status(vault, mailbox_id)
        if state["state"] != "running":
            raise ValueError(state["message"])
        host = config["host"]
        if ipaddress.ip_address(host).is_unspecified:
            host = "::1" if ":" in host else "127.0.0.1"
        run = "self-test-" + uuid.uuid4().hex
        message = EmailMessage(policy=policy.SMTP)
        message["From"], message["To"] = "sender@ogygia.test", "recipient@ogygia.test"
        message["Subject"] = "Ogygia SMTP capture connection test"
        message["X-Ogygia-Test-Run"] = run
        message.set_content("This synthetic message travelled through the real SMTP listener into the encrypted vault.")
        try:
            with smtplib.SMTP(host, config["port"], timeout=10) as smtp:
                smtp.ehlo()
                if smtp.has_extn("starttls"):
                    # A locally configured test certificate is trusted only for
                    # this same-host diagnostic, never for an external target.
                    context = ssl.create_default_context(cafile=os.getenv("OGYGIA_CAPTURE_TLS_CERT"))
                    smtp.starttls(context=context)
                    smtp.ehlo()
                smtp.login(config["username"], config["password"])
                smtp.sendmail(message["From"], [message["To"], "bcc@ogygia.test"], message.as_bytes())
        except Exception:
            raise ValueError("SMTP connection/authentication or encrypted capture failed. Check listener status and TLS hostname.") from None
        events = vault.capture_query(mailbox_id, run_id=run)
        if not events:
            raise ValueError("SMTP accepted but the capture event could not be read.")
        return events[0]

    def shutdown(self):
        with self._control:
            for entry in self._listeners.values():
                entry["handler"].replace_routes(())
                entry["controller"].stop(no_assert=True)
            self._listeners.clear()
            self._routes.clear()
            self._errors.clear()
            self._retry_at.clear()
            self._prune_at.clear()


smtp_capture = CaptureService()
