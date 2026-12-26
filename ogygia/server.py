"""
ogygia.server - FastAPI backend for Ogygia Mail Vault.

Acts as a bridge between the encrypted .cbox vault file and the portable web UI.
Interactive owner sessions, scoped agent keys and deployment service credentials
authenticate separately. Owner logout controls interactive access; authorized
background work and agent access have independent connection lifetimes.

Multi-account: IMAP credentials are stored inside the vault (per
account). Sync works per-account or all-at-once.
"""

from __future__ import annotations

import asyncio
import anyio
import hashlib
import ipaddress
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from ogygia import __version__, oauth_login
from ogygia.storage import InvalidPasswordError, OgygiaStorage, StorageError, VaultLockedError
from ogygia.sync import SyncEngine
from ogygia.vault_runtime import VaultMaintenanceBusy, vault_runtime
from ogygia.vault_requests import VaultRequestRoute
from ogygia.permissions import PERMISSIONS
from ogygia.local_write import LocalMutationResult
from ogygia.workspace_api import (
    AccountsResponse, ActionResponse, AttachmentsResponse, FilterCreatedResponse, FiltersResponse, FoldersResponse,
    JobRequest, LabelsChangedResponse, LabelsResponse, MessageContent, MessageDetail, MessageSummary,
    SyncStartedResponse, SyncStatusResponse, ThreadResponse, TotalResponse, WorkspaceContext, install_routes,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pydantic request/response models
# ---------------------------------------------------------------------------


class UnlockRequest(BaseModel):
    password: str
    vault_path: str | None = None


class ClientUnlockRequest(UnlockRequest):
    """Unlock request for API clients that cannot use the owner UI cookie."""

    client_name: str = "Ogygia Client"


class CreateVaultRequest(BaseModel):
    password: str
    vault_path: str | None = None


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class AccountRequest(BaseModel):
    name: str | None = None
    imap_host: str
    imap_port: int = 993
    imap_user: str
    imap_pass: str = ""
    idle_enabled: bool = False
    use_ssl: bool = True
    sync_mark_read: bool = False
    sync_archive: bool = False
    max_messages: int = 200
    enabled: bool = True
    sync_folders: str = ""
    mailbox_roles: dict[str, str] = {}


class AccountUpdateRequest(BaseModel):
    name: str | None = None
    imap_host: str | None = None
    imap_port: int | None = None
    imap_user: str | None = None
    imap_pass: str | None = None
    idle_enabled: bool | None = None
    use_ssl: bool | None = None
    sync_mark_read: bool | None = None
    sync_archive: bool | None = None
    max_messages: int | None = None
    enabled: bool | None = None
    sync_folders: str | None = None
    mailbox_roles: dict[str, str] | None = None


class ReorderAccountsRequest(BaseModel):
    account_ids: list[int]


class SyncRequest(JobRequest):
    pass


class MarkReadRequest(BaseModel):
    is_read: bool = True


class MarkFlaggedRequest(BaseModel):
    is_flagged: bool = True


class MoveEmailRequest(BaseModel):
    folder: str


class CreateFolderRequest(BaseModel):
    name: str
    account_id: int = 0


class FilterRequest(BaseModel):
    account_id: int = 0
    name: str
    criteria: str
    action: str
    action_value: str | None = None
    enabled: bool = True


class FilterUpdateRequest(BaseModel):
    name: str | None = None
    criteria: str | None = None
    action: str | None = None
    action_value: str | None = None
    enabled: bool | None = None


class AddLabelRequest(BaseModel):
    label: str


class SetLabelsRequest(BaseModel):
    tags: list[str]


class PurgeFolderRequest(BaseModel):
    folder: str
    account_id: int | None = None
    older_than_days: int | None = None


class StatusResponse(BaseModel):
    status: str
    message: str


class CreateApiKeyRequest(BaseModel):
    # Compatibility clients must fail closed when sending grant fields that
    # this legacy endpoint cannot represent; typed grants use /api/keys.
    model_config = {"extra": "forbid"}
    name: str = "API Key"
    permissions: str = "read"         # comma-separated: read,sync,write
    account_ids: str = ""             # comma-separated account IDs, empty = all


class DesktopProxyRequest(BaseModel):
    server_url: str
    dns_server: str


class RemoteImageRequest(BaseModel):
    url: str


# ---------------------------------------------------------------------------
# Application state
# ---------------------------------------------------------------------------

_SESSION_COOKIE = "ogygia_session"
_SESSION_TTL = float(os.getenv("OGYGIA_SESSION_TTL", "3600"))  # seconds
_COOKIE_SECURE_ENV = os.getenv("OGYGIA_COOKIE_SECURE")

_vault_sessions: dict[str, OgygiaStorage] = {}
_sync_in_progress: dict[str, bool] = {}
_last_sync_result: dict[str, dict[str, Any] | None] = {}
_sync_progress: dict[str, dict[str, Any] | None] = {}
_active_vault_sync: dict[str, str] = {}
_last_vault_sync: dict[str, str] = {}
_detached_sync_sessions: set[str] = set()
_session_last_seen: dict[str, float] = {}
_sync_generation: dict[str, int] = {}
_current_session_id: ContextVar[str | None] = ContextVar("ogygia_session_id", default=None)
_desktop_proxy_targets: dict[str, Any] = {}


def _require_loopback_desktop_request(request: Request) -> None:
    """Keep the desktop relay unavailable to cross-origin browser pages."""
    if os.getenv("OGYGIA_DESKTOP_MODE") != "1":
        raise HTTPException(status_code=404, detail="Custom DNS is available only in the desktop app.")
    host = (request.url.hostname or "").lower()
    try:
        loopback_host = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback_host = host == "localhost"
    if not loopback_host:
        raise HTTPException(status_code=403, detail="The desktop DNS relay is loopback-only.")
    origin = request.headers.get("origin")
    expected_origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if origin and origin.rstrip("/") != expected_origin.rstrip("/"):
        raise HTTPException(status_code=403, detail="Cross-origin desktop relay requests are not allowed.")


def _cookie_secure(request: "Request") -> bool:
    """Determine `Secure` flag for session cookie."""
    if _COOKIE_SECURE_ENV is not None:
        return _COOKIE_SECURE_ENV.lower() in {"1", "true", "yes", "on"}
    return request.url.scheme == "https"


def _cleanup_expired_sessions() -> None:
    """Remove sessions that have not been seen within _SESSION_TTL."""
    now = time.time()
    # A long full-mailbox catch-up must not lose its vault merely because the
    # owner closed the UI and stopped refreshing the session cookie.
    with vault_runtime.lock:
        expired = [
            sid for sid, ts in _session_last_seen.items()
            if now - ts > _SESSION_TTL and not _sync_in_progress.get(sid, False)
        ]
    for sid in expired:
        with vault_runtime.gate("session:" + sid):
            with vault_runtime.lock:
                if now - _session_last_seen.get(sid, now) <= _SESSION_TTL:
                    continue
                vault = _vault_sessions.pop(sid, None)
                _session_last_seen.pop(sid, None)
                _sync_in_progress.pop(sid, None)
                _last_sync_result.pop(sid, None)
                _sync_progress.pop(sid, None)
                _sync_generation.pop(sid, None)
            from ogygia.sync_jobs import sync_jobs
            sync_jobs.unregister_owner(sid)
            oauth_login.cancel(sid)
            if vault is not None:
                vault_runtime.retire(vault)


def _refresh_owner_session(session_id: str) -> None:
    # This housekeeping can acquire the sync service's maintenance lock.
    # Never perform it on the ASGI event loop.
    _cleanup_expired_sessions()
    with vault_runtime.gate("session:" + session_id):
        with vault_runtime.lock:
            if session_id not in _vault_sessions:
                return
            _session_last_seen[session_id] = time.time()
        from ogygia.sync_jobs import sync_jobs
        sync_jobs.touch_owner(session_id, time.time() + _SESSION_TTL)


def _new_session_id() -> str:
    return secrets.token_urlsafe(32)


def _api_bearer_session(path: str, authorization: str) -> str | None:
    """Extract first-party client auth without consuming /agent API keys."""
    if path.startswith("/api/") and authorization.startswith("Bearer "):
        return authorization.removeprefix("Bearer ").strip() or None
    return None


def _get_session_id() -> str:
    sid = _current_session_id.get()
    if sid is None:
        raise HTTPException(status_code=500, detail="Missing session context.")
    return sid


def _get_vault() -> OgygiaStorage:
    """Return the current vault or raise 403."""
    sid = _get_session_id()
    with vault_runtime.lock:
        vault = _vault_sessions.get(sid)
        if vault is None or not vault.is_open:
            raise HTTPException(status_code=403, detail="Vault is locked.")
        return vault_runtime.lease(vault)


# ---------------------------------------------------------------------------
# FastAPI lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Ogygia Mail Vault starting up …")
    # Ensure vault directory exists
    _VAULT_DIR.mkdir(parents=True, exist_ok=True)
    from ogygia.services import background_services
    await run_in_threadpool(background_services.start, _VAULT_DIR)
    yield
    await run_in_threadpool(oauth_login.cancel)
    await run_in_threadpool(background_services.stop)
    from ogygia.sync_jobs import sync_jobs
    await run_in_threadpool(sync_jobs.shutdown, stop_workers=True, wait=True)
    from ogygia.outbound_service import outbound_service
    await run_in_threadpool(outbound_service.shutdown, wait=True)
    from ogygia.local_read import shutdown_search_indexes
    await run_in_threadpool(shutdown_search_indexes)
    for vault in list(_vault_sessions.values()):
        try:
            vault_runtime.retire(vault)
        except Exception:
            pass
    _vault_sessions.clear()
    _sync_in_progress.clear()
    _last_sync_result.clear()
    _sync_progress.clear()
    _active_vault_sync.clear()
    _last_vault_sync.clear()
    _detached_sync_sessions.clear()
    _session_last_seen.clear()
    _sync_generation.clear()
    _desktop_proxy_targets.clear()
    for _ck, (v, _m, _t) in list(_agent_vault_cache.items()):
        try:
            vault_runtime.retire(v)
        except Exception:
            pass
    _agent_vault_cache.clear()
    logger.info("Ogygia Mail Vault shut down.")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Ogygia Mail Vault",
    version=__version__,
    description="Self-hosted encrypted email client API",
    lifespan=lifespan,
)
app.router.route_class = VaultRequestRoute

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # Remote clients authenticate with a bearer session, not cross-origin
    # cookies. Keeping credentials disabled makes wildcard CORS valid and lets
    # the same API contract serve desktop, browser, and future mobile clients.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


