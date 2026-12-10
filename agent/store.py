"""Veyra's chats and settings, kept in ``state/veyra.db``.

Each chat is a list of entries (``chat_events``) plus the model's memory of it, so a chat can be
picked up again after Veyra restarts. Entry ids are shared by every chat and only grow, so one
cursor can follow any of them. Entries an edit or a regenerated reply replaced stay in the
database, hidden.

Nothing secret belongs here: API keys, passwords and sign-ins live in the vault. The older
``events`` table belongs to the ``local`` branch, which shares this file; ``main`` leaves it alone.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time

PAGE_SIZE = 200


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS chats (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "title TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL, memory TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS chat_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "chat INTEGER NOT NULL, event TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0)")
            db.execute("CREATE INDEX IF NOT EXISTS chat_events_by_chat ON chat_events (chat, id)")

    def connect(self):
        """A connection that commits when its ``with`` block succeeds and then closes."""
        return Connection(sqlite3.connect(self.path, timeout=10))

    # Chats -------------------------------------------------------------------------------

    def create_chat(self, title=""):
        now = time.time()
        with self.connect() as db:
            return db.execute("INSERT INTO chats(title, created, updated) VALUES (?, ?, ?)",
                              (title, now, now)).lastrowid

    def chats(self):
        """Every chat, the most recently used first: ``[{id, title, updated}]``."""
        with self.connect() as db:
            rows = db.execute("SELECT id, title, updated FROM chats ORDER BY updated DESC, id DESC").fetchall()
        return [{"id": row[0], "title": row[1], "updated": row[2]} for row in rows]

    def chat(self, chat_id):
        """One chat's ``{id, title, updated}``, or None."""
        with self.connect() as db:
            row = db.execute("SELECT id, title, updated FROM chats WHERE id = ?", (chat_id,)).fetchone()
        return {"id": row[0], "title": row[1], "updated": row[2]} if row else None

    def rename_chat(self, chat_id, title):
        with self.connect() as db:
            return db.execute("UPDATE chats SET title = ? WHERE id = ?", (title, chat_id)).rowcount == 1

    def pictures(self, chat_id):
        """The ids of the images a chat's entries name, hidden entries too."""
        with self.connect() as db:
            rows = db.execute("SELECT event FROM chat_events WHERE chat = ? AND event LIKE '%\"images\"%'",
                              (chat_id,)).fetchall()
        found = set()
        for (event,) in rows:
            images = json.loads(event).get("images")
            for image in images if isinstance(images, list) else []:
                if isinstance(image, dict) and isinstance(image.get("id"), str):
                    found.add(image["id"])
        return found

    def names_picture(self, picture_id):
        """Whether any entry still names this image."""
        with self.connect() as db:
            return db.execute("SELECT 1 FROM chat_events WHERE event LIKE ? LIMIT 1",
                              ("%" + picture_id + "%",)).fetchone() is not None

    def delete_chat(self, chat_id):
        """Delete a chat, its entries and the model's memory of it, for good."""
        with self.connect() as db:
            db.execute("DELETE FROM chat_events WHERE chat = ?", (chat_id,))
            return db.execute("DELETE FROM chats WHERE id = ?", (chat_id,)).rowcount == 1

    def memory(self, chat_id):
        """What the model remembers of a chat, as saved by ``set_memory``, or None."""
        with self.connect() as db:
            row = db.execute("SELECT memory FROM chats WHERE id = ?", (chat_id,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def set_memory(self, chat_id, memory):
        with self.connect() as db:
            db.execute("UPDATE chats SET memory = ? WHERE id = ?",
                       (None if memory is None else json.dumps(memory, ensure_ascii=False), chat_id))

    # Chat entries ------------------------------------------------------------------------

    def append(self, chat_id, event):
        with self.connect() as db:
            db.execute("UPDATE chats SET updated = ? WHERE id = ?", (time.time(), chat_id))
            return db.execute("INSERT INTO chat_events(chat, event) VALUES (?, ?)",
                              (chat_id, json.dumps(event, ensure_ascii=False))).lastrowid

    def events_after(self, chat_id, after=0, limit=PAGE_SIZE):
        """A chat's shown entries after ``after``, oldest first."""
        with self.connect() as db:
            rows = db.execute("SELECT id, event FROM chat_events WHERE chat = ? AND id > ? AND hidden = 0 "
                              "ORDER BY id LIMIT ?", (chat_id, after, limit)).fetchall()
        return [{"id": row[0], **json.loads(row[1])} for row in rows]

    def event(self, chat_id, event_id):
        """One shown entry of a chat, or None."""
        with self.connect() as db:
            row = db.execute("SELECT id, event FROM chat_events WHERE chat = ? AND id = ? AND hidden = 0",
                             (chat_id, event_id)).fetchone()
        return {"id": row[0], **json.loads(row[1])} if row else None

    def hide_from(self, chat_id, event_id):
        """Hide a chat's entries from ``event_id`` on: an edit or a regenerated reply replaces them."""
        with self.connect() as db:
            db.execute("UPDATE chat_events SET hidden = 1 WHERE chat = ? AND id >= ?", (chat_id, event_id))

    def last_event_id(self):
        with self.connect() as db:
            return db.execute("SELECT COALESCE(MAX(id), 0) FROM chat_events").fetchone()[0]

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
