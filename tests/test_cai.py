import datetime as dt
import json

import pytest
from mock_usage import KEY, FakeUsageApi, record

from workloads_report.cai import (
    ApiError,
    UsageClient,
    UsageFilters,
    cache_name,
    parse_usage_filters,
    parse_usage_paging,
    seconds,
    usage_params,
)
from workloads_report.filters import FilterError

TODAY = dt.date(2026, 12, 16)
NOW = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
def api():
    recs = [record(i) for i in range(7)]
    recs[1].update(
        workload_type="job",
        status="failed",
        creator="bo",
        project_name="Beta",
        oom_killed=True,
        cpu=4,
        memory=8,
        nvidia_gpu=1,
        duration="1800",
    )
    recs[2].update(status="running", duration="0", created_at="2026-12-16T10:00:00Z")
    fake = FakeUsageApi(recs)
    yield fake
    fake.close()


def test_parse_filters_defaults_to_all_types_all_time():
    assert parse_usage_filters({}) == UsageFilters(None, None, None)
    assert parse_usage_filters({"type": ["all"], "from": ["2026-12-01"]}) == UsageFilters(None, None, None)  # no dates
    assert parse_usage_filters({"type": ["session"]}).type == "session"
    g = parse_usage_filters({"type": ["job"], "status": ["failed"], "user": ["bo"], "project": ["Be"], "name": ["x"]})
    assert (g.type, g.status, g.user, g.project, g.name) == ("job", "failed", "bo", "Be", "x")


def test_month_filter():
    from workloads_report.cai import month_list, parse_month

    assert parse_usage_filters({"month": ["2026-11"]}) == UsageFilters(
        dt.date(2026, 11, 1), dt.date(2026, 11, 30), None
    )
    assert parse_month("2026-12") == (dt.date(2026, 12, 1), dt.date(2026, 12, 31))
    assert parse_month("2024-02") == (dt.date(2024, 2, 1), dt.date(2024, 2, 29))
    for bad in ("2026-13", "11/2026", "2026"):
        with pytest.raises(FilterError):
            parse_month(bad)
    assert month_list(dt.date(2026, 9, 7), TODAY) == ["2026-12", "2026-11", "2026-10", "2026-09"]
    assert month_list(dt.date(2025, 12, 31), dt.date(2026, 1, 5)) == ["2026-01", "2025-12"]
    assert month_list(None, TODAY) == ["2026-12"]
    params = usage_params(parse_usage_filters({"month": ["2026-11"]}))
    assert json.loads(params["time_range_search_filter"]) == {
        "created_time": {"min": "2026-11-01 00:00:00", "max": "2026-11-30 23:59:59"}
    }


def test_timeline_monthly_for_all_time_and_daily_for_a_month():
    from workloads_report.cai import summarize

    recs = [
        record(1, created_at="2026-11-30T10:00:00Z", cpu=2, memory=4, duration="3600"),
        record(2, created_at="2026-12-02T10:00:00Z", cpu=1, memory=2, duration="7200"),
        record(3, created_at="2026-12-02T11:00:00Z", cpu=1, memory=1, duration="3600"),
    ]
    t = summarize(UsageFilters(None, None), recs, 3, NOW)["timeline"]
    assert t["bucket"] == "month"  # even though the data spans only a few days
    assert t["points"] == [
        {"period": "2026-11", "count": 1, "cpu_hours": 2.0, "memory_gb_hours": 4.0},
        {"period": "2026-12", "count": 2, "cpu_hours": 3.0, "memory_gb_hours": 5.0},
    ]
    d = summarize(UsageFilters(dt.date(2026, 12, 1), dt.date(2026, 12, 31)), recs[1:], 2, NOW)["timeline"]
    assert d["bucket"] == "day" and len(d["points"]) == 31
    assert d["points"][1] == {"period": "2026-12-02", "count": 2, "cpu_hours": 3.0, "memory_gb_hours": 5.0}


def test_paging_params():
    assert parse_usage_paging({}) == (None, 50)
    assert parse_usage_paging({"page_token": ["abc"], "size": ["25"]}) == ("abc", 25)
    with pytest.raises(FilterError):
        parse_usage_paging({"size": ["7"]})


