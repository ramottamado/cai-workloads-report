import base64
import datetime as dt
import json

import pytest
from mock_usage import KEY, V1_KEY, FakeCai, export_row, record

from workloads_report.cai import ApiError, CaiApi, iso, parse_time, with_token
from workloads_report.filters import FilterError, Filters, month_list, parse_filters, parse_month, parse_paging

TODAY = dt.date(2026, 12, 16)


@pytest.fixture
def fake():
    f = FakeCai()
    yield f
    f.close()


def test_parse_filters_defaults_to_all_types_all_time():
    assert parse_filters({}) == Filters()
    assert parse_filters({"type": ["all"]}) == Filters()
    g = parse_filters({"type": ["job"], "status": ["failed"], "user": ["bo"], "project": ["Be"], "name": ["x"]})
    assert (g.type, g.status, g.user, g.project, g.name) == ("job", "failed", "bo", "Be", "x")


def test_month_filter():
    assert parse_filters({"month": ["2026-11"]}) == Filters(dt.date(2026, 11, 1), dt.date(2026, 11, 30))
    assert parse_month("2026-12") == (dt.date(2026, 12, 1), dt.date(2026, 12, 31))
    assert parse_month("2024-02") == (dt.date(2024, 2, 1), dt.date(2024, 2, 29))
    for bad in ("2026-13", "11/2026", "2026"):
        with pytest.raises(FilterError):
            parse_month(bad)
    assert month_list(dt.date(2026, 9, 7), TODAY) == ["2026-12", "2026-11", "2026-10", "2026-09"]
    assert month_list(dt.date(2025, 12, 31), dt.date(2026, 1, 5)) == ["2026-01", "2025-12"]
    assert month_list(None, TODAY) == ["2026-12"]


def test_date_range_filter():
    d = dt.date
    assert parse_filters({"from": ["2026-12-01"], "to": ["2026-12-10"]}) == Filters(d(2026, 12, 1), d(2026, 12, 10))
    assert parse_filters({"from": ["2026-12-01"]}) == Filters(date_from=d(2026, 12, 1))  # either end may be open
    assert parse_filters({"to": ["2026-12-10"]}) == Filters(date_to=d(2026, 12, 10))
    assert parse_filters({"from": ["2026-12-05"], "to": ["2026-12-05"]}).date_to == d(2026, 12, 5)  # one day
    for bad in (
        {"from": ["2026-12-1"]},
        {"to": ["12/01/2026"]},
        {"from": ["2026-02-30"]},
        {"from": ["2026-12-10"], "to": ["2026-12-01"]},  # backwards
        {"month": ["2026-12"], "from": ["2026-12-01"]},  # both
    ):
        with pytest.raises(FilterError):
            parse_filters(bad)


def test_paging():
    assert parse_paging({}) == (1, 50)
    assert parse_paging({"page": ["3"], "size": ["100"]}) == (3, 100)
    for bad in ({"size": ["7"]}, {"page": ["0"]}, {"page": ["x"]}):
        with pytest.raises(FilterError):
            parse_paging(bad)


def test_times():
    assert iso(parse_time("2026-12-16T05:12:33.123Z")) == "2026-12-16T05:12:33Z"  # type: ignore[arg-type]
    assert iso(parse_time("2026-12-16T12:00:00+07:00")) == "2026-12-16T05:00:00Z"  # type: ignore[arg-type]
    assert parse_time("2026-12-16T05:00:00") == dt.datetime(2026, 12, 16, 5, tzinfo=dt.UTC)  # no zone: UTC
    assert parse_time("") is None and parse_time("nope") is None and parse_time(None) is None


def test_export_sends_the_v1_key_and_reads_the_csv(fake):
    fake.export_rows = [export_row(1), export_row(2), export_row(3, **{"Created At": "2026-11-30T23:59:59.000Z"})]
    api = CaiApi(fake.url, KEY, V1_KEY)
    rows = api.export(dt.datetime(2026, 12, 1, tzinfo=dt.UTC), dt.datetime(2026, 12, 31, 23, 59, 59, tzinfo=dt.UTC))
    assert [r["Id"] for r in rows] == ["w1", "w2"] and rows[0]["Kernel"] == "Python 3.12"
    q = fake.calls("/api/v1/site/dashboards/export")[0]
    assert (q["start_min"], q["start_max"]) == ("2026-12-01T00:00:00+00:00", "2026-12-31T23:59:59+00:00")
    assert (q["order_by"], q["order_sort"], q["apiv2"]) == ("created_at", "desc", "false")
    with pytest.raises(ApiError) as e:
        CaiApi(fake.url, KEY, "wrong").export(dt.datetime(2026, 1, 1, tzinfo=dt.UTC), dt.datetime.now(dt.UTC))
    assert e.value.status == 502 and "401" in str(e.value)


def test_usage_reads_every_page_and_the_time_range(fake):
    fake.records = [record(i) for i in range(5)] + [record(9, workload_type="session")]
    api = CaiApi(fake.url, KEY, V1_KEY)
    import workloads_report.cai as cai

    cai.USAGE_PAGE_SIZE, old = 2, cai.USAGE_PAGE_SIZE
    try:
        assert len(api.usage({"workload_type": "model"})) == 5
        assert len(fake.calls("/api/v2/usage")) == 3  # pages of 2
        since = api.usage({"workload_type": "model"}, since=dt.datetime(2026, 12, 14, tzinfo=dt.UTC))
    finally:
        cai.USAGE_PAGE_SIZE = old
    assert {r["id"] for r in since} == {"m0", "m1", "m2"}  # created on the 14th to the 16th
    sent = json.loads(fake.calls("/api/v2/usage")[-1]["time_range_search_filter"])["created_time"]
    assert sent["min"] == "2026-12-14 00:00:00"


def test_count_projects_reads_every_page(fake):
    fake.projects = [{"id": f"p{i}"} for i in range(5)]
    assert CaiApi(fake.url, KEY, V1_KEY).count_projects() == 5


def test_missing_keys_and_errors(fake):
    for api, name in ((CaiApi(fake.url, "", V1_KEY), "CAI_API_KEY"), (CaiApi(fake.url, KEY, ""), "CAI_API_V1_KEY")):
        assert not api.configured
        with pytest.raises(ApiError) as e:
            api.count_projects()
        assert e.value.status == 503 and name in str(e.value)
    fake.failing.add("/api/v2/projects")
    with pytest.raises(ApiError) as e:
        CaiApi(fake.url, KEY, V1_KEY).count_projects()
    assert e.value.status == 502 and "boom" in str(e.value)
    with pytest.raises(ApiError) as e:
        CaiApi("http://127.0.0.1:9", KEY, V1_KEY).count_projects()
    assert e.value.status == 502 and "cannot reach" in str(e.value)


def test_with_token_repeats_the_filters_the_server_used():
    state = {"pageSize": 1, "offset": 1, "searchFilter": {"workload_type": "session", "creator": "ana"}, "sort": []}
    token = base64.b64encode(json.dumps(state).encode()).decode().rstrip("=")
    params = {"sort": "-created_at", "search_filter": json.dumps({"workload_type": "session"}), "page_size": 1}
    out = with_token(params, token)
    assert out["page_token"] == token and out["sort"] == "-created_at"
    assert json.loads(out["search_filter"]) == {"workload_type": "session", "creator": "ana"}
    assert with_token(params, "opaque!") == {**params, "page_token": "opaque!"}  # unreadable: sent as is
    assert with_token(params, "10") == {**params, "page_token": "10"}
