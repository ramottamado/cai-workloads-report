import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from mock_usage import KEY, V1_KEY, FakeCai, export_row

from workloads_report.cai import CaiApi
from workloads_report.config import Settings
from workloads_report.report import WorkloadsService
from workloads_report.server import make_handler
from workloads_report.store import WorkloadStore


def start(usage: WorkloadsService) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(usage))
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return httpd


@pytest.fixture
def server():
    api = FakeCai(export_rows=[export_row(i) for i in range(3)])
    httpd = start(WorkloadsService(CaiApi(api.url, KEY, V1_KEY), WorkloadStore()))
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    api.close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def get(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {})) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def post(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="POST", data=b"")) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def location(url: str) -> tuple[int, str | None]:
    try:
        with urllib.request.build_opener(NoRedirect).open(url) as r:
            return r.status, None
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location")


def test_page_health_and_static(server):
    assert get(server + "/health") == (200, b"ok")
    status, body = get(server + "/")
    assert status == 200 and b"<title>Workloads Report" in body and b"static/workloads.js" in body
    for path in (
        "/static/common.js",
        "/static/workloads.js",
        "/static/app.css",
        "/static/vendor/bootstrap.min.css",
        "/static/vendor/chart.umd.min.js",
    ):
        assert get(server + path)[0] == 200, path
    assert get(server + "/static/../server.py")[0] == 404
    assert get(server + "/api/events")[0] == 404  # the events page is another app now


def test_old_page_addresses_redirect_to_the_root(server):
    assert location(server + "/workloads?month=2026-11") == (302, "./?month=2026-11")
    assert location(server + "/sessions") == (302, "./")
    assert location(server + "/workloads/") == (302, "../")


def test_config_never_contains_the_key(server):
    data = json.loads(get(server + "/api/config", {"Remote-User": "ana"})[1])
    assert data == {"cai_api": True, "user": "ana"} and KEY not in json.dumps(data) and V1_KEY not in json.dumps(data)


def test_workloads_routes(server):
    data = json.loads(get(server + "/api/workloads?size=25")[1])
    assert data["total"] == 3 and len(data["rows"]) == 3
    data = json.loads(get(server + "/api/workloads?size=25&page=2")[1])
    assert data["total"] == 3 and data["rows"] == [] and data["page"] == 2
    assert json.loads(get(server + "/api/workloads/summary")[1])["total"] == 3
    assert json.loads(get(server + "/api/workloads/options")[1])["types"] == ["session"]
    assert set(json.loads(get(server + "/api/workloads/allocated")[1])) == {
        "running",
        "cpu",
        "memory",
        "users",
        "by_user",
        "fetched_at",
    }
    assert json.loads(get(server + "/api/workloads/projects")[1])["projects"] == 1
    assert json.loads(get(server + "/api/workloads/projects?month=2026-01")[1])["projects"] == 0
    assert json.loads(get(server + "/api/workloads/projects?to=2026-01-31")[1])["projects"] == 0
    status, body = get(server + "/api/workloads/summary?from=2026-12-10&to=2026-12-01")
    assert status == 400 and "after" in json.loads(body)["error"]
    status, body = get(server + "/api/workloads?size=7")
    assert status == 400 and "size" in json.loads(body)["error"]
    status, body = get(server + "/api/workloads/summary?tz=../../etc/passwd")
    assert status == 400 and "time zone" in json.loads(body)["error"]
    assert get(server + "/api/workloads/options?tz=Asia/Jakarta")[0] == 200


def test_refresh_is_post_only(server):
    get(server + "/api/workloads/summary")  # the first sync
    assert json.loads(post(server + "/api/workloads/refresh")[1])["skipped"] is True  # synced just now
    status, body = post(server + "/api/workloads/refresh?all=1")
    assert status == 429 and "min" in json.loads(body)["error"]  # everything was read just now
    assert get(server + "/api/workloads/refresh")[0] == 404
    assert post(server + "/api/workloads")[0] == 404


def test_without_keys_the_api_answers_503():
    httpd = start(WorkloadsService(CaiApi("https://cai.example", KEY, ""), WorkloadStore()))
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, body = get(base + "/api/workloads")
        assert status == 503 and "CAI_API_V1_KEY" in json.loads(body)["error"]
        assert json.loads(get(base + "/api/config")[1])["cai_api"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_settings():
    s = Settings.from_env({"CDSW_DOMAIN": "cai.example", "CAI_API_KEY": " k ", "CDSW_APP_PORT": "8100"})
    assert (s.cai_base_url, s.cai_api_key, s.cai_api_v1_key, s.port) == ("https://cai.example", "k", "", 8100)
    assert s.cache_db.endswith("/.cache/cai_cache.sqlite3")
    assert Settings.from_env({"CAI_HOST": "https://x.example/api/v2/"}).cai_base_url == "https://x.example"
