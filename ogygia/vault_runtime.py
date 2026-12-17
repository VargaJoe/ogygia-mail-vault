"""Concurrent request lifetimes and exclusive vault lifecycle operations.

Long SQLCipher calls run in workers. A request lease keeps an accepted handle
alive across owner lock/cache expiry; only opens and rekey are serialized.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from weakref import WeakValueDictionary


class VaultMaintenanceBusy(RuntimeError):
    pass


class VaultRuntime:
    def __init__(self):
        self.lock = threading.RLock()
        self.request_handles: ContextVar[list | None] = ContextVar("vault_request_handles", default=None)
        self._leases: dict[int, int] = {}
        self._path_leases: dict[str, int] = {}
        self._retired: dict[int, object] = {}
        self._opening: dict[str, int] = {}
        self._maintenance: set[str] = set()
        self._gates = WeakValueDictionary()

    @staticmethod
    def path(vault) -> str:
        return str(Path(vault.vault_path).resolve()).casefold()

    def lease(self, vault):
        handles = self.request_handles.get()
        with self.lock:
            path = self.path(vault)
            if path in self._maintenance:
                raise VaultMaintenanceBusy("Vault maintenance is in progress. Retry after it finishes.")
            if handles is not None and all(handle is not vault for handle in handles):
                handles.append(vault)
                self._leases[id(vault)] = self._leases.get(id(vault), 0) + 1
                self._path_leases[path] = self._path_leases.get(path, 0) + 1
        return vault

    def retire(self, vault) -> None:
        with self.lock:
            if self._leases.get(id(vault), 0):
                self._retired[id(vault)] = vault
                return
        vault.close()

    def release(self, handles: list) -> None:
        closing = []
        with self.lock:
            for vault in handles:
                identity, path = id(vault), self.path(vault)
                self._leases[identity] -= 1
                self._path_leases[path] -= 1
                if not self._leases[identity]:
                    del self._leases[identity]
                    retired = self._retired.pop(identity, None)
                    if retired is not None:
                        closing.append(retired)
                if not self._path_leases[path]:
                    del self._path_leases[path]
            handles.clear()
        for vault in closing:
            vault.close()

    @contextmanager
    def gate(self, name: str):
        with self.lock:
            gate = self._gates.get(name)
            if gate is None:
                gate = threading.RLock()
                self._gates[name] = gate
        with gate:
            yield

    @contextmanager
    def opening(self, vault):
        path = self.path(vault)
        with self.gate("open:" + path):
            with self.lock:
                self.lease(vault)
                self._opening[path] = self._opening.get(path, 0) + 1
            try:
                yield
            finally:
                with self.lock:
                    self._opening[path] -= 1
                    if not self._opening[path]:
                        del self._opening[path]

    @contextmanager
    def maintenance(self, vault):
        path = self.path(vault)
        own = sum(self.path(handle) == path for handle in self.request_handles.get() or [])
        with self.lock:
            if path in self._maintenance or self._opening.get(path) or self._path_leases.get(path, 0) > own:
                raise VaultMaintenanceBusy("Finish active vault requests before changing the master password.")
            self._maintenance.add(path)
        try:
            yield
        finally:
            with self.lock:
                self._maintenance.remove(path)


vault_runtime = VaultRuntime()


def serialized_vault_open(operation):
    @wraps(operation)
    def open_serially(vault, *args, **kwargs):
        with vault_runtime.opening(vault):
            return operation(vault, *args, **kwargs)
    return open_serially


def serialized_keyring_access(operation):
    @wraps(operation)
    def access_serially(keyring, *args, **kwargs):
        path = str(keyring.sidecar_path.resolve()).casefold()
        with vault_runtime.gate("keyring:" + path):
            return operation(keyring, *args, **kwargs)
    return access_serially
