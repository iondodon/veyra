"""The chat log and settings, kept in ``state/veyra.db``.

Nothing secret belongs here: API keys, passwords and sign-ins live in the vault.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

PAGE_SIZE = 200


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def connect(self):
        """A connection that commits when its ``with`` block succeeds and then closes."""
        return Connection(sqlite3.connect(self.path, timeout=10))

    # Chat events -------------------------------------------------------------------------

    def append(self, event):
        with self.connect() as db:
            return db.execute("INSERT INTO events(event) VALUES (?)", (json.dumps(event, ensure_ascii=False),)).lastrowid

    def events_after(self, after, limit=PAGE_SIZE):
        with self.connect() as db:
            rows = db.execute("SELECT id, event FROM events WHERE id > ? ORDER BY id LIMIT ?", (after, limit)).fetchall()
        return [{"id": row[0], **json.loads(row[1])} for row in rows]

    def last_event_id(self):
        with self.connect() as db:
            return db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]

    # Settings ----------------------------------------------------------------------------

    def setting(self, name, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, name, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (name, json.dumps(value)))

    def delete_setting(self, name):
        with self.connect() as db:
            db.execute("DELETE FROM settings WHERE name = ?", (name,))


class Connection:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *exc):
        with closing(self.connection):
            if exc[0] is None:
                self.connection.commit()
            else:
                self.connection.rollback()
