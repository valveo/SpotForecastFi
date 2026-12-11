"""Baseline forecasts (PLAN.md 8). They use only prices public at the decision time.

prices: hourly FI prices (EUR/MWh) indexed by UTC hour start, all history.
"""

from __future__ import annotations

import pandas as pd

from spotforecast.timeutil import known_cutoff, same_local_time_weeks_before


def known_prices(prices: pd.Series, decision_time: pd.Timestamp) -> pd.Series:
    if prices.empty:  # e.g. an area with no data at all (no datetime index to compare)
        return prices
    return prices[prices.index < known_cutoff(decision_time)]


def weeks_back(known: pd.Series, t: pd.Timestamp, weeks: int) -> float | None:
    """Known price of the same Finnish weekday and hour `weeks` weeks before t, or None."""
    lagged = same_local_time_weeks_before(t, weeks)
    if lagged is None:
        return None
    value = known.get(lagged)
    return None if value is None or pd.isna(value) else float(value)


def same_hour_last_week(
    prices: pd.Series, decision_time: pd.Timestamp, targets: pd.DatetimeIndex
) -> pd.Series:
    """Price of the same Finnish hour one week earlier, or two weeks if that is not yet known."""
    known = known_prices(prices, decision_time)
    out = {}
    for t in targets:
        for weeks in (1, 2):
            value = weeks_back(known, t, weeks)
            if value is not None:
                out[t] = value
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
            v = weeks_back(known, t, weeks)
            if v is not None:
                values.append(v)
            weeks += 1
        out[t] = float(pd.Series(values).median()) if len(values) == 4 else float("nan")
    return pd.Series(out, dtype=float)


BASELINES = {
    "last-week": same_hour_last_week,
    "median-4w": median_4_weeks,
}
