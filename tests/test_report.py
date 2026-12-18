import datetime as dt

import pytest
from mock_usage import KEY, V1_KEY, FakeCai, export_row, record

import workloads_report.report as report
from workloads_report.cai import ApiError, CaiApi
from workloads_report.filters import Filters
from workloads_report.report import WorkloadsService, project_languages, summarize
from workloads_report.store import WorkloadStore, from_export

NOW = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
EXPORT = "/api/v1/site/dashboards/export"
DECEMBER = Filters(dt.date(2026, 12, 1), dt.date(2026, 12, 31))


def stored(*rows):
    return [{**from_export(r), "oom": 0, "detail": ""} for r in rows]  # type: ignore[dict-item]


class Clock:
    def __init__(self) -> None:
        self.t = NOW

    def __call__(self) -> dt.datetime:
        return self.t


@pytest.fixture
def fake():
    f = FakeCai(
        export_rows=[
            export_row(1),  # Dec 15, ana, Alpha, Python
            export_row(
                2,
                Status="running",
                Project="Beta",
                Owner="bo",
                Creator="bo",
                Kernel="R 4.5",
                **{"Created At": "2026-12-10T02:00:00Z"},
            ),
            export_row(3, Status="failed", **{"Pod Type": "job-run", "Created At": "2026-11-20T10:00:00Z"}),
            export_row(4, **{"Pod Type": "spark-executor", "Parent Id": "w1"}),
        ],
        records=[
            record(5),  # a model, Dec 11
            record(7, id="w3", workload_type="job", status="failed", oom_killed=True, message="OOMKilled"),
        ],
    )
    yield f
    f.close()


def service(fake, store=None, clock=None):
    return WorkloadsService(CaiApi(fake.url, KEY, V1_KEY), store or WorkloadStore(), now=clock or Clock())


# ---- calculations ------------------------------------------------------------------------------
def test_timeline_monthly_for_all_time_and_daily_for_a_month():
    rows = stored(
        export_row(1, **{"Created At": "2026-11-30T10:00:00Z"}, CPU="2", Memory="4", Duration="3600"),
        export_row(2, **{"Created At": "2026-12-02T10:00:00Z"}, CPU="1", Memory="2", Duration="7200"),
        export_row(3, **{"Created At": "2026-12-02T11:00:00Z"}, CPU="1", Memory="1", Duration="3600"),
    )
    t = summarize(Filters(), rows, NOW)["timeline"]
    assert t["bucket"] == "month"  # even though the data spans only a few days
    assert t["points"] == [
        {"period": "2026-11", "count": 1, "cpu_hours": 2.0, "memory_gb_hours": 4.0},
        {"period": "2026-12", "count": 2, "cpu_hours": 3.0, "memory_gb_hours": 5.0},
    ]
    d = summarize(DECEMBER, rows[1:], NOW)["timeline"]
    assert d["bucket"] == "day" and len(d["points"]) == 31
    assert d["points"][1] == {"period": "2026-12-02", "count": 2, "cpu_hours": 3.0, "memory_gb_hours": 5.0}
    r = summarize(Filters(dt.date(2026, 11, 29), dt.date(2026, 12, 3)), rows, NOW)["timeline"]
    assert r["bucket"] == "day" and [p["period"] for p in r["points"]][0::4] == ["2026-11-29", "2026-12-03"]
    long = summarize(Filters(dt.date(2026, 6, 1), dt.date(2026, 12, 31)), rows, NOW)["timeline"]
    assert long["bucket"] == "month" and len(long["points"]) == 7  # over MAX_DAILY_BUCKETS days
    since = summarize(Filters(date_from=dt.date(2026, 12, 1)), rows, NOW)
    assert not since["all_time"] and since["timeline"]["bucket"] == "day" and since["total"] == 3


def test_running_workload_counts_until_now():
    rows = stored(export_row(1, Status="running", Duration="60", **{"Created At": "2026-12-17T10:00:00Z"}))
    assert summarize(Filters(), rows, NOW)["cpu_hours"] == 4.0  # 2 vCPU for 2 hours, not the export's 60 s


