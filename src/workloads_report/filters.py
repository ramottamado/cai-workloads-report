"""Query-string helpers and the zero-filled timeline the charts use."""

from __future__ import annotations

import datetime as dt
from typing import Any

PAGE_SIZES = (25, 50, 100, 200)
MAX_DAILY_BUCKETS = 92  # longer ranges are charted per month


class FilterError(ValueError):
    """A query-string filter is invalid (answered with 400)."""


def one(qs: dict[str, list[str]], key: str) -> str | None:
    """The first value of key in a parsed query string, stripped; None when missing or blank."""
    v = (qs.get(key) or [""])[0].strip()
    return v or None


def timeline(date_from: dt.date | None, date_to: dt.date | None, counts: dict[dt.date, Any],
             bucket: str | None = None) -> dict[str, Any]:
    """Zero-filled totals over the range, per day, or per month when the range is longer
    than MAX_DAILY_BUCKETS days or bucket="month". An unbounded end of the range is taken from
    the data. Values may be counts or other sums (hours)."""
    start = date_from or min(counts, default=None)
    end = date_to or max(counts, default=None)
    if start is None or end is None:
        return {"from": None, "to": None, "bucket": "day", "points": []}
    if bucket != "month" and (end - start).days + 1 <= MAX_DAILY_BUCKETS:
        points = [{"period": (start + dt.timedelta(days=i)).isoformat(),
                   "count": counts.get(start + dt.timedelta(days=i), 0)}
                  for i in range((end - start).days + 1)]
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
