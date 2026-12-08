"""SQLite storage. One database holds many client businesses (white-label friendly)."""
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

DB_PATH = os.getenv("REVIEWFLOW_DB", "reviewflow.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    review_url TEXT NOT NULL,
    api_key TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL DEFAULT 'sms',          -- sms | email
    delay_minutes INTEGER NOT NULL DEFAULT 60,    -- wait after job completion
    followup_hours INTEGER NOT NULL DEFAULT 48,   -- reminder if no click
    cooldown_days INTEGER NOT NULL DEFAULT 90,    -- no new ask to a repeat customer within this
    sms_template TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    customer_name TEXT NOT NULL,
    phone TEXT,
    email TEXT,
    completed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    kind TEXT NOT NULL,                 -- initial | followup
    token TEXT NOT NULL UNIQUE,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | sent | skipped | failed
    sent_at TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS clicks (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    clicked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rating_snapshots (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    rating REAL NOT NULL,               -- Google star rating, 1.0 to 5.0
    review_count INTEGER NOT NULL,      -- total Google reviews at that time
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS optouts (
    phone TEXT PRIMARY KEY,
    opted_out_at TEXT NOT NULL
);
"""

DEFAULT_TEMPLATE = (
    "Hi {first_name}, thanks for choosing {business}! "
    "Could you share a quick review? It really helps: {link} Reply STOP to opt out."
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def new_token() -> str:
    return secrets.token_urlsafe(8)


@contextmanager
def connect(path: str | None = None):
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(path: str | None = None) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(businesses)")}
        if "cooldown_days" not in cols:  # databases created before this column existed
            conn.execute("ALTER TABLE businesses ADD COLUMN cooldown_days INTEGER NOT NULL DEFAULT 90")
