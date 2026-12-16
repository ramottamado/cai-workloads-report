"""A fake CAI API for tests: GET /api/v2/usage, and the projects, runtimes, applications and jobs
lists (two items a page, to exercise paging). Expects `Bearer testkey`.

Records are newest first. search_filter workload_type/status match substrings, ignoring case, as
the real API does; time_range_search_filter keeps created_at within min and max; page_token is the offset as a string.
"""

from __future__ import annotations

import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

KEY = "testkey"
V1_KEY = "v1testkey"  # the legacy API v1 key, sent as the Basic-auth user name


def record(i: int, **over: Any) -> dict[str, Any]:
    rec = {
        "id": f"w{i}",
        "name": f"Session {i}",
        "workload_type": "session",
        "status": "stopped",
        "created_at": f"2026-12-{16 - i % 10:02d}T0{i % 10}:00:00.000000Z",
        "duration": "3600",
        "cpu": 2,
        "memory": 4,
        "nvidia_gpu": 0,
        "creator": "ana",
        "group": "",
        "project_name": "Alpha",
        "creator_info": {"name": "Ana", "user_name": "ana", "html_url": "https://cai.example/ana"},
        "project_info": {"html_url": "https://cai.example/ana/alpha"},
        "workload_url": f"https://cai.example/ana/alpha/sessions/w{i}",
        "message": "",
        "oom_killed": False,
        "k8s_info": {"k8s_exit_code": 0, "k8s_reason": "", "k8s_message": ""},
    }
    rec.update(over)
    return rec


class FakeUsageApi:
    def __init__(
        self,
        records: list[dict[str, Any]],
        projects: list[dict[str, Any]] | None = None,
        runtimes: list[dict[str, Any]] | None = None,
        apps: dict[str, list[dict[str, Any]]] | None = None,
        jobs: dict[str, list[dict[str, Any]]] | None = None,
        failing: set[str] | None = None,
        dashboards: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.records = records
        self.lists: dict[str, list[dict[str, Any]]] = {
            "/api/v2/projects": projects or [],
            "/api/v2/runtimes": runtimes or [],
        }
        for pid, items in (apps or {}).items():
            self.lists[f"/api/v2/projects/{pid}/applications"] = items
        for pid, items in (jobs or {}).items():
            self.lists[f"/api/v2/projects/{pid}/jobs"] = items
        self.failing = failing or set()  # paths that answer 500
        # API v1: "/api/v1/projects/<owner>/<slug>" -> that project's dashboards (workloads)
        self.dashboards = dashboards or {}
        self.v1_requests: list[str] = []
        self.requests: list[dict[str, str]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                url = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                if url.path.startswith("/api/v1/"):
                    return self._v1(url.path, q)
                api.requests.append(q)
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self._json(401, {"message": "unauthorized"})
                if url.path in api.failing:
                    return self._json(500, {"message": "boom"})
                if url.path != "/api/v2/usage":
                    key = url.path.rsplit("/", 1)[-1]
                    if url.path not in api.lists and not url.path.endswith(("/applications", "/jobs")):
                        return self._json(404, {"message": "not found"})
                    items = api.lists.get(url.path, [])
                    start = int(q.get("page_token", "0"))
                    nxt = str(start + 2) if start + 2 < len(items) else ""
                    return self._json(200, {key: items[start : start + 2], "next_page_token": nxt})
                rows = api.records
                for k, v in json.loads(q.get("search_filter", "{}")).items():
                    rows = [r for r in rows if str(v).lower() in str(r.get(k, "")).lower()]
                span = json.loads(q.get("time_range_search_filter", "{}")).get("created_time")
                if span:  # "YYYY-MM-DD HH:MM:SS" in UTC, compared as text with created_at
                    lo, hi = (span[k].replace(" ", "T") for k in ("min", "max"))
                    rows = [r for r in rows if lo <= r["created_at"][:19] <= hi]
                start = int(q.get("page_token", "0"))
                size = int(q.get("page_size", "10"))
                page = rows[start : start + size]
                nxt = str(start + size) if start + size < len(rows) else ""
                self._json(200, {"usage_response": page, "total_count": str(len(rows)), "next_page_token": nxt})

            def _v1(self, path: str, q: dict[str, str]) -> None:
                api.v1_requests.append(path)
                basic = "Basic " + base64.b64encode(f"{V1_KEY}:".encode()).decode()
                if self.headers.get("Authorization") != basic:
                    return self._json(401, {"message": "Invalid auth token"})
                if path in api.failing:
                    return self._json(500, {"message": "boom"})
                project = path.removesuffix("/dashboards")
                if not path.endswith("/dashboards") or project not in api.dashboards:
                    return self._json(404, {"message": "not found"})
                items = api.dashboards[project]
                offset, limit = int(q.get("offset", "0")), min(
                    int(q.get("limit", "30")), 2
                )  # 2 a page: exercise paging
                self._json(200, items[offset : offset + limit], {"x-total-count": str(len(items))})

            def _json(self, status: int, obj: Any, headers: dict[str, str] | None = None) -> None:
                body = json.dumps(obj).encode()
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
