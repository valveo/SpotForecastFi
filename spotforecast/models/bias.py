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


def debiased(
    forecast: Model, hourly: pd.Series, window_days: int = WINDOW_DAYS, decision_at: time = time(10, 0)
) -> Model:
    """forecast minus its mean D+1 error over the last window_days known days."""
    past: dict = {}

    def d1_forecast(day) -> pd.Series:
        if day not in past:
            (decision,) = decision_times(day - timedelta(days=1), day - timedelta(days=1), decision_at)
            hours = day_hours(day)
            past[day] = forecast(decision, hours).reindex(hours)
        return past[day]

    def shift_at(decision: pd.Timestamp) -> float:
        known = last_known_day(decision)
        errors = []
        for i in range(window_days):
            day = known - timedelta(days=i)
            err = (d1_forecast(day) - hourly.reindex(day_hours(day))).dropna()
            if len(err):
                errors.append(err)
        return float(pd.concat(errors).mean()) if errors else 0.0

    def corrected(decision: pd.Timestamp, hours: pd.DatetimeIndex) -> pd.Series:
        return forecast(decision, hours) - shift_at(decision)

    return corrected
