"""Exercise SQLCipher's page integrity diagnostic beyond 4 GiB on synthetic data."""

import shutil
import tempfile
from contextlib import closing
from pathlib import Path

from sqlcipher3 import dbapi2 as sqlcipher


def check_encrypted_pages(connection) -> None:
    # Unknown pragmas also yield no rows. Require a real diagnostic result set.
    cursor = connection.execute("PRAGMA cipher_integrity_check")
    if not cursor.description or cursor.description[0][0] != "cipher_integrity_check":
        raise RuntimeError("SQLCipher page integrity diagnostic is unavailable")
    failure = cursor.fetchone()
    if failure is not None:
        raise RuntimeError(f"Encrypted page integrity failed: {failure}")


def main() -> None:
    boundary = 4 * 1024**3
    with tempfile.TemporaryDirectory(prefix="ogygia-large-") as directory:
        if shutil.disk_usage(directory).free < 2 * boundary:
            raise SystemExit("At least 8 GiB of temporary free space is required.")
        path = Path(directory) / "synthetic.cbox"
        # Create a real encrypted file, including the pages past the boundary.
        with closing(sqlcipher.connect(str(path))) as writer:
            writer.execute("PRAGMA key = 'synthetic-only'")
            if not writer.execute("PRAGMA cipher_version").fetchone():
                raise RuntimeError("SQLCipher is required for the large vault check")
            writer.execute("CREATE TABLE blocks (body BLOB)")
            check_encrypted_pages(writer)
            for _ in range(64):
                writer.execute("INSERT INTO blocks VALUES (zeroblob(67108864))")
                writer.commit()
        size = path.stat().st_size
        if size <= boundary:
            raise RuntimeError(f"Fixture did not cross the 4 GiB boundary: {size}")
        with closing(sqlcipher.connect(str(path))) as reader:
            reader.execute("PRAGMA key = 'synthetic-only'")
            if reader.execute("SELECT sum(length(body)) FROM blocks").fetchone() != (boundary,):
                raise RuntimeError("Unexpected payload size")
            check_encrypted_pages(reader)
            if reader.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("SQLite integrity check failed")
            version = reader.execute("PRAGMA cipher_version").fetchone()[0]
            print(f"SQLCipher {version}, SQLite {sqlcipher.sqlite_version}: {size} bytes verified")


if __name__ == "__main__":
    main()
