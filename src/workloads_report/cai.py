"""CAI API v2 usage records (GET /api/v2/usage) for the workloads page. Read-only: GETs only.

What the usage API does (checked against this workspace, 2026-12-16):
- Results depend on the caller: a non-admin key sees only its owner's workloads, and filtering on
  another `creator` answers 400 "no access". Hence a dedicated MLAdmin key (CAI_API_KEY).
- `search_filter` values (name, project_name, status, workload_type) match substrings, ignoring case;
  `creator` matches exactly and case-sensitively. Usernames that differ only in - and _ (e.g.
  alice-x and alice_x) are different accounts.
- `time_range_search_filter` needs both min and max, as "YYYY-MM-DD HH:MM:SS" in UTC.
- Results come oldest-first unless sort=-created_at. Paging is by cursor (next_page_token); there
  is no offset. total_count is a string.
- The page token is base64 JSON holding the filters the server used, and a request with a token
  must repeat them or it answers 400 "provided token did not match parameters". For a non-admin
  key the server adds creator=<the key's owner> itself, so we copy the token's searchFilter into
  the next request (with_token).
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .cache import SqliteCache
from .filters import PAGE_SIZES, FilterError, one, timeline

cai_logger = logging.getLogger("workloads_report.cai")

ALL_TYPES = "all"  # "every workload type", the same as no type
SUMMARY_CAP = 5000  # most records a summary reads
FETCH_PAGE_SIZE = 1000
SUMMARY_TTL = 60.0
OPTIONS_TTL = 600.0
REFRESH_MIN_INTERVAL = 30.0  # a refresh refetches everything (~50 API calls): at most one per 30 s
TOP_N = 10
TOP_ALLOC_USERS = 15
TOP_REQUESTED_USERS = 40  # bars in the requested-per-user chart
LIST_PAGE_SIZE = 100  # projects, runtimes, applications, jobs
PROJECT_THREADS = 8
V1_PAGE_SIZE = 1000  # API v1 lists (dashboards) page by limit/offset


def _code_version() -> str:
    """A hash of the code that shapes the cached answers. Cache keys carry it, so a deploy that
    changes the shape of an answer never serves one cached by the previous code (the cache outlives
    restarts); old entries are deleted a day later (cache.STALE_MAX)."""
    h = hashlib.sha256()
    for name in ("cai.py", "filters.py"):
        h.update((Path(__file__).parent / name).read_bytes())
    return h.hexdigest()[:12]


CACHE_VERSION = _code_version()


def cache_name(key: Any) -> str:
    """The cache's name for key: the code version, then the key's repr."""
    return f"{CACHE_VERSION}:{key!r}"


class ApiError(Exception):
    """The CAI API failed or is not configured. `status` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class UsageFilters:
    date_from: dt.date | None  # None: all time; otherwise the first day of the chosen month
    date_to: dt.date | None  # inclusive: the month's last day
    type: str | None = None  # None: every type
    status: str | None = None
    user: str | None = None  # creator username
    project: str | None = None
    name: str | None = None  # project or workload name


def parse_month(value: str | None) -> tuple[dt.date | None, dt.date | None]:
    """month=YYYY-MM -> (first day, last day); no month -> all time (None, None)."""
    if not value:
        return None, None
    try:
        first = dt.date.fromisoformat(f"{value}-01")
    except ValueError:
        raise FilterError("month must be YYYY-MM") from None
    nxt = dt.date(first.year + 1, 1, 1) if first.month == 12 else dt.date(first.year, first.month + 1, 1)
    return first, nxt - dt.timedelta(days=1)