def test_hours_and_requests_per_application_project_and_user():
    rows = stored(
        export_row(1, **{"Pod Type": "application"}, Name="app", Project="Alpha", CPU="2", Memory="8", Duration="7200"),
        export_row(2, **{"Pod Type": "application"}, Name="app", Project="Beta", CPU="1", Memory="2", Duration="3600"),
        export_row(3, Project="Alpha", Creator="bo", CPU="4", Memory="16", Duration="0"),
    )
    s = summarize(Filters(), rows, NOW)
    h = s["hours_by"]
    assert h["application"]["cpu"] == [{"name": "app · Alpha", "count": 4.0}, {"name": "app · Beta", "count": 1.0}]
    assert h["project"]["cpu"] == [{"name": "Alpha", "count": 4.0}, {"name": "Beta", "count": 1.0}]  # zeros out
    assert h["project"]["memory"] == [{"name": "Alpha", "count": 16.0}, {"name": "Beta", "count": 2.0}]
    assert h["user"]["cpu"] == [{"name": "ana", "count": 5.0}]  # bo's workload ran 0 s
    assert h["type"]["memory"] == [{"name": "application", "count": 18.0}]
    assert s["requested_by_user"] == [
        {"name": "bo", "cpu": 4.0, "memory": 16.0, "workloads": 1},
        {"name": "ana", "cpu": 3.0, "memory": 10.0, "workloads": 2},
    ]
    assert s["users"] == 2 and s["total"] == 3


def test_gpu_hours_per_application_project_user_and_type():
    rows = stored(
        export_row(1, **{"Pod Type": "application"}, Name="llm", Project="Alpha", GPU="1", Duration="7200"),
        export_row(2, Project="Beta", Creator="bo", GPU="2", Duration="3600"),
        export_row(3, Project="Beta", Creator="bo", GPU="0", Duration="3600"),
    )
    s = summarize(Filters(), rows, NOW)
    gpu = {b: s["hours_by"][b]["gpu"] for b in ("application", "project", "user", "type")}
    assert s["gpu_hours"] == 4.0
    assert gpu["application"] == [{"name": "llm · Alpha", "count": 2.0}]
    assert gpu["project"] == [{"name": "Alpha", "count": 2.0}, {"name": "Beta", "count": 2.0}]
    assert gpu["user"] == [{"name": "ana", "count": 2.0}, {"name": "bo", "count": 2.0}]
    assert gpu["type"] == [{"name": "application", "count": 2.0}, {"name": "session", "count": 2.0}]
    assert summarize(Filters(), rows[2:], NOW)["hours_by"]["user"]["gpu"] == []  # no GPU time: nothing to chart


def test_projects_are_told_apart_by_owner():
    rows = stored(
        export_row(1, Owner="ana", Project="Alpha", Kernel="Python 3.12"),
        export_row(2, Owner="bo", Project="Alpha", Kernel="R 4.5"),
        export_row(3, Owner="bo", Project="Alpha", Kernel="Python 3.12"),
        export_row(4, Owner="cy", Project="Models", Kernel=""),
    )
    o = project_languages(rows)
    assert (o["projects"], o["with_runtime"]) == (3, 2)
    assert o["languages"] == [{"name": "Python 3.12", "count": 2}, {"name": "R 4.5", "count": 1}]


# ---- sync --------------------------------------------------------------------------------------
def test_first_request_waits_for_a_full_sync(fake):
    s = service(fake)
    summary = s.summary(Filters())
    # export: Dec and Nov have rows, then 12 empty months stop the walk back
    assert len(fake.calls(EXPORT)) == 14
    assert summary["total"] == 5 and summary["fetched_at"] == "2026-12-17T12:00:00Z"
    assert {x["name"]: x["count"] for x in summary["by_type"]} == {
        "session": 2,
        "spark executor": 1,
        "job": 1,
        "model": 1,
    }
    assert summary["oom_killed"] == 1  # w3, from the usage API's failed workloads
    assert s.projects_overview(Filters())["all_projects"] == 3
    n = len(fake.requests)
    s.summary(DECEMBER)
    s.page(Filters(), 1, 25)
    s.options()
    assert len(fake.requests) == n  # within SYNC_TTL: all answered from the store


