import sqlite3
import tarfile
import tempfile
import unittest
from pathlib import Path

from telegram_channel_duplicator.disaster_recovery import (
    BackupError,
    _decrypt_file,
    _encrypt_file,
    verify_encrypted_archive,
)


class DisasterRecoveryTests(unittest.TestCase):
    def test_encrypted_archive_round_trip_and_isolated_sqlite_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            db = sqlite3.connect(source / "users.db")
            db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
            db.execute("INSERT INTO users(username) VALUES ('private-user')")
            db.commit()
            db.close()

            archive = root / "snapshot.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(source, arcname="relay-data")

            key = b"K" * 32
            encrypted = root / "snapshot.rlyenc"
            _encrypt_file(archive, encrypted, key)
            report = verify_encrypted_archive(encrypted, key, root / "verify")
            self.assertEqual(report["sqlite_databases_verified"], 1)
            self.assertEqual(report["files_restored_to_isolated_test"], 1)
            self.assertFalse((source / "users.db").stat().st_size == 0)

    def test_wrong_key_fails_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "plain"
            original.write_bytes(b"private backup data")
            encrypted = root / "encrypted"
            _encrypt_file(original, encrypted, b"A" * 32)
            decrypted = root / "decrypted"
            with self.assertRaises(BackupError):
                _decrypt_file(encrypted, decrypted, b"B" * 32)

    def test_truncated_archive_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "plain"
            original.write_bytes(b"payload")
            encrypted = root / "encrypted"
            _encrypt_file(original, encrypted, b"C" * 32)
            damaged = root / "damaged"
            damaged.write_bytes(encrypted.read_bytes()[:-3])
            with self.assertRaises(BackupError):
                _decrypt_file(damaged, root / "out", b"C" * 32)


if __name__ == "__main__":
    unittest.main()