def test_usage_params():
    f = UsageFilters(dt.date(2026, 12, 1), dt.date(2026, 12, 2), "session", "running", "ana", "Alpha", "ssh")
    p = usage_params(f)
    assert p["sort"] == "-created_at"
    assert json.loads(p["search_filter"]) == {
        "workload_type": "session",
        "status": "running",
        "creator": "ana",
        "project_name": "Alpha",
    }
    assert json.loads(p["multi_column_search_filter"]) == {"project_or_workload_name": "ssh"}
    assert json.loads(p["time_range_search_filter"]) == {
        "created_time": {"min": "2026-12-01 00:00:00", "max": "2026-12-02 23:59:59"}
    }
    assert usage_params(UsageFilters(None, None, None)) == {"sort": "-created_at"}  # all time, all types


def test_running_workload_counts_until_now():
    assert seconds({"status": "running", "duration": "0", "created_at": "2026-12-16T10:00:00Z"}, NOW) == 7200
    assert seconds({"status": "stopped", "duration": "90"}, NOW) == 90
    assert seconds({"status": "stopped", "duration": None}, NOW) == 0


def test_page_follows_tokens_and_trims(api):
    c = UsageClient(api.url, KEY)
    f = UsageFilters(None, None, None)
    first = c.page(f, None, 25)
    assert first["total"] == 7 and len(first["rows"]) == 7 and first["next_token"] is None
    row = first["rows"][0]
    assert set(row) >= {"id", "name", "status", "seconds", "creator", "creator_url", "project_url", "workload_url"}
    assert "k8s_info" not in row and "creator_info" not in row
    assert api.requests[-1]["page_size"] == "25" and api.requests[-1]["sort"] == "-created_at"
    c.page(f, "5", 25)
    assert api.requests[-1]["page_token"] == "5"


def test_project_link_has_the_owner():
    from workloads_report.cai import project_page

    rec = record(
        1,
        project_info={
            "id": 7,
            "html_url": "https://cai.example/alpha",
            "url": "https://cai.example/api/v1/projects/ana/alpha",
        },
    )
    assert project_page(rec) == "https://cai.example/ana/alpha"
    assert project_page(record(1, project_info={"html_url": "https://cai.example/alpha"})) is None
    assert project_page(record(1, project_info={"url": "javascript:x/api/v1/projects/a/b"})) is None


def test_non_http_links_are_dropped(api):
    api.records[0]["workload_url"] = "javascript:alert(1)"
    row = UsageClient(api.url, KEY).page(UsageFilters(None, None, None), None, 25)["rows"][0]
    assert row["workload_url"] is None and row["creator_url"] == "https://cai.example/ana"


def test_summary_aggregates_and_caches(api):
    c = UsageClient(api.url, KEY)
    s = c.summary(UsageFilters(None, None, None))
    assert s["total"] == 7 and s["counted"] == 7 and not s["truncated"]
    assert {x["name"]: x["count"] for x in s["by_type"]} == {"session": 6, "job": 1}
    assert {x["name"]: x["count"] for x in s["by_status"]} == {"stopped": 5, "failed": 1, "running": 1}
    assert s["top_users"][0] == {"name": "ana", "count": 6}
    assert s["oom_killed"] == 1 and s["gpu_hours"] == 0.5
    # requested vCPU and GiB summed per user (not per hour), largest first
    assert s["requested_by_user"] == [
        {"name": "ana", "cpu": 12.0, "memory": 24.0, "workloads": 6},
        {"name": "bo", "cpu": 4.0, "memory": 8.0, "workloads": 1},
    ]
    assert s["users"] == 2
    assert sum(p["count"] for p in s["timeline"]["points"]) == 7
    n = len(api.requests)
    c.summary(UsageFilters(None, None, None))
    assert len(api.requests) == n  # cached


def test_summary_cap_marks_truncated(api):
    s = UsageClient(api.url, KEY, summary_cap=3).summary(UsageFilters(None, None, None))
    assert (s["total"], s["counted"], s["truncated"]) == (7, 3, True)


def test_options(api):
    o = UsageClient(api.url, KEY).options()
    assert (o["types"], o["statuses"]) == (["job", "session"], ["failed", "running", "stopped"])
    # every month from now back to the oldest record's, newest first
    assert o["months"] == sorted(o["months"], reverse=True)
    assert o["months"][-1] == min(r["created_at"][:7] for r in api.records)