@app.middleware("http")
async def session_middleware(request: Request, call_next):
    started_at = time.perf_counter()
    started_stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    authorization = request.headers.get("Authorization", "")
    bearer_session = _api_bearer_session(request.url.path, authorization)
    session_id = bearer_session or request.cookies.get(_SESSION_COOKIE) or _new_session_id()
    public_probe = request.url.path in {"/health", "/api/info"}
    token = _current_session_id.set(session_id)
    handles = []
    lease_token = vault_runtime.request_handles.set(handles)
    response = None
    error_name = None
    try:
        if not public_probe:
            await run_in_threadpool(_refresh_owner_session, session_id)
        response = await call_next(request)
    except Exception as exc:
        error_name = exc.__class__.__name__
        raise
    finally:
        try:
            if handles:
                with anyio.CancelScope(shield=True):
                    await run_in_threadpool(vault_runtime.release, handles)
        finally:
            vault_runtime.request_handles.reset(lease_token)
            _current_session_id.reset(token)
        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
        logger.info(
            "[%s] %s %s -> %s in %.1f ms (session=%s%s)",
            started_stamp,
            request.method,
            request.url.path,
            getattr(response, "status_code", 0),
            elapsed_ms,
            hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12],
            f", error={error_name}" if error_name else "",
        )

    if (
        bearer_session is None
        and request.url.path != "/api/client/unlock"
        and request.cookies.get(_SESSION_COOKIE) != session_id
    ):
        secure_flag = _cookie_secure(request)
        response.set_cookie(
            key=_SESSION_COOKIE,
            value=session_id,
            httponly=True,
            samesite="lax",
            secure=secure_flag,
            path="/",
        )
    if request.url.path.startswith(("/agent/", "/api/capture/")):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(VaultMaintenanceBusy)
async def vault_maintenance_busy(request: Request, exc: VaultMaintenanceBusy):
    return JSONResponse(status_code=409, content={"detail": str(exc)})

# ---------------------------------------------------------------------------
# Static files – serve the web UI
# ---------------------------------------------------------------------------

_STATIC_DIR = Path(__file__).parent / "static"
if _STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Root → serve index.html
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
async def root():
    index = _STATIC_DIR / "index.html"
    if index.exists():
        # The app shell changes independently of the long-lived encrypted
        # vault. Do not let a browser or WebView keep an older renderer after
        # a Docker/desktop upgrade.
        return FileResponse(str(index), headers={"Cache-Control": "no-store"})
    return JSONResponse({"status": "ok", "message": "Ogygia Mail Vault API"})


@app.get("/health", include_in_schema=False)
async def health():
    """Process liveness without vault I/O or worker-pool capacity."""
    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


@app.get("/api/info")
async def api_info():
    """Small public compatibility document for first-party API clients."""
    capabilities = [
        "remote-client",
        "client-bootstrap",
        "split-bootstrap",
        "bearer-session",
        "sync-progress",
        "remote-images",
        "agent-mail-workspace",
        "durable-sync-jobs",
        "saved-views",
        "bulk-undo",
        "scoped-events",
        "delegated-client",
        "smtp-test-capture",
    ]
    if os.getenv("OGYGIA_DESKTOP_MODE") == "1":
        capabilities.append("desktop-custom-dns")
    return {
        "product": "ogygia-mail-vault",
        "name": "Ogygia Mail Vault",
        "app_version": __version__,
        "api_version": 1,
        "capabilities": capabilities,
    }


@app.post("/api/desktop/remote-proxy")
async def configure_desktop_remote_proxy(req: DesktopProxyRequest, request: Request):
    """Create an opaque loopback relay using an explicit DNS resolver."""
    _require_loopback_desktop_request(request)
    from ogygia.remote_proxy import ProxyTarget, validate_dns_server, validate_server_url

    try:
        server_url = validate_server_url(req.server_url)
        dns_server = validate_dns_server(req.dns_server)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    now = time.time()
    for stale_id, stale_target in list(_desktop_proxy_targets.items()):
        if now - stale_target.created_at > _SESSION_TTL:
            _desktop_proxy_targets.pop(stale_id, None)
    proxy_id = secrets.token_urlsafe(32)
    _desktop_proxy_targets[proxy_id] = ProxyTarget(server_url, dns_server, now)
    logger.info("[remote-client] custom_dns_proxy configured host=%s dns=%s", server_url, dns_server)
    api_base = f"/api/desktop/remote-proxy/{proxy_id}"
    return {"api_base": api_base, "agent_base": api_base + "/agent", "server_url": server_url}


