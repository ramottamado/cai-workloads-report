"""The workloads store: every workload the report knows, in SQLite, filled from the CAI API by
report.WorkloadsService and read for every answer. It outlives restarts, so after the first full
fetch only what is new or still changing is fetched again.

The file sits on the project's shared filesystem, so: one connection behind a lock (the app is one
process), the default rollback journal (WAL needs shared memory, which network filesystems may not
offer), and the file and its folder readable only by the app's account (it names users and projects).
"""

from __future__ import annotations

import datetime as dt
import os
import sqlite3
import threading
import urllib.parse
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .cai import iso, num, parse_time
from .filters import Filters, local_midnight

MEMORY = ":memory:"
# a workload in one of these may still change (status, duration), so a sync reads it again
UNFINISHED = ("running", "pending", "starting", "scheduling", "stopping", "unknown")
COLUMNS = (
    "id",
    "created_at",
    "type",
    "status",
    "creator",
    "owner",
    "project",
    "name",
    "cpu",
    "memory",
    "gpu",
    "duration",
    "kernel",
    "message",
    "source",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS workloads (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL,
    creator TEXT NOT NULL, owner TEXT NOT NULL, project TEXT NOT NULL, name TEXT NOT NULL,
    cpu REAL NOT NULL, memory REAL NOT NULL, gpu REAL NOT NULL, duration REAL NOT NULL,
    kernel TEXT NOT NULL, message TEXT NOT NULL, source TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS workloads_created_at ON workloads (created_at);
CREATE TABLE IF NOT EXISTS oom (id TEXT PRIMARY KEY, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
DROP TABLE IF EXISTS cache;
"""
# what the export's Pod Type is called on the page; an empty Pod Type is a job run that failed to
# start when it has a Job Id (141 of 156 such rows, all from September and October 2026), else a session
POD_TYPES = {"job-run": "job", "spark-executor": "spark executor"}


def from_export(row: dict[str, str]) -> dict[str, Any] | None:
    """A site export CSV row as a store row; None without an id or a start time."""
    created = parse_time(row.get("Created At"))
    wid = (row.get("Id") or "").strip()
    if not wid or created is None:
        return None
    pod = (row.get("Pod Type") or "").strip()
    return {
        "id": wid,
        "created_at": iso(created),
        "type": POD_TYPES.get(pod, pod) or ("job" if (row.get("Job Id") or "").strip() else "session"),
        "status": (row.get("Status") or "").strip(),
        "creator": (row.get("Creator") or "").strip(),
        "owner": (row.get("Owner") or "").strip(),
        "project": (row.get("Project") or "").strip(),
        "name": (row.get("Name") or "").strip(),
        "cpu": num(row.get("CPU")),
        "memory": num(row.get("Memory")),
        "gpu": num(row.get("GPU")),
        "duration": num(row.get("Duration")),
        "kernel": (row.get("Kernel") or "").strip(),
        "message": (row.get("Error Message") or "").strip(),
        "source": "export",
    }


def owner_of(rec: dict[str, Any]) -> str:
    """The project owner of a usage record, from project_info.url (…/api/v1/projects/<owner>/<slug>)."""
    url = (rec.get("project_info") or {}).get("url")
    if not isinstance(url, str) or "/api/v1/projects/" not in url:
        return ""
    parts = urllib.parse.urlparse(url).path.split("/api/v1/projects/", 1)[1].strip("/").split("/")
    return parts[0] if len(parts) == 2 else ""


def from_usage(rec: dict[str, Any]) -> dict[str, Any] | None:
    """A usage API record (a model) as a store row; None without an id or a start time."""
    created = parse_time(rec.get("created_at"))
    if not rec.get("id") or created is None:
        return None
    return {
        "id": str(rec["id"]),
        "created_at": iso(created),
        "type": str(rec.get("workload_type") or ""),
        "status": str(rec.get("status") or ""),
        "creator": str(rec.get("creator") or ""),
        "owner": owner_of(rec),
        "project": str(rec.get("project_name") or ""),
        "name": str(rec.get("name") or ""),
        "cpu": num(rec.get("cpu")),
        "memory": num(rec.get("memory")),
        "gpu": num(rec.get("nvidia_gpu")),
        "duration": num(rec.get("duration")),
        "kernel": "",
        "message": str(rec.get("message") or ""),
        "source": "usage",
    }


def where(f: Filters, *, month: bool = True, status: bool = True) -> tuple[str, list[Any]]:
    """f as an SQL condition, matching as the usage API does: substrings ignoring case (ASCII),
    except the username. month/status False leave the date range and status out."""
    sql: list[str] = []
    args: list[Any] = []

    def contains(column: str, value: str) -> None:
        sql.append(f"instr(lower({column}), lower(?)) > 0")
        args.append(value)

    # the date range, its days in the viewer's time zone, as UTC bounds
    if month and f.date_from:
        sql.append("created_at >= ?")
        args.append(iso(local_midnight(f.date_from, f.tz)))
    if month and f.date_to:
        sql.append("created_at < ?")
        args.append(iso(local_midnight(f.date_to + dt.timedelta(days=1), f.tz)))
    if f.type:
        contains("type", f.type)
    if status and f.status:
        contains("status", f.status)
    if f.user:
        sql.append("creator = ?")
        args.append(f.user)
    if f.project:
        contains("project", f.project)
    if f.name:
        sql.append("(instr(lower(name), lower(?)) > 0 OR instr(lower(project), lower(?)) > 0)")
        args += [f.name, f.name]
    return (" AND ".join(sql) or "1"), args


class WorkloadStore:
    def __init__(self, path: str = MEMORY) -> None:
        self.path = path
        if path != MEMORY:
            folder = Path(path).parent
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
            Path(path).touch(mode=0o600, exist_ok=True)
            os.chmod(path, 0o600)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    # ---- meta ----------------------------------------------------------------------------------
    def meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, **values: str) -> None:
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", values.items())

    def reset(self, version: str) -> None:
        """Forget everything, for a full fetch by code of this version."""
        with self._lock, self._db:
            for table in ("workloads", "oom", "meta"):
                self._db.execute(f"DELETE FROM {table}")
            self._db.execute("INSERT INTO meta (key, value) VALUES ('version', ?)", (version,))

    # ---- writing -------------------------------------------------------------------------------
    def upsert(self, rows: Iterable[dict[str, Any]]) -> int:
        """Insert or replace rows by id; returns how many."""
        cols = ", ".join(COLUMNS)
        marks = ", ".join("?" for _ in COLUMNS)
        values = [tuple(r[c] for c in COLUMNS) for r in rows]
        with self._lock, self._db:
            self._db.executemany(f"INSERT OR REPLACE INTO workloads ({cols}) VALUES ({marks})", values)
        return len(values)

    def replace_source(self, source: str, rows: Iterable[dict[str, Any]]) -> int:
        """Replace every row of a source (the models, all read at each sync)."""
        rows = list(rows)
        with self._lock, self._db:
            self._db.execute("DELETE FROM workloads WHERE source = ?", (source,))
        return self.upsert(rows)

    def delete_missing(self, source: str, keep: Iterable[str]) -> int:
        """Delete the rows of source whose id is not in keep; returns how many."""
        with self._lock, self._db:
            self._db.execute("CREATE TEMP TABLE IF NOT EXISTS keep_ids (id TEXT PRIMARY KEY)")
            self._db.execute("DELETE FROM keep_ids")
            self._db.executemany("INSERT OR IGNORE INTO keep_ids (id) VALUES (?)", ((i,) for i in keep))
            n = self._db.execute(
                "DELETE FROM workloads WHERE source = ? AND id NOT IN (SELECT id FROM keep_ids)", (source,)
            ).rowcount
            self._db.execute("DELETE FROM keep_ids")
        return n

    def add_oom(self, items: Iterable[tuple[str, str]]) -> None:
        """Workloads (id, message) killed for running out of memory. Kept apart from the
        workloads, so a workload read again keeps its mark."""
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO oom (id, message) VALUES (?, ?)", items)

    # ---- reading -------------------------------------------------------------------------------
    def newest(self, source: str) -> dt.datetime | None:
        with self._lock:
            row = self._db.execute("SELECT max(created_at) FROM workloads WHERE source = ?", (source,)).fetchone()
        return parse_time(row[0]) if row and row[0] else None

    def unfinished_days(self, source: str, before: dt.datetime) -> list[dt.date]:
        """Days (UTC) with workloads of source, started before `before`, that may still change."""
        marks = ", ".join("?" for _ in UNFINISHED)
        with self._lock:
            rows = self._db.execute(
                f"SELECT DISTINCT substr(created_at, 1, 10) FROM workloads WHERE source = ? AND created_at < ?"
                f" AND lower(status) IN ({marks}) ORDER BY 1",
                (source, iso(before), *UNFINISHED),
            ).fetchall()
        return [dt.date.fromisoformat(r[0]) for r in rows]

    def rows(self, f: Filters, *, month: bool = True, status: bool = True) -> list[dict[str, Any]]:
        """Every workload matching f, newest first, with `oom` and its message."""
        cond, args = where(f, month=month, status=status)
        with self._lock:
            cur = self._db.execute(
                "SELECT w.*, o.id IS NOT NULL AS oom, coalesce(nullif(w.message, ''), o.message, '') AS detail"
                f" FROM workloads w LEFT JOIN oom o ON o.id = w.id WHERE {cond} ORDER BY created_at DESC, w.id",
                args,
            )
            return [dict(r) for r in cur.fetchall()]

    def page(self, f: Filters, page: int, size: int) -> tuple[int, list[dict[str, Any]]]:
        """(how many match, the rows of page `page` of `size`), newest first."""
        cond, args = where(f)
        with self._lock:
            total = self._db.execute(f"SELECT count(*) FROM workloads WHERE {cond}", args).fetchone()[0]
            cur = self._db.execute(
                "SELECT w.*, o.id IS NOT NULL AS oom, coalesce(nullif(w.message, ''), o.message, '') AS detail"
                f" FROM workloads w LEFT JOIN oom o ON o.id = w.id WHERE {cond}"
                " ORDER BY created_at DESC, w.id LIMIT ? OFFSET ?",
                [*args, size, (page - 1) * size],
            )
            return total, [dict(r) for r in cur.fetchall()]

    def distinct(self, column: str) -> list[str]:
        if column not in ("type", "status"):
            raise ValueError(column)
        with self._lock:
            rows = self._db.execute(f"SELECT DISTINCT {column} FROM workloads WHERE {column} != '' ORDER BY 1")
            return [r[0] for r in rows.fetchall()]

    def oldest(self) -> dt.datetime | None:
        with self._lock:
            row = self._db.execute("SELECT min(created_at) FROM workloads").fetchone()
        return parse_time(row[0]) if row and row[0] else None

    def count(self, source: str | None = None) -> int:
        with self._lock:
            if source is None:
                return self._db.execute("SELECT count(*) FROM workloads").fetchone()[0]
            return self._db.execute("SELECT count(*) FROM workloads WHERE source = ?", (source,)).fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self._db.close()