def test_errors(api):
    with pytest.raises(ApiError) as e:
        UsageClient(api.url, "wrong").page(UsageFilters(None, None, None), None, 25)
    assert e.value.status == 502 and "401" in str(e.value) and "unauthorized" in str(e.value)
    with pytest.raises(ApiError) as e:
        UsageClient(api.url, "").page(UsageFilters(None, None, None), None, 25)
    assert e.value.status == 503 and "CAI_API_KEY" in str(e.value)
    assert not UsageClient(api.url, "").configured


def test_with_token_repeats_the_filters_the_server_used():
    import base64

    from workloads_report.cai import with_token

    state = {"pageSize": 1, "offset": 1, "searchFilter": {"workload_type": "session", "creator": "ana"}, "sort": []}
    token = base64.b64encode(json.dumps(state).encode()).decode().rstrip("=")
    params = {"sort": "-created_at", "search_filter": json.dumps({"workload_type": "session"}), "page_size": 1}
    out = with_token(params, token)
    assert out["page_token"] == token and out["sort"] == "-created_at"
    assert json.loads(out["search_filter"]) == {"workload_type": "session", "creator": "ana"}
    assert with_token(params, "opaque!") == {**params, "page_token": "opaque!"}  # unreadable: sent as is
    assert with_token(params, "10") == {**params, "page_token": "10"}


def test_hours_per_application_and_project():
    from workloads_report.cai import summarize

    recs = [
        record(1, workload_type="application", name="Dash", project_name="Alpha", cpu=2, memory=4, duration="7200"),
        record(2, workload_type="application", name="Dash", project_name="Beta", cpu=1, memory=2, duration="3600"),
        record(3, workload_type="session", project_name="Alpha", cpu=4, memory=8, duration="1800"),
        record(4, workload_type="application", name="Idle", project_name="Beta", cpu=1, memory=1, duration="0"),
    ]
    s = summarize(UsageFilters(None, None), recs, 4, NOW)
    assert s["cpu_hours_by_app"] == [{"name": "Dash · Alpha", "count": 4.0}, {"name": "Dash · Beta", "count": 1.0}]
    assert s["memory_hours_by_app"] == [{"name": "Dash · Alpha", "count": 8.0}, {"name": "Dash · Beta", "count": 2.0}]
    assert s["cpu_hours_by_project"] == [
        {"name": "Alpha", "count": 6.0},
        {"name": "Beta", "count": 1.0},
    ]  # sessions too
    assert s["memory_hours_by_project"] == [{"name": "Alpha", "count": 12.0}, {"name": "Beta", "count": 2.0}]


def test_allocated_now_counts_only_running_and_ignores_dates(api):
    api.records.append(record(20, status="running", creator="bo", cpu=8, memory=32, created_at="2025-01-01T00:00:00Z"))
    api.records.append(record(21, status="not running", creator="bo", cpu=99, memory=99))
    c = UsageClient(api.url, KEY)
    a = c.allocated_now(UsageFilters(TODAY, TODAY, None, status="failed"))  # dates and status are ignored
    assert (a["running"], a["cpu"], a["memory"], a["users"]) == (2, 10.0, 36.0, 2)
    assert a["by_user"] == [
        {"name": "bo", "cpu": 8.0, "memory": 32.0, "workloads": 1},
        {"name": "ana", "cpu": 2.0, "memory": 4.0, "workloads": 1},
    ]
    sent = json.loads(api.requests[-1]["search_filter"])
    assert sent["status"] == "running" and "time_range_search_filter" not in api.requests[-1]


ALL_TIME = UsageFilters(None, None)


def _in_project(rec: dict, pid: int, owner: str, slug: str, base: str = "https://cai.example") -> dict:
    rec["project_info"] = {"id": pid, "url": f"{base}/api/v1/projects/{owner}/{slug}", "html_url": f"{base}/{slug}"}
    return rec


