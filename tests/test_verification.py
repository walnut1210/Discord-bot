import secrets
import sqlite3
import tempfile
import unittest
from pathlib import Path

from web.verification import Settings, decrypt_token, encrypt_token, initialize_database


class VerificationStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = Settings()
        self.settings.database_path = Path(self.temp_dir.name) / "verification.sqlite"
        self.settings.encryption_key = secrets.token_hex(32)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_aes_gcm_token_round_trip(self):
        token = "test-oauth-access-token"
        encrypted, iv, auth_tag = encrypt_token(self.settings, token)
        row = {
            "encrypted_token": encrypted,
            "iv": iv,
            "auth_tag": auth_tag,
        }
        self.assertEqual(decrypt_token(self.settings, row), token)

    def test_existing_database_schema_is_migrated(self):
        self.settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.settings.database_path)
        try:
            db.execute("""CREATE TABLE verification_jobs (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, username TEXT NOT NULL,
                encrypted_token TEXT NOT NULL, iv TEXT NOT NULL, auth_tag TEXT NOT NULL,
                ip_address TEXT NOT NULL, created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                lease_until INTEGER, completed_at TEXT, last_error TEXT
            )""")
            db.commit()
        finally:
            db.close()
        initialize_database(self.settings)
        with sqlite3.connect(self.settings.database_path) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(verification_jobs)")}
        self.assertIn("email", columns)


if __name__ == "__main__":
    unittest.main()
