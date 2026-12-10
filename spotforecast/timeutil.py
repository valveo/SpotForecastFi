"""Finnish delivery days, publication times and hourly aggregation."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

HELSINKI = ZoneInfo("Europe/Helsinki")
UTC = ZoneInfo("UTC")

# Nord Pool publishes next-day prices around 13:55 Finnish time. Treat a
# day's prices as known only from 14:30, a conservative margin for backtests.
PUBLICATION_TIME = time(14, 30)


def day_start(day: date) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(day, time(0), tzinfo=HELSINKI)).tz_convert(UTC)


def day_hours(day: date) -> pd.DatetimeIndex:
    """UTC hour starts of one Finnish day: 23, 24 or 25 hours."""
    return pd.date_range(day_start(day), day_start(day + timedelta(days=1)), freq="h", inclusive="left")


def helsinki_day(ts: pd.Timestamp) -> date:
    return ts.tz_convert(HELSINKI).date()


def prices_known_at(delivery_day: date) -> pd.Timestamp:
    """Conservative time at which the day-ahead prices of delivery_day are public."""
    return pd.Timestamp(
        datetime.combine(delivery_day - timedelta(days=1), PUBLICATION_TIME, tzinfo=HELSINKI)
    ).tz_convert(UTC)


def last_known_day(decision_time: pd.Timestamp) -> date:
    """Latest delivery day whose prices are public at decision_time."""
    local = decision_time.tz_convert(HELSINKI)
    today = local.date()
    return today + timedelta(days=1) if decision_time >= prices_known_at(today + timedelta(days=1)) else today


def to_hourly(frame: pd.DataFrame, value: str = "price") -> pd.Series:
    """Time-weighted hourly means of rows with valid_from, valid_to and a value.

    15-minute prices become their hourly mean; hourly prices stay as they are.
    An hour is returned only if it is fully covered.
    """
    if frame.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz=UTC))
    vf = pd.to_datetime(frame["valid_from"], utc=True)
    vt = pd.to_datetime(frame["valid_to"], utc=True)
    secs = (vt - vf).dt.total_seconds()
    hour = vf.dt.floor("h")
    if ((vt - hour) > pd.Timedelta(hours=1)).any():
        raise ValueError("rows longer than one hour or crossing an hour boundary are not supported")
    df = pd.DataFrame({"hour": hour, "w": secs, "wv": secs * frame[value].astype(float)})
    grouped = df.groupby("hour").sum()
    full = grouped[grouped["w"] >= 3600 - 1e-6]
    out = full["wv"] / full["w"]
    out.index = pd.DatetimeIndex(out.index).tz_convert(UTC)
    out.index.name = None
    return out.sort_index()
