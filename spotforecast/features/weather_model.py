"""Features for the WeatherModel (PLAN.md 8), built point in time.

Every feature for a target hour uses only data available at the decision time:
the newest weather run published by then, prices public by then and outage
messages created by then. The same function builds training rows and live
forecasts, so training and production cannot drift apart.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import holidays
import numpy as np
import pandas as pd

from spotforecast.models.baselines import known_prices, weeks_back
from spotforecast.timeutil import HELSINKI, day_hours, last_known_day

FEATURE_SCHEMA = "weather-v1"
NEIGHBOURS = ("SE1", "SE3", "EE")
QUARTER_HOUR_MARKET = pd.Timestamp("2025-10-01T00:00", tz=HELSINKI).tz_convert("UTC")
_FI_HOLIDAYS = holidays.Finland(years=range(2015, 2040))
# is_holiday also marks the Christmas season, 21 December to 6 January: prices stay low
# between the public holidays too. Models trained before this have no holiday_calendar
# in their manifest and get the official holidays only (official_holidays), the input
# they were trained on.
HOLIDAY_CALENDAR = "fi-christmas-season-1"
# Each target hour takes its weather from the newest available run that covers it,
# looking back this many runs (06/18 UTC runs are shorter than 00/12 UTC ones, and
# the far end of the horizon may only be in an older, longer run).
RUNS_BACK = 3

# unavailable MW per hour for (decision_time, hours)
OutageLookup = Callable[[pd.Timestamp, pd.DatetimeIndex], pd.Series]


@dataclass
class FeatureData:
    """All inputs, loaded once. Prices are hourly Series by area (EUR/MWh)."""

    prices: dict[str, pd.Series]
    # columns: issued_at, available_at, location, variable, valid_from, value. Consumed
    # by __post_init__ into one wide table per run and then emptied to free memory.
    weather: pd.DataFrame
    locations: tuple[str, ...]
    outages: OutageLookup | None = None
    _runs: pd.DataFrame = field(init=False, repr=False)
    _by_run: dict = field(init=False, repr=False)

    def __post_init__(self) -> None:
        w = self.weather
        if w.empty:
            self._runs = pd.DataFrame(columns=["issued_at", "available_at"])
            self._by_run = {}
            return
        runs = w.groupby("issued_at", as_index=False)["available_at"].min().sort_values("available_at")
        self._runs = runs.reset_index(drop=True)
        # Plain string labels per run (the loader may hand location/variable over as
        # categoricals to save memory; the feature code looks columns up by name).
        # A run fetched while still being published gets its far hours from later fetches,
        # so its tables are kept per availability time.
        self._by_run = {}
        for (run, available_at), g in w.groupby(["issued_at", "available_at"], observed=True):
            table = g.astype({"variable": str, "location": str}).pivot_table(
                index="valid_from", columns=["variable", "location"], values="value", aggfunc="last"
            )
            self._by_run.setdefault(run, []).append((available_at, table))
        # The per-run tables hold everything the features need; drop the long table.
        self.weather = w.iloc[0:0]

    @property
    def has_weather(self) -> bool:
        return bool(self._by_run)

    def weather_runs(self, decision: pd.Timestamp, limit: int = RUNS_BACK) -> list[pd.Timestamp]:
        """Runs available at the decision time, newest initialisation first."""
        if self._runs.empty:
            return []
        pos = self._runs["available_at"].searchsorted(decision, side="right")
        available = self._runs.iloc[:pos]["issued_at"]
        return sorted(available.unique(), reverse=True)[:limit]

    def run_table(self, run: pd.Timestamp, decision: pd.Timestamp) -> pd.DataFrame:
        """The part of a run that had been published by the decision time."""
        first, *later = (table for available_at, table in self._by_run[run] if available_at <= decision)
        for table in later:
            first = first.combine_first(table)
        return first

    def weather_run(self, decision: pd.Timestamp) -> pd.Timestamp | None:
        runs = self.weather_runs(decision, limit=1)
        return runs[0] if runs else None


def christmas_season(day) -> bool:
    """21 December to 6 January."""
    return (day.month == 12 and day.day >= 21) or (day.month == 1 and day.day <= 6)


def is_holiday(hours: pd.DatetimeIndex) -> np.ndarray:
    """1 on Finnish public holidays and in the Christmas season (Helsinki dates)."""
    return np.array([int(d in _FI_HOLIDAYS or christmas_season(d)) for d in hours.tz_convert(HELSINKI).date])


def official_holidays(hours: pd.DatetimeIndex) -> np.ndarray:
    """1 on Finnish public holidays only: is_holiday before HOLIDAY_CALENDAR."""
    return np.array([int(d in _FI_HOLIDAYS) for d in hours.tz_convert(HELSINKI).date])


def feature_names(locations: tuple[str, ...]) -> list[str]:
    return [
        "hour_local",
        "weekday",
        "month",
        "is_holiday",
        "day_offset",
        "hours_ahead",
        "quarter_hour_market",
        "weather_run_age_h",
        "temp_mean",
        "temp_min",
        "wind100_mean",
        "wind100_cubed_mean",
        "radiation_mean",
        "cloud_mean",
        *[f"wind100_{loc}" for loc in locations],
        "fi_same_hour_last_week",
        "fi_median_4w",
        "fi_last_day_mean",
        "fi_last_day_min",
        "fi_last_day_max",
        "fi_last_day_same_hour",
        *[f"{a.lower()}_last_day_mean" for a in NEIGHBOURS],
        "nuclear_unavailable_mw",
    ]


def _weather_block(data: FeatureData, decision: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.DataFrame:
    cols = {}
    nan = pd.Series(np.nan, index=hours)
    table: pd.DataFrame | None = None
    age = pd.Series(np.nan, index=hours)
    for run in data.weather_runs(decision):
        part = data.run_table(run, decision).reindex(hours)
        if "temperature_2m" in part.columns.get_level_values(0):
            covered = part["temperature_2m"].notna().any(axis=1) & age.isna()
            age[covered] = (decision - run).total_seconds() / 3600
        table = part if table is None else table.combine_first(part)

    def var(name: str) -> pd.DataFrame:
        if table is None or name not in table.columns.get_level_values(0):
            return pd.DataFrame(index=hours)
        return table[name].reindex(hours)

    temp, wind, rad, cloud = (
        var("temperature_2m"),
        var("wind_speed_100m"),
        var("shortwave_radiation"),
        var("cloud_cover"),
    )
    cols["weather_run_age_h"] = age
    cols["temp_mean"] = temp.mean(axis=1) if not temp.empty else nan
    cols["temp_min"] = temp.min(axis=1) if not temp.empty else nan
    cols["wind100_mean"] = wind.mean(axis=1) if not wind.empty else nan
    # Turbine output grows roughly with v^3 up to rated speed (~12 m/s).
    cols["wind100_cubed_mean"] = (wind.clip(upper=12) ** 3 / 12**3).mean(axis=1) if not wind.empty else nan
    cols["radiation_mean"] = rad.mean(axis=1) if not rad.empty else nan
    cols["cloud_mean"] = cloud.mean(axis=1) if not cloud.empty else nan
    for loc in data.locations:
        cols[f"wind100_{loc}"] = wind[loc] if loc in wind.columns else nan
    return pd.DataFrame(cols, index=hours)


def _price_block(data: FeatureData, decision: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.DataFrame:
    fi = known_prices(data.prices.get("FI", pd.Series(dtype=float)), decision)
    last_day = day_hours(last_known_day(decision))
    last = fi.reindex(last_day)
    cols: dict[str, object] = {}
    lw, med = [], []
    for t in hours:
        v = weeks_back(fi, t, 1)
        if v is None:
            v = weeks_back(fi, t, 2)
        lw.append(np.nan if v is None else v)
        vals = [x for x in (weeks_back(fi, t, k) for k in range(1, 5)) if x is not None]
        med.append(float(np.median(vals)) if len(vals) == 4 else np.nan)
    cols["fi_same_hour_last_week"] = lw
    cols["fi_median_4w"] = med
    cols["fi_last_day_mean"] = last.mean()
    cols["fi_last_day_min"] = last.min()
    cols["fi_last_day_max"] = last.max()
    by_local_hour = dict(zip(last_day.tz_convert(HELSINKI).hour, last.to_numpy(), strict=True))
    cols["fi_last_day_same_hour"] = [by_local_hour.get(h, np.nan) for h in hours.tz_convert(HELSINKI).hour]
    for area in NEIGHBOURS:
        series = known_prices(data.prices.get(area, pd.Series(dtype=float)), decision)
        cols[f"{area.lower()}_last_day_mean"] = series.reindex(last_day).mean() if len(series) else np.nan
    return pd.DataFrame(cols, index=hours)


def build_features(data: FeatureData, decision: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.DataFrame:
    """Feature rows for the target hours, in the schema's column order."""
    local = hours.tz_convert(HELSINKI)
    decision_day = decision.tz_convert(HELSINKI).date()
    cal = pd.DataFrame(
        {
            "hour_local": local.hour,
            "weekday": local.day_of_week,
            "month": local.month,
            "is_holiday": is_holiday(hours),
            "day_offset": [(d - decision_day).days for d in local.date],
            "hours_ahead": (hours - decision).total_seconds() / 3600,
            "quarter_hour_market": int(decision >= QUARTER_HOUR_MARKET),
        },
        index=hours,
    )
    outage = (
        data.outages(decision, hours).reindex(hours)
        if data.outages is not None
        else pd.Series(np.nan, index=hours)
    )
    frame = pd.concat(
        [cal, _weather_block(data, decision, hours), _price_block(data, decision, hours)], axis=1
    )
    frame["nuclear_unavailable_mw"] = outage.to_numpy()
    return frame[feature_names(data.locations)].astype(float)
