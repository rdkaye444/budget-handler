"""Local state for the Google Drive budget inbox."""

from contextlib import closing, contextmanager
import fcntl
import json
import os
import sqlite3

from budget_env import PROJECT_ROOT


LEDGER_PATH = PROJECT_ROOT / ".budget" / "ledger.sqlite3"
SCHEMA = """
BEGIN;
CREATE TABLE source_versions (
    id INTEGER PRIMARY KEY,
    drive_file_id TEXT NOT NULL,
    bank TEXT NOT NULL,
    name TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    remote_fingerprint TEXT,
    UNIQUE (drive_file_id, bank, content_sha256)
);
CREATE INDEX source_fingerprints ON source_versions (drive_file_id, bank, remote_fingerprint);
CREATE TABLE transactions (
    id TEXT PRIMARY KEY,
    transaction_date TEXT NOT NULL,
    normalized_row TEXT NOT NULL
);
CREATE TABLE file_transactions (
    source_version_id INTEGER NOT NULL REFERENCES source_versions(id),
    transaction_id TEXT NOT NULL REFERENCES transactions(id),
    position INTEGER NOT NULL,
    original_category TEXT NOT NULL,
    PRIMARY KEY (source_version_id, transaction_id)
);
CREATE TABLE review_decisions (
    transaction_id TEXT PRIMARY KEY REFERENCES transactions(id),
    category TEXT NOT NULL
);
CREATE TABLE upload_confirmations (
    spreadsheet_id TEXT NOT NULL,
    transaction_id TEXT NOT NULL REFERENCES transactions(id),
    confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (spreadsheet_id, transaction_id)
);
PRAGMA user_version = 1;
COMMIT;
"""


@contextmanager
def open_ledger(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep review and upload from two local runs from interleaving.
    lock_fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        database_fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if os.fstat(database_fd).st_mode & 0o077:
                raise ValueError(f"{path}: restrict SQLite file permissions to 600")
        finally:
            os.close(database_fd)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                connection.executescript(SCHEMA)
            elif version != 1:
                raise ValueError(f"{path}: unsupported ledger schema version {version}")
            yield BudgetLedger(connection)


class BudgetLedger:
    def __init__(self, connection):
        self.connection = connection

    def cached_version(self, file_id, bank, fingerprint):
        if fingerprint is None:
            return None
        result = self.connection.execute(
            """SELECT id FROM source_versions
               WHERE drive_file_id = ? AND bank = ? AND remote_fingerprint = ?""",
            (file_id, bank, fingerprint),
        ).fetchone()
        return result[0] if result else None

    def ingest_version(self, file_id, bank, name, checksum, fingerprint, rows):
        with self.connection:
            existing = self.connection.execute(
                """SELECT id FROM source_versions
                   WHERE drive_file_id = ? AND bank = ? AND content_sha256 = ?""",
                (file_id, bank, checksum),
            ).fetchone()
            if existing:
                version_id = existing[0]
                self.connection.execute(
                    "UPDATE source_versions SET name = ?, remote_fingerprint = ? WHERE id = ?",
                    (name, fingerprint, version_id),
                )
                return version_id

            version_id = self.connection.execute(
                """INSERT INTO source_versions
                   (drive_file_id, bank, name, content_sha256, remote_fingerprint)
                   VALUES (?, ?, ?, ?, ?)""",
                (file_id, bank, name, checksum, fingerprint),
            ).lastrowid
            for position, (transaction_id, row) in enumerate(rows):
                self.connection.execute(
                    """INSERT INTO transactions (id, transaction_date, normalized_row)
                       VALUES (?, ?, ?) ON CONFLICT (id) DO NOTHING""",
                    (transaction_id, row[1], json.dumps(row, ensure_ascii=False)),
                )
                self.connection.execute(
                    """INSERT INTO file_transactions
                       (source_version_id, transaction_id, position, original_category)
                       VALUES (?, ?, ?, ?)""",
                    (version_id, transaction_id, position, row[4]),
                )
            return version_id

    def transactions_for_month(self, version_ids, month):
        rows = {}
        decisions = {}
        for version_id in version_ids:
            matches = self.connection.execute(
                """SELECT t.id, t.normalized_row, f.original_category, d.category
                   FROM file_transactions AS f
                   JOIN transactions AS t ON t.id = f.transaction_id
                   LEFT JOIN review_decisions AS d ON d.transaction_id = t.id
                   WHERE f.source_version_id = ? AND t.transaction_date BETWEEN ? AND ?
                   ORDER BY f.position""",
                (version_id, f"{month}-01", f"{month}-31"),
            )
            for transaction_id, encoded_row, original_category, decision in matches:
                if transaction_id not in rows:
                    row = json.loads(encoded_row)
                    row[4] = original_category
                    rows[transaction_id] = tuple(row)
                    if decision is not None:
                        decisions[transaction_id] = decision
        return rows, decisions

    def save_decision(self, transaction_id, category):
        with self.connection:
            self.connection.execute(
                """INSERT INTO review_decisions (transaction_id, category) VALUES (?, ?)
                   ON CONFLICT (transaction_id) DO UPDATE SET category = excluded.category""",
                (transaction_id, category),
            )

    def confirm_uploads(self, spreadsheet_id, transaction_ids):
        with self.connection:
            self.connection.executemany(
                """INSERT INTO upload_confirmations (spreadsheet_id, transaction_id) VALUES (?, ?)
                   ON CONFLICT (spreadsheet_id, transaction_id)
                   DO UPDATE SET confirmed_at = excluded.confirmed_at""",
                ((spreadsheet_id, transaction_id) for transaction_id in transaction_ids),
            )
