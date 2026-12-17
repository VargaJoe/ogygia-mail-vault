"""Encrypted snapshots and isolated restore to a new vault only.

The backup page key is independent of both the live password and API keys.
Staging never writes plaintext mail or persists a backup/restore password.
"""
from __future__ import annotations

import hashlib
import base64
import json
import os
import secrets
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, File, Form, HTTPException, Request, Security, UploadFile
from fastapi.responses import FileResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .vault_runtime import VaultMaintenanceBusy, vault_runtime

MAX_PACKAGE_BYTES = 20 * 1024**3
RESTORE_POLICY = "manual-resume; automatic-sync-and-provider-writes-disabled"


class BackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup_password: SecretStr = Field(min_length=12, max_length=1024)


class CommitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vault_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.cbox$")
    backup_password: SecretStr = Field(min_length=12, max_length=1024)
    new_password: SecretStr = Field(min_length=12, max_length=1024)


class TransferResult(BaseModel):
    id: str
    status: str
    bytes: int
    sha256: str
    schema_version: int
    encrypted: bool | None = None
    restored_keys: str | None = None
    target_policy: str | None = None
    vault_name: str | None = None
    rollback: str | None = None
    recovery_policy: str | None = None
    recovery_summary: dict[str, int] | None = None


def _whole(ctx):
    if ctx.allowed_account_ids is not None:
        raise HTTPException(403, {"code": "whole_vault_required", "message": "This operation requires an unrestricted whole-vault key."})


def _authorize(ctx, permission):
    # A queued worker must honor narrowing or revocation before committing work.
    from .key_admin import validate_principal
    principal = validate_principal(ctx.vault, ctx.initiator)
    if principal is None:
        raise HTTPException(401, {"code": "key_revoked", "message": "Key is no longer active."})
    if ctx.initiator.get("type") == "agent" and ctx.initiator.get("fingerprint") != principal.get("fingerprint"):
        raise HTTPException(401, {"code": "key_rotated", "message": "Key changed while the transfer was waiting. Sign in again."})
    if permission not in principal["permissions"] or principal["account_ids"] is not None:
        raise HTTPException(403, {"code": "whole_vault_required", "message": "Current whole-vault transfer permission is required."})


def _directory(vault):
    path = vault.vault_path.parent / ".ogygia-transfers"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def _connection(path, password):
    from .storage import _HAS_SQLCIPHER, _escape_pragma, sqlcipher
    if not _HAS_SQLCIPHER:
        raise HTTPException(503, {"code": "encryption_unavailable", "message": "Encrypted transfers require SQLCipher."})
    conn = sqlcipher.connect(str(path))
    try:
        conn.execute("PRAGMA key='" + _escape_pragma(password) + "'")
        conn.execute("PRAGMA cipher_compatibility=4")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn
    except Exception:
        conn.close()
        raise


def _digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _sidecar_key(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)


def _decrypt_sidecar(stage, password, manifest):
    from nacl.secret import SecretBox
    try:
        config = manifest["sidecar_encryption"]
        if config["algorithm"] != "scrypt-secretbox-v1":
            raise ValueError("Unsupported sidecar encryption")
        salt = base64.b64decode(config["salt"], validate=True)
        if len(salt) != 16:
            raise ValueError("Invalid salt")
        content = SecretBox(_sidecar_key(password, salt)).decrypt((stage / "vault.cbox.keys").read_bytes())
        data = json.loads(content)
        if not isinstance(data.get("key_slots"), list):
            raise ValueError("Invalid sidecar")
        return data
    except Exception as exc:
        raise HTTPException(422, {"code": "backup_authentication_failed", "message": "Encrypted backup metadata authentication failed."}) from exc


