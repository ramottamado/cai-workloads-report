"""A fake CAI API for tests:
- GET /api/v1/site/dashboards/export (Basic auth with V1_KEY): `export_rows` as CSV, kept to
  Created At within start_min/start_max when given, newest first.
- GET /api/v2/usage (Bearer KEY): `records`, newest first. search_filter values match substrings,
  ignoring case, as the real API does; time_range_search_filter keeps created_at within min and max;
  page_token is the offset as a string.
- GET /api/v2/projects (Bearer KEY): `projects`, two a page.
Every request's path and query are kept in `requests`.
"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

KEY = "testkey"
V1_KEY = "v1testkey"  # the legacy API v1 key, sent as the Basic-auth user name
EXPORT_COLUMNS = [
    "Id",
    "Name",
    "Creator",
    "Team",
    "Owner",
    "Project",
    "Job Id",
    "Kernel",
    "Editor",
    "Edition",
    "Version",
    "CPU",
    "Memory",
    "GPU",
    "Created At",
    "Duration",
    "Status",
    "Engine Image",
    "Error Message",
    "Deleted",
    "Pod Type",
    "Parent Id",
    "Finished At",
]


def export_row(i: int, **over: str) -> dict[str, str]:
    """A site export row; Created At defaults to a December 2026 day by i."""
    row = {c: "" for c in EXPORT_COLUMNS}
    row.update(
        {
            "Id": f"w{i}",
            "Name": f"Session {i}",
            "Creator": "ana",
            "Owner": "ana",
            "Project": "Alpha",
            "Kernel": "Python 3.12",
            "CPU": "2",
            "Memory": "4",
            "GPU": "0",
            "Created At": f"2026-12-{16 - i % 10:02d}T0{i % 10}:00:00.000Z",
            "Duration": "3600",
            "Status": "stopped",
            "Deleted": "false",
            "Pod Type": "session",
        }
    )
    row.update(over)
    return row


def record(i: int, **over: Any) -> dict[str, Any]:
    """A usage API record (a model unless told otherwise)."""
    rec = {
        "id": f"m{i}",
        "name": f"Model {i}",
        "workload_type": "model",
        "status": "deployed",
        "created_at": f"2026-12-{16 - i % 10:02d}T0{i % 10}:00:00.000000Z",
        "duration": "3600",
        "cpu": 1,
        "memory": 2,
        "nvidia_gpu": 0,
        "creator": "bo",
        "project_name": "Beta",
        "project_info": {"url": "https://cai.example/api/v1/projects/bo/beta", "html_url": "https://cai.example/beta"},
        "message": "",
        "oom_killed": False,
    }
    rec.update(over)
    return rec


def _t(value: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


class FakeCai:
    def __init__(
        self,
        export_rows: list[dict[str, str]] | None = None,
        records: list[dict[str, Any]] | None = None,
        projects: list[dict[str, Any]] | None = None,
    ) -> None:
        self.export_rows = export_rows or []
        self.records = records or []
        self.projects = projects if projects is not None else [{"id": f"p{i}"} for i in range(3)]
        self.failing: set[str] = set()  # paths that answer 500
        self.requests: list[tuple[str, dict[str, str]]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                url = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                api.requests.append((url.path, q))
                if url.path in api.failing:
                    return self._send(500, {"message": "boom"})
                if url.path == "/api/v1/site/dashboards/export":
                    return self._export(q)
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self._send(401, {"message": "unauthorized"})
                if url.path == "/api/v2/projects":
                    start = int(q.get("page_token", "0"))
                    nxt = str(start + 2) if start + 2 < len(api.projects) else ""
                    return self._send(200, {"projects": api.projects[start : start + 2], "next_page_token": nxt})
                if url.path == "/api/v2/usage":
                    return self._usage(q)
                return self._send(404, {"message": "not found"})

            def _export(self, q: dict[str, str]) -> None:
                if self.headers.get("Authorization") != "Basic " + base64.b64encode(f"{V1_KEY}:".encode()).decode():
                    return self._send(401, {"message": "Invalid auth token"})
                rows = api.export_rows
                if "start_min" in q:
                    lo, hi = _t(q["start_min"]), _t(q["start_max"])
                    rows = [r for r in rows if lo <= _t(r["Created At"]) <= hi]
                rows = sorted(rows, key=lambda r: r["Created At"], reverse=True)
                out = io.StringIO()
                w = csv.DictWriter(out, fieldnames=EXPORT_COLUMNS)
                w.writeheader()
                w.writerows(rows)
                self._send(200, out.getvalue().encode(), "text/csv; charset=utf-8")

            def _usage(self, q: dict[str, str]) -> None:
                rows = api.records
                for k, v in json.loads(q.get("search_filter", "{}")).items():
                    rows = [r for r in rows if str(v).lower() in str(r.get(k, "")).lower()]
                span = json.loads(q.get("time_range_search_filter", "{}")).get("created_time")
                if span:  # "YYYY-MM-DD HH:MM:SS" in UTC, compared as text with created_at
                    lo, hi = (span[k].replace(" ", "T") for k in ("min", "max"))
                    rows = [r for r in rows if lo <= r["created_at"][:19] <= hi]
                start = int(q.get("page_token", "0"))
                size = int(q.get("page_size", "10"))
                nxt = str(start + size) if start + size < len(rows) else ""
                page = rows[start : start + size]
                self._send(200, {"usage_response": page, "total_count": str(len(rows)), "next_page_token": nxt})

            def _send(self, status: int, obj: Any, ctype: str = "application/json") -> None:
                body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def calls(self, path: str) -> list[dict[str, str]]:
        return [q for p, q in self.requests if p == path]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
