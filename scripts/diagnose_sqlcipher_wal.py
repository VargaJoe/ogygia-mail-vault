"""Disposable crash-recovery diagnostic; never imports Ogygia or alters its config.

Run with a SQLCipher-capable Python. Every case uses a new synthetic database.
Database/WAL/SHM evidence is retained before the first reopen in --output.
DELETE mode and unencrypted cases are diagnostic controls, not app settings.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time


KEY = "public-disposable-fixture"


def driver(name):
    if name == "sqlite":
        return importlib.import_module("sqlite3")
    try:
        return importlib.import_module("sqlcipher3.dbapi2")
    except ModuleNotFoundError as error:
        if error.name != "sqlcipher3":
            raise
        return importlib.import_module("pysqlcipher3.dbapi2")


def connect(path, backend, encrypted):
    connection = driver(backend).connect(str(path), timeout=5)
    if encrypted:
        connection.execute(f"PRAGMA key='{KEY}'")
        connection.execute("PRAGMA cipher_compatibility=4")
    return connection


def error_details(error):
    return {
        "error_type": type(error).__name__, "error": str(error),
        "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
        "sqlite_errorname": getattr(error, "sqlite_errorname", None),
    }


def read_database(path, backend, encrypted):
    connection = None
    result = {}
    try:
        connection = connect(path, backend, encrypted)
        result["rows"] = connection.execute("SELECT value FROM fixture").fetchall()
        result["integrity_check"] = connection.execute("PRAGMA integrity_check").fetchall()
        result["outcome"] = (
            "integrity_failed" if result["integrity_check"] != [("ok",)]
            else "recovered" if result["rows"] == [(7,)] else "wrong_rows"
        )
    except Exception as error:
        result.update(outcome="reopen_failed", **error_details(error))
    finally:
        if connection is not None:
            connection.close()
    return result


def child(args):
    if args.role == "reader":
        print(json.dumps(read_database(args.path, args.backend, args.encrypted)), flush=True)
        return
    connection = connect(args.path, args.backend, args.encrypted)
    try:
        mode = connection.execute(f"PRAGMA journal_mode={args.journal}").fetchone()[0]
        connection.execute("CREATE TABLE fixture(value INTEGER)")
        connection.execute("INSERT INTO fixture VALUES(7)")
        connection.commit()
        print(json.dumps({"ready": True, "journal_mode": mode}), flush=True)
        sys.stdin.readline()  # Graceful case receives a newline; crash case kills this process.
    finally:
        connection.close()


def metadata():
    result = {"at_utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
              "os_name": os.name, "python": sys.version, "executable": sys.executable,
              "application_imports": False, "production_settings_changed": False, "runtimes": {}}
    for backend in ("sqlite", "sqlcipher"):
        module = driver(backend)
        connection = module.connect(":memory:")
        try:
            result["runtimes"][backend] = {
                "sqlite_version": module.sqlite_version,
                "source_id": connection.execute("SELECT sqlite_source_id()").fetchone()[0],
                "cipher_version": connection.execute("PRAGMA cipher_version").fetchall(),
                "compile_options": [r[0] for r in connection.execute("PRAGMA compile_options")],
                "module": module.__file__,
            }
        finally:
            connection.close()
    for distribution in ("sqlcipher3", "pysqlcipher3"):
        try:
            result["sqlcipher_python_distribution"] = {
                "name": distribution, "version": importlib.metadata.version(distribution)}
        except importlib.metadata.PackageNotFoundError:
            pass
    return result


def command(args, role, path, backend, encrypted, journal):
    value = [sys.executable, "-u", str(Path(__file__).resolve()), "--role", role,
             "--path", str(path), "--backend", backend, "--journal", journal]
    if encrypted:
        value.append("--encrypted")
    return value


def snapshot(source, target):
    target.mkdir()
    files = []
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(source) + suffix)
        if path.exists():
            content = path.read_bytes()
            destination = target / path.name
            destination.write_bytes(content)
            files.append({"name": path.name, "size": len(content),
                          "sha256": hashlib.sha256(content).hexdigest()})
    return files


def run_case(args, backend, encrypted, journal, termination, repetition):
    label = f"{backend}-{'encrypted' if encrypted else 'plain'}-{journal}-{termination}-{repetition}"
    root = args.output / label
    root.mkdir()
    path = root / "fixture.db"
    process = subprocess.Popen(command(args, "writer", path, backend, encrypted, journal),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    result = {"case": label, "backend": backend, "encrypted": encrypted,
              "journal": journal, "termination": termination}
    try:
        line = process.stdout.readline()
        if not line:
            raise RuntimeError("Writer did not commit: " + process.stderr.read())
        result["writer"] = json.loads(line)
        if args.capture_live:
            result["before_stop"] = snapshot(path, root / "before-stop")
        if termination == "kill":
            delay = args.kill_delays_ms[(repetition - 1) % len(args.kill_delays_ms)]
            result["kill_delay_ms"] = delay
            if delay:
                time.sleep(delay / 1000)
            process.kill()
        else:
            process.stdin.write("\n")
            process.stdin.flush()
        result["writer_exit_code"] = process.wait(timeout=15)
        result["before_reopen"] = snapshot(path, root / "before-reopen")
        # Read the actual writer path first: copied-path recovery must not add a
        # delay that could hide transient Windows locks on the original files.
        result["original-path"] = read_database(path, backend, encrypted)
        # Two independent copies start from precisely the same captured bytes.
        # Preserve the original untouched as evidence even if recovery modifies copies.
        for reader in ("parent", "fresh-process"):
            directory = root / reader
            shutil.copytree(root / "before-reopen", directory)
            copied = directory / path.name
            if reader == "parent":
                result[reader] = read_database(copied, backend, encrypted)
            else:
                completed = subprocess.run(command(args, "reader", copied, backend, encrypted, journal),
                                           capture_output=True, text=True, timeout=20,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                result[reader] = json.loads(completed.stdout)
                if completed.stderr:
                    result[reader]["stderr"] = completed.stderr
        if result["original-path"]["outcome"] != "recovered":
            time.sleep(0.5)
            result["original-path-retry"] = read_database(path, backend, encrypted)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=15)
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".build/sqlcipher-wal-diagnostic"))
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--encrypted-wal-kill-only", action="store_true")
    parser.add_argument("--capture-live", action="store_true",
                        help="Also snapshot before stopping; adds delay after writer commit")
    parser.add_argument("--kill-delays-ms", default="0",
                        help="Comma-separated delays cycled across repetitions (default: 0)")
    parser.add_argument("--role", choices=("writer", "reader"))
    parser.add_argument("--path", type=Path)
    parser.add_argument("--backend", choices=("sqlite", "sqlcipher"))
    parser.add_argument("--journal", choices=("WAL", "DELETE"), default="WAL")
    parser.add_argument("--encrypted", action="store_true")
    args = parser.parse_args()
    try:
        args.kill_delays_ms = [int(value) for value in args.kill_delays_ms.split(",")]
        if not args.kill_delays_ms or any(not 0 <= value <= 1000 for value in args.kill_delays_ms):
            raise ValueError
    except ValueError:
        parser.error("--kill-delays-ms requires integers between 0 and 1000")
    if args.role:
        child(args)
        return
    if not 1 <= args.repeat <= 100:
        parser.error("--repeat must be between 1 and 100")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)  # Never overwrite an earlier receipt/evidence.
    receipt = metadata()
    receipt["cases"] = []
    for repetition in range(1, args.repeat + 1):
        for backend, encrypted in (("sqlite", False), ("sqlcipher", False), ("sqlcipher", True)):
            for journal in ("WAL", "DELETE"):
                for termination in ("graceful", "kill"):
                    if args.encrypted_wal_kill_only and (backend, encrypted, journal, termination) != (
                            "sqlcipher", True, "WAL", "kill"):
                        continue
                    case = run_case(args, backend, encrypted, journal, termination, repetition)
                    receipt["cases"].append(case)
                    (args.output / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
                    print(case["case"], {reader: case[reader]["outcome"] for reader in
                          ("parent", "fresh-process", "original-path")}, flush=True)
    print("Evidence:", args.output / "receipt.json")
    if any(case[reader]["outcome"] != "recovered" for case in receipt["cases"]
           for reader in ("parent", "fresh-process", "original-path")):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