async def desktop_remote_proxy(proxy_id: str, upstream_path: str, request: Request):
    """Relay a remote API call through the desktop process and custom DNS."""
    _require_loopback_desktop_request(request)
    target = _desktop_proxy_targets.get(proxy_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Custom DNS connection expired; configure it again.")
    if time.time() - target.created_at > _SESSION_TTL:
        _desktop_proxy_targets.pop(proxy_id, None)
        raise HTTPException(status_code=404, detail="Custom DNS connection expired; configure it again.")
    target.created_at = time.time()
    from ogygia.remote_proxy import relay_request

    namespace = "api"
    if upstream_path.startswith("agent/"):
        namespace, upstream_path = "agent", upstream_path[6:]

    try:
        status, headers, content = await asyncio.to_thread(
            relay_request,
            target,
            request.method,
            upstream_path,
            request.url.query,
            dict(request.headers),
            await request.body(),
            api_namespace=namespace,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, TimeoutError) as exc:
        logger.warning("[remote-client] custom_dns_proxy failed: %s", exc)
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    return Response(content=content, status_code=status, headers=headers)


# One schema operation per HTTP method gives client generators stable unique
# operation IDs, even though all methods share the relay implementation.
for _proxy_method in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
    app.add_api_route("/api/desktop/remote-proxy/{proxy_id}/{upstream_path:path}", desktop_remote_proxy,
                      methods=[_proxy_method], name=f"desktop_remote_proxy_{_proxy_method.lower()}")


# ---------------------------------------------------------------------------
# Vault lifecycle endpoints
# ---------------------------------------------------------------------------

_VAULT_DIR = Path(os.getenv("OGYGIA_VAULT_DIR", "."))
_INITIAL_VAULT = os.getenv("OGYGIA_INITIAL_VAULT")


def _resolve_vault_path(user_input: str | None) -> Path:
    """Resolve a vault filename into _VAULT_DIR.

    Strips directory components and leading dots/slashes so the user
    can type anything ('test.cbox', './foo.cbox', '/evil/path.cbox')
    and it always lands in _VAULT_DIR.  Appends .cbox if missing.
    """
    if not user_input:
        return _VAULT_DIR / "ogygia.cbox"
    # Take only the filename portion — no directory traversal
    name = Path(user_input).name
    if not name:
        name = "ogygia.cbox"
    if not name.endswith(".cbox"):
        name += ".cbox"
    return _VAULT_DIR / name


def _open_vault_session(session_id: str, req: UnlockRequest | CreateVaultRequest, *, create: bool = False) -> OgygiaStorage:
    """Open the requested server-side vault and bind it to a session."""
    started = time.perf_counter()
    vault_path = _resolve_vault_path(req.vault_path)
    vault = OgygiaStorage(vault_path)
    with vault_runtime.gate("session:" + session_id), vault_runtime.opening(vault):
        if create and vault_path.exists():
            raise HTTPException(409, "Vault file already exists. Use /api/unlock instead.")
        if not create and not vault_path.exists():
            raise HTTPException(status_code=404, detail="Vault file not found.")
        try:
            vault.open(req.password)
            from ogygia.sync_jobs import sync_jobs
            sync_jobs.register_owner(vault, session_id, expires_at=time.time() + _SESSION_TTL)
            with vault_runtime.lock:
                existing = _vault_sessions.get(session_id)
                _vault_sessions[session_id] = vault
                _session_last_seen[session_id] = time.time()
            if existing is not None:
                oauth_login.cancel(session_id)
                vault_runtime.retire(existing)
            logger.info(
                "[remote-client] vault_opened vault=%s elapsed_ms=%.1f",
                vault_path.name,
                (time.perf_counter() - started) * 1000.0,
            )
        except InvalidPasswordError:
            vault_runtime.retire(vault)
            raise HTTPException(status_code=401, detail="Invalid master password.")
        except VaultMaintenanceBusy:
            vault_runtime.retire(vault)
            raise
        except Exception as exc:
            vault_runtime.retire(vault)
            logger.exception("Unlock vault failed for path=%s: %s", vault_path, exc)
            raise HTTPException(500, "Internal server error while unlocking vault.") from exc
    # The deployment coordinator may open another handle. Never take its lock
    # under the per-path opening gate (concurrent service setup uses the reverse
    # order). Interactive binding is complete before independent setup begins.
    from ogygia.services import background_services
    background_services.configure(_VAULT_DIR)
    if background_services.running:
        try:
            background_services.enroll(vault)
        except Exception as exc:
            logger.error("Background service setup unavailable (%s)", type(exc).__name__)
    return vault


def _masked_accounts(vault: OgygiaStorage) -> list[dict[str, Any]]:
    accounts = vault.list_accounts()
    for account in accounts:
        account["imap_pass"] = "••••" if account.get("imap_pass") else ""
    return accounts


def _client_bootstrap(vault: OgygiaStorage, session_id: str) -> dict[str, Any]:
    """Return the initial mailbox state in one latency-efficient response."""
    started = time.perf_counter()
    messages = vault.list_emails(
        folder="INBOX",
        account_id=None,
        limit=50,
        offset=0,
        sort="date_desc",
    )
    messages_ms = (time.perf_counter() - started) * 1000.0
    accounts_started = time.perf_counter()
    accounts = _masked_accounts(vault)
    accounts_ms = (time.perf_counter() - accounts_started) * 1000.0
    folders_started = time.perf_counter()
    folders = vault.list_folders(None)
    folders_ms = (time.perf_counter() - folders_started) * 1000.0
    labels_started = time.perf_counter()
    labels = vault.list_labels(None)
    labels_ms = (time.perf_counter() - labels_started) * 1000.0
    count_started = time.perf_counter()
    total = vault.email_count("INBOX", None)
    count_ms = (time.perf_counter() - count_started) * 1000.0
    logger.info(
        "[remote-client] bootstrap messages_ms=%.1f accounts_ms=%.1f "
        "folders_ms=%.1f labels_ms=%.1f count_ms=%.1f total_ms=%.1f",
        messages_ms,
        accounts_ms,
        folders_ms,
        labels_ms,
        count_ms,
        (time.perf_counter() - started) * 1000.0,
    )
    return {
        "status": {
            "locked": False,
            "vault_name": Path(vault.vault_path).stem,
            "sync_in_progress": _sync_status_payload(session_id, vault, include_vault_activity=True)["in_progress"],
            "last_sync": _sync_status_payload(session_id, vault, include_vault_activity=True)["last_result"],
            "sync_progress": _sync_status_payload(session_id, vault, include_vault_activity=True)["progress"],
        },
        "accounts": accounts,
        "folders": folders,
        "labels": labels,
        "messages": messages,
        "total": total,
        "folder": "INBOX",
    }


@app.get("/api/vaults")
def list_vault_files():
    """List .cbox vault files in the vault directory."""
    vault_dir = _VAULT_DIR
    if not vault_dir.is_dir():
        return {"vaults": [], "vault_dir": str(vault_dir), "initial_vault": None}
    files = sorted(
        [
            {"name": f.stem, "path": str(f), "size": f.stat().st_size}
            for f in vault_dir.iterdir()
            if f.is_file() and f.suffix.lower() == ".cbox"
        ],
        key=lambda x: x["name"],
    )
    initial_vault = _INITIAL_VAULT if any(f["name"] == _INITIAL_VAULT for f in files) else None
    return {"vaults": files, "vault_dir": str(vault_dir), "initial_vault": initial_vault}


@app.get("/api/status")
def vault_status(include_sync: bool = True):
    sid = _get_session_id()
    with vault_runtime.lock:
        vault = _vault_sessions.get(sid)
        is_open = vault is not None and vault.is_open
        if is_open:
            vault_runtime.lease(vault)
    vault_path = str(vault.vault_path) if vault else None
    result = {
        "locked": not is_open,
        "vault_path": vault_path,
    }
    if include_sync:
        sync = _sync_status_payload(sid, vault, include_vault_activity=is_open)
        result.update(sync_in_progress=sync["in_progress"], last_sync=sync["last_result"],
                      sync_progress=sync["progress"])
    return result


@app.post("/api/unlock", response_model=StatusResponse)
def unlock_vault(req: UnlockRequest):
    sid = _get_session_id()
    _open_vault_session(sid, req)
    return StatusResponse(status="ok", message="Vault unlocked.")


@app.post("/api/client/unlock")
def unlock_remote_client(req: ClientUnlockRequest, response: Response):
    """Create an in-memory bearer session for a first-party remote client.

    The token is intentionally not persisted by the server or returned in a
    cookie. The client keeps it in process memory and the remote server owns
    all vault I/O.
    """
    sid = _new_session_id()
    _open_vault_session(sid, req)
    response.headers["Cache-Control"] = "no-store"
    return {
        "access_token": sid,
        "token_type": "bearer",
        "expires_in": int(_SESSION_TTL),
        "server": {
            "name": "Ogygia Mail Vault",
            "api_version": 1,
        },
    }


@app.get("/api/client/bootstrap")
def remote_client_bootstrap(response: Response):
    """Return first-screen data after the remote owner session is established."""
    sid = _get_session_id()
    vault = _get_vault()
    response.headers["Cache-Control"] = "no-store"
    return _client_bootstrap(vault, sid)


@app.post("/api/create", response_model=StatusResponse)
def create_vault(req: CreateVaultRequest):
    sid = _get_session_id()
    _open_vault_session(sid, req, create=True)
    return StatusResponse(status="ok", message="Vault created and unlocked.")


@app.post("/api/lock", response_model=StatusResponse)
def lock_vault():
    sid = _get_session_id()
    with vault_runtime.gate("session:" + sid):
        from ogygia.sync_jobs import sync_jobs
        sync_jobs.unregister_owner(sid)
        oauth_login.cancel(sid)
        with vault_runtime.lock:
            sync_was_running = _sync_in_progress.get(sid, False)
            vault = _vault_sessions.pop(sid, None)
            if vault is not None and sync_was_running:
                _detached_sync_sessions.add(sid)
            if not sync_was_running:
                _sync_generation[sid] = _sync_generation.get(sid, 0) + 1
                _sync_in_progress.pop(sid, None)
                _last_sync_result.pop(sid, None)
                _sync_progress.pop(sid, None)
            _session_last_seen.pop(sid, None)
        if vault is not None and not sync_was_running:
            vault_runtime.retire(vault)
    return StatusResponse(status="ok", message="Vault locked.")


@app.post("/api/change-password", response_model=StatusResponse)
def change_password(req: ChangePasswordRequest):
    vault = _get_vault()
    from ogygia.sync_jobs import SyncBusyError, sync_jobs
    try:
        with vault_runtime.maintenance(vault), sync_jobs.maintenance(vault):
            vault.change_password(req.current_password, req.new_password)
        from ogygia.services import background_services
        if background_services.running:
            try:
                background_services.enroll(vault, refresh=True)
            except Exception as exc:
                logger.error("Background credential refresh unavailable (%s)", type(exc).__name__)
    except SyncBusyError as exc:
        raise HTTPException(409, "Finish or stop the active sync before changing the master password.") from exc
    except InvalidPasswordError:
        raise HTTPException(status_code=401, detail="Current master password is incorrect.")
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return StatusResponse(status="ok", message="Password changed.")


class ServiceConfiguration(BaseModel):
    enabled: bool


@app.get("/api/services")
def service_status():
    from ogygia.services import background_services
    return background_services.status(_get_vault())


@app.put("/api/services")
def configure_services(req: ServiceConfiguration):
    from ogygia.services import background_services
    vault = _get_vault()
    try:
        return background_services.enroll(vault, enabled=req.enabled)
    except VaultMaintenanceBusy:
        raise
    except Exception as exc:
        logger.error("Background service configuration unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "Background service authentication is unavailable. Check the deployment identity.") from None


# ---------------------------------------------------------------------------
# Account CRUD endpoints
# ---------------------------------------------------------------------------


@app.get("/api/accounts")
def list_accounts():
    vault = _get_vault()
    return {"accounts": _masked_accounts(vault)}


@app.post("/api/accounts")
def add_account(req: AccountRequest):
    vault = _get_vault()
    data = req.model_dump(exclude_none=True)
    if not data.get("name"):
        data["name"] = data.get("imap_user", "")
    from ogygia.workspace_api import _call
    account_id = _call(vault.add_account, data)
    return {"status": "ok", "account_id": account_id}


@app.get("/api/accounts/{account_id}")
def get_account(account_id: int):
    vault = _get_vault()
    acct = vault.get_account(account_id)
    if acct is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    acct["imap_pass"] = "••••" if acct.get("imap_pass") else ""
    return acct


@app.put("/api/accounts/{account_id}")
def update_account(account_id: int, req: AccountUpdateRequest):
    vault = _get_vault()
    account = vault.get_account(account_id)
    if account is None:
        raise HTTPException(404, "Account not found.")
    if account.get("source_kind") == "smtp_capture":
        raise HTTPException(409, "Use capture mailbox settings to administer this account.")
    data = req.model_dump(exclude_none=True)
    # If password is the masked placeholder, don't overwrite the real one
    if data.get("imap_pass") == "••••":
        del data["imap_pass"]
    from ogygia.workspace_api import _call
    _call(vault.update_account, account_id, data)
    return StatusResponse(status="ok", message="Account updated.")


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: int):
    vault = _get_vault()
    account = vault.get_account(account_id)
    if account and account.get("source_kind") == "smtp_capture":
        raise HTTPException(409, "Disable the capture mailbox and clear its captured messages instead.")
    vault.delete_account(account_id)
    return StatusResponse(status="ok", message="Account deleted.")


class OAuthStart(BaseModel):
    provider: str


class OAuthFinish(BaseModel):
    flow: str


def _oauth_owner(request: Request):
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.headers.get('host', '')}":
        raise HTTPException(403, "Use the vault's own sign-in page.")
    return _get_session_id(), _get_vault()


@app.post("/api/accounts/{account_id}/oauth/start")
def start_oauth(account_id: int, req: OAuthStart, request: Request):
    from ogygia.workspace_api import _call
    sid, vault = _oauth_owner(request)
    with vault_runtime.gate("session:" + sid):
        if _get_vault() is not vault:
            raise HTTPException(403, "Vault session changed.")
        data = _call(oauth_login.start, sid, vault.get_account(account_id), req.provider)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.post("/api/accounts/{account_id}/oauth/finish")
def finish_oauth(account_id: int, req: OAuthFinish, request: Request):
    from ogygia.workspace_api import _call
    sid, vault = _oauth_owner(request)
    return _call(oauth_login.finish, sid, vault, account_id, req.flow, _get_vault)


