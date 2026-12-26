"""Fail the build before opening a vault when encrypted search is unavailable."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ogygia.storage import _HAS_SQLCIPHER, sqlcipher


def main() -> None:
    if not _HAS_SQLCIPHER:
        raise SystemExit("SQLCipher is required; plain SQLite cannot validate this runtime.")
    connection = sqlcipher.connect(":memory:")
    try:
        version = connection.execute("PRAGMA cipher_version").fetchone()
        if not version:
            raise SystemExit("SQLCipher 4.22+ with FTS5 and the trigram tokenizer is required.")
        connection.execute("CREATE VIRTUAL TABLE token_probe USING fts5(body)")
        connection.execute("CREATE VIRTUAL TABLE trigram_probe USING fts5(body, tokenize='trigram')")
        connection.execute("INSERT INTO trigram_probe(body) VALUES ('encrypted search probe')")
        matches = connection.execute(
            "SELECT COUNT(*) FROM trigram_probe WHERE trigram_probe MATCH 'search'"
        ).fetchone()[0]
        if matches != 1:
            raise SystemExit("SQLCipher trigram search did not return the expected result.")
        print(f"SQLCipher {version[0]}, SQLite {sqlcipher.sqlite_version}: FTS5 and trigram search verified")
    except sqlcipher.DatabaseError as error:
        raise SystemExit(
            "SQLCipher runtime lacks working FTS5/trigram support. "
            "Use the project's Debian trixie Docker image or an FTS5-enabled SQLCipher 4.22+ build."
        ) from error
    finally:
        connection.close()


if __name__ == "__main__":
    main()