def test_projects_overview_without_v1_key_uses_app_and_job_runtimes():
    runtimes = [
        {"image_identifier": "img/py39", "kernel": "Python 3.9"},
        {"image_identifier": "img/py310", "kernel": "Python 3.10"},
        {"image_identifier": "img/r", "kernel": "R 4.5"},
    ]
    projects = [{"id": f"p{i}", "name": f"P{i}", "slug": f"p{i}", "owner": {"username": "ana"}} for i in range(5)]
    apps = {
        "p0": [{"runtime_identifier": "img/py39"}, {"runtime_identifier": "img/py39"}],
        "p1": [{"runtime_identifier": "img/py310"}],
        "p3": [{"runtime_identifier": "img/gone"}],
    }
    jobs = {"p1": [{"runtime_identifier": "img/r"}], "p2": [{"runtime_identifier": "img/py39"}]}
    # workloads in p0, p1 (twice) and p4 (no runtime); none in p2 or p3
    recs = [
        _in_project(record(1), 10, "ana", "p0"),
        _in_project(record(2), 11, "ana", "p1"),
        _in_project(record(3), 11, "ana", "p1"),
        _in_project(record(4), 14, "ana", "p4"),
    ]
    fake = FakeUsageApi(
        recs, projects=projects, runtimes=runtimes, apps=apps, jobs=jobs, failing={"/api/v2/projects/p4/jobs"}
    )
    try:
        o = UsageClient(fake.url, KEY).projects_overview(ALL_TIME)
    finally:
        fake.close()
    assert (o["projects"], o["all_projects"], o["with_runtime"], o["failed_lookups"], o["source"]) == (
        3,
        5,
        2,
        1,
        "applications and jobs",
    )
    assert o["languages"] == [
        {"name": "Python 3.10", "count": 1},
        {"name": "Python 3.9", "count": 1},
        {"name": "R 4.5", "count": 1},
    ]


def test_dashboard_kernel():
    from workloads_report.cai import dashboard_kernel

    assert dashboard_kernel({"runtime": {"kernel": "Python 3.12", "edition": "Standard"}}) == "Python 3.12"
    assert dashboard_kernel({"runtime": {"kernel": None, "edition": "Agent Studio"}}) == "Agent Studio"
    assert dashboard_kernel({"runtime": None, "kernel": "python3"}) == "Engine: python3"  # legacy engine
    assert dashboard_kernel({"runtime": {}, "kernel": None}) is None


def test_languages_from_every_workload_with_the_v1_key():
    from mock_usage import V1_KEY

    def dash(i: int, kernel: str | None, legacy: str | None = None) -> dict:
        return {"id": f"w{i}", "runtime": {"kernel": kernel} if kernel else None, "kernel": legacy}

    # w1, w2: alpha on Python 3.12 and R; w3: beta on a legacy engine; w4: broken (lookup fails)
    dashboards = {
        "/api/v1/projects/ana/alpha": [dash(1, "Python 3.12"), dash(2, "R 4.5"), dash(90, "Julia"), dash(91, "Julia")],
        "/api/v1/projects/bo/beta": [dash(3, None, "python3")],
        "/api/v1/projects/bo/broken": [dash(4, "Python 3.9")],
    }
    fake = FakeUsageApi(
        [],
        projects=[{"id": f"p{i}"} for i in range(6)],
        dashboards=dashboards,
        failing={"/api/v1/projects/bo/broken/dashboards"},
    )
    recs = [
        _in_project(record(1), 1, "ana", "alpha", fake.url),
        _in_project(record(2), 1, "ana", "alpha", fake.url),
        _in_project(record(3), 2, "bo", "beta", fake.url),
        _in_project(record(4), 3, "bo", "broken", fake.url),
        _in_project(record(5), 4, "eve", "x", "https://elsewhere.example"),
    ]  # never gets the key
    fake.records = recs
    try:
        o = UsageClient(fake.url, KEY, api_v1_key=V1_KEY).projects_overview(ALL_TIME)
        calls = sorted(fake.v1_requests)
    finally:
        fake.close()
    assert o["source"] == "workloads" and (o["projects"], o["all_projects"]) == (4, 6)
    assert (o["with_runtime"], o["failed_lookups"]) == (2, 1)
    # Julia ran in alpha, but not in these workloads
    assert o["languages"] == [
        {"name": "Engine: python3", "count": 1},
        {"name": "Python 3.12", "count": 1},
        {"name": "R 4.5", "count": 1},
    ]
    # alpha's 4 dashboards come in pages of 2; no call to the other host
    assert calls.count("/api/v1/projects/ana/alpha/dashboards") == 2
    assert not any("eve" in c for c in calls)


