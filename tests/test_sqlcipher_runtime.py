import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ogygia.storage import _check_engine, sqlcipher
from scripts.check_large_vault import check_encrypted_pages


class SQLCipherRuntimeTests(unittest.TestCase):
    def test_missing_page_diagnostic_is_not_a_pass(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            with self.assertRaisesRegex(RuntimeError, "diagnostic is unavailable"):
                check_encrypted_pages(connection)

    def test_page_diagnostic_errors_are_reported(self):
        with closing(sqlcipher.connect(":memory:")) as connection:
            connection.execute("PRAGMA key = 'synthetic-only'")
            # SQLCipher reports an error row for a database with no backing file.
            with self.assertRaisesRegex(RuntimeError, "Encrypted page integrity failed"):
                check_encrypted_pages(connection)

    def test_requires_large_file_and_wal_fixes(self):
        for cipher, sqlite in (("4.12.0 community", "3.55.0"), ("4.22.0 community", "3.51.2")):
            with self.subTest(cipher=cipher, sqlite=sqlite), self.assertRaises(RuntimeError):
                _check_engine(cipher, sqlite)
        _check_engine("4.22.0 community", "3.55.0")

    def test_encrypted_trigram_index_across_wal_checkpoint_and_reopen(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "probe.cbox"
            with closing(sqlcipher.connect(str(path))) as writer:
                writer.execute("PRAGMA key = 'synthetic-only'")
                writer.execute("PRAGMA cipher_compatibility = 4")
                self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                writer.execute("CREATE VIRTUAL TABLE mail USING fts5(body, tokenize='trigram')")
                with closing(sqlcipher.connect(str(path))) as reader:
                    reader.execute("PRAGMA key = 'synthetic-only'")
                    for n in range(3):
                        writer.execute("INSERT INTO mail VALUES (?)", (f"árvíztűrő {n}",))
                        writer.commit()
                        self.assertEqual(reader.execute(
                            "SELECT count(*) FROM mail WHERE mail MATCH 'víz'"
                        ).fetchone(), (n + 1,))
                        self.assertEqual(reader.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
            self.assertNotEqual(path.read_bytes()[:16], b"SQLite format 3\x00")
            with closing(sqlcipher.connect(str(path))) as reopened:
                reopened.execute("PRAGMA key = 'synthetic-only'")
                self.assertEqual(reopened.execute("SELECT count(*) FROM mail").fetchone(), (3,))
                check_encrypted_pages(reopened)
                self.assertEqual(reopened.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
