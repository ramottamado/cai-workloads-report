"""The workloads report: keeps the store in step with CAI (WorkloadsService.sync) and computes
every answer the page asks for from the store, with the page's filters applied locally.

Sync:
- The first time, and whenever STORE_VERSION changes (a deploy that changes how rows are read or
  stored), the store is emptied and filled again: the site export month by month, newest first,
  until EMPTY_MONTHS_STOP months in a row are empty. Requests wait for it.
- Then, when the data is older than sync_ttl, a request starts one sync in the background and is
  answered from the store as it is. A sync reads: the export since the newest stored workload
  (less OVERLAP); each older day that has a workload that may still change (running, pending, ...);
  every model (usage API); the failed workloads since the newest one seen (usage API, for OOM
  kills); and, every PROJECTS_TTL, the number of projects.
- "Refresh data" (refresh()) runs a sync now, at most once per REFRESH_MIN_INTERVAL.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .cai import ApiError, CaiApi, iso, num, parse_time
from .filters import Filters, month_list, next_month, timeline
from .store import WorkloadStore, from_export, from_usage

logger = logging.getLogger("workloads_report.report")

SYNC_TTL = 60.0  # seconds before a request starts a background sync
REFRESH_MIN_INTERVAL = 30.0  # "Refresh data" at most once per 30 s
PROJECTS_TTL = 600.0  # seconds between counts of the projects
OVERLAP = dt.timedelta(days=1)  # an incremental sync reads again the last day it has
EMPTY_MONTHS_STOP = 12  # a full fetch stops after this many empty months in a row
MAX_MONTHS = 240
TOP_N = 10
TOP_ALLOC_USERS = 15
TOP_REQUESTED_USERS = 40  # bars in the requested-per-user chart
MAX_ANSWERS = 500  # answers kept in memory between syncs


def _store_version() -> str:
    """A hash of the code that reads and stores rows. The store keeps it, so a deploy that
    changes it fetches everything again instead of mixing rows of two formats."""
    h = hashlib.sha256()
    for name in ("cai.py", "store.py"):
        h.update((Path(__file__).parent / name).read_bytes())
    return h.hexdigest()[:12]


STORE_VERSION = _store_version()


def seconds(r: dict[str, Any], now: dt.datetime) -> int:
    """How long the workload ran; a running one counts until now."""
    if (r.get("status") or "").lower() == "running":
        started = parse_time(r.get("created_at"))
        if started:
            return max(0, int((now - started).total_seconds()))
    return max(0, int(num(r.get("duration"))))


def project_key(r: dict[str, Any]) -> str:
    """A project, told apart from others of the same name by its owner."""
    return f"{r.get('owner') or ''}/{r.get('project') or ''}"


def _ranked(c: Mapping[str, float], n: int | None = None, digits: int | None = None) -> list[dict[str, Any]]:
    items = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    return [{"name": k, "count": v if digits is None else round(v, digits)} for k, v in items]


def summarize(f: Filters, rows: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    """Totals, the timeline and every chart's data for the workloads matching f."""
    days: Counter[dt.date] = Counter()
    cpu_days: defaultdict[dt.date, float] = defaultdict(float)
    mem_days: defaultdict[dt.date, float] = defaultdict(float)
    cpu_app: defaultdict[str, float] = defaultdict(float)
    mem_app: defaultdict[str, float] = defaultdict(float)
    cpu_proj: defaultdict[str, float] = defaultdict(float)
    mem_proj: defaultdict[str, float] = defaultdict(float)
    requested: dict[str, dict[str, float]] = {}
    cpu_h = mem_h = gpu_h = 0.0
    for r in rows:
        hours = seconds(r, now) / 3600
        cpu, mem = r["cpu"] * hours, r["memory"] * hours
        day = r["created_at"][:10]  # a workload's hours count on the day it started (UTC)
        d = dt.date.fromisoformat(day)
        days[d] += 1
        cpu_days[d] += cpu
        mem_days[d] += mem
        cpu_h += cpu
        mem_h += mem
        gpu_h += r["gpu"] * hours
        project = r["project"] or "(none)"
        cpu_proj[project] += cpu
        mem_proj[project] += mem
        if r["type"] == "application":  # an application is known by its name within its project
            app = f"{r['name'] or '(unnamed)'} · {project}"
            cpu_app[app] += cpu
            mem_app[app] += mem
        u = requested.setdefault(r["creator"] or "(none)", {"cpu": 0.0, "memory": 0.0, "workloads": 0})
        u["cpu"] += r["cpu"]
        u["memory"] += r["memory"]
        u["workloads"] += 1

    def count_by(key: str, n: int | None = None) -> list[dict[str, Any]]:
        return _ranked(Counter((r[key] or "(none)") for r in rows), n)

    def nonzero_hours(c: Mapping[str, float]) -> list[dict[str, Any]]:
        return [x for x in _ranked(c, digits=1) if x["count"] > 0]

    by_user = sorted(requested.items(), key=lambda kv: (-(kv[1]["cpu"] + kv[1]["memory"]), kv[0]))
    return {
        "all_time": f.date_from is None,
        "total": len(rows),
        "timeline": usage_timeline(f, dict(days), dict(cpu_days), dict(mem_days)),
        "by_status": count_by("status"),
        "by_type": count_by("type"),
        "top_users": count_by("creator", TOP_N),
        "top_projects": count_by("project", TOP_N),
        "requested_by_user": [
            {"name": k, "cpu": round(v["cpu"], 2), "memory": round(v["memory"], 2), "workloads": int(v["workloads"])}
            for k, v in by_user[:TOP_REQUESTED_USERS]
        ],
        "users": len(requested),
        "cpu_hours": round(cpu_h, 1),
        "memory_gb_hours": round(mem_h, 1),
        "gpu_hours": round(gpu_h, 1),
        "oom_killed": sum(1 for r in rows if r["oom"]),
        "cpu_hours_by_app": nonzero_hours(cpu_app),
        "memory_hours_by_app": nonzero_hours(mem_app),
        "cpu_hours_by_project": nonzero_hours(cpu_proj),
        "memory_hours_by_project": nonzero_hours(mem_proj),
    }