def _save(ctx, identity, kind, payload):
    conn = ctx.vault._get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS vault_transfers (id TEXT PRIMARY KEY, principal TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("INSERT OR REPLACE INTO vault_transfers VALUES(?,?,?,?)",
                 (identity, ctx.initiator["id"], kind, json.dumps(payload)))
    ctx.vault.append_event("vault_" + kind, payload={"transfer_id": identity, "status": payload["status"]}, _commit=False)
    conn.commit()


def _get(ctx, identity, kind=None):
    if not identity or any(c not in "0123456789abcdef" for c in identity) or len(identity) != 32:
        raise HTTPException(404, "Transfer not found.")
    conn = ctx.vault._get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS vault_transfers (id TEXT PRIMARY KEY, principal TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL)")
    row = conn.execute("SELECT principal,kind,payload FROM vault_transfers WHERE id=?", (identity,)).fetchone()
    if row is None or row[0] != ctx.initiator["id"] and ctx.initiator["type"] != "owner" or kind and row[1] != kind:
        raise HTTPException(404, "Transfer not found.")
    return json.loads(row[2])


@contextmanager
def _exclusive(vault):
    from .sync_jobs import SyncBusyError, sync_jobs
    try:
        with vault_runtime.maintenance(vault), sync_jobs.maintenance(vault):
            with vault_runtime.gate("keyring:" + str(vault._keyring.sidecar_path.resolve()).casefold()):
                # Background index workers must leave their connection before copy/rekey.
                stop = getattr(vault, "stop_search_index", None)
                if stop:
                    stop()
                try:
                    yield
                finally:
                    start = getattr(vault, "start_search_index", None)
                    if start and vault.is_open:
                        start()
    except (VaultMaintenanceBusy, SyncBusyError) as exc:
        raise HTTPException(409, {"code": "vault_busy", "message": "Finish active vault work before a snapshot or restore commit."}) from exc


def create_backup(ctx, password):
    _whole(ctx)
    if password == ctx.vault._password:
        raise HTTPException(400, {"code": "independent_backup_password", "message": "Use a backup password different from the live vault password."})
    from .storage import _escape_pragma
    identity = secrets.token_hex(16)
    directory = _directory(ctx.vault)
    final = directory / (identity + ".zip")
    with _exclusive(ctx.vault), tempfile.TemporaryDirectory(prefix="snapshot-", dir=directory) as temp:
        _authorize(ctx, "backup")
        stage = Path(temp)
        cipher_path = stage / "vault.cbox"
        # A closed consistent snapshot preserves schema, triggers, FTS and all accounts.
        # Maintenance excludes opens/requests/sync; sidecar gate excludes key mutation.
        checkpoint = ctx.vault._get_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint and int(checkpoint[0]) != 0:
            raise HTTPException(409, {"code": "snapshot_busy", "message": "Snapshot checkpoint is busy."})
        shutil.copyfile(ctx.vault.vault_path, cipher_path)
        copy = _connection(cipher_path, ctx.vault._password)
        try:
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise HTTPException(422, {"code": "backup_integrity", "message": "Snapshot integrity verification failed."})
            copy.execute("PRAGMA rekey='" + _escape_pragma(password) + "'")
            version = int(copy.execute("SELECT value FROM vault_meta WHERE key='schema_version'").fetchone()[0])
        finally:
            copy.close()
        check = _connection(cipher_path, password)
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise HTTPException(422, "Encrypted snapshot verification failed.")
        finally:
            check.close()
        sidecar = stage / "vault.cbox.keys"
        from nacl.secret import SecretBox
        salt = secrets.token_bytes(16)
        sidecar.write_bytes(SecretBox(_sidecar_key(password, salt)).encrypt(
            json.dumps(ctx.vault._keyring._ensure_sidecar()).encode()))
        manifest = {"format": "ogygia-encrypted-backup-v1", "schema_version": version,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "sidecar_encryption": {"algorithm": "scrypt-secretbox-v1", "salt": base64.b64encode(salt).decode()},
                    "files": {p.name: {"sha256": _digest(p), "bytes": p.stat().st_size}
                              for p in (cipher_path, sidecar)}}
        (stage / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with zipfile.ZipFile(final, "w", zipfile.ZIP_STORED) as archive:
            for filename in ("vault.cbox", "vault.cbox.keys", "manifest.json"):
                archive.write(stage / filename, filename)
        if final.stat().st_size > MAX_PACKAGE_BYTES:
            final.unlink()
            raise HTTPException(413, {"code": "backup_too_large", "message": "Snapshot exceeds the transfer size limit."})
        result = {"id": identity, "status": "verified", "bytes": final.stat().st_size,
                  "sha256": _digest(final), "schema_version": version, "encrypted": True}
        # Publish the verified package before maintenance restarts an unfinished
        # metadata index, whose BEGIN IMMEDIATE would otherwise block this write.
        _save(ctx, identity, "backup", result)
    return result


def _extract(package, stage):
    from .storage import _SCHEMA_VERSION
    try:
        with zipfile.ZipFile(package) as archive:
            items = archive.infolist()
            names = {i.filename for i in items}
            if len(items) != 3 or names != {"vault.cbox", "vault.cbox.keys", "manifest.json"}:
                raise ValueError("Unexpected backup members")
            if sum(i.file_size for i in items) > MAX_PACKAGE_BYTES or any(i.compress_type != zipfile.ZIP_STORED for i in items):
                raise ValueError("Invalid package size or compression")
            if archive.getinfo("manifest.json").file_size > 65536 or archive.getinfo("vault.cbox.keys").file_size > 16 * 1024**2:
                raise ValueError("Metadata size limit")
            manifest = json.loads(archive.read("manifest.json"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
                raise ValueError("Invalid manifest structure")
            if manifest.get("format") != "ogygia-encrypted-backup-v1":
                raise ValueError("Unsupported backup format")
            if not 1 <= int(manifest["schema_version"]) <= _SCHEMA_VERSION:
                raise HTTPException(409, {"code": "newer_schema", "message": "Backup schema is not supported by this server."})
            for name in ("vault.cbox", "vault.cbox.keys"):
                target = stage / name
                with archive.open(name) as source, target.open("wb") as dest:
                    shutil.copyfileobj(source, dest, 1024 * 1024)
                expected = manifest["files"][name]
                if _digest(target) != expected["sha256"] or target.stat().st_size != expected["bytes"]:
                    raise ValueError("Backup checksum mismatch")
            return manifest
    except HTTPException:
        raise
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile, OSError) as exc:
        raise HTTPException(422, {"code": "invalid_backup", "message": "Backup format or checksums are invalid."}) from exc


def validate_restore(ctx, stream, password):
    _whole(ctx)
    identity = secrets.token_hex(16)
    directory = _directory(ctx.vault)
    package = directory / (identity + ".zip")
    try:
        total = 0
        with package.open("wb") as destination:
            while block := stream.read(1024 * 1024):
                total += len(block)
                if total > MAX_PACKAGE_BYTES:
                    raise HTTPException(413, {"code": "backup_too_large", "message": "Backup exceeds the transfer size limit."})
                destination.write(block)
        with tempfile.TemporaryDirectory(prefix="validate-", dir=directory) as temp:
            stage = Path(temp)
            manifest = _extract(package, stage)
            _validate_cipher(stage / "vault.cbox", password, manifest)
            _decrypt_sidecar(stage, password, manifest)
        _authorize(ctx, "restore")
        result = {"id": identity, "status": "validated", "bytes": total,
                  "sha256": _digest(package), "schema_version": manifest["schema_version"],
                  "restored_keys": "disabled", "target_policy": "new-vault-only",
                  "recovery_policy": RESTORE_POLICY}
        _save(ctx, identity, "restore", result)
        return result
    except Exception:
        package.unlink(missing_ok=True)
        raise


def _validate_cipher(path, password, manifest):
    try:
        conn = _connection(path, password)
        try:
            row = conn.execute("SELECT value FROM vault_meta WHERE key='schema_version'").fetchone()
            if row is None or int(row[0]) != int(manifest["schema_version"]) or conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Schema or integrity mismatch")
        finally:
            conn.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, {"code": "backup_authentication_failed", "message": "Backup password, schema or ciphertext integrity is invalid."}) from exc


def _pause_restored_work(vault):
    """Change execution authority only, preserving MIME and delivery evidence.

    Run solely against the isolated restore after migrations and before rekey.
    A restored owner must explicitly configure schedules/provider opt-ins and
    resume each paused submission through the existing current-authority route.
    """
    conn = vault._get_conn()
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    summary = {"paused_submissions": 0, "uncertain_submissions": 0, "disabled_schedules": 0,
               "paused_archive_jobs": 0}
    with vault.outbound_transaction():
        if "archive_jobs" in tables:
            for identity, state, raw in conn.execute("SELECT id,state,payload FROM archive_jobs").fetchall():
                if state in {"completed", "cancelled", "failed"}:
                    continue
                payload = json.loads(raw)
                payload.update(resume_state=state, restored_requires_review=True)
                conn.execute("UPDATE archive_jobs SET state='cancelled',payload=? WHERE id=?", (json.dumps(payload), identity))
                summary["paused_archive_jobs"] += 1
        row = conn.execute("SELECT value FROM vault_meta WHERE key='sync_schedule'").fetchone()
        if row:
            schedule = json.loads(row[0])
            summary["disabled_schedules"] += bool(schedule.get("enabled"))
            schedule.update(enabled=False, next_run_at=None)
            conn.execute("UPDATE vault_meta SET value=? WHERE key='sync_schedule'", (json.dumps(schedule),))
        if "delegated_sync_schedules" in tables:
            for identity, raw in conn.execute("SELECT id,payload FROM delegated_sync_schedules").fetchall():
                schedule = json.loads(raw)
                summary["disabled_schedules"] += bool(schedule.get("enabled"))
                schedule.update(enabled=False, next_run_at=None)
                conn.execute("UPDATE delegated_sync_schedules SET payload=? WHERE id=?", (json.dumps(schedule), identity))
        # Owner IMAP post-import actions predate the delegated remote policy.
        # Disable both independently; merely clearing remote_write is insufficient.
        conn.execute("UPDATE accounts SET sync_mark_read=0,sync_archive=0")
        if "account_remote_policy" in tables:
            conn.execute("UPDATE account_remote_policy SET enabled=0")
        if "capture_mailboxes" in tables:
            # Listener configuration and submit credentials are authority too.
            # Restored mail remains inspectable, but reception needs a separate
            # owner review even after background services are enabled again.
            conn.execute("UPDATE capture_mailboxes SET enabled=0,revision=revision+1")
        if "relay_policies" in tables:
            for aid, raw in conn.execute("SELECT account_id,settings FROM relay_policies").fetchall():
                relay = json.loads(raw)
                relay.update(enabled=False, automatic=False)
                relay.pop("authorizing_principal", None)
                conn.execute("UPDATE relay_policies SET settings=?,revision=revision+1 WHERE account_id=?",
                             (json.dumps(relay), aid))
        for aid, raw in conn.execute("SELECT account_id,settings FROM outbound_accounts").fetchall():
            settings = json.loads(raw)
            settings["sent_enabled"] = False
            conn.execute("UPDATE outbound_accounts SET settings=? WHERE account_id=?", (json.dumps(settings), aid))
        for identity, who, aid, state, raw in conn.execute(
                "SELECT id,principal,account_id,status,result FROM outbound_jobs").fetchall():
            result = json.loads(raw)
            # Keep original initiator as provenance in the immutable payload;
            # a former explicit-resume authorization is never portable authority.
            result.pop("authorization", None)
            result["restored_from_status"] = state
            result["restored_requires_review"] = True
            next_state = state
            if state in {"queued", "preparing", "awaiting_unlock"}:
                next_state = "awaiting_unlock"
                result.update(error_code="restore_review_required", retryable=False)
                summary["paused_submissions"] += 1
            elif state == "submitting":
                # A snapshot can contain an interrupted DATA marker. Even an
                # unexpired old worker lease must never make it replayable.
                next_state = "delivery_unknown"
                result.update(error_code="restore_delivery_unknown", retryable=False)
                summary["uncertain_submissions"] += 1
            if result.get("filing_status") == "filing":
                result.update(filing_status="filing_unknown", filing_error="restore_interrupted")
            result.pop("filing_owner", None)
            result.pop("filing_until", None)
            conn.execute("UPDATE outbound_jobs SET status=?,result=?,lease_owner=NULL,lease_until=NULL,revision=revision+1 WHERE id=?",
                         (next_state, json.dumps(result), identity))
            vault._outbound_audit(conn, who, aid, identity, "restore_review_required")
        conn.execute("INSERT OR REPLACE INTO vault_meta(key,value) VALUES('restore_recovery_policy',?)", (RESTORE_POLICY,))
    return summary


def _publish_no_replace(source, destination):
    # Windows rename fails if the destination exists; POSIX rename would replace
    # it, so use no-replace link publication there. Staging is on the same volume.
    if os.name == "nt":
        os.rename(source, destination)
    else:
        os.link(source, destination)


def _publish_pair(stage, target):
    """Publish complete encrypted files without replacing any existing path.

    Both files share a filesystem with staging. Rename/link publish complete
    bytes atomically, sidecar first, under the target's open/maintenance gate.
    On failure, remove only links that this operation actually created.
    """
    owned = []
    try:
        for source, destination in ((stage / "vault.cbox.keys", target.with_suffix(".cbox.keys")),
                                    (stage / "vault.cbox", target)):
            source.chmod(0o600)
            with source.open("r+b") as stream:
                os.fsync(stream.fileno())
            _publish_no_replace(source, destination)
            owned.append(destination)
    except BaseException:
        for path in reversed(owned):
            path.unlink(missing_ok=True)
        raise


def _resume_publication(ctx, identity, previous, target):
    """Recover a process interruption using encrypted, prepublished intent.

    Only exact expected bytes are attributable to this operation. Unknown files,
    links, or WAL/SHM always fail closed without cleanup or replacement.
    """
    publication = previous["_publication"]
    paths = (target, target.with_suffix(".cbox.keys"))
    present = []
    for path, expected in zip(paths, (publication["db_sha256"], publication["sidecar_sha256"])):
        exists = os.path.lexists(path)
        if exists and (path.is_symlink() or not path.is_file() or _digest(path) != expected):
            raise HTTPException(409, {"code": "target_exists", "message": "The interrupted restore target changed. Preserve it and choose a separate restore."})
        present.append(exists)
    if any(os.path.lexists(Path(str(target) + suffix)) for suffix in ("-wal", "-shm")):
        raise HTTPException(409, {"code": "target_exists", "message": "The interrupted restore target has active or unknown journal files. Preserve it before retrying."})
    if all(present):
        result = publication["result"]
        try:
            _save(ctx, identity, "restore", result)
        except Exception:
            ctx.vault._get_conn().rollback()
            raise
        return result, None
    # A crash between pair members left at most one complete owned file.
    # Remove it only after both paths and ancillary files passed the checks.
    for path, exists in zip(paths, present):
        if exists:
            path.unlink()
    validated = publication["validated"]
    try:
        _save(ctx, identity, "restore", validated)
    except Exception:
        ctx.vault._get_conn().rollback()
        raise
    return None, validated


def commit_restore(ctx, identity, req):
    _whole(ctx)
    from .storage import OgygiaStorage, VaultKeyring
    previous = _get(ctx, identity, "restore")
    _authorize(ctx, "restore")
    # A dropped successful HTTP response is safely recoverable by GET status
    # or by repeating the same transfer/target. A different target never clones it.
    if previous["status"] == "committed" and previous.get("vault_name") == req.vault_name:
        return previous
    if previous["status"] == "publishing" and previous.get("vault_name") != req.vault_name:
        raise HTTPException(409, {"code": "restore_state", "message": "Retry this interrupted restore with its original target name."})
    if previous["status"] not in {"validated", "publishing"}:
        raise HTTPException(409, {"code": "restore_state", "message": "Restore has already been committed."})
    directory = _directory(ctx.vault)
    package = directory / (identity + ".zip")
    if not package.is_file() or _digest(package) != previous["sha256"]:
        raise HTTPException(422, {"code": "backup_changed", "message": "Validated package changed."})
    target = ctx.vault.vault_path.parent / req.vault_name
    with _exclusive(ctx.vault), vault_runtime.gate("restore-target:" + str(target.resolve()).casefold()), vault_runtime.maintenance(SimpleNamespace(vault_path=target)):
        _authorize(ctx, "restore")
        current = _get(ctx, identity, "restore")
        if current["status"] == "committed" and current.get("vault_name") == req.vault_name:
            return current
        if current["status"] == "publishing":
            if current.get("vault_name") != req.vault_name:
                raise HTTPException(409, {"code": "restore_state", "message": "Retry this interrupted restore with its original target name."})
            recovered, previous = _resume_publication(ctx, identity, current, target)
            if recovered:
                return recovered
        elif current["status"] != "validated":
            raise HTTPException(409, {"code": "restore_state", "message": "Restore has already been committed."})
        if any(os.path.lexists(path) for path in (target, target.with_suffix(".cbox.keys"),
                                                  Path(str(target) + "-wal"), Path(str(target) + "-shm"))):
            raise HTTPException(409, {"code": "target_exists", "message": "Choose a new vault name. Existing vaults cannot be overwritten."})
        with tempfile.TemporaryDirectory(prefix="restore-", dir=directory) as temp:
            stage = Path(temp)
            manifest = _extract(package, stage)
            # Verify the exact package being extracted again after waiting for
            # maintenance; replacing a previously validated ZIP cannot swap it.
            if _digest(package) != previous["sha256"]:
                raise HTTPException(422, {"code": "backup_changed", "message": "Validated package changed."})
            _validate_cipher(stage / "vault.cbox", req.backup_password.get_secret_value(), manifest)
            old = _decrypt_sidecar(stage, req.backup_password.get_secret_value(), manifest)
            # Storage expects a JSON live sidecar; replace only the isolated staged one.
            (stage / "vault.cbox.keys").write_text(json.dumps({"version": 2, "key_slots": [], "background_service": {"enabled": False}}), encoding="utf-8")
            copy = OgygiaStorage(stage / "vault.cbox")
            try:
                copy.open(req.backup_password.get_secret_value())
                stop = getattr(copy, "stop_search_index", None)
                if stop:
                    stop()
                recovery_summary = _pause_restored_work(copy)
                # Old sidecar slots cannot decrypt the independently encrypted snapshot.
                # Discard their ciphertext/public keys and require fresh owner-issued keys.
                ring = VaultKeyring(copy.vault_path)
                ring.save({"version": 2, "next_slot_id": max(int(old.get("next_slot_id", 1)),
                          max((int(s["id"]) for s in old.get("key_slots", [])), default=0) + 1),
                          "key_slots": [], "restored_keys_disabled": True,
                          "background_service": {"enabled": False}})
                copy.change_password(req.backup_password.get_secret_value(), req.new_password.get_secret_value())
            finally:
                # Rekey restarts independent indexing. This isolated staging
                # vault is about to be published/moved or deleted, so its owner
                # must explicitly stop that path's worker before retiring it.
                copy.stop_search_index()
                copy.close()
            result = {**previous, "status": "committed", "vault_name": req.vault_name,
                      "recovery_policy": RESTORE_POLICY, "recovery_summary": recovery_summary,
                      "rollback": "Original encrypted backup retained; existing vault unchanged."}
            intent = {**previous, "status": "publishing", "vault_name": req.vault_name,
                      "_publication": {"validated": previous, "result": result,
                                       "db_sha256": _digest(stage / "vault.cbox"),
                                       "sidecar_sha256": _digest(stage / "vault.cbox.keys")}}
            try:
                # SQLCipher intent is durable before either destination exists.
                # It contains hashes and target metadata, never a password.
                _save(ctx, identity, "restore", intent)
            except Exception:
                ctx.vault._get_conn().rollback()
                raise
            try:
                _publish_pair(stage, target)
            except Exception:
                # Publication cleans only owned files. If resetting the journal
                # itself fails, durable publishing state remains retryable.
                try:
                    _save(ctx, identity, "restore", previous)
                except Exception:
                    ctx.vault._get_conn().rollback()
                raise
        try:
            _save(ctx, identity, "restore", result)
        except Exception:
            ctx.vault._get_conn().rollback()
            # A transport/storage wrapper may fail after the SQL commit. Never
            # remove a pair whose committed result is already durable.
            if _get(ctx, identity, "restore").get("status") == "committed":
                raise
            target.unlink(missing_ok=True)
            target.with_suffix(".cbox.keys").unlink(missing_ok=True)
            try:
                _save(ctx, identity, "restore", previous)
            except Exception:
                ctx.vault._get_conn().rollback()
            raise
    return result


def install_routes(app, context):
    for prefix in ("/api", "/agent"):
        router = APIRouter(prefix=prefix, tags=["Encrypted backup and restore"], route_class=app.router.route_class)
        if prefix == "/agent":
            router.dependencies.append(Security(HTTPBearer(auto_error=False, scheme_name="AgentBearer")))

        @router.post("/backups", status_code=201, response_model=TransferResult, response_model_exclude_none=True)
        def backup(req: BackupRequest, request: Request):
            return create_backup(context(request, "backup"), req.backup_password.get_secret_value())

        @router.get("/backups/{identity}", response_model=TransferResult, response_model_exclude_none=True)
        def backup_status(identity: str, request: Request):
            ctx = context(request, "backup")
            _whole(ctx)
            return _get(ctx, identity, "backup")

        @router.get("/backups/{identity}/download", response_class=FileResponse)
        def download(identity: str, request: Request):
            ctx = context(request, "backup")
            _whole(ctx)
            _get(ctx, identity, "backup")
            path = _directory(ctx.vault) / (identity + ".zip")
            if not path.is_file():
                raise HTTPException(404, "Backup file unavailable.")
            return FileResponse(path, media_type="application/zip", filename="ogygia-encrypted-backup.zip", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

        @router.post("/restores/validate", status_code=201, response_model=TransferResult, response_model_exclude_none=True)
        def validate(request: Request, file: UploadFile = File(...), backup_password: str = Form(min_length=12, max_length=1024)):
            if file.size is not None and file.size > MAX_PACKAGE_BYTES:
                raise HTTPException(413, "Backup exceeds transfer limit.")
            return validate_restore(context(request, "restore"), file.file, backup_password)

        @router.get("/restores/{identity}", response_model=TransferResult, response_model_exclude_none=True)
        def status(identity: str, request: Request):
            ctx = context(request, "restore")
            _whole(ctx)
            return _get(ctx, identity, "restore")

        @router.post("/restores/{identity}/commit", response_model=TransferResult, response_model_exclude_none=True)
        def commit(identity: str, req: CommitRequest, request: Request):
            return commit_restore(context(request, "restore"), identity, req)

        app.include_router(router)
