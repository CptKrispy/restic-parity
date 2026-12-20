"""The manifest: a small SQLite database in the parity folder.

It records the settings chosen at init and one row per protected file.
SQLite gives us transactions: a row is either fully written or not there at
all, even if sync is killed halfway.
"""

import os
import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    path         TEXT PRIMARY KEY,   -- repo-relative, e.g. data/ab/ab12...
    size         INTEGER NOT NULL,   -- bytes, when parity was made
    sha256       TEXT NOT NULL,      -- hash when parity was made
    parity_bytes INTEGER NOT NULL,   -- total size of its par2 files
    added_at     TEXT NOT NULL       -- UTC, ISO 8601
);
CREATE TABLE IF NOT EXISTS parity_files (
    name      TEXT PRIMARY KEY,      -- under par2/, e.g. data/ab/ab12....vol000+200.par2
    repo_path TEXT NOT NULL,         -- the repo file this par2 file protects
    sha256    TEXT NOT NULL,         -- so verify --deep can check our own files too
    size      INTEGER NOT NULL
);
"""

# Format 2 added parity_files. open_parity upgrades format 1 manifests.
FORMAT_VERSION = 2


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Manifest:
    def __init__(self, db_path):
        self.conn = sqlite3.connect(db_path)
        # Rows come back like dicts: row["path"] instead of row[0].
        self.conn.row_factory = sqlite3.Row

    def close(self):
        self.conn.close()

    def create_schema(self):
        with self.conn:
            self.conn.executescript(SCHEMA)

    # "with self.conn:" wraps each change in a transaction: commit on success,
    # roll back if anything inside raises.

    def integrity_problem(self):
        """SQLite's own consistency check. None if fine, else a description.
        It can't see everything: SQLite pages carry no checksums, so a flipped
        byte inside a row's text passes. verify cross-checks those against the
        repo's file names."""
        try:
            messages = [row[0] for row in self.conn.execute("PRAGMA integrity_check")]
        except sqlite3.DatabaseError as error:
            return str(error)
        return None if messages == ["ok"] else "; ".join(messages[:3])

    def backup_to(self, path):
        """Copy the database with SQLite's backup API (safe while it's open,
        unlike copying the file), via a temp file so the old copy survives
        until the new one is complete."""
        temp = path.with_name(path.name + ".tmp")
        destination = sqlite3.connect(temp)
        try:
            self.conn.backup(destination)
        finally:
            destination.close()
        os.replace(temp, path)

    def get_setting(self, key, default=None):
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key, value):
        with self.conn:
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def paths(self):
        return {row["path"] for row in self.conn.execute("SELECT path FROM files")}

    def files(self):
        return list(self.conn.execute("SELECT * FROM files ORDER BY path"))

    def add_file(self, path, size, sha256, parity_files):
        """Record a protected file and its par2 files in one transaction.
        parity_files: list of (name under par2/, sha256, size)."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO files (path, size, sha256, parity_bytes, added_at) VALUES (?, ?, ?, ?, ?)",
                (path, size, sha256, sum(size for _, _, size in parity_files), now_utc()),
            )
            self.conn.executemany(
                "INSERT INTO parity_files (name, repo_path, sha256, size) VALUES (?, ?, ?, ?)",
                [(name, path, digest, size) for name, digest, size in parity_files],
            )

    def add_parity_files(self, path, parity_files):
        """Only for the format 1 -> 2 upgrade: record existing par2 files."""
        with self.conn:
            self.conn.executemany(
                "INSERT INTO parity_files (name, repo_path, sha256, size) VALUES (?, ?, ?, ?)",
                [(name, path, digest, size) for name, digest, size in parity_files],
            )

    def parity_files_for(self, path):
        return list(self.conn.execute(
            "SELECT * FROM parity_files WHERE repo_path = ? ORDER BY name", (path,)))

    def remove_file(self, path):
        with self.conn:
            self.conn.execute("DELETE FROM parity_files WHERE repo_path = ?", (path,))
            self.conn.execute("DELETE FROM files WHERE path = ?", (path,))