def usage_timeline(
    f: Filters, counts: dict[dt.date, int], cpu: dict[dt.date, float], mem: dict[dt.date, float]
) -> dict[str, Any]:
    """Workloads, vCPU-hours and memory GiB-hours per month (all time) or per day (one month)."""
    bucket = "month" if f.date_from is None else "day"
    t = timeline(f.date_from, f.date_to, counts, bucket)
    by_cpu = {p["period"]: p["count"] for p in timeline(f.date_from, f.date_to, cpu, bucket)["points"]}
    by_mem = {p["period"]: p["count"] for p in timeline(f.date_from, f.date_to, mem, bucket)["points"]}
    for p in t["points"]:
        p["cpu_hours"] = round(by_cpu.get(p["period"], 0.0), 1)
        p["memory_gb_hours"] = round(by_mem.get(p["period"], 0.0), 1)
    return t


def allocated_by_user(running: list[dict[str, Any]], n: int = TOP_ALLOC_USERS) -> dict[str, Any]:
    """vCPU and memory GiB held right now by running workloads, per user (most vCPU first)."""
    per: dict[str, dict[str, Any]] = {}
    for r in running:
        u = per.setdefault(r["creator"] or "(none)", {"cpu": 0.0, "memory": 0.0, "workloads": 0})
        u["cpu"] += r["cpu"]
        u["memory"] += r["memory"]
        u["workloads"] += 1
    users = sorted(per.items(), key=lambda kv: (-kv[1]["cpu"], -kv[1]["memory"], kv[0]))
    return {
        "running": len(running),
        "cpu": round(sum(r["cpu"] for r in running), 2),
        "memory": round(sum(r["memory"] for r in running), 2),
        "users": len(per),
        "by_user": [
            {"name": k, "cpu": round(v["cpu"], 2), "memory": round(v["memory"], 2), "workloads": v["workloads"]}
            for k, v in users[:n]
        ],
    }