@app.post("/api/oauth/cancel")
def cancel_oauth(req: OAuthFinish, request: Request):
    sid, _ = _oauth_owner(request)
    with vault_runtime.gate("session:" + sid):
        oauth_login.cancel(sid, req.flow)
    return {"status": "cancelled"}


@app.delete("/api/accounts/{account_id}/oauth")
def disconnect_oauth(account_id: int, request: Request):
    from ogygia.workspace_api import _call
    from ogygia.local_sync_api import mutation_guard
    sid, vault = _oauth_owner(request)
    with vault_runtime.gate("session:" + sid), mutation_guard(vault):
        account = vault.get_account(account_id)
        if _get_vault() is not vault or not account or not account.get("oauth_provider"):
            raise HTTPException(409, "No OAuth connection for this account.")
        oauth_login.cancel(sid)
        _call(oauth_login.bind, vault, account)
    return {"status": "disconnected"}


@app.post("/api/accounts/reorder")
def reorder_accounts(req: ReorderAccountsRequest):
    vault = _get_vault()
    vault.reorder_accounts(req.account_ids)
    return StatusResponse(status="ok", message="Accounts reordered.")


# ---------------------------------------------------------------------------
# Email endpoints
# ---------------------------------------------------------------------------


@app.get("/api/messages")
def list_messages(
    folder: str = "INBOX",
    account_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
    sort: str = "date_desc",
    search: str | None = None,
    search_body: str | None = None,
    label: str | None = None,
    all_folders: bool = False,
    include_deleted: bool = False,
    search_from: str | None = None,
    search_subject: str | None = None,
    search_account: str | None = None,
    search_date: str | None = None,
    search_to: str | None = None,
    has_attachment: bool = False,
    include_total: bool = True,
):
    vault = _get_vault()
    list_started = time.perf_counter()
    emails = vault.list_emails(
        folder=folder,
        account_id=account_id,
        limit=limit,
        offset=offset,
        sort=sort,
        search=search,
        search_body=search_body,
        label=label,
        all_folders=all_folders,
        include_deleted=include_deleted,
        search_from=search_from,
        search_subject=search_subject,
        search_account=search_account,
        search_date=search_date,
        search_to=search_to,
        has_attachment=has_attachment,
    )
    list_ms = (time.perf_counter() - list_started) * 1000.0
    total = None
    if include_total:
        count_started = time.perf_counter()
        total = vault.email_count(
            folder, account_id,
            label=label,
            all_folders=all_folders,
            include_deleted=include_deleted,
            search=search,
            search_body=search_body,
            search_from=search_from,
            search_subject=search_subject,
            search_account=search_account,
            search_date=search_date,
            search_to=search_to,
            has_attachment=has_attachment,
        )
        count_ms = (time.perf_counter() - count_started) * 1000.0
        logger.info(
            "[perf] list_messages folder=%s account=%s rows=%d total=%s list_ms=%.1f count_ms=%.1f",
            folder,
            account_id,
            len(emails),
            total,
            list_ms,
            count_ms,
        )
    else:
        logger.info(
            "[perf] list_messages folder=%s account=%s rows=%d include_total=false list_ms=%.1f",
            folder,
            account_id,
            len(emails),
            list_ms,
        )
    return {"messages": emails, "total": total, "folder": folder}


@app.get("/api/messages/count")
def count_messages(
    folder: str = "INBOX",
    account_id: int | None = None,
    search: str | None = None,
    search_body: str | None = None,
    label: str | None = None,
    all_folders: bool = False,
    include_deleted: bool = False,
    search_from: str | None = None,
    search_subject: str | None = None,
    search_account: str | None = None,
    search_date: str | None = None,
    search_to: str | None = None,
    has_attachment: bool = False,
):
    vault = _get_vault()
    started = time.perf_counter()
    total = vault.email_count(
        folder,
        account_id,
        label=label,
        all_folders=all_folders,
        include_deleted=include_deleted,
        search=search,
        search_body=search_body,
        search_from=search_from,
        search_subject=search_subject,
        search_account=search_account,
        search_date=search_date,
        search_to=search_to,
        has_attachment=has_attachment,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    logger.info(
        "[perf] count_messages folder=%s account=%s total=%s count_ms=%.1f",
        folder,
        account_id,
        total,
        elapsed_ms,
    )
    return {"total": total}


@app.get("/api/messages/{email_id}")
def get_message(
    email_id: int,
    include_content: bool = True,
    include_attachments: bool = True,
):
    vault = _get_vault()
    started = time.perf_counter()
    email_data = vault.get_email(email_id)
    if email_data is None:
        raise HTTPException(status_code=404, detail="Email not found.")
    email_data["capture_envelope"] = vault.capture_envelope(email_id)
    if email_data["capture_envelope"]:
        email_data["capture_envelope"]["relay"] = vault.capture_relay_result(email_data["capture_envelope"]["id"])
    meta_ms = (time.perf_counter() - started) * 1000.0
    attachments_ms = 0.0
    if not include_content:
        email_data.pop("body", None)
        email_data.pop("html_body", None)
    if include_attachments:
        attachments_started = time.perf_counter()
        attachments = vault.get_attachments(email_id)
        email_data["attachments"] = attachments
        attachments_ms = (time.perf_counter() - attachments_started) * 1000.0
    else:
        email_data["attachments"] = []
    logger.info(
        "[perf] get_message id=%s include_content=%s include_attachments=%s meta_ms=%.1f attachments_ms=%.1f",
        email_id,
        include_content,
        include_attachments,
        meta_ms,
        attachments_ms,
    )
    return email_data


def _message_content_payload(email_data: dict[str, Any]) -> dict[str, Any]:
    return {
        "html_content": email_data.get("html_body"),
        "plain_text_content": email_data.get("body"),
    }


@app.get("/api/messages/{email_id}/content")
def get_message_content(email_id: int):
    vault = _get_vault()
    started = time.perf_counter()
    email_data = vault.get_email(email_id)
    if email_data is None:
        raise HTTPException(status_code=404, detail="Email not found.")
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    logger.info("[perf] get_message_content id=%s content_ms=%.1f", email_id, elapsed_ms)
    return _message_content_payload(email_data)


@app.post("/api/remote-images")
async def load_remote_image(req: RemoteImageRequest):
    """Fetch a user-approved email image through a privacy and SSRF filter."""
    _get_vault()
    return await _remote_image_response(req)


async def _remote_image_response(req: RemoteImageRequest):
    from ogygia.remote_images import RemoteImageError, TrackingImageError, fetch_remote_image

    try:
        image = await asyncio.to_thread(fetch_remote_image, req.url)
    except TrackingImageError as exc:
        raise HTTPException(status_code=422, detail="Tracking image blocked.") from exc
    except RemoteImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=image.content,
        media_type=image.content_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/messages/{email_id}/raw")
def get_message_raw(email_id: int):
    vault = _get_vault()
    email_data = vault.get_email(email_id)
    if email_data is None:
        raise HTTPException(status_code=404, detail="Email not found.")
    return {"raw_headers": email_data.get("raw_headers") or "(no raw headers stored)",
            "message_id": email_data.get("message_id"),
            "in_reply_to": email_data.get("in_reply_to"),
            "references_": email_data.get("references_"),
            "uid": email_data.get("uid"),
            "folder": email_data.get("folder"),
            "date": email_data.get("date"),
            "sender": email_data.get("sender"),
            "recipients": email_data.get("recipients"),
            "cc": email_data.get("cc"),
            "size": email_data.get("size"),
            "labels": email_data.get("labels"),
            }


@app.get("/api/messages/{email_id}/thread")
def get_message_thread(email_id: int, account_id: int | None = None):
    vault = _get_vault()
    email_data = vault.get_email(email_id)
    if email_data is None:
        raise HTTPException(status_code=404, detail="Email not found.")
    if account_id is not None and email_data.get("account_id") != account_id:
        raise HTTPException(404, "Email not found in this account.")
    thread = vault.get_thread_for_email(email_id, account_ids={account_id} if account_id is not None else None)
    if not thread:
        thread = [email_data]
    return {"thread": thread, "count": len(thread)}


def _individual_mutation(request: Request, email_id: int, action: str, value=None):
    from ogygia.local_write import mutate_route
    return mutate_route(_workspace_context(request, "write"), request, email_id, action, value)


@app.patch("/api/messages/{email_id}/read")
def mark_message_read(request: Request, email_id: int, req: MarkReadRequest):
    return _individual_mutation(request, email_id, "read", req.is_read)


@app.patch("/api/messages/{email_id}/flag")
def mark_message_flagged(request: Request, email_id: int, req: MarkFlaggedRequest):
    return _individual_mutation(request, email_id, "flag", req.is_flagged)


@app.delete("/api/messages/{email_id}")
def delete_message(request: Request, email_id: int):
    return _individual_mutation(request, email_id, "trash")


@app.patch("/api/messages/{email_id}/spam")
def mark_message_spam(request: Request, email_id: int):
    return _individual_mutation(request, email_id, "spam")


@app.patch("/api/messages/{email_id}/labels")
def add_message_label(request: Request, email_id: int, req: AddLabelRequest):
    return _individual_mutation(request, email_id, "label_add", req.label)


@app.delete("/api/messages/{email_id}/labels/{label}")
def remove_message_label(request: Request, email_id: int, label: str):
    return _individual_mutation(request, email_id, "label_remove", label)


@app.delete("/api/messages/{email_id}/purge")
def purge_message(email_id: int):
    _get_vault()
    raise HTTPException(409, {"code": "purge_preview_required", "message": "Use purge preview and apply to remove local content safely."})


@app.patch("/api/messages/{email_id}/phantom")
def phantom_message(email_id: int):
    _get_vault()
    raise HTTPException(409, {"code": "purge_preview_required", "message": "Use purge preview and apply to remove local content safely."})


@app.patch("/api/messages/{email_id}/restore")
def restore_message(request: Request, email_id: int):
    return _individual_mutation(request, email_id, "restore")


@app.patch("/api/messages/{email_id}/move")
def move_message(request: Request, email_id: int, req: MoveEmailRequest):
    return _individual_mutation(request, email_id, "move", req.folder)


# ---------------------------------------------------------------------------
# Attachment endpoint
# ---------------------------------------------------------------------------


@app.get("/api/attachments/{attachment_id}")
def get_attachment(attachment_id: int):
    vault = _get_vault()
    attachment = vault.get_attachment(attachment_id)
    if attachment is None:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    data = vault.get_attachment_data(attachment_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    filename = str(attachment.get("filename") or f"attachment_{attachment_id}")
    safe_filename = filename.replace('"', "_")
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


@app.get("/api/inline-images/{attachment_id}")
def get_inline_image(attachment_id: int):
    """Render a stored CID attachment as a validated raster image."""
    vault = _get_vault()
    attachment = vault.get_attachment(attachment_id)
    if attachment is None:
        raise HTTPException(status_code=404, detail="Inline image not found.")
    data = vault.get_attachment_data(attachment_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Inline image not found.")
    from ogygia.remote_images import RemoteImageError, validate_raster_image

    try:
        image = validate_raster_image(data)
    except RemoteImageError as exc:
        raise HTTPException(status_code=415, detail="Unsupported inline image format.") from exc
    return Response(
        content=image.content,
        media_type=image.content_type,
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Export endpoints
# ---------------------------------------------------------------------------


@app.get("/api/export")
def export_emails(
    folder: str = "INBOX",
    account_id: int | None = None,
    format: str = "mbox",
):
    """Export emails in the given folder to .eml (zip), .mbox, or .txt (zip) format."""
    vault = _get_vault()
    emails = vault.get_emails_for_export(folder, account_id)
    if not emails:
        raise HTTPException(status_code=404, detail="No emails to export.")

    safe_folder = "".join(c if c.isalnum() or c in "-_" else "_" for c in folder)

    if format == "eml":
        return _export_eml_zip(vault, emails, safe_folder)
    elif format == "txt":
        return _export_txt_zip(vault, emails, safe_folder)
    else:
        return _export_mbox(emails, safe_folder)


def _build_eml(em: dict[str, Any]) -> str:
    """Build a minimal RFC 822 .eml string from stored email data."""
    from email.utils import formatdate  # noqa: PLC0415

    lines = [
        f"From: {em.get('sender', '')}",
        f"To: {em.get('recipients', '')}",
        f"Cc: {em.get('cc', '')}" if em.get("cc") else None,
        f"Subject: {em.get('subject', '')}",
        f"Date: {em.get('date', '')}",
        f"Message-ID: {em.get('message_id', '')}",
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
        "",
        em.get("body") or em.get("html_body") or "",
    ]
    return "\r\n".join(line for line in lines if line is not None)


def _export_eml_zip(
    vault: "OgygiaStorage", emails: list[dict[str, Any]], safe_folder: str
) -> Response:
    import io  # noqa: PLC0415
    import zipfile  # noqa: PLC0415

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, em in enumerate(emails, 1):
            eml_content = _build_eml(em)
            fname = f"{idx:05d}_{_safe_filename(em.get('subject', 'email'))}.eml"
            zf.writestr(f"{safe_folder}/{fname}", eml_content)
    buf.seek(0)
    return Response(
        content=buf.read(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_folder}_emails.zip"'
        },
    )


def _export_mbox(emails: list[dict[str, Any]], safe_folder: str) -> Response:
    lines: list[str] = []
    for em in emails:
        sender = em.get("sender", "unknown@unknown")
        date = em.get("date", "")
        # mbox From_ line
        lines.append(f"From {sender} {date}")
        lines.append(_build_eml(em))
        lines.append("")  # blank line between messages
    content = "\n".join(lines).encode("utf-8")
    return Response(
        content=content,
        media_type="application/mbox",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_folder}.mbox"'
        },
    )


def _export_txt_zip(
    vault: "OgygiaStorage", emails: list[dict[str, Any]], safe_folder: str
) -> Response:
    import io  # noqa: PLC0415
    import zipfile  # noqa: PLC0415

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, em in enumerate(emails, 1):
            prefix = f"{idx:05d}_{_safe_filename(em.get('subject', 'email'))}"
            text = (
                f"From: {em.get('sender', '')}\n"
                f"To: {em.get('recipients', '')}\n"
                f"Date: {em.get('date', '')}\n"
                f"Subject: {em.get('subject', '')}\n"
                f"{'=' * 60}\n\n"
                f"{em.get('body') or '(no text body)'}\n"
            )
            zf.writestr(f"{safe_folder}/{prefix}.txt", text)
            # Include attachments
            atts = vault.get_attachments_for_email(em["id"])
            for att in atts:
                att_fname = att.get("filename", "attachment")
                zf.writestr(
                    f"{safe_folder}/{prefix}_attachments/{att_fname}",
                    att.get("data", b""),
                )
    buf.seek(0)
    return Response(
        content=buf.read(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_folder}_emails.zip"'
        },
    )


