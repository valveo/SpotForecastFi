"""Rolling backtest by delivery day (PLAN.md 9).

For each decision time (default 10:00 Finnish time, before the day's prices
are published) the model forecasts the next delivery days whose prices are
not yet known: D+1, D+2, D+3. Only full Finnish days are scored.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import date, datetime, time, timedelta

import pandas as pd

from spotforecast.evaluation.metrics import fixed_block_regret, score_day
from spotforecast.timeutil import HELSINKI, UTC, day_hours, last_known_day

Model = Callable[[pd.Timestamp, pd.DatetimeIndex], pd.Series]


def decision_times(first: date, last: date, at: time = time(10, 0)) -> list[pd.Timestamp]:
    days = (last - first).days + 1
    return [
        pd.Timestamp(datetime.combine(first + timedelta(days=i), at, tzinfo=HELSINKI)).tz_convert(UTC)
        for i in range(days)
    ]


def run_backtest(
    model: Model,
    hourly: pd.Series,
    raw: pd.DataFrame,
    first: date,
    last: date,
    offsets: tuple[int, ...] = (1, 2, 3),
    decision_at: time = time(10, 0),
    night_start_hour: int = 1,
) -> pd.DataFrame:
    """One row per (decision, delivery day) with the day's scores.

    hourly: hourly prices (for scoring ranks and errors); raw: prices at their
    original resolution with valid_from, valid_to, price (for costs).
    offset is counted from the decision day, so D+1 is tomorrow.
    """
    raw = raw.assign(
        valid_from=pd.to_datetime(raw["valid_from"], utc=True),
        valid_to=pd.to_datetime(raw["valid_to"], utc=True),
    )
    rows = []
    for decision in decision_times(first, last, decision_at):
        known_until = last_known_day(decision)
        decision_day = decision.tz_convert(HELSINKI).date()
        for offset in offsets:
            day = decision_day + timedelta(days=offset)
            if day <= known_until:
                continue  # already published: not a forecasting task
            hours = day_hours(day)
            actual = hourly.reindex(hours)
            if actual.isna().any():
                continue
            forecast = model(decision, hours).reindex(hours)
            if forecast.isna().any():
                continue
            day_raw = raw[
                (raw["valid_from"] >= hours[0]) & (raw["valid_to"] <= hours[-1] + pd.Timedelta(hours=1))
            ]
            scores = asdict(score_day(forecast, actual, day_raw))
            night = hours[hours.tz_convert(HELSINKI).hour == night_start_hour]
            scores["night_regret3_eur_mwh"] = (
                fixed_block_regret(day_raw, night[0], hours[:-2], 3) if len(night) else float("nan")
            )
            rows.append({"decision_time": decision, "delivery_day": day, "offset": offset, **scores})
    return pd.DataFrame(rows)


def summarise(results: pd.DataFrame) -> pd.DataFrame:
    if results.empty:
        return results
    metrics = [c for c in results.columns if c not in ("decision_time", "delivery_day", "offset")]
    summary = results.groupby("offset")[metrics].mean()
    summary.insert(0, "days", results.groupby("offset").size())
    return summary
