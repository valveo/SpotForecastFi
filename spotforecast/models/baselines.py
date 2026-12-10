"""Baseline forecasts (PLAN.md 8). They use only prices public at the decision time.

prices: hourly FI prices (EUR/MWh) indexed by UTC hour start, all history.
"""

from __future__ import annotations

import pandas as pd

from spotforecast.timeutil import day_start, last_known_day

WEEK = pd.Timedelta(days=7)


def known_prices(prices: pd.Series, decision_time: pd.Timestamp) -> pd.Series:
    cutoff = day_start(last_known_day(decision_time)) + pd.Timedelta(days=1)
    return prices[prices.index < cutoff]


def same_hour_last_week(
    prices: pd.Series, decision_time: pd.Timestamp, targets: pd.DatetimeIndex
) -> pd.Series:
    """Price of the same hour one week earlier, or two weeks if that is not yet known."""
    known = known_prices(prices, decision_time)
    out = {}
    for t in targets:
        for weeks in (1, 2):
            value = known.get(t - weeks * WEEK)
            if value is not None and pd.notna(value):
                out[t] = float(value)
                break
        else:
            out[t] = float("nan")
    return pd.Series(out, dtype=float)


def median_4_weeks(prices: pd.Series, decision_time: pd.Timestamp, targets: pd.DatetimeIndex) -> pd.Series:
    """Median of the same hour of the week over the last four known weeks."""
    known = known_prices(prices, decision_time)
    out = {}
    for t in targets:
        weeks = 1
        values = []
        while len(values) < 4 and weeks <= 8:
            v = known.get(t - weeks * WEEK)
            if v is not None and pd.notna(v):
                values.append(float(v))
            weeks += 1
        out[t] = float(pd.Series(values).median()) if len(values) == 4 else float("nan")
    return pd.Series(out, dtype=float)


BASELINES = {
    "last-week": same_hour_last_week,
    "median-4w": median_4_weeks,
}