def _safe_filename(s: str, max_len: int = 50) -> str:
    """Sanitise a string for use as a filename."""
    safe = "".join(c if c.isalnum() or c in " -_." else "_" for c in (s or "email"))
    return safe[:max_len].strip("_. ")


# ---------------------------------------------------------------------------
# Folder endpoints
# ---------------------------------------------------------------------------


@app.get("/api/folders")
def list_folders(account_id: int | None = None):
    vault = _get_vault()
    return {"folders": vault.list_folders(account_id)}


@app.post("/api/folders")
def create_folder(req: CreateFolderRequest, request: Request):
    """Create a custom local folder."""
    from ogygia.local_write import _call, _actor
    ctx = _workspace_context(request, "write")
    return _call(ctx.vault.create_local_folder, req.account_id, req.name,
                 account_ids=ctx.allowed_account_ids, initiator=_actor(ctx))


# ---------------------------------------------------------------------------
# Labels endpoint
# ---------------------------------------------------------------------------


@app.get("/api/labels")
def list_labels(account_id: int | None = None):
    vault = _get_vault()
    return {"labels": vault.list_labels(account_id)}


# ---------------------------------------------------------------------------
# Account reset-deleted endpoint
# ---------------------------------------------------------------------------


@app.post("/api/accounts/{account_id}/reset-deleted")
def reset_deleted_emails(account_id: int):
    """Purge soft-deleted emails for an account so they re-sync on next run."""
    vault = _get_vault()
    removed = vault.reset_deleted_emails(account_id)
    return {"status": "ok", "removed": removed}


@app.post("/api/reset-deleted")
def reset_all_deleted():
    """Purge ALL soft-deleted emails across every account."""
    vault = _get_vault()
    removed = vault.reset_deleted_emails()
    return {"status": "ok", "removed": removed}


@app.post("/api/purge-folder")
def purge_folder_endpoint(req: PurgeFolderRequest):
    _get_vault()
    raise HTTPException(409, {"code": "purge_preview_required", "message": "Use purge preview and apply to remove local content safely."})


@app.post("/api/phantom-folder")
def phantom_folder_endpoint(req: PurgeFolderRequest):
    _get_vault()
    raise HTTPException(409, {"code": "purge_preview_required", "message": "Use purge preview and apply to remove local content safely."})


@app.get("/api/phantom-emails")
def list_phantom_emails(account_id: int | None = None):
    """List phantom (removed) emails that retain synced status."""
    vault = _get_vault()
    return {"emails": vault.list_phantom_emails(account_id)}


@app.delete("/api/phantom-emails/{email_id}")
def hard_delete_phantom(email_id: int):
    _get_vault()
    raise HTTPException(409, {"code": "purge_preview_required", "message": "Use purge preview and apply to remove local content safely."})


# ---------------------------------------------------------------------------
# Filter / rules endpoints
# ---------------------------------------------------------------------------


@app.get("/api/filters")
def list_filters(account_id: int | None = None):
    vault = _get_vault()
    return {"filters": vault.list_filters(account_id)}


@app.post("/api/filters")
def create_filter(req: FilterRequest):
    vault = _get_vault()
    data = req.model_dump(exclude_none=True)
    fid = vault.add_filter(data)
    return {"status": "ok", "filter_id": fid}


@app.put("/api/filters/{filter_id}")
def update_filter(filter_id: int, req: FilterUpdateRequest):
    vault = _get_vault()
    vault.update_filter(filter_id, req.model_dump(exclude_none=True))
    return StatusResponse(status="ok", message="Filter updated.")


@app.delete("/api/filters/{filter_id}")
def delete_filter(filter_id: int):
    vault = _get_vault()
    vault.delete_filter(filter_id)
    return StatusResponse(status="ok", message="Filter deleted.")


# ---------------------------------------------------------------------------
# IMAP sync endpoints
# ---------------------------------------------------------------------------


def _vault_sync_key(vault: OgygiaStorage) -> str:
    """Return a stable, case-insensitive identity for a vault file."""
    return str(Path(vault.vault_path).resolve()).casefold()


def _active_vault_sync_owner(vault: OgygiaStorage) -> str | None:
    return _active_vault_sync.get(_vault_sync_key(vault))


def _prepare_sync_state(session_id: str, vault: OgygiaStorage) -> None:
    """Reserve a vault-wide sync slot before its background task is scheduled."""
    if _active_vault_sync_owner(vault) is not None:
        raise HTTPException(status_code=409, detail="This vault is already syncing.")
    now = datetime.now(timezone.utc).isoformat()
    vault_key = _vault_sync_key(vault)
    _active_vault_sync[vault_key] = session_id
    _last_vault_sync[vault_key] = session_id
    _sync_in_progress[session_id] = True
    _last_sync_result[session_id] = None
    _sync_progress[session_id] = {
        "phase": "queued",
        "started_at": now,
        "updated_at": now,
        "elapsed_seconds": 0.0,
        "eta_seconds": None,
        "percent": None,
    }