def test_later_syncs_read_only_what_is_new_or_unfinished(fake):
    clock = Clock()
    s = service(fake, clock=clock)
    s.summary(Filters())
    fake.export_rows.append(export_row(8, **{"Created At": "2026-12-17T11:00:00Z"}))
    fake.export_rows[1]["Status"] = "stopped"  # w2 (Dec 14, running) has finished
    fake.requests.clear()
    clock.t = NOW + dt.timedelta(seconds=61)
    assert s.summary(Filters())["total"] == 5  # stale: answered at once, a sync starts behind it
    s._sync.result(5)  # type: ignore[union-attr]
    windows = [(q["start_min"][:10], q["start_max"][:10]) for q in fake.calls(EXPORT)]
    # since the newest stored workload (Dec 15) less a day, then w2's day (Dec 10), which was unfinished
    assert windows == [("2026-12-14", "2026-12-18"), ("2026-12-10", "2026-12-10")]
    after = s.summary(Filters())
    assert after["total"] == 6 and after["fetched_at"] == "2026-12-17T12:01:01Z"
    assert {x["name"]: x["count"] for x in after["by_status"]}.get("running") is None
    failed = fake.calls("/api/v2/usage")[-1]
    assert "time_range_search_filter" in failed  # failed workloads: only since the newest seen


def test_a_new_store_version_fetches_everything_again(fake, monkeypatch):
    store = WorkloadStore()
    service(fake, store).summary(Filters())
    fake.requests.clear()
    monkeypatch.setattr(report, "STORE_VERSION", "other")
    service(fake, store).summary(Filters())
    assert len(fake.calls(EXPORT)) == 14


def test_the_store_outlives_a_restart(fake, tmp_path):
    path = str(tmp_path / "store.sqlite3")
    service(fake, WorkloadStore(path)).summary(Filters())
    fake.requests.clear()
    assert service(fake, WorkloadStore(path)).summary(Filters())["total"] == 5
    assert not fake.requests  # synced less than SYNC_TTL ago


def test_a_failed_background_sync_keeps_the_data(fake):
    clock = Clock()
    s = service(fake, clock=clock)
    s.summary(Filters())
    fake.failing.add(EXPORT)
    clock.t = NOW + dt.timedelta(seconds=61)
    assert s.summary(Filters())["total"] == 5
    with pytest.raises(ApiError):
        s._sync.result(5)  # type: ignore[union-attr]
    assert s.summary(Filters())["fetched_at"] == "2026-12-17T12:00:00Z"
    n = len(fake.requests)
    s.summary(Filters())
    assert len(fake.requests) == n  # not retried at every request: only after SYNC_TTL


def test_a_failed_first_sync_answers_the_error(fake):
    fake.failing.add(EXPORT)
    with pytest.raises(ApiError) as e:
        service(fake).summary(Filters())
    assert e.value.status == 502


def test_refresh_skips_a_store_synced_under_30_s_ago(fake):
    clock = Clock()
    s = service(fake, clock=clock)
    s.summary(Filters())
    fake.requests.clear()
    assert s.refresh() == {"ok": True, "skipped": True, "synced_at": "2026-12-17T12:00:00Z"}
    assert not fake.requests  # no call to CAI
    clock.t = NOW + dt.timedelta(seconds=31)
    r = s.refresh()
    assert (r["skipped"], r["full"]) == (False, False) and fake.calls(EXPORT)
    # a failed refresh leaves synced_at as it was: the next try waits 30 s, not hammering CAI
    fake.failing.add(EXPORT)
    clock.t = NOW + dt.timedelta(seconds=62)
    with pytest.raises(ApiError) as e:
        s.refresh()
    assert e.value.status == 502
    with pytest.raises(ApiError) as e:
        s.refresh()
    assert e.value.status == 429
    fake.failing.clear()
    clock.t = NOW + dt.timedelta(seconds=93)
    assert s.refresh()["skipped"] is False


