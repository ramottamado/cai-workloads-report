"""A small key/value cache with expiry in SQLite, for the CAI API answers of the workloads page, so
they survive a restart of the app. Values are JSON.

The file sits on the project's shared filesystem, so: one connection behind a lock (the app is one
process), the default rollback journal (WAL needs shared memory, which network filesystems may not
offer), and the file and its folder readable only by the app's account (the answers name users and
projects).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

MEMORY = ":memory:"
STALE_MAX = 86400.0  # an expired answer can still be served (while a fresh one is fetched) for a day


class SqliteCache:
    def __init__(self, path: str = MEMORY) -> None:
        self.path = path
        if path != MEMORY:
            folder = Path(path).parent
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
            Path(path).touch(mode=0o600, exist_ok=True)
            os.chmod(path, 0o600)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.execute("""CREATE TABLE IF NOT EXISTS cache (
                key TEXT PRIMARY KEY, value TEXT NOT NULL, stored_at REAL NOT NULL, expires_at REAL NOT NULL)""")

    def lookup(self, key: str) -> tuple[Any, bool] | None:
        """(value, fresh): fresh is False once it has expired. None when missing, or expired for
        more than STALE_MAX."""
        with self._lock:
            row = self._db.execute("SELECT value, expires_at FROM cache WHERE key = ?", (key,)).fetchone()
        now = time.time()
        if row is None or row[1] + STALE_MAX <= now:
            return None
        return json.loads(row[0]), row[1] > now

    def get(self, key: str) -> Any | None:
        """The value while it is fresh, else None."""
        hit = self.lookup(key)
        return hit[0] if hit and hit[1] else None

    def set(self, key: str, value: Any, ttl: float) -> None:
        now = time.time()
        with self._lock, self._db:
            self._db.execute("DELETE FROM cache WHERE expires_at <= ?", (now - STALE_MAX,))
            self._db.execute(
                "INSERT OR REPLACE INTO cache (key, value, stored_at, expires_at) VALUES (?, ?, ?, ?)",
                (key, json.dumps(value), now, now + ttl),
            )

    def clear(self) -> int:
        """Drop everything; returns how many entries there were (expired ones included)."""
        with self._lock, self._db:
            return self._db.execute("DELETE FROM cache").rowcount

    def close(self) -> None:
        with self._lock:
            self._db.close()