def _sync_status_payload(
    session_id: str,
    vault: OgygiaStorage | None = None,
    *,
    include_vault_activity: bool = False,
) -> dict[str, Any]:
    if vault is not None and hasattr(vault, "_get_conn"):
        from ogygia.workspace_api import job_status
        durable_status = job_status(vault)
        if durable_status is not None:
            return durable_status
    status_session_id = session_id
    if vault is not None and include_vault_activity:
        vault_key = _vault_sync_key(vault)
        status_session_id = (
            _active_vault_sync_owner(vault)
            or _last_vault_sync.get(vault_key)
            or session_id
        )
    return {
        "in_progress": _sync_in_progress.get(status_session_id, False),
        "last_result": _last_sync_result.get(status_session_id),
        "progress": _sync_progress.get(status_session_id),
    }


@app.post("/api/sync", response_model=SyncStartedResponse)
def start_sync(
    background_tasks: BackgroundTasks,
    req: SyncRequest | None = None,
):
    """Compatibility entry point backed by the durable job service."""
    from ogygia.workspace_api import JobRequest, start_job
    job = start_job(_owner_workspace_context(), JobRequest(**(req.model_dump() if req else {})))
    return {"status": "ok", "message": "Sync started in background.", "job_id": job["id"], "job": job}


@app.get("/api/sync/status", response_model=SyncStatusResponse)
def sync_status():
    sid = _get_session_id()
    vault = _get_vault()
    return _sync_status_payload(sid, vault, include_vault_activity=True)


def _run_sync(
    session_id: str,
    vault: OgygiaStorage,
    account_id: int | None,
    folders: list[str] | None,
    generation: int,
    account_ids: set[int] | None = None,
) -> None:
    """Background sync task (runs in thread-pool)."""

    started_monotonic = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    current_folder_key: tuple[Any, ...] | None = None
    current_folder_started = started_monotonic
    sync_warnings: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _stale() -> bool:
        """Return True if the session was locked/cleared since sync started."""
        return _sync_generation.get(session_id, 0) != generation

    def _update_progress(event: dict[str, Any]) -> None:
        """Enrich engine events with timings and a current-folder ETA."""
        nonlocal current_folder_key, current_folder_started
        if _stale():
            return

        now_monotonic = time.monotonic()
        phase = str(event.get("phase", "working"))
        folder_key = (
            event.get("account_id"),
            event.get("folder"),
            event.get("folder_index"),
        )
        if (
            phase == "downloading"
            and int(event.get("message_index") or 0) == 0
        ):
            current_folder_key = folder_key
            current_folder_started = now_monotonic

        message_index = int(event.get("message_index") or 0)
        message_total = int(event.get("message_total") or 0)
        warning_key = (
            event.get("account_id"),
            event.get("folder"),
            phase,
        )
        if phase == "mailbox_identity_reset":
            sync_warnings[warning_key] = {
                key: event.get(key) for key in (
                    "account_id", "account_name", "folder", "warning_code", "warning",
                    "uidvalidity", "previous_uidvalidity", "identity_reset",
                )
            }
        elif phase in {"folder_error", "account_error"}:
            fallback_error = (
                "Account sync failed." if phase == "account_error" else "Mailbox sync failed."
            )
            sync_warnings[warning_key] = {
                "account_id": event.get("account_id"),
                "account_name": event.get("account_name"),
                "folder": event.get("folder"),
                "error": event.get("error") or fallback_error,
            }
        elif phase == "folder_complete" and int(event.get("failed") or 0) > 0:
            sync_warnings[warning_key] = {
                "account_id": event.get("account_id"),
                "account_name": event.get("account_name"),
                "folder": event.get("folder"),
                "failed_messages": int(event.get("failed") or 0),
            }
        percent: float | None = None
        eta_seconds: int | None = None
        if message_total > 0:
            percent = round(min(100.0, message_index * 100.0 / message_total), 1)
            if current_folder_key == folder_key and message_index > 0:
                folder_elapsed = max(0.001, now_monotonic - current_folder_started)
                eta_seconds = max(
                    0,
                    round((message_total - message_index) * folder_elapsed / message_index),
                )

        _sync_progress[session_id] = {
            **event,
            "warnings": list(sync_warnings.values()),
            "started_at": started_at,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "elapsed_seconds": round(now_monotonic - started_monotonic, 1),
            "eta_seconds": eta_seconds,
            "percent": percent,
        }

    _sync_in_progress[session_id] = True
    try:
        engine = SyncEngine(
            vault,
            progress_callback=_update_progress,
        )
        if account_id is not None:
            account_result: dict[str, int] = engine.sync(account_id, folders=folders)
            if _stale():
                logger.info("Sync finished but session %s was invalidated; discarding result.", session_id)
                return
            _last_sync_result[session_id] = {"account_id": account_id, **account_result}
        else:
            all_results = engine.sync_all_accounts(
                folders=folders,
                account_ids=account_ids,
            )
            if _stale():
                logger.info("Sync finished but session %s was invalidated; discarding result.", session_id)
                return
            _last_sync_result[session_id] = {str(k): v for k, v in all_results.items()}
        if sync_warnings:
            _last_sync_result[session_id]["_warnings"] = list(sync_warnings.values())
        logger.info("Sync completed (session=%s): %s", session_id, _last_sync_result.get(session_id))
        if not _stale():
            completed = dict(_sync_progress.get(session_id) or {})
            completed.update(
                {
                    "phase": "complete_with_warnings" if sync_warnings else "complete",
                    "warnings": list(sync_warnings.values()),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "elapsed_seconds": round(time.monotonic() - started_monotonic, 1),
                    "eta_seconds": 0,
                    "percent": 100.0,
                }
            )
            _sync_progress[session_id] = completed
    except Exception as exc:
        logger.error("Sync failed (session=%s): %s", session_id, exc)
        if not _stale():
            _last_sync_result[session_id] = {"error": str(exc)}
            failed = dict(_sync_progress.get(session_id) or {})
            failed.update(
                {
                    "phase": "failed",
                    "error": str(exc),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "elapsed_seconds": round(time.monotonic() - started_monotonic, 1),
                    "eta_seconds": None,
                    "percent": None,
                }
            )
            _sync_progress[session_id] = failed
    finally:
        stale = _stale()
        if not stale:
            _sync_in_progress[session_id] = False
        else:
            _sync_in_progress.pop(session_id, None)
            _last_sync_result.pop(session_id, None)
            _sync_progress.pop(session_id, None)
        vault_key = _vault_sync_key(vault)
        if _active_vault_sync.get(vault_key) == session_id:
            _active_vault_sync.pop(vault_key, None)
        if stale and _last_vault_sync.get(vault_key) == session_id:
            _last_vault_sync.pop(vault_key, None)
        if session_id in _detached_sync_sessions:
            _detached_sync_sessions.discard(session_id)
            vault_runtime.retire(vault)


# ---------------------------------------------------------------------------
# API Key management (session-authenticated)
# ---------------------------------------------------------------------------


@app.post("/api/api-keys")
def create_api_key(req: CreateApiKeyRequest):
    vault = _get_vault()
    permissions = {value.strip() for value in req.permissions.split(",") if value.strip()}
    if not permissions or not permissions.issubset(PERMISSIONS):
        raise HTTPException(400, "permissions must contain implemented grants only.")
    account_values = [value.strip() for value in req.account_ids.split(",") if value.strip()]
    if req.account_ids.strip() and not account_values:
        raise HTTPException(400, "account_ids must contain positive integer account IDs.")
    if not req.name.strip():
        raise HTTPException(400, "API key name must not be empty.")
    if account_values and any(not value.isdigit() or int(value) <= 0 for value in account_values):
        raise HTTPException(400, "account_ids must contain positive integer account IDs.")
    account_ids = {int(value) for value in account_values}
    if not account_ids.issubset({account["id"] for account in vault.list_accounts()}):
        raise HTTPException(400, "account_ids contains an unknown account.")
    data = req.model_dump()
    data["permissions"] = ",".join(sorted(permissions))
    data["account_ids"] = ",".join(str(value) for value in sorted(account_ids))
    key_id, raw_key = vault.add_api_key(data)
    return {"id": key_id, "key": raw_key, "message": "Save this key — it won't be shown again."}


@app.get("/api/api-keys")
def list_api_keys():
    vault = _get_vault()
    return {"keys": vault.list_api_keys()}


@app.post("/api/api-keys/{key_id}/revoke")
def revoke_api_key(key_id: int):
    vault = _get_vault()
    vault.revoke_api_key(key_id)
    return StatusResponse(status="ok", message="API key revoked.")


@app.delete("/api/api-keys/{key_id}")
def delete_api_key(key_id: int):
    vault = _get_vault()
    vault.delete_api_key(key_id)
    return StatusResponse(status="ok", message="API key deleted.")


# ---------------------------------------------------------------------------
# Agent API (API-key authenticated)
# ---------------------------------------------------------------------------


