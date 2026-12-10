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

from spotforecast.models.baselines import WEEK, known_prices
from spotforecast.timeutil import HELSINKI, day_hours, last_known_day

FEATURE_SCHEMA = "weather-v1"
NEIGHBOURS = ("SE1", "SE3", "EE")
QUARTER_HOUR_MARKET = pd.Timestamp("2025-10-01T00:00", tz=HELSINKI).tz_convert("UTC")
_FI_HOLIDAYS = holidays.Finland(years=range(2015, 2040))

# unavailable MW per hour for (decision_time, hours)
OutageLookup = Callable[[pd.Timestamp, pd.DatetimeIndex], pd.Series]


@dataclass
class FeatureData:
    """All inputs, loaded once. Prices are hourly Series by area (EUR/MWh)."""

    prices: dict[str, pd.Series]
    # columns: issued_at, available_at, location, variable, valid_from, value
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
        self._by_run = {
            run: g.pivot_table(
                index="valid_from", columns=["variable", "location"], values="value", aggfunc="last"
            )
            for run, g in w.groupby("issued_at")
        }

    def weather_run(self, decision: pd.Timestamp) -> pd.Timestamp | None:
        if self._runs.empty:
            return None
        pos = self._runs["available_at"].searchsorted(decision, side="right") - 1
        if pos < 0:
            return None
        # Among runs available by now, the newest initialisation.
        return self._runs.iloc[: pos + 1]["issued_at"].max()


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
    run = data.weather_run(decision)
    nan = pd.Series(np.nan, index=hours)
    table = data._by_run.get(run) if run is not None else None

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
    cols["weather_run_age_h"] = (
        pd.Series((decision - run).total_seconds() / 3600, index=hours) if run is not None else nan
    )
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
        v = fi.get(t - WEEK)
        if v is None or pd.isna(v):
            v = fi.get(t - 2 * WEEK)
        lw.append(np.nan if v is None else v)
        vals = [fi.get(t - k * WEEK) for k in range(1, 5)]
        vals = [x for x in vals if x is not None and pd.notna(x)]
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
            "weekday": local.weekday,
            "month": local.month,
            "is_holiday": [int(d in _FI_HOLIDAYS) for d in local.date],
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
