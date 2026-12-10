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


def known_cutoff(decision_time: pd.Timestamp) -> pd.Timestamp:
    """First UTC instant whose price is not yet public at decision_time.

    The start of the next local calendar day, not local midnight + 24 h: the
    days around DST changes have 23 or 25 hours.
    """
    return day_start(last_known_day(decision_time) + timedelta(days=1))


def same_local_time_weeks_before(ts: pd.Timestamp, weeks: int) -> pd.Timestamp | None:
    """The UTC hour with the same Finnish weekday and wall-clock hour `weeks` weeks earlier.

    None if that wall-clock hour did not exist (spring DST change). If it
    occurred twice (autumn), the one with the same UTC offset as ts is used when
    possible, otherwise the first (summer time) one.
    """
    local = ts.tz_convert(HELSINKI)
    wall = local.tz_localize(None) - pd.Timedelta(days=7 * weeks)
    is_dst = bool(local.dst())
    lagged = wall.tz_localize(HELSINKI, ambiguous=is_dst, nonexistent="NaT")
    return None if pd.isna(lagged) else lagged.tz_convert(UTC)


def _tiles_hour(vf: pd.Series, vt: pd.Series, hour: pd.Timestamp) -> bool:
    """True if the intervals cover [hour, hour + 1 h) exactly: no gap, no overlap."""
    order = vf.argsort(kind="stable")
    vf, vt = vf.iloc[order].reset_index(drop=True), vt.iloc[order].reset_index(drop=True)
    return (
        vf.iloc[0] == hour
        and vt.iloc[-1] == hour + pd.Timedelta(hours=1)
        and bool((vf.iloc[1:].to_numpy() == vt.iloc[:-1].to_numpy()).all())
    )


def canonical_intervals(frame: pd.DataFrame) -> pd.DataFrame:
    """Rows of the hours that are covered exactly once, at one consistent set of intervals.

    Each hour must be tiled by its rows without gaps or overlaps. If an hour has
    rows at two resolutions (e.g. one hourly price and four quarter-hour prices
    for the same hour) and one resolution alone tiles it, the finest such
    resolution is kept. Otherwise the hour is ambiguous or incomplete and all its
    rows are dropped, so means and costs are never computed from double-counted
    or partial data. Rows must not cross an hour boundary.
    """
    vf = pd.to_datetime(frame["valid_from"], utc=True)
    vt = pd.to_datetime(frame["valid_to"], utc=True)
    if frame.empty:
        return frame.assign(valid_from=vf, valid_to=vt)
    hour = vf.dt.floor("h")
    if ((vt - hour) > pd.Timedelta(hours=1)).any() or (vt <= vf).any():
        raise ValueError("rows longer than one hour or crossing an hour boundary are not supported")
    df = frame.assign(valid_from=vf, valid_to=vt, _hour=hour, _len=vt - vf).sort_values(
        ["_hour", "valid_from"]
    )
    # Fast path: within each hour, starts follow the previous end and the hour is fully covered.
    prev_end = df.groupby("_hour")["valid_to"].shift()
    contiguous = (prev_end.isna() & (df["valid_from"] == df["_hour"])) | (df["valid_from"] == prev_end)
    g = df.assign(_ok=contiguous).groupby("_hour")
    good = g["_ok"].all() & (g["valid_to"].max() == g["_hour"].first() + pd.Timedelta(hours=1))
    keep = [df[df["_hour"].isin(good[good].index)]]
    for h in good[~good].index:
        rows = df[df["_hour"] == h]
        for length in sorted(rows["_len"].unique()):
            candidate = rows[rows["_len"] == length]
            if _tiles_hour(candidate["valid_from"], candidate["valid_to"], h):
                keep.append(candidate)
                break
    return pd.concat(keep).drop(columns=["_hour", "_len"]).sort_values("valid_from")


def to_hourly(frame: pd.DataFrame, value: str = "price") -> pd.Series:
    """Time-weighted hourly means of rows with valid_from, valid_to and a value.

    15-minute prices become their hourly mean; hourly prices stay as they are.
    An hour is returned only if it is covered exactly (see canonical_intervals).
    """
    frame = canonical_intervals(frame)
    if frame.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz=UTC))
    vf, vt = frame["valid_from"], frame["valid_to"]
    secs = (vt - vf).dt.total_seconds()
    df = pd.DataFrame({"hour": vf.dt.floor("h"), "w": secs, "wv": secs * frame[value].astype(float)})
    grouped = df.groupby("hour").sum()
    out = grouped["wv"] / grouped["w"]
    out.index = pd.DatetimeIndex(out.index).tz_convert(UTC)
    out.index.name = None
    return out.sort_index()
