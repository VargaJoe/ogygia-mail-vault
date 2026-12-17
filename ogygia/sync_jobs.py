"""Durable sync jobs and an owner-accessible scheduler, inside the encrypted vault.

Workers and schedules use independent service handles. Owner session expiry
does not affect launches or in-flight work. Interrupted jobs rescan
mailbox identity and deduplicate committed messages when explicitly retried.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from ogygia.storage import OgygiaStorage
from ogygia.sync import SyncEngine, SyncStopped, provider_error
from ogygia.vault_runtime import VaultMaintenanceBusy, vault_runtime

logger = logging.getLogger(__name__)
TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
_PROGRESS_KEYS = {"phase", "account_id", "account_name", "account_index", "account_total",
                  "folder", "folder_index", "folder_total", "message_index", "message_total",
                  "mailbox_messages", "remote_messages", "scan_limit", "downloaded", "failed",
                  "uidvalidity", "previous_uidvalidity", "legacy_uidvalidity", "identity_reset",
                  "warning_code", "warning", "error_code", "error", "retryable",
                  "retry_attempt", "retry_limit", "retry_delay_seconds", "scanned",
                  "downloaded_messages", "committed"}


def _stamp(value: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if value is None else value, timezone.utc).isoformat()


def _path(vault: OgygiaStorage) -> str:
    return str(Path(vault.vault_path).resolve()).casefold()


@contextmanager
def _storage_lease(vault: OgygiaStorage):
    """Keep internal scheduler SQL alive across immediate owner-session lock."""
    if vault_runtime.request_handles.get() is not None:
        vault_runtime.lease(vault)
        yield
        return
    handles = []
    token = vault_runtime.request_handles.set(handles)
    try:
        vault_runtime.lease(vault)
        yield
    finally:
        try:
            vault_runtime.release(handles)
        finally:
            vault_runtime.request_handles.reset(token)


def _leased_start(operation):
    @wraps(operation)
    def start(self, vault, *args, **kwargs):
        try:
            with _storage_lease(vault):
                return operation(self, vault, *args, **kwargs)
        except VaultMaintenanceBusy:
            raise SyncBusyError(None) from None
    return start


class SyncBusyError(RuntimeError):
    def __init__(self, job_id: str | None):
        super().__init__("A sync is already active for this vault.")
        self.job_id = job_id


class SyncScheduleUnavailable(RuntimeError):
    """A scheduled launch lost live authorization before worker acceptance."""


class SyncOwnerUnavailable(SyncScheduleUnavailable):
    """A scheduled launch lost its live owner before worker acceptance."""


class SyncJobService:
    def __init__(self, *, engine_factory: Callable[..., Any] | None = None,
                 auto_scheduler: bool = True) -> None:
        self._lock = threading.RLock()
        # Session refresh/lock must not queue behind scheduler/history SQL.
        # Only in-memory registry operations and worker acceptance use this lock.
        self._owner_lock = threading.RLock()
        self._active: dict[str, dict[str, Any]] = {}
        self._provider_leases: dict[str, tuple[int, int]] = {}
        self._maintenance: set[str] = set()
        self._recovered: set[str] = set()
        self._owners: dict[str, OgygiaStorage] = {}
        self._owner_expiry: dict[str, float | None] = {}
        self._owner_paths: dict[str, str] = {}
        self._owner_tokens: dict[str, object] = {}
        self._services: dict[str, tuple] = {}
        self._engine_factory = engine_factory
        self._auto_scheduler = auto_scheduler
        self._scheduler_thread: threading.Thread | None = None
        self._shutdown = threading.Event()
        self.principal_validator: Callable | None = None

    @staticmethod
    def _save(vault: OgygiaStorage, job: dict[str, Any]) -> None:
        conn = vault._get_conn()
        conn.execute("CREATE TABLE IF NOT EXISTS sync_jobs (job_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute("INSERT OR REPLACE INTO sync_jobs(job_id,payload) VALUES (?,?)",
                     (job["id"], json.dumps(job, ensure_ascii=False)))
        conn.commit()

    @staticmethod
    def _audit(vault: OgygiaStorage, kind: str, job: dict[str, Any]) -> None:
        append = getattr(vault, "append_event", None)
        if append:
            for account_id in job["account_ids"]:
                append(kind, account_id=account_id, payload={"job_id": job["id"],
                       "status": job["status"], "initiator": job["initiator"].get("type", "unknown")})

    def _recover(self, vault: OgygiaStorage) -> None:
        key = _path(vault)
        if key in self._recovered:
            return
        conn = vault._get_conn()
        conn.execute("CREATE TABLE IF NOT EXISTS sync_jobs (job_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.commit()
        active_id = self._active.get(key, {}).get("job", {}).get("id")
        for row in conn.execute("SELECT payload FROM sync_jobs").fetchall():
            job = json.loads(row[0])
            if job["status"] not in TERMINAL and job["id"] != active_id:
                job.update(status="interrupted", finished_at=_stamp(),
                           error="Application stopped before this job completed. Retry to rescan safely.")
                job["progress"].update(phase="interrupted", updated_at=job["finished_at"], eta_seconds=0)
                self._save(vault, job)
                self._audit(vault, "sync_interrupted", job)
        self._recovered.add(key)

    @_leased_start
    def start(self, vault: OgygiaStorage, initiator: dict[str, Any] | str,
              account_id: int | None = None, folders: list[str] | None = None,
              account_ids: set[int] | None = None, progress_callback=None,
              on_complete=None, run_async: bool = True, retry_of: str | None = None,
              allow_remote_write: bool | None = None, schedule_service: tuple | None = None,
              schedule_check: Callable | None = None) -> dict[str, Any]:
        with self._lock:
            key = _path(vault)
            if key in self._provider_leases or key in self._maintenance:
                raise SyncBusyError(None)
            if schedule_service is not None and not self.service_active(schedule_service):
                raise SyncScheduleUnavailable("Background service is disabled.")
            self._recover(vault)
            if key in self._active:
                raise SyncBusyError(self._active[key]["job"]["id"])
            accounts = vault.list_accounts()
            available = {int(account["id"]) for account in accounts}
            requested = {account_id} if account_id is not None else account_ids
            if requested is not None and not set(requested).issubset(available):
                raise ValueError("Selected account does not exist in this vault.")
            capture = {int(account["id"]) for account in accounts if account.get("source_kind") == "smtp_capture"}
            if requested is not None and set(requested).intersection(capture):
                raise ValueError("Capture mailboxes cannot sync with an IMAP provider.")
            if account_id is not None and account_ids is not None and account_id not in account_ids:
                raise ValueError("Selected account is outside the sync scope.")
            selected = sorted(int(account["id"]) for account in accounts
                              if account.get("source_kind") != "smtp_capture" and (account_id == account["id"] if account_id is not None
                                  else bool(account.get("enabled", 1)) and (account_ids is None or account["id"] in account_ids)))
            if not selected:
                raise ValueError("No enabled accounts are available in this sync scope.")
            if folders is not None and (not folders or any(not isinstance(folder, str) or not folder.strip() or "\r" in folder or "\n" in folder for folder in folders)):
                raise ValueError("Select at least one valid mailbox.")
            source = initiator if isinstance(initiator, dict) else {"type": "owner", "id": str(initiator)}
            identity = {name: source[name] for name in ("type", "id", "name") if name in source}
            # Session IDs are bearer credentials. Durable job observers may be
            # restricted agents, so never expose an owner's live token as an actor.
            if identity.get("type") in {"owner", "scheduler"} and "id" in identity:
                identity["id"] = "owner_" + hashlib.sha256(str(identity["id"]).encode()).hexdigest()
            password = vault._password
            if password is None:
                raise ValueError("Vault must be unlocked to start a sync.")
            job = {"id": uuid.uuid4().hex, "status": "queued", "account_ids": selected,
                   "account_id": account_id, "folders": list(dict.fromkeys(folders)) if folders is not None else None,
                   "initiator": identity, "created_at": _stamp(), "started_at": None,
                   "finished_at": None, "progress": {"phase": "queued"}, "warnings": [],
                   "result": None, "error": None, "retry_of": retry_of}
            job["allow_remote_write"] = bool(source.get("type") != "agent" if allow_remote_write is None else allow_remote_write)
            self._save(vault, job)
            self._audit(vault, "sync_started", job)
            control = {"job": job, "stop": threading.Event(), "thread": None}
            control["service"] = schedule_service
            args = (str(vault.vault_path), password, key, control, progress_callback, on_complete)
            schedule_error = None
            if schedule_service is not None:
                # SQL preparation may wait for an arbitrarily long time. Check
                # accounts first, then fresh sidecar grants, without holding the
                # owner registry lock across either storage operation.
                enabled = {int(account["id"]) for account in vault.list_accounts() if account.get("enabled", 1)}
                scope = set(requested) if requested is not None else set(selected)
                if not scope.issubset(enabled):
                    schedule_error = "Scheduled accounts became unavailable before sync could start."
                if source.get("type") == "agent":
                    try:
                        live = self.principal_validator(vault, source) if self.principal_validator else None
                    except Exception:
                        live = None
                    if not live or not {"manage_sync", "sync"}.issubset(set(live.get("permissions", []))) or (
                            live.get("account_ids") is not None and not scope.issubset(set(live["account_ids"]))):
                        schedule_error = "Scheduled issuer authorization changed before sync could start."
                    else:
                        job["allow_remote_write"] = "remote_write" in set(live.get("permissions", []))
            with self._owner_lock:
                owner_lost = schedule_service is not None and not self.service_active(schedule_service)
                if schedule_check is not None and not schedule_check():
                    schedule_error = "Schedule changed before worker acceptance."
                if not owner_lost and schedule_error is None:
                    # This is the acceptance boundary: unregister either wins
                    # first, or leaves an already accepted independent worker.
                    self._active[key] = control
                    if run_async:
                        thread = threading.Thread(target=self._run, args=args, daemon=False,
                                                  name="ogygia-sync-" + job["id"][:8])
                        control["thread"] = thread
                        thread.start()
            if owner_lost or schedule_error is not None:
                job.update(status="cancelled", finished_at=_stamp(),
                           error="Service disabled before the scheduled sync could start." if owner_lost else schedule_error)
                job["progress"].update(phase="cancelled", updated_at=job["finished_at"])
                self._save(vault, job)
                self._audit(vault, "sync_schedule_paused", job)
                raise SyncScheduleUnavailable(job["error"])
            if run_async:
                return copy.deepcopy(job)
        self._run(*args)
        return copy.deepcopy(job)

    def _run(self, vault_path, password, key, control, callback, on_complete) -> None:
        vault = OgygiaStorage(vault_path)
        job = control["job"]
        started = time.monotonic()
        errors: list[str] = []
        partial_results: dict[str, dict[str, int]] = {}
        folder_started: dict[tuple[Any, Any], float] = {}

        def progress(event):
            with self._lock:
                clean = {name: value for name, value in event.items() if name in _PROGRESS_KEYS}
                now = time.monotonic()
                folder_key = (event.get("account_id"), event.get("folder"))
                index, total = int(event.get("message_index") or 0), int(event.get("message_total") or 0)
                if event.get("phase") == "downloading" and index == 0:
                    folder_started[folder_key] = now
                if folder_key[0] is not None and folder_key[1] is not None and "downloaded" in event:
                    partial_results.setdefault(str(folder_key[0]), {})[str(folder_key[1])] = int(event["downloaded"])
                clean.update(elapsed_seconds=round(now - started, 1),
                             started_at=job["started_at"], updated_at=_stamp(),
                             percent=round(min(100, index * 100 / total), 1) if total else None,
                             eta_seconds=max(0, round((total - index) * (now - folder_started[folder_key]) / index))
                                         if total and index and folder_key in folder_started else None)
                job["progress"] = clean
                if event.get("phase") in {"account_error", "folder_error"}:
                    errors.append(event["phase"])
                    clean["error"] = event.get("error") or "Remote sync operation failed. Retry to rescan safely."
                    job["error_code"] = event.get("error_code", "provider_operation")
                    job["retryable"] = bool(event.get("retryable"))
                    job["warnings"].append({"account_id": event.get("account_id"),
                        "folder": event.get("folder"), "warning_code": event.get("error_code", event["phase"]),
                        "warning": clean["error"], "retryable": bool(event.get("retryable"))})
                if event.get("phase") == "folder_complete" and int(event.get("failed") or 0) > 0:
                    errors.append("message_import_failed")
                    job["warnings"].append({"account_id": event.get("account_id"),
                        "folder": event.get("folder"), "warning_code": "message_import_failed",
                        "warning": "Some messages could not be stored. Retry to fetch uncommitted messages."})
                if event.get("warning_code"):
                    warning = {name: clean[name] for name in ("account_id", "folder", "uidvalidity",
                               "previous_uidvalidity", "warning_code", "warning") if name in clean}
                    if warning not in job["warnings"] and len(job["warnings"]) < 100:
                        job["warnings"].append(warning)
                        self._audit(vault, "sync_warning", job)
                clean["warnings"] = copy.deepcopy(job["warnings"])
                self._save(vault, job)
            if callback:
                try:
                    callback(copy.deepcopy(clean))
                except Exception:
                    logger.warning("Sync observer callback failed.")

        try:
            vault.open(password)
            password = None
            with self._lock:
                job.update(status="running", started_at=_stamp())
                self._save(vault, job)
            factory = self._engine_factory or SyncEngine
            engine = factory(vault, progress_callback=progress, stop_event=control["stop"])
            engine._allow_remote_write = job["allow_remote_write"]
            engine._delegated = job["initiator"].get("type") == "agent"
            def authority_check():
                service = control.get("service")
                if service is not None and not self.service_active(service):
                    raise SyncStopped("Background service disabled.")
                if engine._delegated:
                    live = self.principal_validator(vault, job["initiator"]) if self.principal_validator else None
                    if (not live or "sync" not in set(live.get("permissions", [])) or
                            service is not None and "manage_sync" not in set(live.get("permissions", [])) or
                            live.get("account_ids") is not None and not set(job["account_ids"]).issubset(set(live["account_ids"]))):
                        raise SyncStopped("Sync authority was revoked or narrowed.")
                    if job["allow_remote_write"] and "remote_write" not in set(live.get("permissions", [])):
                        raise SyncStopped("Provider write authority was withdrawn.")
                    engine._allow_remote_write = job["allow_remote_write"] and "remote_write" in set(live.get("permissions", []))
                if service is not None:
                    enabled = {a["id"] for a in vault.list_accounts() if a.get("enabled", 1)}
                    if not set(job["account_ids"]).issubset(enabled):
                        raise SyncStopped("Scheduled account disabled.")
            engine._authority_check = authority_check
            authority_check()
            if job["account_id"] is not None:
                result = {str(job["account_id"]): engine.sync(job["account_id"], folders=job["folders"])}
            else:
                result = {str(account): value for account, value in engine.sync_all_accounts(
                    folders=job["folders"], account_ids=set(job["account_ids"])).items()}
            with self._lock:
                job["result"] = result
                job["status"] = "cancelled" if control["stop"].is_set() else "failed" if errors else "completed"
                if errors:
                    job["error"] = "One or more remote mailboxes failed. Retry to rescan safely."
        except SyncStopped:
            job["status"] = "cancelled"
        except BaseException as exc:
            job["status"] = "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed"
            error = provider_error(exc)
            job["error"] = str(error)
            job["error_code"] = error.code
            job["retryable"] = error.retryable
            logger.warning("Sync job failed (%s).", type(exc).__name__)
        finally:
            with self._lock:
                job["finished_at"] = _stamp()
                job["elapsed_seconds"] = round(time.monotonic() - started, 1)
                if job["result"] is None:
                    job["result"] = partial_results
                phase = {"completed": "complete_with_warnings" if job["warnings"] else "complete",
                         "failed": "failed", "cancelled": "cancelled", "interrupted": "interrupted"}[job["status"]]
                job["progress"].update(phase=phase, updated_at=job["finished_at"],
                    started_at=job["started_at"], elapsed_seconds=job["elapsed_seconds"], eta_seconds=0,
                    warnings=copy.deepcopy(job["warnings"]),
                    percent=100 if job["status"] == "completed" else job["progress"].get("percent"))
                try:
                    self._save(vault, job)
                    self._audit(vault, "sync_" + job["status"], job)
                except Exception:
                    logger.error("Could not persist sync job completion.")
                    self._recovered.discard(key)
            try:
                vault.close()
            finally:
                # Keep the worker visible to shutdown until SQLCipher has
                # released its connections, including completion-close races.
                with self._lock:
                    self._active.pop(key, None)
                    if on_complete:
                        try:
                            on_complete(copy.deepcopy(job))
                        except Exception:
                            logger.warning("Sync completion observer failed.")

    def list_jobs(self, vault: OgygiaStorage, allowed_account_ids: set[int] | None = None,
                  initiator: dict[str, Any] | str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            self._recover(vault)
            rows = vault._get_conn().execute("SELECT payload FROM sync_jobs").fetchall()
            jobs = [json.loads(row[0]) for row in rows]
            if allowed_account_ids is not None:
                jobs = [job for job in jobs if set(job["account_ids"]).issubset(allowed_account_ids)]
            if initiator is not None:
                jobs = [job for job in jobs if (job["initiator"] == initiator if isinstance(initiator, dict)
                                              else job["initiator"].get("id") == initiator)]
            return sorted(jobs, key=lambda job: job["created_at"], reverse=True)[:max(1, min(limit, 200))]

    def get(self, vault: OgygiaStorage, job_id: str,
            allowed_account_ids: set[int] | None = None) -> dict[str, Any] | None:
        with self._lock:
            self._recover(vault)
            row = vault._get_conn().execute("SELECT payload FROM sync_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                return None
            job = json.loads(row[0])
            return job if allowed_account_ids is None or set(job["account_ids"]).issubset(allowed_account_ids) else None

    def stop(self, vault: OgygiaStorage, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self.get(vault, job_id)
            control = self._active.get(_path(vault))
            if control and control["job"]["id"] == job_id:
                control["stop"].set()
                control["job"]["status"] = "stopping"
                control["job"]["progress"].update(phase="stopping", updated_at=_stamp())
                self._save(vault, control["job"])
                self._audit(vault, "sync_stop_requested", control["job"])
                return copy.deepcopy(control["job"])
            return job

    @contextmanager
    def provider_maintenance(self, vault: OgygiaStorage):
        """Per-vault provider/configuration lease without holding the global lock."""
        key, identity = _path(vault), threading.get_ident()
        with self._lock:
            if key in self._maintenance:
                raise SyncBusyError(None)
            if key in self._active:
                raise SyncBusyError(self._active[key]["job"]["id"])
            previous = self._provider_leases.get(key)
            if previous and previous[0] != identity:
                raise SyncBusyError(None)
            self._provider_leases[key] = (identity, previous[1] + 1 if previous else 1)
        try:
            yield
        finally:
            with self._lock:
                current = self._provider_leases[key]
                if current[1] == 1:
                    self._provider_leases.pop(key, None)
                else:
                    self._provider_leases[key] = (identity, current[1] - 1)

    @contextmanager
    def maintenance(self, vault: OgygiaStorage):
        """Reserve one vault for rekey/transfer without blocking other vaults."""
        key = _path(vault)
        with self._lock:
            if key in self._provider_leases or key in self._maintenance:
                raise SyncBusyError(None)
            active = self._active.get(key)
            if active:
                raise SyncBusyError(active["job"]["id"])
            self._maintenance.add(key)
        try:
            yield
        finally:
            with self._lock:
                self._maintenance.remove(key)

    def retry(self, vault: OgygiaStorage, job_id: str, initiator: dict[str, Any] | str,
              allowed_account_ids: set[int] | None = None, **kwargs) -> dict[str, Any]:
        previous = self.get(vault, job_id, allowed_account_ids)
        if previous is None:
            raise ValueError("Sync job was not found in this scope.")
        if previous["status"] not in TERMINAL:
            raise ValueError("Active sync jobs cannot be retried.")
        return self.start(vault, initiator, account_id=previous["account_id"],
                          account_ids=set(previous["account_ids"]), folders=previous["folders"],
                          retry_of=job_id, **kwargs)

    @staticmethod
    def _schedule(vault: OgygiaStorage) -> dict[str, Any]:
        row = vault._get_conn().execute("SELECT value FROM vault_meta WHERE key='sync_schedule'").fetchone()
        return json.loads(row[0]) if row else {"enabled": False, "interval_seconds": 300,
               "account_ids": None, "folders": None, "next_run_at": None,
               "last_run_at": None, "last_job_id": None}

    @staticmethod
    def _save_schedule(vault, settings):
        conn = vault._get_conn()
        conn.execute("INSERT OR REPLACE INTO vault_meta(key,value) VALUES ('sync_schedule',?)",
                     (json.dumps(settings),))
        conn.commit()

    def configure(self, vault: OgygiaStorage, owner_id: str, *, enabled: bool,
                  interval_seconds: int = 300, account_ids: set[int] | None = None,
                  folders: list[str] | None = None) -> dict[str, Any]:
        if not 30 <= interval_seconds <= 86400:
            raise ValueError("Autosync interval must be between 30 and 86400 seconds.")
        if account_ids is not None and not account_ids.issubset({account["id"] for account in vault.list_accounts()
                                                               if account.get("source_kind") != "smtp_capture"}):
            raise ValueError("Autosync scope includes an unavailable IMAP account.")
        if folders is not None and (not folders or any(not isinstance(folder, str) or not folder.strip() or "\r" in folder or "\n" in folder for folder in folders)):
            raise ValueError("Select at least one valid mailbox.")
        with self._lock:
            settings = self._schedule(vault)
            settings.update(enabled=bool(enabled), interval_seconds=int(interval_seconds),
                            account_ids=sorted(account_ids) if account_ids is not None else None,
                            folders=folders, next_run_at=_stamp(time.time() + interval_seconds) if enabled else None)
            self._save_schedule(vault, settings)
            return self.scheduler_status(vault)

    def register_owner(self, vault: OgygiaStorage, owner_id: str,
                       expires_at: float | None = None) -> None:
        key = _path(vault)
        with self._owner_lock:
            if self._owners.get(owner_id) is not vault:
                self._owner_tokens[owner_id] = object()
            self._owners[owner_id] = vault
            self._owner_paths[owner_id] = key
            if owner_id not in self._owner_expiry or expires_at is not None:
                self._owner_expiry[owner_id] = expires_at
            self._shutdown.clear()
            if self._auto_scheduler and (self._scheduler_thread is None or not self._scheduler_thread.is_alive()):
                self._scheduler_thread = threading.Thread(target=self._schedule_loop, daemon=True,
                                                          name="ogygia-autosync")
                self._scheduler_thread.start()

    def unregister_owner(self, owner_id: str) -> None:
        with self._owner_lock:
            self._owners.pop(owner_id, None)
            self._owner_expiry.pop(owner_id, None)
            self._owner_paths.pop(owner_id, None)
            self._owner_tokens.pop(owner_id, None)

    def touch_owner(self, owner_id: str, expires_at: float) -> None:
        with self._owner_lock:
            if owner_id in self._owners:
                self._owner_expiry[owner_id] = expires_at

    def _expire_owners(self, now: float) -> None:
        with self._owner_lock:
            for owner_id, expiry in list(self._owner_expiry.items()):
                if expiry is not None and expiry <= now:
                    self.unregister_owner(owner_id)

    def owner_snapshots(self, vault: OgygiaStorage | None = None, now: float | None = None) -> list[tuple]:
        key = _path(vault) if vault is not None else None
        with self._owner_lock:
            self._expire_owners(time.time() if now is None else now)
            return [(identity, owner, self._owner_tokens[identity]) for identity, owner in self._owners.items()
                    if owner.is_open and (key is None or self._owner_paths[identity] == key)]

    def owner_active(self, snapshot: tuple) -> bool:
        identity, owner, token = snapshot
        with self._owner_lock:
            self._expire_owners(time.time())
            return self._owners.get(identity) is owner and self._owner_tokens.get(identity) is token and owner.is_open

    def scheduler_status(self, vault: OgygiaStorage) -> dict[str, Any]:
        with self._lock:
            settings = self._schedule(vault)
            accessible = bool(self.service_snapshots(vault))
            return {**settings, "paused": not settings["enabled"] or not accessible,
                    "active_job_id": self._active.get(_path(vault), {}).get("job", {}).get("id"),
                    "last_job": self.get(vault, settings["last_job_id"]) if settings["last_job_id"] else None,
                    "pause_reason": "disabled" if not settings["enabled"] else None if accessible else "service_unavailable"}

    def register_service(self, vault: OgygiaStorage, *, validator=None) -> None:
        """Register a service-owned handle, never an interactive owner session."""
        with self._owner_lock:
            self._services[_path(vault)] = (vault, object(), validator)
            self._shutdown.clear()
            if self._auto_scheduler and (self._scheduler_thread is None or not self._scheduler_thread.is_alive()):
                self._scheduler_thread = threading.Thread(target=self._schedule_loop, daemon=True, name="ogygia-autosync")
                self._scheduler_thread.start()

    def unregister_service(self, vault):
        with self._owner_lock:
            self._services.pop(_path(vault), None)

    def service_snapshots(self, vault=None):
        with self._owner_lock:
            values = list(self._services.items())
        return [(key, *value) for key, value in values
                if (vault is None or key == _path(vault)) and self.service_active((key, *value))]

    def service_active(self, snapshot):
        key, vault, token, validator = snapshot
        with self._owner_lock:
            current = self._services.get(key)
            valid = current is not None and current[0] is vault and current[1] is token and vault.is_open
        return valid and (validator is None or validator())

    def scheduler_tick(self, now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        started = []
        with self._lock:
            visited: set[str] = set()
            for service_state in self.service_snapshots():
                service_id, vault, _token, _validator = service_state
                key = _path(vault)
                if not vault.is_open or key in visited or key in self._maintenance:
                    continue
                visited.add(key)
                try:
                    with _storage_lease(vault):
                        settings = self._schedule(vault)
                        if not self.service_active(service_state):
                            continue
                        started.extend(self._delegated_tick(vault, now))
                        due = settings.get("next_run_at")
                        if not settings["enabled"] or due and datetime.fromisoformat(due).timestamp() > now:
                            continue
                        if key in self._active:
                            # Keep the due run pending until the current worker releases the vault.
                            continue
                        job = self.start(vault, {"type": "scheduler", "id": service_id},
                                         account_ids=set(settings["account_ids"]) if settings["account_ids"] is not None else None,
                                         folders=settings["folders"], schedule_service=service_state,
                                         schedule_check=lambda: self._schedule(vault) == settings)
                        settings.update(last_run_at=_stamp(now), next_run_at=_stamp(now + settings["interval_seconds"]),
                                        last_job_id=job["id"])
                        self._save_schedule(vault, settings)
                        started.append(job)
                except Exception as exc:
                    logger.warning("Autosync tick skipped (%s).", type(exc).__name__)
        return started

    def _delegated_tick(self, vault: OgygiaStorage, now: float) -> list[dict[str, Any]]:
        # Imported lazily: the API module holds the schedule persistence contract.
        from ogygia.local_sync_api import delegated_schedule_tick
        return delegated_schedule_tick(self, vault, now)

    def _schedule_loop(self) -> None:
        while not self._shutdown.wait(1):
            self.scheduler_tick()

    def shutdown(self, *, stop_workers: bool = False, wait: bool = False) -> None:
        with self._owner_lock:
            self._shutdown.set()
            self._owners.clear()
            self._owner_expiry.clear()
            self._owner_paths.clear()
            self._owner_tokens.clear()
            self._services.clear()
        if stop_workers:
            with self._lock:
                for control in self._active.values():
                    control["stop"].set()
        if wait:
            # Stop dispatch before taking the worker snapshot. A scheduler
            # already inside acceptance may still be creating its worker.
            scheduler = self._scheduler_thread
            if scheduler is not None and scheduler is not threading.current_thread():
                scheduler.join()
            with self._lock:
                if stop_workers:
                    for control in self._active.values():
                        control["stop"].set()
                workers = [control["thread"] for control in self._active.values()
                           if control.get("thread") is not None]
            for worker in workers:
                if worker is not threading.current_thread():
                    worker.join()


sync_jobs = SyncJobService()
