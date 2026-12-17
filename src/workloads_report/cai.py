"""The CAI API, read-only (GETs only): where the workloads report's data comes from.

Sources (checked live 2026-12-17):
- API v1 site export, GET /api/v1/site/dashboards/export: a CSV of every session, application,
  job run, spark executor and worker of the whole site, each with its runtime (Kernel), CPU,
  Memory, GPU, Created At, Duration (seconds), Status, Owner, Project (name), Creator, Pod Type and
  Error Message. One call, no paging; start_min/start_max bound Created At, and without them it
  returns everything. It needs an MLAdmin's v1 key (CAI_API_V1_KEY, Basic auth with the key as the
  user name). It has no models and no OOM flag, and more sessions, job runs and history than the
  usage API (which barely covers September and October 2026 here).
- API v2 usage, GET /api/v2/usage, with an MLAdmin v2 key (CAI_API_KEY): only for models
  (search_filter workload_type=model) and OOM kills (status=failed, oom_killed). Its search_filter
  values match substrings, ignoring case. Paging is by cursor, and the page token is base64 JSON
  of the filters the server used: the next request must repeat them (with_token).
- API v2 projects: how many projects there are.
"""

from __future__ import annotations

import base64
import binascii
import csv
import datetime as dt
import io
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

EXPORT_PATH = "/api/v1/site/dashboards/export"
USAGE_PAGE_SIZE = 1000
LIST_PAGE_SIZE = 100
TIMEOUT = 300  # seconds; a month of a busy site's export is one response


class ApiError(Exception):
    """The CAI API failed or is not configured. `status` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_time(value: Any) -> dt.datetime | None:
    """An ISO time (with Z, an offset, or none: then UTC), or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        t = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def iso(t: dt.datetime) -> str:
    """The store's time format, UTC to the second: it sorts and compares as text."""
    return t.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def with_token(params: dict[str, Any], token: str) -> dict[str, Any]:
    """params for the usage page after `token`: the token's own searchFilter replaces ours, because
    the server may have added to it (creator, for a non-admin key). An unreadable token is sent as is."""
    out = {**params, "page_token": token}
    try:
        state = json.loads(base64.b64decode(token + "=" * (-len(token) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return out
    search = state.get("searchFilter") if isinstance(state, dict) else None
    if isinstance(search, dict) and search:
        out["search_filter"] = json.dumps(search)
    return out


class CaiApi:
    def __init__(self, base_url: str, api_key: str, api_v1_key: str = "", ca_bundle: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_v1_key = api_v1_key
        self._ssl = ssl.create_default_context(cafile=ca_bundle or None)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.api_v1_key)

    def _check(self) -> None:
        if not self.base_url:
            raise ApiError(503, "CAI_HOST (or CDSW_DOMAIN) is not set.")
        if not self.api_key:
            raise ApiError(503, "CAI_API_KEY is not set on the app: the report needs an MLAdmin API v2 key.")
        if not self.api_v1_key:
            raise ApiError(503, "CAI_API_V1_KEY is not set on the app: the report needs an MLAdmin API v1 key.")

    def _open(self, path: str, params: dict[str, Any], auth: str, accept: str) -> Any:
        self._check()
        req = urllib.request.Request(
            f"{self.base_url}{path}?{urllib.parse.urlencode(params)}",
            headers={"Authorization": auth, "Accept": accept},
        )
        try:
            return urllib.request.urlopen(req, context=self._ssl, timeout=TIMEOUT)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                body = json.loads(body).get("message", body)
            except (ValueError, AttributeError):
                pass
            raise ApiError(502, f"CAI API answered {e.code} on {path}: {str(body)[:300]}") from None
        except urllib.error.URLError as e:
            raise ApiError(502, f"cannot reach CAI at {self.base_url}: {e.reason}") from None

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._open(path, params, f"Bearer {self.api_key}", "application/json") as resp:
            return json.loads(resp.read() or b"{}")

    def export(self, start: dt.datetime, end: dt.datetime) -> list[dict[str, str]]:
        """The site export's rows created from start to end (inclusive), newest first. The v1 key
        goes only to this one path on our own CAI host."""
        params = {
            "start_min": start.astimezone(dt.UTC).isoformat(timespec="seconds"),
            "start_max": end.astimezone(dt.UTC).isoformat(timespec="seconds"),
            "order_by": "created_at",
            "order_sort": "desc",
            "apiv2": "false",
        }
        auth = "Basic " + base64.b64encode(f"{self.api_v1_key}:".encode()).decode()
        with self._open(EXPORT_PATH, params, auth, "text/csv") as resp:
            text = io.TextIOWrapper(resp, encoding="utf-8", errors="replace", newline="")
            return list(csv.DictReader(text))

    def usage(self, search: dict[str, str], since: dt.datetime | None = None) -> list[dict[str, Any]]:
        """Every usage record matching search (and created since `since`), all pages, newest first."""
        params: dict[str, Any] = {
            "sort": "-created_at",
            "page_size": USAGE_PAGE_SIZE,
            "search_filter": json.dumps(search),
        }
        if since is not None:  # the API needs both ends, as "YYYY-MM-DD HH:MM:SS" in UTC
            end = dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
            fmt = "%Y-%m-%d %H:%M:%S"
            params["time_range_search_filter"] = json.dumps(
                {"created_time": {"min": since.astimezone(dt.UTC).strftime(fmt), "max": end.strftime(fmt)}}
            )
        records: list[dict[str, Any]] = []
        while True:
            data = self._get("/api/v2/usage", params)
            records.extend(data.get("usage_response") or [])
            token = data.get("next_page_token")
            if not token:
                return records
            params = with_token(params, token)

    def count_projects(self) -> int:
        """How many projects there are (/api/v2/projects?include_all_projects=true)."""
        params: dict[str, Any] = {"include_all_projects": "true", "page_size": LIST_PAGE_SIZE}
        n = 0
        while True:
            data = self._get("/api/v2/projects", params)
            n += len(data.get("projects") or [])
            token = data.get("next_page_token")
            if not token:
                return n
            params = {**params, "page_token": token}
