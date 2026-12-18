"""The page's filters from the query string, and the zero-filled timeline the charts use."""

from __future__ import annotations

import datetime as dt
import functools
import zoneinfo
from dataclasses import dataclass
from typing import Any

PAGE_SIZES = (25, 50, 100, 200)
MAX_DAILY_BUCKETS = 92  # longer ranges are charted per month
ALL_TYPES = "all"  # "every workload type", the same as no type


class FilterError(ValueError):
    """A query-string filter is invalid (answered with 400)."""


@dataclass(frozen=True)
class Filters:
    """A date range (from, to, either end open) or a month, else all time. Days are the viewer's
    (tz, an IANA zone the browser sends; the store keeps UTC). Text filters match as the
    CAI usage API does: substrings ignoring case, except the username, which is exact."""

    date_from: dt.date | None = None  # None: from the start
    date_to: dt.date | None = None  # inclusive; None: up to now
    type: str | None = None  # None: every type
    status: str | None = None
    user: str | None = None  # creator username, exact and case-sensitive
    project: str | None = None
    name: str | None = None  # workload or project name
    tz: str = "UTC"  # the viewer's time zone


@functools.lru_cache(maxsize=64)
def zone(name: str) -> zoneinfo.ZoneInfo:
    """An IANA time zone; FilterError for anything else (a path included)."""
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise FilterError("tz must be an IANA time zone, such as Asia/Jakarta") from None


def parse_tz(qs: dict[str, list[str]]) -> str:
    tz = one(qs, "tz") or "UTC"
    zone(tz)
    return tz


def local_midnight(day: dt.date, tz: str) -> dt.datetime:
    """The start of day in tz, as an aware time."""
    return dt.datetime.combine(day, dt.time(), zone(tz))


def one(qs: dict[str, list[str]], key: str) -> str | None:
    """The first value of key in a parsed query string, stripped; None when missing or blank."""
    v = (qs.get(key) or [""])[0].strip()
    return v or None


def parse_month(value: str | None) -> tuple[dt.date | None, dt.date | None]:
    """month=YYYY-MM -> (first day, last day); no month -> all time (None, None)."""
    if not value:
        return None, None
    try:
        first = dt.date.fromisoformat(f"{value}-01")
    except ValueError:
        raise FilterError("month must be YYYY-MM") from None
    return first, next_month(first) - dt.timedelta(days=1)


def parse_day(value: str | None, key: str) -> dt.date | None:
    """from=/to=YYYY-MM-DD, a day in the viewer's time zone; None when missing."""
    if not value:
        return None
    try:
        if len(value) == 10:  # strptime alone would take 2026-1-1
            return dt.datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        pass
    raise FilterError(f"{key} must be YYYY-MM-DD")


def parse_range(qs: dict[str, list[str]]) -> tuple[dt.date | None, dt.date | None]:
    """from/to (either may be left out), or month=YYYY-MM, or all time."""
    date_from, date_to = parse_day(one(qs, "from"), "from"), parse_day(one(qs, "to"), "to")
    if one(qs, "month"):
        if date_from or date_to:
            raise FilterError("give either month or from/to, not both")
        return parse_month(one(qs, "month"))
    if date_from and date_to and date_from > date_to:
        raise FilterError("from must not be after to")
    return date_from, date_to


def next_month(d: dt.date) -> dt.date:
    """The first day of the month after d's."""
    return dt.date(d.year + 1, 1, 1) if d.month == 12 else dt.date(d.year, d.month + 1, 1)


def month_list(oldest: dt.date | None, today: dt.date) -> list[str]:
    """YYYY-MM from today's month back to the oldest workload's month, newest first."""
    if oldest is None or oldest > today:
        return [f"{today.year:04d}-{today.month:02d}"]
    out, (y, m) = [], (today.year, today.month)
    while (y, m) >= (oldest.year, oldest.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def parse_filters(qs: dict[str, list[str]]) -> Filters:
    """The page's filters: a date range or month (or all time), type (default every type) and the rest."""
    date_from, date_to = parse_range(qs)
    wtype = one(qs, "type")
    return Filters(
        date_from=date_from,
        date_to=date_to,
        type=None if not wtype or wtype.lower() == ALL_TYPES else wtype,
        status=one(qs, "status"),
        user=one(qs, "user"),
        project=one(qs, "project"),
        name=one(qs, "name"),
        tz=parse_tz(qs),
    )


def parse_paging(qs: dict[str, list[str]]) -> tuple[int, int]:
    """(page, size): page counts from 1."""
    try:
        size = int(one(qs, "size") or 50)
        page = int(one(qs, "page") or 1)
    except ValueError:
        raise FilterError("page and size must be numbers") from None
    if size not in PAGE_SIZES:
        raise FilterError(f"size must be one of {', '.join(map(str, PAGE_SIZES))}")
    if page < 1:
        raise FilterError("page must be 1 or more")
    return page, size


def timeline(
    date_from: dt.date | None, date_to: dt.date | None, counts: dict[dt.date, Any], bucket: str | None = None
) -> dict[str, Any]:
    """Zero-filled totals over the range, per day, or per month when the range is longer
    than MAX_DAILY_BUCKETS days or bucket="month". An unbounded end of the range is taken from
    the data. Values may be counts or other sums (hours)."""
    start = date_from or min(counts, default=None)
    end = date_to or max(counts, default=None)
    if start is None or end is None:
        return {"from": None, "to": None, "bucket": "day", "points": []}
    if bucket != "month" and (end - start).days + 1 <= MAX_DAILY_BUCKETS:
        points = [
            {"period": (start + dt.timedelta(days=i)).isoformat(), "count": counts.get(start + dt.timedelta(days=i), 0)}
            for i in range((end - start).days + 1)
        ]
        bucket = "day"
    else:
        months: dict[str, Any] = {}
        y, m = start.year, start.month
        while (y, m) <= (end.year, end.month):
            months[f"{y:04d}-{m:02d}"] = 0
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        for d, c in counts.items():
            key = f"{d.year:04d}-{d.month:02d}"
            if key in months:
                months[key] += c
        points = [{"period": k, "count": v} for k, v in months.items()]
        bucket = "month"
    return {"from": start.isoformat(), "to": end.isoformat(), "bucket": bucket, "points": points}
