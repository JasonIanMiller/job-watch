"""SQLite store: the source of truth. Everything else can be rewritten from it."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

from .util import iso, parse_iso

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY,
    watch_id TEXT UNIQUE,
    merge_key TEXT NOT NULL,
    company TEXT NOT NULL, title TEXT NOT NULL,
    city TEXT, state_region TEXT, country TEXT, location_text TEXT,
    is_remote INTEGER, employment_type TEXT,
    salary_min REAL, salary_max REAL, salary_period TEXT,
    publisher TEXT, description TEXT,
    posted_at TEXT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    passed INTEGER NOT NULL DEFAULT 0, reject_reason TEXT,
    home_area INTEGER NOT NULL DEFAULT 0,
    referrals TEXT NOT NULL DEFAULT '[]',
    repost_of TEXT,
    state TEXT NOT NULL DEFAULT 'Open', state_reason TEXT, state_changed_at TEXT,
    dismiss_reason TEXT, dismissed_at TEXT,
    pipeline_match TEXT,
    screen_status TEXT NOT NULL DEFAULT 'pending',
    failed_runs INTEGER NOT NULL DEFAULT 0,
    label TEXT, screen TEXT, screened_at TEXT, rulebook TEXT,
    alert_due INTEGER NOT NULL DEFAULT 0, alerted_at TEXT, no_alert_reason TEXT,
    packet_path TEXT, packet_dirty INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS matches_merge ON matches(merge_key);
CREATE TABLE IF NOT EXISTS vendor_ids (
    vendor TEXT NOT NULL, vendor_job_id TEXT NOT NULL, match_id INTEGER NOT NULL,
    PRIMARY KEY (vendor, vendor_job_id)
);
CREATE TABLE IF NOT EXISTS links (
    match_id INTEGER NOT NULL, url_key TEXT NOT NULL, url TEXT NOT NULL,
    publisher TEXT, is_direct INTEGER, is_apply INTEGER,
    PRIMARY KEY (match_id, url_key)
);
CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY, match_id INTEGER NOT NULL, query_id TEXT NOT NULL,
    seen_at TEXT NOT NULL, vendor_job_id TEXT
);
CREATE INDEX IF NOT EXISTS sightings_match ON sightings(match_id);
CREATE TABLE IF NOT EXISTS state_history (
    id INTEGER PRIMARY KEY, match_id INTEGER NOT NULL, at TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, query_id TEXT NOT NULL, slot TEXT NOT NULL,
    started_at TEXT NOT NULL, ok INTEGER NOT NULL, error TEXT,
    results INTEGER DEFAULT 0, new_matches INTEGER DEFAULT 0,
    rejected INTEGER DEFAULT 0, merged INTEGER DEFAULT 0,
    reposts INTEGER DEFAULT 0, contract_typed INTEGER DEFAULT 0,
    full_page INTEGER DEFAULT 0, malformed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS credits (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, query_id TEXT, credits INTEGER NOT NULL,
    ok INTEGER NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS claude_calls (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, match_id INTEGER, model TEXT, effort TEXT,
    outcome TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL,
    duration_ms INTEGER, rulebook TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT,
    message_id TEXT, watch_ids TEXT, ok INTEGER NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


def _value(value):
    if isinstance(value, dt.datetime):
        return iso(value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return value


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"store schema {version} is newer than this code")
        self.db.executescript(_SCHEMA)
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def commit(self) -> None:
        self.db.commit()

    def rows(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.db.execute(sql, [_value(a) for a in args]).fetchall()

    def row(self, sql: str, *args) -> sqlite3.Row | None:
        return self.db.execute(sql, [_value(a) for a in args]).fetchone()

    def scalar(self, sql: str, *args):
        found = self.row(sql, *args)
        return None if found is None else found[0]

    def execute(self, sql: str, *args):
        return self.db.execute(sql, [_value(a) for a in args])

    def insert(self, table: str, **values) -> int:
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cursor = self.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})",
                              *values.values())
        return cursor.lastrowid

    def update_match(self, match_id: int, **values) -> None:
        if not values:
            return
        assignments = ", ".join(f"{column} = ?" for column in values)
        self.execute(f"UPDATE matches SET {assignments} WHERE id = ?",
                     *values.values(), match_id)

    def match(self, match_id: int) -> sqlite3.Row:
        return self.row("SELECT * FROM matches WHERE id = ?", match_id)

    def by_watch_id(self, watch_id: str) -> sqlite3.Row | None:
        return self.row("SELECT * FROM matches WHERE watch_id = ?", watch_id)

    def links(self, match_id: int) -> list[sqlite3.Row]:
        """Employer links first: direct apply link, other direct links, the
        vendor's apply link, then the rest."""
        return self.rows(
            "SELECT * FROM links WHERE match_id = ? ORDER BY "
            "(is_direct AND is_apply) DESC, is_direct DESC, is_apply DESC, url", match_id)

    def apply_link(self, match_id: int) -> str:
        found = self.links(match_id)
        return found[0]["url"] if found else ""

    def query_ids(self, match_id: int) -> list[str]:
        return [r[0] for r in self.rows(
            "SELECT query_id FROM sightings WHERE match_id = ? "
            "GROUP BY query_id ORDER BY MIN(id)", match_id)]

    def next_watch_id(self) -> str:
        """W0001, W0002, ... growing past four digits; never reused."""
        number = int(self.get("last_watch_number") or 0) + 1
        self.set("last_watch_number", number)
        return f"W{number:04d}"

    def get(self, key: str, default=None):
        value = self.scalar("SELECT value FROM kv WHERE key = ?", key)
        return default if value is None else value

    def set(self, key: str, value) -> None:
        if value is None:
            self.execute("DELETE FROM kv WHERE key = ?", key)
            return
        self.execute("INSERT INTO kv (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", key, value)

    def get_time(self, key: str) -> dt.datetime | None:
        return parse_iso(self.get(key))

    def event(self, moment: dt.datetime, kind: str, detail: str = "") -> None:
        self.insert("events", at=moment, kind=kind, detail=detail[:500])

    def last_attempts(self) -> dict[str, dt.datetime]:
        return {r["query_id"]: parse_iso(r["at"]) for r in self.rows(
            "SELECT query_id, MAX(started_at) AS at FROM runs GROUP BY query_id")}

    def credits_between(self, start: dt.datetime, end: dt.datetime) -> tuple[int, int]:
        """(credits used, credits on failed calls) in [start, end)."""
        found = self.row(
            "SELECT COALESCE(SUM(credits), 0), "
            "COALESCE(SUM(CASE WHEN ok = 0 THEN credits ELSE 0 END), 0) "
            "FROM credits WHERE at >= ? AND at < ?", start, end)
        return found[0], found[1]