def month_list(oldest: dt.date | None, today: dt.date) -> list[str]:
    """YYYY-MM from today's month back to the oldest record's month, newest first."""
    if oldest is None or oldest > today:
        return [f"{today.year:04d}-{today.month:02d}"]
    out, (y, m) = [], (today.year, today.month)
    while (y, m) >= (oldest.year, oldest.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def parse_usage_filters(qs: dict[str, list[str]]) -> UsageFilters:
    """Filters for the workloads page: month (or all time), type (default every type) and the rest."""
    date_from, date_to = parse_month(one(qs, "month"))
    wtype = one(qs, "type")
    return UsageFilters(
        date_from=date_from,
        date_to=date_to,
        type=None if not wtype or wtype.lower() == ALL_TYPES else wtype,
        status=one(qs, "status"),
        user=one(qs, "user"),
        project=one(qs, "project"),
        name=one(qs, "name"),
    )


def parse_usage_paging(qs: dict[str, list[str]]) -> tuple[str | None, int]:
    """(page_token, size)."""
    try:
        size = int(one(qs, "size") or 50)
    except ValueError:
        raise FilterError("size must be a number") from None
    if size not in PAGE_SIZES:
        raise FilterError(f"size must be one of {', '.join(map(str, PAGE_SIZES))}")
    return one(qs, "page_token"), size


def usage_params(f: UsageFilters) -> dict[str, str]:
    """Query parameters for GET /api/v2/usage, newest first."""
    params = {"sort": "-created_at"}
    search = {
        k: v
        for k, v in (("workload_type", f.type), ("status", f.status), ("creator", f.user), ("project_name", f.project))
        if v
    }
    if search:
        params["search_filter"] = json.dumps(search)
    if f.name:
        params["multi_column_search_filter"] = json.dumps({"project_or_workload_name": f.name})
    if f.date_from and f.date_to:
        params["time_range_search_filter"] = json.dumps(
            {"created_time": {"min": f"{f.date_from.isoformat()} 00:00:00", "max": f"{f.date_to.isoformat()} 23:59:59"}}
        )
    return params


def with_token(params: dict[str, Any], token: str) -> dict[str, Any]:
    """params for the page after `token`: the token's own searchFilter replaces ours, because the
    server may have added to it (creator, for a non-admin key). An unreadable token is sent as is."""
    out = {**params, "page_token": token}
    try:
        state = json.loads(base64.b64decode(token + "=" * (-len(token) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return out
    search = state.get("searchFilter") if isinstance(state, dict) else None
    if isinstance(search, dict) and search:
        out["search_filter"] = json.dumps(search)
    return out


def _parse_time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def seconds(rec: dict[str, Any], now: dt.datetime) -> int:
    """How long the workload ran. A running workload reports duration 0: count it until now."""
    d = int(_num(rec.get("duration")))
    if d <= 0 and (rec.get("status") or "").lower() == "running":
        started = _parse_time(rec.get("created_at"))
        if started:
            d = max(0, int((now - started).total_seconds()))
    return d


def _http_url(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith(("https://", "http://")) else None


def project_page(rec: dict[str, Any]) -> str | None:
    """The project's page, https://<cai>/<owner>/<slug>. Not project_info.html_url: CAI gives
    https://<cai>/<slug> there, without the owner, which leads nowhere (checked 2026-12-16)."""
    info = rec.get("project_info") or {}
    path = owner_slug(rec)
    if path:
        u = urllib.parse.urlparse(info["url"])
        return _http_url(f"{u.scheme}://{u.netloc}/{path}")
    return None


def trim(rec: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    """The fields the table shows."""
    creator = rec.get("creator_info") or {}
    k8s = rec.get("k8s_info") or {}
    return {
        "id": rec.get("id"),
        "name": rec.get("name"),
        "workload_type": rec.get("workload_type"),
        "status": rec.get("status"),
        "created_at": rec.get("created_at"),
        "seconds": seconds(rec, now),
        "cpu": rec.get("cpu"),
        "memory": rec.get("memory"),
        "nvidia_gpu": rec.get("nvidia_gpu"),
        "creator": rec.get("creator") or creator.get("user_name"),
        "creator_name": creator.get("name"),
        "creator_url": _http_url(creator.get("html_url")),
        "project_name": rec.get("project_name"),
        "project_url": project_page(rec),
        "workload_url": _http_url(rec.get("workload_url")),
        "message": rec.get("message") or None,
        "oom_killed": bool(rec.get("oom_killed")),
        "k8s_reason": k8s.get("k8s_reason") or None,
        "k8s_exit_code": k8s.get("k8s_exit_code"),
    }


def summarize(f: UsageFilters, records: list[dict[str, Any]], total: int, now: dt.datetime) -> dict[str, Any]:
    days: Counter[dt.date] = Counter()
    cpu_days: defaultdict[dt.date, float] = defaultdict(float)
    mem_days: defaultdict[dt.date, float] = defaultdict(float)
    cpu_h = mem_h = gpu_h = 0.0
    for r in records:
        t = _parse_time(r.get("created_at"))
        hours = seconds(r, now) / 3600
        if t:  # a workload's hours count on the day it started
            day = t.astimezone(dt.UTC).date()
            days[day] += 1
            cpu_days[day] += _num(r.get("cpu")) * hours
            mem_days[day] += _num(r.get("memory")) * hours
        cpu_h += _num(r.get("cpu")) * hours
        mem_h += _num(r.get("memory")) * hours
        gpu_h += _num(r.get("nvidia_gpu")) * hours

    def top(key: str, n: int | None = TOP_N) -> list[dict[str, Any]]:
        c = Counter((r.get(key) or "(none)") for r in records)
        return [{"name": k, "count": v} for k, v in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]

    def hours_by(name_of: Any, only_type: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(vCPU-hours, memory GiB-hours) per name, largest first, zeros left out."""
        cpu: defaultdict[str, float] = defaultdict(float)
        mem: defaultdict[str, float] = defaultdict(float)
        for r in records:
            if only_type and (r.get("workload_type") or "").lower() != only_type:
                continue
            hours = seconds(r, now) / 3600
            cpu[name_of(r)] += _num(r.get("cpu")) * hours
            mem[name_of(r)] += _num(r.get("memory")) * hours

        def ranked(c: dict[str, float]) -> list[dict[str, Any]]:
            return [
                {"name": k, "count": round(v, 1)} for k, v in sorted(c.items(), key=lambda kv: (-kv[1], kv[0])) if v > 0
            ]

        return ranked(cpu), ranked(mem)

    def requested_by_user() -> list[dict[str, Any]]:
        """vCPU and memory GiB requested by each user's workloads (summed, not per hour), largest first."""
        per: dict[str, dict[str, float]] = {}
        for r in records:
            u = per.setdefault(r.get("creator") or "(none)", {"cpu": 0.0, "memory": 0.0, "workloads": 0})
            u["cpu"] += _num(r.get("cpu"))
            u["memory"] += _num(r.get("memory"))
            u["workloads"] += 1
        ranked = sorted(per.items(), key=lambda kv: (-(kv[1]["cpu"] + kv[1]["memory"]), kv[0]))
        return [
            {"name": k, "cpu": round(v["cpu"], 2), "memory": round(v["memory"], 2), "workloads": int(v["workloads"])}
            for k, v in ranked[:TOP_REQUESTED_USERS]
        ]

    # an application is known by its name within its project (names repeat across projects)
    cpu_by_app, mem_by_app = hours_by(
        lambda r: f"{r.get('name') or '(unnamed)'} · {r.get('project_name') or '(no project)'}", "application"
    )
    cpu_by_project, mem_by_project = hours_by(lambda r: r.get("project_name") or "(none)")

    return {
        "all_time": f.date_from is None,
        "total": total,
        "counted": len(records),
        "truncated": len(records) < total,
        "timeline": usage_timeline(f, dict(days), dict(cpu_days), dict(mem_days)),
        "by_status": top("status", None),
        "by_type": top("workload_type", None),
        "top_users": top("creator"),
        "top_projects": top("project_name"),
        "requested_by_user": requested_by_user(),
        "users": len({r.get("creator") or "(none)" for r in records}),
        "cpu_hours": round(cpu_h, 1),
        "memory_gb_hours": round(mem_h, 1),
        "gpu_hours": round(gpu_h, 1),
        "oom_killed": sum(1 for r in records if r.get("oom_killed")),
        "cpu_hours_by_app": cpu_by_app,
        "memory_hours_by_app": mem_by_app,
        "cpu_hours_by_project": cpu_by_project,
        "memory_hours_by_project": mem_by_project,
    }


def usage_timeline(
    f: UsageFilters, counts: dict[dt.date, int], cpu: dict[dt.date, float], mem: dict[dt.date, float]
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
        u = per.setdefault(r.get("creator") or "(none)", {"cpu": 0.0, "memory": 0.0, "workloads": 0})
        u["cpu"] += _num(r.get("cpu"))
        u["memory"] += _num(r.get("memory"))
        u["workloads"] += 1
    users = sorted(per.items(), key=lambda kv: (-kv[1]["cpu"], -kv[1]["memory"], kv[0]))
    return {
        "running": len(running),
        "cpu": round(sum(_num(r.get("cpu")) for r in running), 2),
        "memory": round(sum(_num(r.get("memory")) for r in running), 2),
        "users": len(per),
        "by_user": [
            {"name": k, "cpu": round(v["cpu"], 2), "memory": round(v["memory"], 2), "workloads": v["workloads"]}
            for k, v in users[:n]
        ],
    }


def dashboard_kernel(d: dict[str, Any]) -> str | None:
    """The language of an API v1 dashboard (a session, application run or job run): its runtime's
    kernel, or for a legacy engine its kernel name."""
    rt = d.get("runtime") or {}
    if isinstance(rt, dict) and (rt.get("kernel") or rt.get("edition")):
        return rt.get("kernel") or rt.get("edition")
    return f"Engine: {d['kernel']}" if d.get("kernel") else None


def project_key(rec: dict[str, Any]) -> str:
    """A project, told apart from others of the same name: "<owner>/<slug>", else its name. Not
    project_info.id: it repeats across projects (live, 44 projects with workloads gave 10 ids, 2026-12-16)."""
    path = owner_slug(rec)
    return f"path:{path}" if path else f"name:{rec.get('project_name') or '(none)'}"


def owner_slug(rec: dict[str, Any]) -> str | None:
    """ "<owner>/<slug>" of a usage record's project, from project_info.url (…/api/v1/projects/<owner>/<slug>);
    html_url holds only the slug."""
    url = (rec.get("project_info") or {}).get("url")
    if not isinstance(url, str) or "/api/v1/projects/" not in url:
        return None
    parts = urllib.parse.urlparse(url).path.split("/api/v1/projects/", 1)[1].strip("/").split("/")
    return "/".join(parts) if len(parts) == 2 and all(parts) else None


def project_languages(
    records: list[dict[str, Any]], kernels_of: Callable[[dict[str, Any]], set[str]]
) -> dict[str, Any]:
    """The distinct projects of these workloads, and projects per runtime kernel. A project using
    several kernels counts under each."""
    per_project: dict[str, set[str]] = {}
    for r in records:
        per_project.setdefault(project_key(r), set()).update(kernels_of(r))
    per = Counter(k for ks in per_project.values() for k in ks)
    return {
        "projects": len(per_project),
        "with_runtime": sum(1 for ks in per_project.values() if ks),
        "languages": [{"name": k, "count": v} for k, v in sorted(per.items(), key=lambda kv: (-kv[1], kv[0]))],
    }


class UsageClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        ca_bundle: str = "",
        summary_cap: int = SUMMARY_CAP,
        api_v1_key: str = "",
        cache: SqliteCache | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_v1_key = api_v1_key
        self.summary_cap = summary_cap
        self._ssl = ssl.create_default_context(cafile=ca_bundle or None)
        self._cache = cache or SqliteCache()  # in memory unless given a file
        self._lock = threading.Lock()
        self._last_refresh = float("-inf")
        # stale-while-refresh: one fetch per key at a time, in the background when a stale answer can be served
        self._inflight: dict[str, tuple[int, Future[Any]]] = {}  # name -> (generation, fetch)
        self._background = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cai-refresh")
        self._generation = 0  # bumped by refresh(): fetches started before it are not stored

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.base_url)

    def _get(self, params: dict[str, Any], path: str = "/api/v2/usage") -> dict[str, Any]:
        if not self.api_key:
            raise ApiError(503, "CAI_API_KEY is not set on the app: the workloads page needs an MLAdmin API v2 key.")
        if not self.base_url:
            raise ApiError(503, "CAI_HOST (or CDSW_DOMAIN) is not set.")
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, context=self._ssl, timeout=60) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                body = json.loads(body).get("message", body)
            except (ValueError, AttributeError):
                pass
            raise ApiError(502, f"CAI API answered {e.code} on {path}: {str(body)[:300]}") from None
        except urllib.error.URLError as e:
            raise ApiError(502, f"cannot reach CAI at {self.base_url}: {e.reason}") from None

    def page(self, f: UsageFilters, token: str | None, size: int) -> dict[str, Any]:
        params: dict[str, Any] = {**usage_params(f), "page_size": size}
        data = self._get(with_token(params, token) if token else params)
        now = dt.datetime.now(dt.UTC)
        return {
            "total": int(_num(data.get("total_count"))),
            "next_token": data.get("next_page_token") or None,
            "size": size,
            "rows": [trim(r, now) for r in data.get("usage_response") or []],
        }

    def _fetch_all(self, params: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        """Records up to summary_cap, and the API's total_count."""
        params = {**params, "page_size": min(FETCH_PAGE_SIZE, self.summary_cap)}
        records: list[dict[str, Any]] = []
        total = 0
        while True:
            data = self._get(params)
            total = int(_num(data.get("total_count")))
            records.extend(data.get("usage_response") or [])
            token = data.get("next_page_token")
            if not token or len(records) >= self.summary_cap:
                return records[: self.summary_cap], max(total, len(records))
            params = with_token(params, token)

    def _list_all(self, path: str, key: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Every item of a paged CAI list endpoint (projects, runtimes, applications, jobs)."""
        params = {**(params or {}), "page_size": LIST_PAGE_SIZE}
        items: list[dict[str, Any]] = []
        while True:
            data = self._get(params, path)
            items.extend(data.get(key) or [])
            token = data.get("next_page_token")
            if not token:
                return items
            params = {**params, "page_token": token}

    def _cached(self, key: Any, ttl: float, compute: Any) -> Any:
        """The cached answer for key (any value with a stable repr, such as a frozen dataclass),
        kept ttl seconds in the SQLite cache as JSON. Stale-while-refresh:
        - fresh: served as is;
        - expired (up to cache.STALE_MAX): served at once, and one background fetch replaces it;
        - missing: fetched while the request waits; simultaneous requests share one fetch."""
        name = cache_name(key)
        hit = self._cache.lookup(name)
        if hit is not None and hit[1]:
            return hit[0]
        future = self._start_fetch(name, ttl, compute)
        if hit is not None:
            return hit[0]  # stale, its replacement is on the way
        return future.result()

    def _start_fetch(self, name: str, ttl: float, compute: Any) -> Future[Any]:
        """The fetch already running for name, or a new one in the background."""
        with self._lock:
            running = self._inflight.get(name)
            if running is not None:
                return running[1]
            generation = self._generation
            future: Future[Any] = self._background.submit(self._fetch, name, ttl, compute, generation)
            self._inflight[name] = (generation, future)
            return future

    def _fetch(self, name: str, ttl: float, compute: Any, generation: int) -> Any:
        try:
            value = compute()
            if isinstance(value, dict):  # say how fresh it is; the page shows it next to the refresh button
                value = {**value, "fetched_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
            with self._lock:
                current = generation == self._generation
            if current:  # a refresh since it started means it may predate the refresh: don't store it
                self._cache.set(name, value, ttl)
            return value
        except Exception as e:
            cai_logger.warning("fetching %s failed: %s", name[:80], e)
            raise
        finally:
            with self._lock:  # one fetch per name and generation, so an entry of this generation is this one
                entry = self._inflight.get(name)
                if entry is not None and entry[0] == generation:
                    del self._inflight[name]

    def refresh(self) -> dict[str, Any]:
        """Drop every cached answer, so the next requests fetch fresh data from CAI. At most one
        refresh per REFRESH_MIN_INTERVAL; sooner answers 429."""
        with self._lock:
            waited = time.monotonic() - self._last_refresh
            if waited < REFRESH_MIN_INTERVAL:
                wait = int(REFRESH_MIN_INTERVAL - waited) + 1
                raise ApiError(429, f"The data was refreshed {int(waited)} s ago: try again in {wait} s.")
            self._last_refresh = time.monotonic()
            self._generation += 1
            self._inflight.clear()  # running fetches finish but are not stored, nor shared
        dropped = self._cache.clear()
        cai_logger.info("refresh: dropped %d cached answers", dropped)
        return {"ok": True, "dropped": dropped}

    def summary(self, f: UsageFilters) -> dict[str, Any]:
        def compute() -> dict[str, Any]:
            records, total = self._fetch_all(usage_params(f))
            return summarize(f, records, total, dt.datetime.now(dt.UTC))

        return self._cached(("summary", f), SUMMARY_TTL, compute)

    def allocated_now(self, f: UsageFilters) -> dict[str, Any]:
        """Resources held by workloads running now: the page's filters apart from dates and status."""

        def compute() -> dict[str, Any]:
            records, _ = self._fetch_all(usage_params(replace(f, status="running", date_from=None, date_to=None)))
            # the status filter matches substrings: keep exactly "running"
            return allocated_by_user([r for r in records if (r.get("status") or "").lower() == "running"])

        return self._cached(("allocated", replace(f, status=None, date_from=None, date_to=None)), SUMMARY_TTL, compute)

    def projects_overview(self, f: UsageFilters) -> dict[str, Any]:
        """The projects of the workloads matching f (all filters, month included), and projects per
        language among them. Cached like the summary; the languages come from _language_map().

        With the v1 key a workload's language is the runtime it ran on, so it follows the month.
        Without it a project's languages are the runtimes of its applications and jobs now (API v2
        gives none for sessions), whatever the month."""
        langs = self._cached("languages", OPTIONS_TTL, self._language_map)

        def compute() -> dict[str, Any]:
            records, total = self._fetch_all(usage_params(f))
            if langs["source"] == "workloads":
                by_workload: dict[str, str] = langs["by_workload"]

                def kernels_of(r: dict[str, Any]) -> set[str]:
                    k = by_workload.get(str(r.get("id")))
                    return {k} if k else set()

            else:
                by_project: dict[str, list[str]] = langs["by_project"]

                def kernels_of(r: dict[str, Any]) -> set[str]:
                    return set(by_project.get(owner_slug(r) or "", ()))

            return {
                **project_languages(records, kernels_of),
                "all_projects": langs["all_projects"],
                "truncated": len(records) < total,
                "failed_lookups": langs["failed_lookups"],
                "source": langs["source"],
            }

        return self._cached(("projects", f), SUMMARY_TTL, compute)

    def _language_map(self) -> dict[str, Any]:
        """Not filtered; cached 600 s. The number of projects in CAI, and either (v1 key) the runtime
        kernel of every workload by id, from GET <project_info.url>/dashboards for each project in
        the usage records, one call per project; or (no v1 key) the kernels of each project's
        applications and jobs (API v2) by "<owner>/<slug>"."""
        projects = self._list_all("/api/v2/projects", "projects", {"include_all_projects": "true"})
        if self.api_v1_key:
            by_workload, failed = self._kernels_by_workload()
            return {
                "source": "workloads",
                "all_projects": len(projects),
                "by_workload": by_workload,
                "failed_lookups": failed,
            }
        by_project, failed = self._kernels_by_project(projects)
        return {
            "source": "applications and jobs",
            "all_projects": len(projects),
            "by_project": by_project,
            "failed_lookups": failed,
        }

    def _kernels_by_workload(self) -> tuple[dict[str, str], int]:
        records, _ = self._fetch_all({"sort": "-created_at"})
        found_urls = ((r.get("project_info") or {}).get("url") for r in records)
        urls: list[str] = sorted({u for u in found_urls if isinstance(u, str) and self._is_v1_project_url(u)})
        failed = [0]

        def kernels_of(url: str) -> dict[str, str]:
            try:
                return {
                    str(d["id"]): k
                    for d in self._v1_list(url + "/dashboards")
                    if d.get("id") is not None and (k := dashboard_kernel(d))
                }
            except ApiError as e:
                cai_logger.warning("languages: %s", e)
                failed[0] += 1
                return {}

        by_workload: dict[str, str] = {}
        with ThreadPoolExecutor(PROJECT_THREADS) as pool:
            for found in pool.map(kernels_of, urls):
                by_workload.update(found)
        return by_workload, failed[0]

    def _kernels_by_project(self, projects: list[dict[str, Any]]) -> tuple[dict[str, list[str]], int]:
        kernels = {
            r.get("image_identifier"): r.get("kernel") or r.get("edition") or "(unnamed runtime)"
            for r in self._list_all("/api/v2/runtimes", "runtimes")
        }
        failed = [0]

        def kernels_of(project: dict[str, Any]) -> list[str]:
            found: set[str] = set()
            pid = urllib.parse.quote(str(project.get("id")), safe="")
            for kind in ("applications", "jobs"):
                try:
                    items = self._list_all(f"/api/v2/projects/{pid}/{kind}", kind)
                except ApiError:
                    failed[0] += 1
                    continue
                for it in items:
                    rid = it.get("runtime_identifier")
                    if rid:
                        found.add(kernels.get(rid) or "(runtime no longer listed)")
            return sorted(found)

        with ThreadPoolExecutor(PROJECT_THREADS) as pool:
            found = list(pool.map(kernels_of, projects))
        by_project = {
            f"{(p.get('owner') or {}).get('username')}/{p.get('slug')}": ks
            for p, ks in zip(projects, found, strict=True)
            if ks
        }
        return by_project, failed[0]

    def _is_v1_project_url(self, url: Any) -> bool:
        """Only URLs on our own CAI host get the v1 key."""
        return isinstance(url, str) and url.startswith(f"{self.base_url}/api/v1/projects/") and ".." not in url

    def _v1_list(self, url: str) -> list[dict[str, Any]]:
        """Every item of an API v1 list (limit/offset paging, total in x-total-count). Basic auth, the
        v1 key as the user name."""
        if not self._is_v1_project_url(url):
            raise ApiError(502, "refusing to send the v1 key outside this CAI's /api/v1/projects/")
        path = urllib.parse.urlparse(url).path
        auth = base64.b64encode(f"{self.api_v1_key}:".encode()).decode()
        items: list[dict[str, Any]] = []
        while True:
            req = urllib.request.Request(
                f"{url}?limit={V1_PAGE_SIZE}&offset={len(items)}",
                headers={"Authorization": f"Basic {auth}", "Accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, context=self._ssl, timeout=60) as resp:
                    page = json.loads(resp.read() or b"[]")
                    total = int(_num(resp.headers.get("x-total-count")))
            except urllib.error.HTTPError as e:
                raise ApiError(502, f"CAI API v1 answered {e.code} on {path}") from None
            except urllib.error.URLError as e:
                raise ApiError(502, f"cannot reach CAI at {self.base_url}: {e.reason}") from None
            if not isinstance(page, list):
                raise ApiError(502, f"unexpected CAI API v1 answer on {path}")
            items.extend(page)
            if not page or len(items) >= total:
                return items

    def options(self) -> dict[str, list[str]]:
        """Workload types and statuses seen in (up to summary_cap of) all records, for the dropdowns."""

        def compute() -> dict[str, list[str]]:
            records, _ = self._fetch_all({"sort": "-created_at"})
            starts = [t for t in (_parse_time(r.get("created_at")) for r in records) if t]
            oldest = min(starts).astimezone(dt.UTC).date() if starts else None
            return {
                "types": sorted({r["workload_type"] for r in records if r.get("workload_type")}),
                "statuses": sorted({r["status"] for r in records if r.get("status")}),
                "months": month_list(oldest, dt.datetime.now(dt.UTC).date()),
            }

        return self._cached("options", OPTIONS_TTL, compute)