def _get_agent_vault(request: Request) -> tuple[OgygiaStorage, dict[str, Any]]:
    """Open a vault on-demand using a private API key.

    The Bearer token is a base64-encoded X25519 private key.  We scan
    all ``.cbox.keys`` sidecars in the vault directory for a matching
    key slot, unseal the master password, and open the vault with it.
    Results are cached briefly to avoid re-opening for every request.
    """
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token.")
    raw_key = auth[7:].strip()
    if not raw_key:
        raise HTTPException(status_code=401, detail="Empty API key.")

    cache_key = hashlib.sha256(raw_key.encode()).hexdigest()
    now = time.time()
    _cleanup_agent_cache(now)

    # Serialize a key's cold discovery and recheck after waiting. Different
    # keys may read concurrently; storage serializes schema upgrades per path.
    with vault_runtime.gate("agent:" + cache_key):
        with vault_runtime.lock:
            cached = _agent_vault_cache.get(cache_key)
            if cached and cached[0].is_open:
                vault_runtime.lease(cached[0])
        if cached:
            vault, slot_meta, opened_at = cached
            if vault.is_open and time.time() - opened_at < _AGENT_CACHE_TTL:
                # Cached handles never replace live revoke/scope verification.
                live_meta = vault.verify_api_key(raw_key)
                if live_meta is not None and live_meta.get("sealed_password") == slot_meta.get("sealed_password"):
                    with vault_runtime.lock:
                        if _agent_vault_cache.get(cache_key) is cached:
                            _agent_vault_cache[cache_key] = (vault, live_meta, opened_at)
                    return vault, live_meta
            with vault_runtime.lock:
                if _agent_vault_cache.get(cache_key) is cached:
                    _agent_vault_cache.pop(cache_key, None)
            _close_agent_handle(vault, slot_meta)

        for keys_file in _VAULT_DIR.glob("*.cbox.keys"):
            vault_file = keys_file.with_suffix("")
            if not vault_file.exists():
                continue
            storage = OgygiaStorage(vault_file)
            try:
                slot_meta = storage.open_with_private_key(raw_key)
                with vault_runtime.lock:
                    _agent_vault_cache[cache_key] = (storage, slot_meta, time.time())
                return storage, slot_meta
            except VaultMaintenanceBusy:
                vault_runtime.retire(storage)
                raise
            except Exception:
                vault_runtime.retire(storage)
                continue

    raise HTTPException(status_code=401, detail="Invalid or revoked API key.")


_agent_vault_cache: dict[str, tuple[OgygiaStorage, dict[str, Any], float]] = {}
_AGENT_CACHE_TTL = 300.0  # seconds


def _agent_identity(vault: OgygiaStorage, metadata: dict[str, Any]) -> str:
    """A slot number is only unique inside its vault."""
    vault_identity = hashlib.sha256(_vault_sync_key(vault).encode()).hexdigest()[:24]
    return f"agent_{vault_identity}_{metadata.get('id')}"


def _close_agent_handle(vault: OgygiaStorage, metadata: dict[str, Any]) -> None:
    # Legacy workers may retain the cache handle. Durable workers own a
    # separate handle and are consequently unaffected by cache eviction.
    identity = _agent_identity(vault, metadata) if hasattr(vault, "vault_path") else f"agent_{metadata.get('id')}"
    if _sync_in_progress.get(identity, False):
        _detached_sync_sessions.add(identity)
    else:
        vault_runtime.retire(vault)


def _cleanup_agent_cache(now: float) -> None:
    """Evict expired entries from the agent vault cache."""
    with vault_runtime.lock:
        expired = [
            k for k, (_v, metadata, opened_at) in _agent_vault_cache.items()
            if now - opened_at > _AGENT_CACHE_TTL
            and not _sync_in_progress.get(
                _agent_identity(_v, metadata) if hasattr(_v, "vault_path") else f"agent_{metadata.get('id')}", False)
        ]
        entries = [_agent_vault_cache.pop(k) for k in expired]
    for vault, metadata, _ in entries:
        _close_agent_handle(vault, metadata)


def _check_agent_permission(key_record: dict[str, Any], perm: str) -> None:
    """Raise 403 if the API key doesn't have the required permission."""
    perms = {p.strip() for p in key_record.get("permissions", "").split(",") if p.strip()}
    if perm not in perms:
        raise HTTPException(status_code=403, detail=f"API key lacks '{perm}' permission.")


def _filter_agent_account(key_record: dict[str, Any], account_id: int | None) -> int | None:
    """Validate account_id against the key's allowed accounts.

    Returns the account_id to use (None = all allowed).
    """
    allowed_str = key_record.get("account_ids", "").strip()
    if not allowed_str:
        return account_id  # key has access to all accounts

    allowed = {int(x) for x in allowed_str.split(",") if x.strip().isdigit()}
    if account_id is not None and account_id not in allowed:
        raise HTTPException(status_code=403, detail="API key does not have access to this account.")
    return account_id


def _allowed_agent_account_ids(key_record: dict[str, Any]) -> set[int] | None:
    """Return the account allow-list for an API key, or None for all accounts."""
    allowed_str = key_record.get("account_ids", "").strip()
    if not allowed_str:
        return None
    return {int(value) for value in allowed_str.split(",") if value.strip().isdigit()}


def _get_agent_email(vault: OgygiaStorage, key_rec: dict[str, Any], email_id: int) -> dict[str, Any]:
    scope = _allowed_agent_account_ids(key_rec)
    try:
        vault.require_message_scope(email_id, account_ids=scope)
    except PermissionError as exc:
        raise HTTPException(403, "No access to this email account.") from exc
    except KeyError as exc:
        raise HTTPException(404, "Email not found.") from exc
    return vault.get_email_scoped(email_id, account_ids=scope)


@app.get("/agent/accounts", response_model=AccountsResponse)
def agent_list_accounts(request: Request):
    """List accounts accessible to this API key."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    from ogygia.delegated_client_api import account_metadata
    return {"accounts": account_metadata(_agent_workspace_context(vault, key_rec), minimal=False)}


@app.get("/agent/folders", response_model=FoldersResponse)
def agent_list_folders(request: Request, account_id: int | None = None):
    """List folders for accessible accounts."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    acct_id = _filter_agent_account(key_rec, account_id)
    from ogygia.delegated_client_api import folders
    return {"folders": folders(_agent_workspace_context(vault, key_rec), acct_id)}


@app.get("/agent/messages", response_model=list[MessageSummary])
def agent_list_messages(
    request: Request,
    folder: str = "INBOX",
    account_id: int | None = None,
    offset: int = 0,
    limit: int = 50,
    search: str | None = None,
    all_folders: bool = False,
    include_deleted: bool = False,
    sort: str = "date_desc",
):
    """List emails accessible to this API key."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    acct_id = _filter_agent_account(key_rec, account_id)
    from ogygia.workspace_api import _call
    if not 1 <= limit <= 1000 or offset < 0:
        raise HTTPException(400, "limit must be 1..1000 and offset non-negative.")
    result = _call(vault.query_messages, {"folder": folder, "account_id": acct_id, "search": search,
                   "all_folders": all_folders, "include_deleted": include_deleted, "sort": sort},
                   account_ids=_allowed_agent_account_ids(key_rec), offset=offset, limit=limit)
    return result["items"]


@app.get("/agent/messages/count", response_model=TotalResponse)
def agent_count_messages(request: Request, folder: str = "INBOX", account_id: int | None = None,
                               search: str | None = None, all_folders: bool = False,
                               include_deleted: bool = False):
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    _filter_agent_account(key_rec, account_id)
    from ogygia.workspace_api import _call
    total = _call(vault.count_messages, {"folder": folder, "account_id": account_id, "search": search,
                 "all_folders": all_folders, "include_deleted": include_deleted},
                 account_ids=_allowed_agent_account_ids(key_rec))
    return {"total": total}


@app.get("/agent/messages/{email_id}", response_model=MessageDetail)
def agent_get_message(request: Request, email_id: int):
    """Get full email details."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    em = _get_agent_email(vault, key_rec, email_id)
    em["attachments"] = vault.get_attachments(email_id)
    em["capture_envelope"] = vault.capture_envelope(email_id)
    if em["capture_envelope"]:
        em["capture_envelope"]["relay"] = vault.capture_relay_result(em["capture_envelope"]["id"])
    return em


@app.get("/agent/messages/{email_id}/content", response_model=MessageContent)
def agent_get_message_content(request: Request, email_id: int):
    """Get the message body content only."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    em = _get_agent_email(vault, key_rec, email_id)
    return _message_content_payload(em)


@app.get("/agent/messages/{email_id}/attachments", response_model=AttachmentsResponse)
def agent_list_attachments(request: Request, email_id: int):
    """List attachments for an email (metadata only, no blobs)."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    _get_agent_email(vault, key_rec, email_id)
    atts = vault.get_attachments(email_id)
    return {"attachments": atts}


