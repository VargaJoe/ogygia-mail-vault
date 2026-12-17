"""Deployment-owned background authority. No interactive session is retained.

The deployment key is outside vault backups. Vault passwords are sealed to its
public key; Windows protects the private key with CurrentUser DPAPI, headless
Unix uses an owner-only file. A restored vault requires explicit enrollment.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

from nacl.public import PrivateKey, SealedBox

from .storage import OgygiaStorage, VaultKeyring
from .vault_runtime import vault_runtime

logger = logging.getLogger(__name__)
MAX_VAULTS = 32


class BackgroundServices:
    def __init__(self):
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._vaults = {}
        self._bindings = {}
        self._credentials = {}
        self._directory = None
        self._retry_at = 0
        self._retry_cursor = 0
        self._mode = "local" if os.getenv("OGYGIA_DESKTOP_MODE") == "1" else "server"

    def configure(self, directory):
        self._directory = Path(directory).resolve()

    @property
    def mode(self):
        return self._mode

    @property
    def _envelope_name(self):
        return "local_background_service" if self.mode == "local" else "background_service"

    def _registry(self, data):
        # A server enrollment is never consent to unattended local access,
        # even when both deployments share an identity file and vault path.
        return data.setdefault("local_vaults" if self.mode == "local" else "vaults", {})

    def _local_consent(self, path, envelope):
        if not envelope.get("enabled"):
            return False
        try:
            identity = self._identity()
            if not identity:
                return False
            data, private = identity
            return bool(self._registry(data).get(path) == envelope.get("binding")
                        and envelope.get("pubkey") == base64.b64encode(bytes(private.public_key)).decode())
        except Exception:
            # An unreadable or different identity must never cause owner
            # login to silently replace/re-enroll unattended local access.
            return False

    @staticmethod
    def _path(vault):
        return os.path.normcase(str(Path(vault.vault_path).resolve()))

    def _dispatch_gate(self, path):
        return vault_runtime.gate("background-dispatch:" + self.mode + ":" + path)

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    @property
    def identity_path(self):
        configured = os.getenv("OGYGIA_SERVICE_IDENTITY")
        return Path(configured).expanduser().resolve() if configured else self._directory / ".ogygia-service" / "identity.json"

    def _identity(self, *, create=False):
        path = self.identity_path
        if not path.exists():
            if not create:
                return None
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            private = base64.b64encode(bytes(PrivateKey.generate())).decode()
            protection = "file-mode-0600"
            if os.name == "nt":
                from .client_settings import _protect_secret
                private = _protect_secret(private, "ogygia-background-service-v1")
                protection = "windows-dpapi"
            data = {"version": 1, "protection": protection, "private_key": private, "vaults": {}}
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return self._identity()
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
        if path.is_symlink() or not path.is_file():
            raise ValueError("Service identity must be a regular protected file")
        if os.name != "nt" and path.stat().st_mode & 0o077:
            raise PermissionError("Service identity must have mode 0600")
        data = json.loads(path.read_text(encoding="utf-8"))
        if (data.get("version") != 1 or not isinstance(data.get("vaults"), dict)
                or not isinstance(data.get("local_vaults", {}), dict)):
            raise ValueError("Unsupported service identity version")
        raw = data["private_key"]
        if data["protection"] == "windows-dpapi":
            from .client_settings import _unprotect_secret
            raw = _unprotect_secret(raw, "ogygia-background-service-v1")
        elif os.name == "nt" or data["protection"] != "file-mode-0600":
            raise ValueError("Unsupported service identity protection")
        return data, PrivateKey(base64.b64decode(raw, validate=True))

    def _save_identity(self, data):
        path = self.identity_path
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def enroll(self, vault, *, enabled=None, refresh=False):
        """Called by authenticated owner setup; disabled services stay disabled.

        Restore writes a disabled envelope so merely logging into a restored
        vault cannot activate its copied jobs. Explicit enabled=True is required.
        """
        path = self._path(vault)
        with self._dispatch_gate(path), self._lock:
            if self.mode == "local" and enabled is None:
                sidecar = vault._keyring._ensure_sidecar()
                envelope = sidecar.get(self._envelope_name, {})
                if not self._local_consent(path, envelope):
                    if sidecar.get("restored_keys_disabled") and not envelope.get("owner_activated"):
                        return self.status(vault)
                    # Manual unlock permits this process to finish accepted
                    # work, without creating any identity or sealed password.
                    self._attach_memory(vault, refresh=refresh)
                    return self.status(vault)
            if enabled is False:
                # Revocation must work even when the deployment key is lost or
                # unreadable. It only needs the authenticated owner's keyring.
                with vault_runtime.gate("keyring:" + str(vault._keyring.sidecar_path.resolve()).casefold()):
                    sidecar = vault._keyring._ensure_sidecar()
                    envelope = sidecar.setdefault(self._envelope_name, {})
                    if self.mode == "local":
                        # Opting out removes this mode's recoverable password;
                        # the independent server envelope is left untouched.
                        activated = envelope.get("owner_activated", False)
                        envelope.clear()
                        if activated:
                            envelope["owner_activated"] = True
                    envelope["enabled"] = False
                    envelope["revision"] = uuid.uuid4().hex
                    vault._keyring.save(sidecar)
                self._detach(path)
                vault.stop_search_index()
                return self.status(vault)
            data, private = self._identity(create=True)
            registry = self._registry(data)
            if path not in registry and len(registry) >= MAX_VAULTS:
                raise ValueError("Deployment service vault limit reached")
            with vault_runtime.gate("keyring:" + str(vault._keyring.sidecar_path.resolve()).casefold()):
                sidecar = vault._keyring._ensure_sidecar()
                envelope = sidecar.get(self._envelope_name, {})
                if enabled is None and envelope.get("enabled") is False:
                    return self.status(vault)
                if (not refresh and enabled is None and path in self._vaults
                        and envelope.get("enabled") and envelope.get("binding") == registry.get(path)
                        and envelope.get("sealed_password") == self._credentials.get(path)):
                    return self.status(vault)
                binding = registry.setdefault(path, uuid.uuid4().hex)
                envelope = {"enabled": bool(True if enabled is None else enabled), "binding": binding,
                            "revision": uuid.uuid4().hex,
                            "pubkey": base64.b64encode(bytes(private.public_key)).decode(),
                            "sealed_password": base64.b64encode(SealedBox(private.public_key).encrypt(vault._password.encode())).decode()}
                if self.mode == "local":
                    envelope["owner_activated"] = True
                sidecar[self._envelope_name] = envelope
                vault._keyring.save(sidecar)
                self._save_identity(data)
            self._detach(path)
            if envelope["enabled"]:
                self._attach(path, private, binding)
            else:
                vault.stop_search_index()
            return self.status(vault)

    def status(self, vault):
        envelope = vault._keyring._ensure_sidecar().get(self._envelope_name, {})
        path = self._path(vault)
        running = path in self._vaults
        enabled = self._local_consent(path, envelope) if self.mode == "local" else bool(envelope.get("enabled"))
        authentication = "deployment-key" if enabled else "none"
        if running and str(self._bindings.get(path, "")).startswith("process-memory:"):
            authentication = "process-memory"
        return {"mode": self.mode, "enabled": enabled,
                "running": running, "authentication": authentication, "requires_owner_session": False}

    def _attach_memory(self, owner, *, refresh=False):
        path = self._path(owner)
        sidecar = owner._keyring._ensure_sidecar()
        credential = (sidecar.get("password_generation"), sidecar.get(self._envelope_name, {}).get("revision"))
        if (not refresh and path in self._vaults and self._credentials.get(path) == credential
                and str(self._bindings.get(path, "")).startswith("process-memory:")):
            return
        if path not in self._vaults and len(self._vaults) >= MAX_VAULTS:
            raise ValueError("Process service vault limit reached")
        self._detach(path)
        vault = OgygiaStorage(path)
        try:
            vault.open(owner._password)
            from .sync_jobs import sync_jobs
            binding = "process-memory:" + uuid.uuid4().hex
            self._vaults[path] = vault
            self._bindings[path] = binding
            self._credentials[path] = credential
            sync_jobs.register_service(vault, validator=lambda: self._authorized(path, binding, credential))
        except BaseException:
            self._detach(path)
            vault.close()
            raise

    def _attach(self, path, private, binding):
        if not Path(path).is_file() or Path(path).parent.resolve() != self._directory:
            return
        if path not in self._vaults and len(self._vaults) >= MAX_VAULTS:
            raise ValueError("Process service vault limit reached")
        ring = VaultKeyring(Path(path))
        envelope = ring.load().get(self._envelope_name, {})
        if not envelope.get("enabled") or envelope.get("binding") != binding:
            return
        password = SealedBox(private).decrypt(base64.b64decode(envelope["sealed_password"])).decode()
        vault = OgygiaStorage(path)
        try:
            vault.open(password)
            from .sync_jobs import sync_jobs
            credential = envelope["sealed_password"]
            sync_jobs.register_service(vault, validator=lambda: self._authorized(path, binding, credential))
            self._vaults[path] = vault
            self._bindings[path] = binding
            self._credentials[path] = credential
        except BaseException:
            vault.close()
            raise

    def _authorized(self, path, binding, credential=None):
        try:
            sidecar = VaultKeyring(Path(path)).load()
            value = sidecar.get(self._envelope_name, {})
            if str(binding).startswith("process-memory:"):
                return bool(self.mode == "local" and self._bindings.get(path) == binding
                            and credential == (sidecar.get("password_generation"), value.get("revision")))
            return bool(value.get("enabled") and value.get("binding") == binding and
                        (credential is None or value.get("sealed_password") == credential))
        except (OSError, ValueError):
            return False

    def _detach(self, path, *, shutdown=False):
        vault = self._vaults.pop(path, None)
        self._bindings.pop(path, None)
        self._credentials.pop(path, None)
        if vault:
            from .sync_jobs import sync_jobs
            sync_jobs.unregister_service(vault)
            vault.stop_search_index(timeout=None if shutdown else 15)
            vault_runtime.retire(vault)

    def _dispatch_current(self, path, vault, binding, credential):
        """Check one exact registration while its per-vault dispatch gate is held."""
        with self._lock:
            if (self._vaults.get(path) is not vault or self._bindings.get(path) != binding
                    or self._credentials.get(path) != credential):
                return False
            if self._authorized(path, binding, credential):
                return True
            self._detach(path)
            return False

    def start(self, directory):
        self.configure(directory)
        with self._lock:
            try:
                identity = self._identity()
            except Exception as exc:
                # Never replace an unreadable deployment key. Interactive
                # access stays available for the owner to diagnose/recover it.
                logger.error("Deployment service identity unavailable (%s)", type(exc).__name__)
                identity = None
        if identity:
            data, private = identity
            for path, binding in list(self._registry(data).items())[:MAX_VAULTS]:
                try:
                    with self._dispatch_gate(path), self._lock:
                        self._attach(path, private, binding)
                except Exception as exc:
                    logger.error("Background vault startup unavailable (%s)", type(exc).__name__)
        with self._lock:
            self._stop.clear()
            if not self._thread or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="ogygia-background", daemon=True)
                self._thread.start()

    def tick(self):
        from .archive_transfer import advance_pending
        from .outbound_service import outbound_service
        with self._lock:
            snapshots = [(path, vault, self._bindings[path], self._credentials[path])
                         for path, vault in self._vaults.items()]
        for path, vault, binding, credential in snapshots:
            handles = []
            token = vault_runtime.request_handles.set(handles)
            try:
                with self._dispatch_gate(path):
                    if not self._dispatch_current(path, vault, binding, credential):
                        continue
                    vault_runtime.lease(vault)
                # Archive batches can outlive Disable. They already passed
                # acceptance; do not hold dispatch or manager locks over them.
                advance_pending(vault)
                with self._dispatch_gate(path):
                    if not self._dispatch_current(path, vault, binding, credential):
                        continue
                    # The gate linearizes worker acceptance with Disable.
                    # SMTP itself runs independently in the worker pool.
                    outbound_service.tick(vault)
                with self._dispatch_gate(path):
                    if not self._dispatch_current(path, vault, binding, credential):
                        continue
                    vault.start_search_index()
            except Exception as exc:
                logger.warning("Background tick deferred (%s)", type(exc).__name__)
            finally:
                vault_runtime.release(handles)
                vault_runtime.request_handles.reset(token)
        # Healthy work runs first. Retry at most one missing vault per pass so
        # several busy/opening vaults cannot monopolize dispatch or shutdown.
        retry = None
        with self._lock:
            if time.monotonic() >= self._retry_at:
                self._retry_at = time.monotonic() + 5
                try:
                    identity = self._identity()
                    if identity:
                        data, private = identity
                        pending = [(path, binding) for path, binding in list(self._registry(data).items())[:MAX_VAULTS]
                                   if path not in self._vaults]
                        if pending:
                            path, binding = pending[self._retry_cursor % len(pending)]
                            self._retry_cursor += 1
                            retry = (path, private, binding)
                except Exception as exc:
                    logger.warning("Background vault authentication/open deferred (%s)", type(exc).__name__)
        if retry:
            path, private, binding = retry
            try:
                with self._dispatch_gate(path), self._lock:
                    if path not in self._vaults:
                        self._attach(path, private, binding)
            except Exception as exc:
                logger.warning("Background vault authentication/open deferred (%s)", type(exc).__name__)
        from .capture_service import smtp_capture
        try:
            smtp_capture.tick(self)
        except Exception as exc:
            logger.warning("SMTP capture reconciliation deferred (%s)", type(exc).__name__)

    def capture_registrations(self):
        """Exact registrations, with no interactive session or owner fallback."""
        from functools import partial
        with self._lock:
            return [(vault, partial(self._capture_operation, path, vault,
                                   self._bindings[path], self._credentials[path]))
                    for path, vault in self._vaults.items()]

    def _capture_operation(self, path, vault, binding, credential, operation):
        handles = []
        token = vault_runtime.request_handles.set(handles)
        try:
            # The encrypted commit and explicit Disable linearize on the same
            # gate. Disable waits for a transaction already accepted here; a
            # stale session cannot begin a transaction after Disable returns.
            with self._dispatch_gate(path):
                if self._stop.is_set() or not self._dispatch_current(path, vault, binding, credential):
                    raise PermissionError("Capture service authority is unavailable.")
                vault_runtime.lease(vault)
                return operation(vault)
        finally:
            vault_runtime.release(handles)
            vault_runtime.request_handles.reset(token)

    def _loop(self):
        while not self._stop.wait(0.25):
            self.tick()

    def stop(self):
        self._stop.set()
        if self._thread:
            # Desktop exit waits for the bounded in-flight batch to release
            # its SQLCipher handles; it must not abandon a daemon worker.
            self._thread.join()
        from .capture_service import smtp_capture
        smtp_capture.shutdown()
        with self._lock:
            paths = list(self._vaults)
        for path in paths:
            with self._dispatch_gate(path), self._lock:
                self._detach(path, shutdown=True)


background_services = BackgroundServices()
