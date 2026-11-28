"""Small SQLite store shared by the feature cogs.

Every cog keeps its rows in this one database file (``data/bell.db`` by
default). Queries are tiny and fast, so they run synchronously behind a
lock; that keeps the code simple and avoids partial writes, which the old
JSON files were prone to.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (guild_id, key)
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL UNIQUE,
    opener_id INTEGER NOT NULL,
    claimed_by INTEGER,
    topic TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    closed_at REAL
);

CREATE TABLE IF NOT EXISTS role_panels (
    message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    style TEXT NOT NULL DEFAULT 'buttons',
    max_choices INTEGER NOT NULL DEFAULT 0,
    role_ids TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS giveaways (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER,
    host_id INTEGER NOT NULL,
    prize TEXT NOT NULL,
    winners INTEGER NOT NULL,
    ends_at REAL NOT NULL,
    min_xp INTEGER NOT NULL DEFAULT 0,
    entry_fee REAL NOT NULL DEFAULT 0,
    required_role_id INTEGER,
    entrants TEXT NOT NULL DEFAULT '[]',
    winner_ids TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'running'
);

CREATE TABLE IF NOT EXISTS starboard_posts (
    source_message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    source_channel_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    star_message_id INTEGER,
    stars INTEGER NOT NULL DEFAULT 0,
    content TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS birthdays (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    month INTEGER NOT NULL,
    day INTEGER NOT NULL,
    last_celebrated TEXT,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS temp_voice (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tags (
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    content TEXT NOT NULL,
    author_id INTEGER NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, name)
);

CREATE TABLE IF NOT EXISTS xp_roles (
    guild_id INTEGER NOT NULL,
    xp INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, role_id)
);

CREATE TABLE IF NOT EXISTS knowledge (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    author_id INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS digests (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    target_channel_id INTEGER NOT NULL,
    every_hours INTEGER NOT NULL,
    last_run REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS music_playlists (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    tracks TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id, name)
);

CREATE TABLE IF NOT EXISTS invite_joins (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    inviter_id INTEGER,
    code TEXT,
    joined_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
"""


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)

    # -- raw helpers -------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write. Returns lastrowid (or rowcount when there is none)."""
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return cur.lastrowid if cur.lastrowid else cur.rowcount

    def fetchone(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- per-guild settings ----------------------------------------------
    def get_setting(self, guild_id: int, key: str, default: Any = None) -> Any:
        row = self.fetchone(
            "SELECT value FROM guild_settings WHERE guild_id=? AND key=?", (guild_id, key)
        )
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def set_setting(self, guild_id: int, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO guild_settings (guild_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, key) DO UPDATE SET value=excluded.value",
            (guild_id, key, json.dumps(value)),
        )

    def delete_setting(self, guild_id: int, key: str) -> None:
        self.execute("DELETE FROM guild_settings WHERE guild_id=? AND key=?", (guild_id, key))

    def settings_for(self, guild_id: int, prefix: str = "") -> dict[str, Any]:
        rows = self.fetchall(
            "SELECT key, value FROM guild_settings WHERE guild_id=? AND key LIKE ?",
            (guild_id, f"{prefix}%"),
        )
        out: dict[str, Any] = {}
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
        return out


def ensure_schema(db: Database, sql: str) -> None:
    """Let a cog add its own tables (CREATE TABLE IF NOT EXISTS ...)."""
    with db._lock:
        db._conn.executescript(sql)