@app.get("/agent/messages/{email_id}/attachments/{attachment_id}", response_class=Response,
         responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
def agent_get_attachment(request: Request, email_id: int, attachment_id: int):
    """Download a single attachment for an email."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "read")
    _get_agent_email(vault, key_rec, email_id)
    att = vault.get_attachment(attachment_id)
    if not att or att.get("email_id") != email_id:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    data = vault.get_attachment_data(attachment_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    filename = str(att.get("filename") or f"attachment_{attachment_id}")
    safe_filename = filename.replace('"', "_")
    content_type = att.get("content_type") or "application/octet-stream"
    return Response(
        content=data,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


@app.patch("/agent/messages/{email_id}/read", response_model=LocalMutationResult)
def agent_mark_message_read(request: Request, email_id: int, req: MarkReadRequest):
    return _individual_mutation(request, email_id, "read", req.is_read)


@app.patch("/agent/messages/{email_id}/flag", response_model=LocalMutationResult)
def agent_mark_message_flagged(request: Request, email_id: int, req: MarkFlaggedRequest):
    return _individual_mutation(request, email_id, "flag", req.is_flagged)


@app.post("/agent/messages/{email_id}/spam", response_model=LocalMutationResult)
def agent_mark_message_spam(request: Request, email_id: int):
    return _individual_mutation(request, email_id, "spam")


@app.patch("/agent/messages/{email_id}/move", response_model=LocalMutationResult)
def agent_move_message(request: Request, email_id: int, req: MoveEmailRequest):
    return _individual_mutation(request, email_id, "move", req.folder)


@app.patch("/agent/messages/{email_id}/labels", response_model=LocalMutationResult)
def agent_set_message_labels(request: Request, email_id: int, req: SetLabelsRequest):
    return _individual_mutation(request, email_id, "labels", req.tags)


@app.post("/agent/sync", response_model=SyncStartedResponse)
def agent_trigger_sync(
    request: Request,
    background_tasks: BackgroundTasks,
    account_id: int | None = Query(default=None, ge=0),
    req: SyncRequest | None = None,
):
    """Trigger sync for permitted accounts."""
    vault, key_rec = _get_agent_vault(request)
    _check_agent_permission(key_rec, "sync")
    from ogygia.workspace_api import JobRequest, start_job
    data = req.model_dump() if req else {}
    if account_id is not None:
        data["account_id"] = account_id
    job = start_job(_agent_workspace_context(vault, key_rec), JobRequest(**data))
    return {"status": "ok", "message": "Sync started.", "job_id": job["id"], "job": job}


@app.get("/agent/sync/status", response_model=SyncStatusResponse)
def agent_sync_status(request: Request):
    """Check sync status for this API key."""
    vault, key_rec = _get_agent_vault(request)
    permissions = {value.strip() for value in key_rec.get("permissions", "").split(",") if value.strip()}
    if not permissions.intersection({"read", "sync"}):
        raise HTTPException(403, "API key lacks read or sync permission.")
    from ogygia.workspace_api import job_status
    sid = _agent_identity(vault, key_rec)
    if hasattr(vault, "_get_conn"):
        durable_status = job_status(vault, _allowed_agent_account_ids(key_rec), initiator=None if "read" in permissions else sid)
        if durable_status is not None:
            return durable_status
    return _sync_status_payload(sid)


def _owner_workspace_context() -> WorkspaceContext:
    # Durable audit identity must never be an owner authentication credential.
    # Read-only agents can inspect scoped operations/jobs, so storing a session
    # bearer here would grant them the owner's broader authority.
    identity = "owner_" + hashlib.sha256(_get_session_id().encode()).hexdigest()
    return WorkspaceContext(_get_vault(), None, {"type": "owner", "id": identity}, set(PERMISSIONS))


def _agent_workspace_context(vault: OgygiaStorage, key_rec: dict[str, Any]) -> WorkspaceContext:
    from ogygia.permissions import senders
    return WorkspaceContext(vault, _allowed_agent_account_ids(key_rec),
                            {"type": "agent", "id": _agent_identity(vault, key_rec), "name": key_rec.get("name", "API Key"),
                             "fingerprint": key_rec.get("fingerprint")},
                            {value.strip() for value in key_rec.get("permissions", "").split(",") if value.strip()},
                            senders(key_rec))


def _workspace_context(request: Request, permission: str) -> WorkspaceContext:
    if request.url.path.startswith("/agent/"):
        vault, key_rec = _get_agent_vault(request)
        if permission != "discover":
            _check_agent_permission(key_rec, permission)
        return _agent_workspace_context(vault, key_rec)
    return _owner_workspace_context()


@app.get("/agent/client/bootstrap")
def delegated_client_bootstrap(request: Request):
    from ogygia.delegated_client_api import bootstrap
    return bootstrap(_workspace_context(request, "discover"))


@app.get("/agent/status/metadata")
def delegated_client_metadata(request: Request):
    from ogygia.delegated_client_api import account_metadata, status
    from ogygia.workspace_api import capabilities_payload
    ctx = _workspace_context(request, "discover")
    return {**status(ctx), "accounts": account_metadata(ctx), "capabilities": capabilities_payload(ctx)}


@app.post("/agent/remote-images")
async def delegated_remote_image(req: RemoteImageRequest, request: Request):
    await run_in_threadpool(_authorize_delegated_remote_image, request)
    return await _remote_image_response(req)


def _authorize_delegated_remote_image(request: Request) -> None:
    # This async endpoint bypasses VaultRequestRoute's synchronous wrapper.
    # Its auth worker must own cleanup if cancellation finishes middleware
    # before cold key discovery acquires a vault lease. Image fetch uses no SQL.
    handles = []
    token = vault_runtime.request_handles.set(handles)
    try:
        _workspace_context(request, "read")
    finally:
        try:
            vault_runtime.release(handles)
        finally:
            vault_runtime.request_handles.reset(token)


@app.get("/agent/inline-images/{attachment_id}")
def delegated_inline_image(attachment_id: int, request: Request):
    from ogygia.delegated_client_api import inline_image
    return inline_image(_workspace_context(request, "read"), attachment_id)


@app.get("/agent/messages/{email_id}/thread", response_model=ThreadResponse)
def agent_message_thread(email_id: int, request: Request, account_id: int | None = None):
    ctx = _workspace_context(request, "read")
    try:
        em = ctx.vault.require_message_scope(email_id, account_ids=ctx.allowed_account_ids)
    except KeyError as exc:
        raise HTTPException(404, "Email not found.") from exc
    except PermissionError as exc:
        raise HTTPException(403, "No access to this email's account.") from exc
    if account_id is not None:
        ctx.validate_accounts({"account_id": account_id})
        if em.get("account_id") != account_id:
            raise HTTPException(404, "Email not found in this account.")
    from ogygia.workspace_api import _call
    thread = _call(ctx.vault.get_thread_for_email, email_id, account_ids=ctx.allowed_account_ids)
    return {"thread": thread, "count": len(thread)}


@app.get("/agent/labels", response_model=LabelsResponse)
def agent_labels(request: Request, account_id: int | None = None):
    ctx = _workspace_context(request, "read")
    if account_id is not None:
        ctx.validate_accounts({"account_id": account_id})
    from ogygia.delegated_client_api import labels
    return {"labels": labels(ctx, account_id)}


@app.get("/agent/filters", response_model=FiltersResponse)
def agent_filters(request: Request, account_id: int | None = None):
    ctx = _workspace_context(request, "read")
    if account_id is not None:
        ctx.validate_accounts({"account_id": account_id})
    if account_id is None and ctx.allowed_account_ids is not None:
        filters = [rule for account in sorted(ctx.allowed_account_ids) for rule in ctx.vault.list_filters(account)]
    else:
        filters = ctx.vault.list_filters(account_id)
    return {"filters": filters}


@app.post("/agent/filters", response_model=FilterCreatedResponse)
def agent_create_filter(req: FilterRequest, request: Request):
    ctx = _workspace_context(request, "write")
    ctx.validate_accounts({"account_id": req.account_id})
    return {"id": ctx.vault.add_filter(req.model_dump())}


def _scoped_filter(ctx: WorkspaceContext, filter_id: int) -> dict[str, Any]:
    rule = next((rule for rule in ctx.vault.list_filters() if rule["id"] == filter_id), None)
    if rule is None:
        raise HTTPException(404, "Filter not found.")
    ctx.validate_accounts({"account_id": rule["account_id"]})
    return rule


@app.put("/agent/filters/{filter_id}", response_model=ActionResponse)
def agent_update_filter(filter_id: int, req: FilterUpdateRequest, request: Request):
    ctx = _workspace_context(request, "write")
    _scoped_filter(ctx, filter_id)
    ctx.vault.update_filter(filter_id, req.model_dump(exclude_none=True))
    return {"status": "ok"}


@app.delete("/agent/filters/{filter_id}", response_model=ActionResponse)
def agent_delete_filter(filter_id: int, request: Request):
    ctx = _workspace_context(request, "write")
    _scoped_filter(ctx, filter_id)
    ctx.vault.delete_filter(filter_id)
    return {"status": "ok"}


install_routes(app, _workspace_context, _get_session_id)
from ogygia.key_admin import install_routes as install_key_routes, validate_principal
from ogygia.vault_transfer import install_routes as install_transfer_routes
from ogygia.local_read import install_routes as install_read_routes
from ogygia.local_write import install_routes as install_write_routes
from ogygia.local_sync_api import install_routes as install_sync_routes
from ogygia.archive_transfer import install_routes as install_archive_routes

install_key_routes(app, _workspace_context)
install_transfer_routes(app, _workspace_context)
install_read_routes(app, _workspace_context)
install_write_routes(app, _workspace_context)
install_sync_routes(app, _workspace_context, validate_principal)
install_archive_routes(app, _workspace_context)
from ogygia.outbound_api import install_routes as install_outbound_routes
install_outbound_routes(app, _workspace_context)
from ogygia.capture_api import install_routes as install_capture_routes
install_capture_routes(app, _workspace_context)
from ogygia.relay_api import install_routes as install_relay_routes
install_relay_routes(app, _workspace_context)
from ogygia.outbound_http import install as install_outbound_http
install_outbound_http(app)
from ogygia.archive_http import install as install_archive_http
install_archive_http(app)

@app.exception_handler(RequestValidationError)
async def safe_validation_error(_request, exc):
    errors = [{"type": e["type"], "loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


def _workspace_openapi():
    """Document bearer security on compatibility and typed agent endpoints."""
    from fastapi.openapi.utils import get_openapi

    if app.openapi_schema is None:
        schema = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["AgentBearer"] = {
            "type": "http", "scheme": "bearer", "bearerFormat": "X25519 private key",
            "description": "Base64 X25519 private key; permissions and account scope are revalidated against the live vault key sidecar."}
        schema["components"]["securitySchemes"].update({
            "OwnerSessionBearer": {"type": "http", "scheme": "bearer", "description": "Session returned by /api/client/unlock."},
            "OwnerSessionCookie": {"type": "apiKey", "in": "cookie", "name": _SESSION_COOKIE},
        })
        for path, methods in schema["paths"].items():
            if path.startswith("/agent/"):
                for method in methods.values():
                    method["security"] = [{"AgentBearer": []}]
            elif path.startswith("/api/") and path not in {"/api/info", "/api/vaults", "/api/status", "/api/unlock", "/api/client/unlock", "/api/create"} and not path.startswith("/api/desktop/"):
                for method in methods.values():
                    method["security"] = [{"OwnerSessionBearer": []}, {"OwnerSessionCookie": []}]
        app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _workspace_openapi