def test_fetch_all_rereads_everything_in_place(fake, tmp_path):
    path = str(tmp_path / "store.sqlite3")
    clock = Clock()
    s = service(fake, WorkloadStore(path), clock)
    s.summary(Filters())
    del fake.export_rows[0]  # w1 is gone from CAI
    next(r for r in fake.export_rows if r["Id"] == "w3")["Status"] = "succeeded"  # changed long after its day
    fake.requests.clear()
    # the first sync read everything: "Fetch all" waits 10 minutes from it
    with pytest.raises(ApiError) as e:
        s.refresh(fetch_all=True)
    assert e.value.status == 429 and "10 min" in str(e.value)
    clock.t = NOW + dt.timedelta(minutes=10)
    r = s.refresh(fetch_all=True)
    assert (r["full"], r["removed"], r["rows"]) == (True, 1, 3)
    assert len(fake.calls(EXPORT)) == 14  # every month again
    assert "time_range_search_filter" not in fake.calls("/api/v2/usage")[-1]  # every failed workload again
    rows = {x["id"]: x for x in s.page(Filters(), 1, 25)["rows"]}
    assert "w1" not in rows and rows["w3"]["status"] == "succeeded" and rows["w3"]["oom_killed"] is True
    assert "m5" in rows  # the models stay
    # at most once per 10 minutes, kept in the store: a restart doesn't reset it
    s2 = service(fake, WorkloadStore(path), clock)
    clock.t = NOW + dt.timedelta(minutes=15)
    with pytest.raises(ApiError) as e:
        s2.refresh(fetch_all=True)
    assert e.value.status == 429 and "5 min" in str(e.value)
    clock.t = NOW + dt.timedelta(minutes=20)
    assert s2.refresh(fetch_all=True)["full"] is True


def test_fetch_all_keeps_the_rows_when_the_export_suddenly_lists_few(fake):
    clock = Clock()
    s = service(fake, clock=clock)
    s.summary(Filters())
    fake.export_rows[:] = fake.export_rows[:1]  # 1 of 4: more likely a CAI glitch than 3 deletions
    clock.t = NOW + dt.timedelta(minutes=10)
    r = s.refresh(fetch_all=True)
    assert r["removed"] == 0 and s.summary(Filters())["total"] == 5


def test_months_and_days_are_cut_in_the_viewers_time_zone(fake):
    # 2026-11-30T20:00Z is Dec 1, 03:00 in Jakarta (UTC+7)
    fake.export_rows.append(export_row(9, **{"Created At": "2026-11-30T20:00:00Z"}))
    s = service(fake)
    jakarta = Filters(dt.date(2026, 12, 1), dt.date(2026, 12, 31), tz="Asia/Jakarta")
    utc = Filters(dt.date(2026, 12, 1), dt.date(2026, 12, 31))
    assert "w9" in {r["id"] for r in s.page(jakarta, 1, 25)["rows"]}
    assert "w9" not in {r["id"] for r in s.page(utc, 1, 25)["rows"]}
    points = {p["period"]: p["count"] for p in s.summary(jakarta)["timeline"]["points"]}
    assert points["2026-12-01"] == 1
    assert s.options("Pacific/Kiritimati")["months"][0] == "2026-12"  # UTC+14: already Dec 18 there


def test_allocated_and_options_and_page(fake):
    s = service(fake)
    a = s.allocated_now(Filters(dt.date(2026, 1, 1), dt.date(2026, 1, 31), status="stopped"))
    assert (a["running"], a["cpu"], a["users"]) == (1, 2.0, 1)  # month and status filters left out
    o = s.options()
    assert o["types"] == ["job", "model", "session", "spark executor"] and o["months"][-1] == "2026-11"
    p = s.page(Filters(), 1, 25)
    assert p["total"] == 5 and p["rows"][0]["id"] == "w1" and "url" not in str(p["rows"][0].keys())
    w3 = next(r for r in s.page(Filters(type="job"), 1, 25)["rows"])
    assert w3["oom_killed"] is True and w3["message"] == "OOMKilled"
    langs = s.projects_overview(DECEMBER)
    assert langs["projects"] == 2 and langs["languages"] == [
        {"name": "Python 3.12", "count": 1},
        {"name": "R 4.5", "count": 1},
    ]