def test_project_count_follows_the_filters_and_tells_same_names_apart():
    from mock_usage import V1_KEY

    dashboards = {
        "/api/v1/projects/ana/alpha": [{"id": "w1", "runtime": {"kernel": "Python 3.12"}}],
        "/api/v1/projects/bo/alpha": [
            {"id": "w2", "runtime": {"kernel": "R 4.5"}},
            {"id": "w3", "runtime": {"kernel": "Python 3.12"}},
        ],
    }
    fake = FakeUsageApi([], projects=[{"id": "a"}, {"id": "b"}], dashboards=dashboards)
    # two projects called Alpha with the same project_info.id (it isn't the project's); w3 is from November
    fake.records = [
        _in_project(record(1), 1, "ana", "alpha", fake.url),
        _in_project(record(2), 1, "bo", "alpha", fake.url),
        _in_project(record(3, created_at="2026-11-20T00:00:00Z"), 1, "bo", "alpha", fake.url),
    ]
    try:
        c = UsageClient(fake.url, KEY, api_v1_key=V1_KEY)
        every = c.projects_overview(ALL_TIME)
        nov = c.projects_overview(UsageFilters(dt.date(2026, 11, 1), dt.date(2026, 11, 30)))
    finally:
        fake.close()
    assert (every["projects"], every["languages"]) == (
        2,
        [{"name": "Python 3.12", "count": 2}, {"name": "R 4.5", "count": 1}],
    )
    assert (nov["projects"], nov["all_projects"], nov["languages"]) == (1, 2, [{"name": "Python 3.12", "count": 1}])


def test_v1_key_is_only_sent_to_this_cai():
    from workloads_report.cai import ApiError

    c = UsageClient("https://cai.example", KEY, api_v1_key="secret")
    assert c._is_v1_project_url("https://cai.example/api/v1/projects/ana/alpha")
    for bad in (
        "https://cai.example.evil.com/api/v1/projects/a/b",
        "https://evil.com/api/v1/projects/a/b",
        "https://cai.example/api/v2/projects/a",
        "https://cai.example/api/v1/projects/../../x",
        None,
    ):
        assert not c._is_v1_project_url(bad)
    with pytest.raises(ApiError):
        c._v1_list("https://evil.com/api/v1/projects/a/b/dashboards")


def test_refresh_drops_the_cache_at_most_every_30_s(api, monkeypatch):
    import workloads_report.cai as cai

    c = UsageClient(api.url, KEY)
    first = c.summary(UsageFilters(None, None))
    assert "fetched_at" in first
    n = len(api.requests)
    c.summary(UsageFilters(None, None))
    assert len(api.requests) == n  # cached
    assert c.refresh() == {"ok": True, "dropped": 1}
    c.summary(UsageFilters(None, None))
    assert len(api.requests) > n  # fetched again
    with pytest.raises(ApiError) as e:
        c.refresh()
    assert e.value.status == 429 and "try again" in str(e.value)
    monkeypatch.setattr(cai, "REFRESH_MIN_INTERVAL", 0.0)
    assert c.refresh()["ok"]


def test_sqlite_cache_survives_a_new_client(api, tmp_path):
    import os
    import stat

    from workloads_report.cache import SqliteCache

    path = str(tmp_path / "c" / "cache.sqlite3")
    c1 = UsageClient(api.url, KEY, cache=SqliteCache(path))
    first = c1.summary(UsageFilters(None, None))
    n = len(api.requests)
    c2 = UsageClient(api.url, KEY, cache=SqliteCache(path))  # as after a restart
    assert c2.summary(UsageFilters(None, None)) == first and len(api.requests) == n
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(tmp_path / "c").st_mode) == 0o700
    assert c2.refresh()["dropped"] == 1
    assert SqliteCache(path).get(cache_name(("summary", UsageFilters(None, None)))) is None


