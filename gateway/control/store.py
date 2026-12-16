"""Small SQLite store for state that must survive a restart: daily spend and kill switches.

Processes on one host can share the file. Replicas on different hosts each keep their own spend.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path


class Store:
    def __init__(self, path: str | None = None):
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path or ":memory:", check_same_thread=False, isolation_level=None, timeout=5)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS spend (tenant TEXT, day TEXT, usd REAL NOT NULL, "
                         "PRIMARY KEY (tenant, day))")
        self._db.execute("CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def add_spend(self, tenant: str, day: str, usd: float) -> None:
        with self._lock:
            self._db.execute("INSERT INTO spend VALUES (?, ?, ?) ON CONFLICT (tenant, day) "
                             "DO UPDATE SET usd = usd + excluded.usd", (tenant, day, usd))

    def spend(self, tenant: str, day: str) -> float:
        with self._lock:
            row = self._db.execute("SELECT usd FROM spend WHERE tenant = ? AND day = ?", (tenant, day)).fetchone()
        return row[0] if row else 0.0

    def set(self, name: str, value) -> None:
        with self._lock:
            self._db.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT (name) "
                             "DO UPDATE SET value = excluded.value", (name, json.dumps(value)))

    def get(self, name: str):
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None
