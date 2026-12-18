import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS emails (
  id INTEGER PRIMARY KEY,
  message_id TEXT NOT NULL UNIQUE,
  uidvalidity INTEGER,
  imap_uid INTEGER,
  from_addr TEXT NOT NULL,
  from_name TEXT NOT NULL DEFAULT '',
  reply_to TEXT,
  subject TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  in_reply_to TEXT,
  received_at TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN
    ('new','replying','auto_replied','needs_review','resolved','dismissed','skipped','error')),
  predicted TEXT,
  category TEXT,
  path TEXT CHECK (path IN ('both','keyword','semantic','llm','conflict','none')),
  human INTEGER NOT NULL DEFAULT 0,
  reason TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  reviewed_by TEXT,
  resolved_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS emails_status_received ON emails (status, received_at);

CREATE TABLE IF NOT EXISTS votes (
  email_id INTEGER NOT NULL REFERENCES emails (id) ON DELETE CASCADE,
  layer TEXT NOT NULL CHECK (layer IN ('keyword','semantic','llm')),
  category TEXT,
  score REAL,
  ms REAL,
  detail TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (email_id, layer)
);

CREATE TABLE IF NOT EXISTS replies (
  id INTEGER PRIMARY KEY,
  email_id INTEGER NOT NULL REFERENCES emails (id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('ack','answer')),
  status TEXT NOT NULL CHECK (status IN ('pending','sent','unknown','failed')),
  to_addr TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  document TEXT,
  sent_message_id TEXT UNIQUE,
  sent_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  sent_at TEXT,
  UNIQUE (email_id, kind)
);
CREATE INDEX IF NOT EXISTS replies_to_created ON replies (to_addr, created_at);
CREATE INDEX IF NOT EXISTS replies_created ON replies (created_at);

CREATE TABLE IF NOT EXISTS examples (
  id INTEGER PRIMARY KEY,
  category TEXT NOT NULL,
  text TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('seed','review')),
  active INTEGER NOT NULL DEFAULT 1,
  email_id INTEGER REFERENCES emails (id) ON DELETE SET NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (category, text)
);

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  signed_out_at REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mailbox_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  uidvalidity INTEGER,
  last_uid INTEGER NOT NULL DEFAULT 0,
  last_poll TEXT,
  last_error TEXT
);
INSERT OR IGNORE INTO mailbox_state (id) VALUES (1);

CREATE TABLE IF NOT EXISTS eval_runs (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  model TEXT NOT NULL,
  thresholds TEXT NOT NULL,
  metrics TEXT NOT NULL
);
"""

OPEN_STATUSES = ("new", "replying", "needs_review")
CLOSED_STATUSES = ("auto_replied", "resolved", "dismissed", "skipped")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def ago(**delta: float) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat(timespec="seconds")


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise SystemExit(f"database schema {version} is newer than this code ({SCHEMA_VERSION})")
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def transition(conn: sqlite3.Connection, email_id: int, from_status: str, to_status: str, **cols: object) -> bool:
    assignments = "".join(f", {name} = ?" for name in cols)
    cur = conn.execute(
        f"UPDATE emails SET status = ?, updated_at = ?{assignments} WHERE id = ? AND status = ?",
        (to_status, now(), *cols.values(), email_id, from_status),
    )
    return cur.rowcount == 1


def sync_seed_examples(conn: sqlite3.Connection, seeds: list[tuple[str, str]]) -> None:
    stamp = now()
    with tx(conn):
        conn.executemany(
            "INSERT OR IGNORE INTO examples (category, text, source, created_by, created_at)"
            " VALUES (?, ?, 'seed', 'rules.toml', ?)",
            [(category, text, stamp) for category, text in seeds],
        )


def active_examples(conn: sqlite3.Connection, categories: set[str]) -> list[tuple[str, str]]:
    rows = conn.execute("SELECT category, text FROM examples WHERE active = 1 ORDER BY id").fetchall()
    return [(r["category"], r["text"]) for r in rows if r["category"] in categories]


def examples_signature(conn: sqlite3.Connection) -> tuple:
    return tuple(
        conn.execute(
            "SELECT count(*), coalesce(max(id), 0), coalesce(sum(id), 0) FROM examples WHERE active = 1"
        ).fetchone()
    )