def project_languages(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """The distinct projects (owner and name) of these workloads, and projects per runtime kernel.
    A project using several kernels counts under each."""
    per_project: dict[str, set[str]] = {}
    for r in rows:
        kernels = per_project.setdefault(project_key(r), set())
        if r["kernel"]:
            kernels.add(r["kernel"])
    return {
        "projects": len(per_project),
        "with_runtime": sum(1 for ks in per_project.values() if ks),
        "languages": _ranked(Counter(k for ks in per_project.values() for k in ks)),
    }


def table_row(r: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    """The fields the workload table shows."""
    return {
        "id": r["id"],
        "name": r["name"],
        "type": r["type"],
        "status": r["status"],
        "created_at": r["created_at"],
        "seconds": seconds(r, now),
        "cpu": r["cpu"],
        "memory": r["memory"],
        "gpu": r["gpu"],
        "creator": r["creator"],
        "project": r["project"],
        "owner": r["owner"],
        "message": r["detail"] or None,
        "oom_killed": bool(r["oom"]),
    }


class WorkloadsService:
    def __init__(
        self,
        api: CaiApi,
        store: WorkloadStore,
        sync_ttl: float = SYNC_TTL,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self.api = api
        self.store = store
        self.sync_ttl = sync_ttl
        self._now = now
        self._lock = threading.Lock()
        self._sync: Future[dict[str, Any]] | None = None
        self._last_attempt: dt.datetime | None = None  # a failing background sync is retried after sync_ttl
        self._last_refresh = float("-inf")
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cai-sync")
        self._answers: dict[Any, dict[str, Any]] = {}
        self._answers_of: str | None = None  # the synced_at the answers were computed from

    @property
    def configured(self) -> bool:
        return self.api.configured

    # ---- sync ----------------------------------------------------------------------------------
    def _synced_at(self) -> dt.datetime | None:
        """When the store was last synced by code of this version; None means a full sync is due."""
        if self.store.meta("version") != STORE_VERSION:
            return None
        return parse_time(self.store.meta("synced_at"))

    def _start_sync(self) -> Future[dict[str, Any]]:
        """The sync already running, or a new one (one at a time)."""
        with self._lock:
            if self._sync is None or self._sync.done():
                self._last_attempt = self._now()
                self._sync = self._pool.submit(self._run_sync)
            return self._sync

    def _run_sync(self) -> dict[str, Any]:
        try:
            return self.sync()
        except Exception as e:
            logger.warning("sync failed: %s", e)
            raise

    def _ensure_synced(self) -> None:
        """Wait for a full sync when one is due; otherwise start a background sync when the data
        is older than sync_ttl, and go on with the data as it is."""
        synced = self._synced_at()
        if synced is None:
            self._start_sync().result()
            return
        now = self._now()
        tried = self._last_attempt
        if (now - synced).total_seconds() >= self.sync_ttl and (
            tried is None or (now - tried).total_seconds() >= self.sync_ttl
        ):
            self._start_sync()

    def _export(self, start: dt.datetime, end: dt.datetime) -> int:
        return self.store.upsert(r for r in map(from_export, self.api.export(start, end)) if r)

    def sync(self) -> dict[str, Any]:
        """Bring the store up to date with CAI; full the first time and after a code change."""
        now = self._now()
        full = self._synced_at() is None
        if full:
            self.store.reset(STORE_VERSION)
            rows = self._backfill(now)
        else:
            newest = self.store.newest("export") or now
            start = newest - OVERLAP
            rows = self._export(start, now + OVERLAP)
            days = self.store.unfinished_days("export", start)
            for day in days:  # older workloads that may have changed since
                first = dt.datetime.combine(day, dt.time(), dt.UTC)
                rows += self._export(first, first + dt.timedelta(days=1, seconds=-1))
        models = self.store.replace_source(
            "usage", (m for m in map(from_usage, self.api.usage({"workload_type": "model"})) if m)
        )
        oom = self._sync_failed()
        counted = parse_time(self.store.meta("projects_at"))  # None after a reset
        if counted is None or (now - counted).total_seconds() >= PROJECTS_TTL:
            self.store.set_meta(all_projects=str(self.api.count_projects()), projects_at=iso(now))
        self.store.set_meta(synced_at=iso(now))
        result = {"full": full, "rows": rows, "models": models, "oom_killed": oom}
        logger.info("sync: %s", result)
        return result

    def _backfill(self, now: dt.datetime) -> int:
        """Every workload of the export, a month at a time, newest first."""
        rows, empty = 0, 0
        this_month = first = dt.date(now.year, now.month, 1)
        for _ in range(MAX_MONTHS):
            if empty >= EMPTY_MONTHS_STOP:
                break
            start = dt.datetime.combine(first, dt.time(), dt.UTC)
            end = dt.datetime.combine(next_month(first), dt.time(), dt.UTC) - dt.timedelta(seconds=1)
            n = self._export(start, now + OVERLAP if first == this_month else end)
            rows += n
            empty = 0 if n else empty + 1
            first = dt.date(first.year - 1, 12, 1) if first.month == 1 else dt.date(first.year, first.month - 1, 1)
        return rows

    def _sync_failed(self) -> int:
        """OOM kills: the usage API's failed workloads since the newest one seen (all the first time)."""
        seen = parse_time(self.store.meta("failed_newest"))
        failed = self.api.usage({"status": "failed"}, seen - OVERLAP if seen else None)
        oom = [(str(r["id"]), str(r.get("message") or "")) for r in failed if r.get("oom_killed") and r.get("id")]
        self.store.add_oom(oom)
        starts = [t for t in (parse_time(r.get("created_at")) for r in failed) if t]
        if starts:
            self.store.set_meta(failed_newest=iso(max([*starts, *([seen] if seen else [])])))
        return len(oom)

    def refresh(self) -> dict[str, Any]:
        """Sync now (at most once per REFRESH_MIN_INTERVAL; sooner answers 429)."""
        with self._lock:
            waited = time.monotonic() - self._last_refresh
            if waited < REFRESH_MIN_INTERVAL:
                wait = int(REFRESH_MIN_INTERVAL - waited) + 1
                raise ApiError(429, f"The data was refreshed {int(waited)} s ago: try again in {wait} s.")
            self._last_refresh = time.monotonic()
        result = self._start_sync().result()
        return {"ok": True, **result}

    # ---- answers -------------------------------------------------------------------------------
    def _answer(self, key: Any, compute: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """compute()'s answer, kept in memory until the next sync."""
        self._ensure_synced()
        synced = self.store.meta("synced_at")
        with self._lock:
            if self._answers_of != synced:
                self._answers, self._answers_of = {}, synced
            hit = self._answers.get(key)
        if hit is not None:
            return hit
        value = {**compute(), "fetched_at": synced}
        with self._lock:
            if self._answers_of == synced and len(self._answers) < MAX_ANSWERS:
                self._answers[key] = value
        return value

    def summary(self, f: Filters) -> dict[str, Any]:
        return self._answer(("summary", f), lambda: summarize(f, self.store.rows(f), self._now()))

    def allocated_now(self, f: Filters) -> dict[str, Any]:
        """Resources held by workloads running now: the page's filters apart from month and status."""

        def compute() -> dict[str, Any]:
            rows = self.store.rows(f, month=False, status=False)
            return allocated_by_user([r for r in rows if r["status"].lower() == "running"])

        return self._answer(("allocated", f.type, f.user, f.project, f.name), compute)

    def projects_overview(self, f: Filters) -> dict[str, Any]:
        """The projects of the workloads matching f (every filter), and projects per language
        (the runtimes those workloads ran on), with the number of projects in CAI as context."""

        def compute() -> dict[str, Any]:
            return {
                **project_languages(self.store.rows(f)),
                "all_projects": int(num(self.store.meta("all_projects"))),
            }

        return self._answer(("projects", f), compute)

    def options(self) -> dict[str, Any]:
        """The types, statuses and months there are, for the dropdowns."""

        def compute() -> dict[str, Any]:
            oldest = self.store.oldest()
            return {
                "types": self.store.distinct("type"),
                "statuses": self.store.distinct("status"),
                "months": month_list(oldest.date() if oldest else None, self._now().date()),
            }

        return self._answer("options", compute)

    def page(self, f: Filters, page: int, size: int) -> dict[str, Any]:
        """One page of the workload table, newest first."""
        self._ensure_synced()
        total, rows = self.store.page(f, page, size)
        now = self._now()
        return {"total": total, "page": page, "size": size, "rows": [table_row(r, now) for r in rows]}
