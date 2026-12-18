import datetime as dt
import os
import stat

from mock_usage import export_row, record

from workloads_report.filters import Filters
from workloads_report.store import WorkloadStore, from_export, from_usage


def rows(store: WorkloadStore, f: Filters = Filters(), **kw) -> list[str]:
    return [r["id"] for r in store.rows(f, **kw)]


def test_export_rows_become_store_rows():
    r = from_export(export_row(1, **{"Error Message": "exit 1", "Created At": "2026-12-16T05:12:33.123Z"}))
    assert r is not None
    assert (r["id"], r["created_at"], r["type"], r["kernel"], r["cpu"], r["duration"]) == (
        "w1",
        "2026-12-16T05:12:33Z",
        "session",
        "Python 3.12",
        2.0,
        3600.0,
    )
    assert (r["owner"], r["project"], r["creator"], r["message"], r["source"]) == (
        "ana",
        "Alpha",
        "ana",
        "exit 1",
        "export",
    )
    types = {
        "job-run": "job",
        "spark-executor": "spark executor",
        "worker": "worker",
        "application": "application",
    }
    for pod, shown in types.items():
        assert from_export(export_row(2, **{"Pod Type": pod}))["type"] == shown  # type: ignore[index]
    # an empty Pod Type: a job run that failed to start when it has a Job Id, else a session
    assert from_export(export_row(3, **{"Pod Type": "", "Job Id": "j1"}))["type"] == "job"  # type: ignore[index]
    assert from_export(export_row(4, **{"Pod Type": ""}))["type"] == "session"  # type: ignore[index]
    assert from_export(export_row(5, Id="")) is None
    assert from_export(export_row(6, **{"Created At": ""})) is None


def test_usage_records_become_store_rows():
    m = from_usage(record(1))
    assert m is not None
    assert (m["id"], m["type"], m["owner"], m["project"], m["creator"], m["kernel"], m["source"]) == (
        "m1",
        "model",
        "bo",
        "Beta",
        "bo",
        "",
        "usage",
    )
    assert from_usage(record(2, project_info={}))["owner"] == ""  # type: ignore[index]
    assert from_usage(record(3, created_at=None)) is None


def test_filters_match_as_the_usage_api_does():
    s = WorkloadStore()
    s.upsert(
        [
            from_export(export_row(1, Name="Train BIG", Project="Alpha", Creator="ana")),
            from_export(export_row(2, Project="beta-x", Creator="Ana", Status="Failed", **{"Pod Type": "job-run"})),
            from_export(export_row(3, Project="Gamma", **{"Created At": "2026-11-30T23:59:59Z"})),
        ]  # type: ignore[list-item]
    )
    assert rows(s) == ["w1", "w2", "w3"]  # newest first
    assert rows(s, Filters(dt.date(2026, 12, 1), dt.date(2026, 12, 31))) == ["w1", "w2"]
    assert rows(s, Filters(dt.date(2026, 11, 1), dt.date(2026, 11, 30))) == ["w3"]
    assert rows(s, Filters(date_from=dt.date(2026, 12, 1))) == ["w1", "w2"]  # open ends
    assert rows(s, Filters(date_to=dt.date(2026, 11, 30))) == ["w3"]  # to is inclusive
    assert rows(s, Filters(status="fail")) == ["w2"]  # substring, ignoring case
    assert rows(s, Filters(type="JOB")) == ["w2"]
    assert rows(s, Filters(user="ana")) == ["w1", "w3"]  # exact and case-sensitive
    assert rows(s, Filters(project="BETA")) == ["w2"]
    assert rows(s, Filters(name="big")) == ["w1"]  # the workload's name...
    assert rows(s, Filters(name="gam")) == ["w3"]  # ...or its project's
    assert rows(s, Filters(dt.date(2026, 11, 1), dt.date(2026, 11, 30), status="x"), month=False, status=False) == [
        "w1",
        "w2",
        "w3",
    ]


def test_oom_marks_survive_a_row_read_again():
    s = WorkloadStore()
    s.upsert([from_export(export_row(1, Status="failed"))])  # type: ignore[list-item]
    s.add_oom([("w1", "Out of memory"), ("w9", "")])  # w9 not stored (yet): no harm
    s.upsert([from_export(export_row(1, Status="failed"))])  # type: ignore[list-item]
    (r,) = s.rows(Filters())
    assert r["oom"] == 1 and r["detail"] == "Out of memory"
    s.upsert([from_export(export_row(1, Status="failed", **{"Error Message": "exit 137"}))])  # type: ignore[list-item]
    assert s.rows(Filters())[0]["detail"] == "exit 137"  # the export's own message comes first


def test_page_newest_first():
    s = WorkloadStore()
    s.upsert([from_export(export_row(i)) for i in range(5)])  # type: ignore[misc]
    total, page = s.page(Filters(), 2, 2)
    assert total == 5 and [r["id"] for r in page] == ["w2", "w3"]


def test_replace_source_and_unfinished_days():
    s = WorkloadStore()
    s.upsert([from_export(export_row(1, Status="running")), from_export(export_row(2, Status="stopped"))])  # type: ignore[list-item]
    s.upsert([from_export(export_row(4, Status="Pending"))])  # type: ignore[list-item]
    s.replace_source("usage", [from_usage(record(1)), from_usage(record(2))])  # type: ignore[list-item]
    s.replace_source("usage", [from_usage(record(1))])  # type: ignore[list-item]
    assert sorted(rows(s, Filters(type="model"))) == ["m1"]
    # w1 (Dec 15, running) and w4 (Dec 12, pending) may change; w2 is done
    assert s.unfinished_days("export", dt.datetime(2026, 12, 16, tzinfo=dt.UTC)) == [
        dt.date(2026, 12, 12),
        dt.date(2026, 12, 15),
    ]
    assert s.unfinished_days("export", dt.datetime(2026, 12, 13, tzinfo=dt.UTC)) == [dt.date(2026, 12, 12)]
    assert s.newest("export") == dt.datetime(2026, 12, 15, 1, tzinfo=dt.UTC)
    assert s.distinct("type") == ["model", "session"]


def test_meta_reset_and_file_permissions(tmp_path):
    path = str(tmp_path / "c" / "store.sqlite3")
    s = WorkloadStore(path)
    s.upsert([from_export(export_row(1))])  # type: ignore[list-item]
    s.set_meta(synced_at="2026-12-17T00:00:00Z")
    s.close()
    again = WorkloadStore(path)  # as after a restart
    assert again.count() == 1 and again.meta("synced_at") == "2026-12-17T00:00:00Z"
    again.reset("v2")
    assert again.count() == 0 and again.meta("synced_at") is None and again.meta("version") == "v2"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(tmp_path / "c").st_mode) == 0o700
