"""Per-user desktop profiles with opt-in DPAPI or Linux Secret Service login storage."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import logging
import os
import re
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


_CONFIG_VERSION = 2
_MAX_URL_LENGTH = 2048
_MAX_FIELD_LENGTH = 255
_DPAPI_DESCRIPTION = "Ogygia remote vault login credential"
_DPAPI_PREFIX = b"ogygia-remote-profile-v1\0"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
logger = logging.getLogger(__name__)


class ClientSettingsError(ValueError):
    """Raised when a client profile cannot be validated or protected."""


def default_client_profile_path() -> Path:
    """Return the settings file owned by the current operating-system user."""
    configured = os.getenv("LOCALAPPDATA") if sys.platform == "win32" else None
    if configured:
        base_dir = Path(configured).expanduser()
    elif sys.platform == "win32":
        base_dir = Path.home() / "AppData" / "Local"
    else:
        base_dir = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base_dir.resolve() / "Ogygia" / "client-profile.json"


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_ulong),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _normalise_server_url(value: object) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw or len(raw) > _MAX_URL_LENGTH:
        raise ClientSettingsError("Enter a valid Ogygia server URL.")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ClientSettingsError("The Ogygia server URL must use HTTP or HTTPS.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ClientSettingsError("The Ogygia server URL cannot contain credentials, a query, or a fragment.")
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))


def _bounded_text(value: object, label: str) -> str:
    text = str(value or "").strip()
    if len(text) > _MAX_FIELD_LENGTH:
        raise ClientSettingsError(f"{label} is too long.")
    return text


def _credential_kind(value: object) -> str:
    kind = "owner" if value is None else value
    if not isinstance(kind, str) or kind not in {"owner", "agent"}:
        raise ClientSettingsError("Invalid remote credential kind.")
    return kind


def _profile_id(server_url: str, vault_name: str, credential_kind: str = "owner") -> str:
    # Keep owner entropy stable so version-1 DPAPI profiles remain readable.
    if credential_kind == "owner":
        value = f"{server_url}\0{vault_name}".encode("utf-8")
    else:
        value = b"ogygia-agent-profile-v2\0" + json.dumps(
            [server_url, vault_name, credential_kind], ensure_ascii=False
        ).encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def _make_blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data)
    blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    return blob, buffer


def _protect_secret(secret: str, profile_id: str) -> str:
    if sys.platform.startswith("linux"):
        from ogygia.linux_credentials import protect_secret

        return protect_secret(secret, profile_id)
    if sys.platform != "win32":
        raise ClientSettingsError("Protected credential storage is unavailable on this platform.")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_bool
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    input_blob, input_buffer = _make_blob(secret.encode("utf-8"))
    entropy_blob, entropy_buffer = _make_blob(_DPAPI_PREFIX + profile_id.encode("ascii"))
    output_blob = _DataBlob()
    try:
        if not crypt32.CryptProtectData(
            ctypes.byref(input_blob),
            _DPAPI_DESCRIPTION,
            ctypes.byref(entropy_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(output_blob),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        encrypted = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return base64.b64encode(encrypted).decode("ascii")
    except OSError as exc:
        raise ClientSettingsError("Windows could not protect the saved credential.") from exc
    finally:
        # Keep the input buffers alive until CryptProtectData returns.
        del input_buffer, entropy_buffer
        if output_blob.pbData:
            kernel32.LocalFree(output_blob.pbData)


def _unprotect_secret(protected: str, profile_id: str) -> str:
    if sys.platform.startswith("linux"):
        from ogygia.linux_credentials import unprotect_secret

        return unprotect_secret(protected, profile_id)
    if sys.platform != "win32":
        raise ClientSettingsError("Protected credential storage is unavailable on this platform.")

    try:
        encrypted = base64.b64decode(protected, validate=True)
    except (ValueError, TypeError) as exc:
        raise ClientSettingsError("The saved credential is invalid.") from exc

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_bool
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    input_blob, input_buffer = _make_blob(encrypted)
    entropy_blob, entropy_buffer = _make_blob(_DPAPI_PREFIX + profile_id.encode("ascii"))
    output_blob = _DataBlob()
    try:
        if not crypt32.CryptUnprotectData(
            ctypes.byref(input_blob),
            None,
            ctypes.byref(entropy_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(output_blob),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(output_blob.pbData, output_blob.cbData).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ClientSettingsError("Windows could not unlock the saved credential.") from exc
    finally:
        del input_buffer, entropy_buffer
        if output_blob.pbData:
            kernel32.LocalFree(output_blob.pbData)


class ClientProfileStore:
    """Read and write the most recently successful remote connection profile."""

    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self._lock = threading.Lock()

    def load(self) -> dict[str, object] | None:
        with self._lock:
            try:
                payload = json.loads(self.config_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
            except (OSError, json.JSONDecodeError, TypeError):
                return None

            profile = payload.get("remote_profile") if isinstance(payload, dict) else None
            if not isinstance(profile, dict):
                return None
            try:
                server_url = _normalise_server_url(profile.get("server_url"))
                vault_name = _bounded_text(profile.get("vault_name"), "Vault name")
                dns_server = _bounded_text(profile.get("dns_server"), "DNS server")
                credential_kind = _credential_kind(profile.get("credential_kind"))
            except ClientSettingsError:
                return None

            result: dict[str, object] = {
                "server_url": server_url,
                "vault_name": vault_name,
                "dns_server": dns_server,
                "credential_kind": credential_kind,
                "trusted": False,
            }
            protected = profile.get("protected_credential")
            if protected is None and credential_kind == "owner":
                protected = profile.get("protected_password")
            profile_id = _profile_id(server_url, vault_name, credential_kind)
            if isinstance(protected, str) and protected:
                try:
                    secret = _unprotect_secret(protected, profile_id)
                    if secret:
                        result["password" if credential_kind == "owner" else "api_key"] = secret
                        result["trusted"] = True
                except ClientSettingsError:
                    # Copying this per-user profile to another Windows account or
                    # machine is expected to make a CurrentUser DPAPI blob unreadable.
                    pass
            return result

    def save(self, values: object) -> dict[str, object]:
        # Protect and replace inside the same lock as load/forget. A slow DPAPI
        # write must finish before a later forget can remove the profile.
        with self._lock:
            return self._save_locked(values)

    def _save_locked(self, values: object) -> dict[str, object]:
        if not isinstance(values, dict):
            raise ClientSettingsError("Invalid remote connection profile.")

        server_url = _normalise_server_url(values.get("server_url"))
        vault_name = _bounded_text(values.get("vault_name"), "Vault name")
        dns_server = _bounded_text(values.get("dns_server"), "DNS server")
        credential_kind = _credential_kind(values.get("credential_kind"))
        remember_login = (
            values.get("remember_login") is True
            if "remember_login" in values
            else values.get("trust_password") is True
        )
        secret = values.get("password" if credential_kind == "owner" else "api_key")

        profile: dict[str, object] = {
            "server_url": server_url,
            "vault_name": vault_name,
            "dns_server": dns_server,
            "credential_kind": credential_kind,
        }
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        if remember_login:
            if not isinstance(secret, str) or not secret:
                raise ClientSettingsError("A login credential is required to remember this login.")
            profile["protected_credential"] = _protect_secret(
                secret, _profile_id(server_url, vault_name, credential_kind)
            )

        payload = {"version": _CONFIG_VERSION, "remote_profile": profile}
        encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        temporary_path = self.config_path.with_suffix(self.config_path.suffix + ".tmp")
        try:
            temporary_path.write_text(encoded, encoding="utf-8")
            # Remove the previous external item before discarding its reference.
            # If the keyring is locked/unavailable the old profile remains so
            # Forget can be retried, rather than silently orphaning a credential.
            self._delete_external_credentials()
            os.replace(temporary_path, self.config_path)
        except Exception:
            self._delete_external_profile(profile)
            raise
        finally:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass

        return {
            "server_url": server_url,
            "vault_name": vault_name,
            "dns_server": dns_server,
            "credential_kind": credential_kind,
            "trusted": remember_login,
        }

    @staticmethod
    def _delete_external_profile(profile: object) -> None:
        if not sys.platform.startswith("linux") or not isinstance(profile, dict):
            return
        protected = profile.get("protected_credential")
        if not isinstance(protected, str) or not re.fullmatch(r"secret-service-v1:[0-9a-f]{32}", protected):
            return
        try:
            profile_id = _profile_id(
                _normalise_server_url(profile.get("server_url")),
                _bounded_text(profile.get("vault_name"), "Vault name"),
                _credential_kind(profile.get("credential_kind")),
            )
        except ClientSettingsError:
            # Corrupt metadata cannot identify a bound keyring item. Permit
            # forgetting it; orphaned items can be removed in the keyring UI.
            return
        from ogygia.linux_credentials import delete_secret

        delete_secret(protected, profile_id)

    def _delete_external_credentials(self) -> None:
        try:
            payload = json.loads(self.config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if isinstance(payload, dict):
            self._delete_external_profile(payload.get("remote_profile"))

    def forget(self) -> None:
        with self._lock:
            self._delete_external_credentials()
            try:
                self.config_path.unlink()
            except FileNotFoundError:
                pass


class DesktopClientApi:
    """Small pywebview bridge; it is not exposed by the remote HTTP server."""

    def __init__(self, store: ClientProfileStore):
        self._store = store

    def load_remote_profile(self) -> dict[str, object] | None:
        profile = self._store.load()
        logger.info("Desktop remote profile loaded (found=%s).", profile is not None)
        return profile

    def save_remote_profile(self, values: object) -> dict[str, object]:
        profile = self._store.save(values)
        logger.info("Desktop remote profile saved (trusted=%s).", profile["trusted"])
        return profile

    def forget_remote_profile(self) -> dict[str, bool]:
        self._store.forget()
        logger.info("Desktop remote profile forgotten.")
        return {"ok": True}
