"""Level correction from recent realised errors.

The first full-data models ranked hours well but sat about 25-30 EUR/MWh below the
realised prices for the whole autumn test period: a level error, not skew. This
wrapper shifts a forecast by the mean error of the model's own D+1 forecasts on the
last `window_days` days whose prices are public at the decision time. Ranking metrics
do not change (a constant shift per day); MAE and the shown price level do.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import time, timedelta

import pandas as pd

from spotforecast.evaluation.backtest import decision_times
from spotforecast.timeutil import day_hours, last_known_day

Model = Callable[[pd.Timestamp, pd.DatetimeIndex], pd.Series]

WINDOW_DAYS = 14


MIN_DAYS = 3  # fewer known days than this: no correction


def recent_shift(
    forecast: Model,
    hourly: pd.Series,
    decision: pd.Timestamp,
    window_days: int = WINDOW_DAYS,
    decision_at: time = time(10, 0),
    cache: dict | None = None,
) -> float:
    """Mean error (forecast - actual) of the model's D+1 forecasts over the last
    window_days days whose prices are public at `decision`; 0.0 with too few days.

    Each past day is forecast as it would have been at decision_at the day before,
    from the model itself, so stored (already corrected) forecasts never feed back.
    """
    past = {} if cache is None else cache
    known = last_known_day(decision)
    errors = []
    for i in range(window_days):
        day = known - timedelta(days=i)
        if day not in past:
            (issued,) = decision_times(day - timedelta(days=1), day - timedelta(days=1), decision_at)
            hours = day_hours(day)
            past[day] = forecast(issued, hours).reindex(hours)
        err = (past[day] - hourly.reindex(day_hours(day))).dropna()
        if len(err):
            errors.append(err)
    if len(errors) < MIN_DAYS:
        return 0.0
    return float(pd.concat(errors).mean())


def debiased(
    forecast: Model, hourly: pd.Series, window_days: int = WINDOW_DAYS, decision_at: time = time(10, 0)
) -> Model:
    """forecast minus its mean D+1 error over the last window_days known days."""
    cache: dict = {}

    def corrected(decision: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.Series:
        shift = recent_shift(forecast, hourly, decision, window_days, decision_at, cache)
        return forecast(decision, hours) - shift

    return corrected