def test_answers_cached_by_other_code_are_not_served(api, tmp_path):
    from workloads_report.cache import SqliteCache

    path = str(tmp_path / "cache.sqlite3")
    key = ("summary", UsageFilters(None, None))
    SqliteCache(path).set(f"0ld0ld0ld0ld:{key!r}", {"total": -1}, 60)  # as if from the previous release
    s = UsageClient(api.url, KEY, cache=SqliteCache(path)).summary(UsageFilters(None, None))
    assert s["total"] == 7 and "requested_by_user" in s


def test_sqlite_cache_expiry(monkeypatch):
    import workloads_report.cache as cache

    c = cache.SqliteCache()
    now = [1000.0]
    monkeypatch.setattr(cache.time, "time", lambda: now[0])
    c.set("k", {"a": [1, 2]}, ttl=60)
    assert c.get("k") == {"a": [1, 2]}
    now[0] += 61
    assert c.get("k") is None
    assert c.lookup("k") == ({"a": [1, 2]}, False)  # expired, still servable while a fresh one is fetched
    now[0] += cache.STALE_MAX
    assert c.lookup("k") is None
    c.set("other", 1, ttl=10)  # writing also prunes rows expired for more than STALE_MAX
    assert c.clear() == 1


def _client_with_clock(monkeypatch):
    import workloads_report.cache as cache

    now = [1000.0]
    monkeypatch.setattr(cache.time, "time", lambda: now[0])
    return UsageClient("https://cai.example", KEY), now


def test_stale_answer_is_served_while_a_fresh_one_is_fetched(monkeypatch):
    import threading

    c, now = _client_with_clock(monkeypatch)
    calls, release = [], threading.Event()

    def compute():
        calls.append(1)
        if len(calls) == 2:
            release.wait(5)  # the background fetch is slow
        return {"n": len(calls)}

    assert c._cached("k", 60, compute)["n"] == 1  # missing: fetched while waiting
    assert c._cached("k", 60, compute)["n"] == 1 and len(calls) == 1  # fresh
    now[0] += 61
    assert c._cached("k", 60, compute)["n"] == 1  # stale: served at once...
    assert c._cached("k", 60, compute)["n"] == 1  # ...and still, without a second fetch
    release.set()
    if c._inflight:
        c._inflight[cache_name("k")][1].result(5)
    assert len(calls) == 2 and c._cached("k", 60, compute)["n"] == 2  # replaced in the background


def test_simultaneous_misses_share_one_fetch(monkeypatch):
    import threading

    c, _ = _client_with_clock(monkeypatch)
    calls, started, release = [], threading.Event(), threading.Event()

    def compute():
        calls.append(1)
        started.set()
        release.wait(5)
        return {"v": 1}

    results = []
    threads = [threading.Thread(target=lambda: results.append(c._cached("k", 60, compute))) for _ in range(4)]
    for t in threads:
        t.start()
    started.wait(5)
    release.set()
    for t in threads:
        t.join(5)
    assert len(calls) == 1 and len(results) == 4 and all(r["v"] == 1 for r in results)


def test_a_fetch_started_before_a_refresh_is_not_stored(monkeypatch):
    import threading

    c, now = _client_with_clock(monkeypatch)
    c._cached("k", 60, lambda: {"v": "old"})
    now[0] += 61
    release = threading.Event()

    def slow():
        release.wait(5)
        return {"v": "pre-refresh"}

    assert c._cached("k", 60, slow)["v"] == "old"  # stale served, slow fetch running
    pending = c._inflight[cache_name("k")][1]
    c.refresh()
    assert c._cached("k", 60, lambda: {"v": "fresh"})["v"] == "fresh"  # after the refresh: fetched anew
    release.set()
    pending.result(5)
    assert c._cached("k", 60, lambda: {"v": "never"})["v"] == "fresh"  # the old fetch did not overwrite it
    assert not c._inflight  # and did not remove the new fetch's entry either


def test_a_failed_background_fetch_keeps_the_stale_answer(monkeypatch):
    c, now = _client_with_clock(monkeypatch)
    c._cached("k", 60, lambda: {"v": 1})
    now[0] += 61

    def boom():
        raise ApiError(502, "CAI is down")

    assert c._cached("k", 60, boom)["v"] == 1
    for _, fut in list(c._inflight.values()):
        fut.exception(5)
    assert c._cached("k", 60, lambda: {"v": 2})["v"] == 1  # still stale: served, and a new fetch starts
