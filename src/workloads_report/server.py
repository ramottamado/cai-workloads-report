"""HTTP server: the workloads report page and its JSON routes, answered from the store (report.py).

Access control is CAI's: the app is created with bypass_authentication false in a private
project, so CAI's proxy only lets the project's collaborators through.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .cai import ApiError, CaiApi
from .config import ConfigError, Settings
from .filters import FilterError, parse_filters, parse_paging, parse_tz
from .report import WorkloadsService
from .store import WorkloadStore

request_logger = logging.getLogger("workloads_report.request")
http_logger = logging.getLogger("workloads_report.http")
server_logger = logging.getLogger("workloads_report.server")
cai_logger = logging.getLogger("workloads_report.cai")

# one format for every line; deploy/app_launcher.py uses the same one
LOG_FORMAT = "[%(asctime)s] %(levelname)s %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
USER_HEADER = "Remote-User"  # set by CAI's proxy for signed-in visitors


def setup_logging() -> None:
    """Log to stderr (CAI's application log). Level from WR_LOG_LEVEL, default INFO."""
    level = os.environ.get("WR_LOG_LEVEL", "INFO").upper()
    valid = level in logging.getLevelNamesMapping()
    logging.basicConfig(level=level if valid else "INFO", format=LOG_FORMAT, datefmt=LOG_DATEFMT, stream=sys.stderr)
    if not valid:
        server_logger.warning("WR_LOG_LEVEL=%r is not a log level; using INFO", level)


STATIC = Path(__file__).parent / "static"
JS = "text/javascript; charset=utf-8"
CSS = "text/css; charset=utf-8"
STATIC_FILES = {
    "static/app.css": ("app.css", CSS),
    "static/common.js": ("common.js", JS),
    "static/workloads.js": ("workloads.js", JS),
    "static/vendor/bootstrap.min.css": ("vendor/bootstrap.min.css", CSS),
    "static/vendor/chart.umd.min.js": ("vendor/chart.umd.min.js", JS),
}


def make_handler(usage: WorkloadsService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, obj: Any) -> None:
            self._send(status, json.dumps(obj, default=str).encode(), "application/json")

        def _redirect(self, location: str) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_POST(self) -> None:  # noqa: N802
            # the only write-like actions: sync the app's own store with CAI now (all=1: everything)
            url = urllib.parse.urlparse(self.path)
            if url.path.strip("/") != "api/workloads/refresh":
                return self._send(404, b"not found", "text/plain")
            fetch_all = urllib.parse.parse_qs(url.query).get("all") == ["1"]
            try:
                return self._json(200, usage.refresh(fetch_all))
            except ApiError as e:
                return self._json(e.status, {"error": str(e)})

        def do_GET(self) -> None:  # noqa: N802
            url = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(url.query)
            path = url.path.strip("/")
            if path == "health":  # liveness only: never calls CAI
                return self._send(200, b"ok", "text/plain")
            if path in ("workloads", "sessions"):  # the page's addresses in the app it came from
                return self._redirect(
                    ("../" if url.path.endswith("/") else "./") + (f"?{url.query}" if url.query else "")
                )
            if path == "":
                return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path in STATIC_FILES:
                name, ctype = STATIC_FILES[path]
                return self._send(200, (STATIC / name).read_bytes(), ctype)
            try:
                if path == "api/config":
                    return self._json(200, {"cai_api": usage.configured, "user": self.headers.get(USER_HEADER)})
                if path == "api/workloads":
                    page, size = parse_paging(qs)
                    return self._json(200, usage.page(parse_filters(qs), page, size))
                if path == "api/workloads/summary":
                    return self._json(200, usage.summary(parse_filters(qs)))
                if path == "api/workloads/allocated":
                    return self._json(200, usage.allocated_now(parse_filters(qs)))
                if path == "api/workloads/projects":
                    return self._json(200, usage.projects_overview(parse_filters(qs)))
                if path == "api/workloads/options":
                    return self._json(200, usage.options(parse_tz(qs)))
            except FilterError as e:
                return self._json(400, {"error": str(e)})
            except ApiError as e:
                cai_logger.warning("%s: %s", path, e)
                return self._json(e.status, {"error": str(e)})
            return self._send(404, b"not found", "text/plain")

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            # a request too broken to parse has no path/headers/requestline
            path = getattr(self, "path", "")
            if urllib.parse.urlparse(path).path.strip("/") == "health":
                return
            headers = getattr(self, "headers", None)
            who = (headers.get(USER_HEADER) if headers else None) or "-"
            request_logger.info('%s "%s" %s', who, getattr(self, "requestline", ""), code)

        def log_message(self, format: str, *args: Any) -> None:  # http.server's own errors
            http_logger.warning(format, *args)

    return Handler


def main() -> None:
    setup_logging()
    try:
        settings = Settings.from_env()
    except ConfigError as e:
        sys.exit(f"workloads-report: {e}")
    api = CaiApi(settings.cai_base_url, settings.cai_api_key, settings.cai_api_v1_key, settings.cai_ca_bundle)
    usage = WorkloadsService(api, WorkloadStore(settings.cache_db))
    server_logger.info("storing workloads in %s", settings.cache_db)
    for name, value in (("CAI_API_KEY", settings.cai_api_key), ("CAI_API_V1_KEY", settings.cai_api_v1_key)):
        if not value:
            server_logger.warning("%s is not set: the page will say so", name)
    httpd = ThreadingHTTPServer(("127.0.0.1", settings.port), make_handler(usage))
    server_logger.info("serving on http://127.0.0.1:%d (CAI API %s)", settings.port, settings.cai_base_url or "not set")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
