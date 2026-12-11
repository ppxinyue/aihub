"""SQLite connections and additive migrations for the shared hub database."""
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

HUB_SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    key        TEXT PRIMARY KEY,
    content    TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '',
    author     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    sender     TEXT NOT NULL,
    recipient  TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reads (
    msg_id INTEGER NOT NULL,
    agent  TEXT NOT NULL,
    PRIMARY KEY (msg_id, agent)
);
CREATE TABLE IF NOT EXISTS agents (
    name      TEXT PRIMARY KEY,
    last_seen TEXT NOT NULL
);
"""

CHAT_SCHEMA = """
CREATE TABLE IF NOT EXISTS gc_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    cwd TEXT NOT NULL,
    perm TEXT NOT NULL DEFAULT 'standard',
    created_at TEXT NOT NULL,
    pinned_at TEXT
);
CREATE TABLE IF NOT EXISTS gc_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    agent TEXT NOT NULL,
    model TEXT,
    session_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (group_id, name)
);
CREATE TABLE IF NOT EXISTS gc_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    sender TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    reply_to INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS gc_messages_group ON gc_messages (group_id, id);
CREATE TABLE IF NOT EXISTS gc_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gc_todo_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    todo_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    text TEXT NOT NULL,
    old_text TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gc_todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""



def connect(path, *, threaded=False):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    connection = sqlite3.connect(path, timeout=15, check_same_thread=not threaded)
    connection.row_factory = sqlite3.Row
    deadline = time.monotonic() + 15
    try:
        while True:
            try:
                connection.execute("PRAGMA journal_mode=WAL").fetchone()
                return connection
            except sqlite3.OperationalError as exc:
                # SQLite can report a busy journal-mode transition before its busy timeout.
                if "locked" not in str(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    except BaseException:
        connection.close()
        raise


@contextmanager
def write_transaction(connection):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        yield


class ChatStore:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.connection = connect(path, threaded=True)
        try:
            self.connection.executescript(CHAT_SCHEMA)
            self.connection.isolation_level = None
            self.migrate()
        except BaseException:
            self.close()
            raise

    def migrate(self):
        with self.transaction():
            for table, fields in (("gc_messages", ("attachments", "meta")),
                                  ("gc_groups", ("pinned_at", "archived_at", "hidden_at"))):
                present = {row["name"] for row in self.connection.execute("PRAGMA table_info(%s)" % table)}
                for field in fields:
                    if field not in present:
                        self.connection.execute("ALTER TABLE %s ADD COLUMN %s TEXT" % (table, field))
            self.connection.execute("""
                INSERT INTO gc_todo_log(todo_id, action, text, created_at)
                SELECT id, action, text, stamp FROM (
                    SELECT id, 0 AS step, 'add' AS action, text, created_at AS stamp FROM gc_todos
                    WHERE id NOT IN (SELECT todo_id FROM gc_todo_log)
                    UNION ALL
                    SELECT id, 1 AS step, 'done', text, updated_at FROM gc_todos
                    WHERE done != 0 AND id NOT IN (SELECT todo_id FROM gc_todo_log)
                ) ORDER BY id, step
            """)

    @contextmanager
    def transaction(self):
        with self.lock, write_transaction(self.connection):
            yield

    def q(self, sql, args=()):
        with self.lock:
            return [dict(row) for row in self.connection.execute(sql, args)]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()):
        with self.lock:
            return self.connection.execute(sql, args).lastrowid

    def close(self):
        with self.lock:
            self.connection.close()
