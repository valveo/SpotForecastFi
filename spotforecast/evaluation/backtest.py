"""Rolling backtest by delivery day (PLAN.md 9).

For each decision time (default 10:00 Finnish time, before the day's prices
are published) the model forecasts the next delivery days whose prices are
not yet known: D+1, D+2, D+3. Only full Finnish days are scored.

Every eligible (decision, delivery day) gets a row with a status, so skipped
days stay visible: "scored", "no_actuals" (the day's prices are incomplete;
nobody can be scored), "no_forecast" (the model returned nothing) or
"partial_forecast" (some hours missing, i.e. a degraded model). Compare
models with compare(), which scores them all on the same sample.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, fields
from datetime import date, datetime, time, timedelta

import pandas as pd

from spotforecast.evaluation.metrics import DayScores, fixed_block_regret, score_day
from spotforecast.timeutil import HELSINKI, UTC, canonical_intervals, day_hours, last_known_day

Model = Callable[[pd.Timestamp, pd.DatetimeIndex], pd.Series]

KEYS = ("decision_time", "delivery_day", "offset")
METRICS = (*(f.name for f in fields(DayScores)), "night_regret3_eur_mwh")
STATUSES = ("scored", "no_actuals", "no_forecast", "partial_forecast")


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
    # Same exact-coverage rule as the hourly series: ambiguous hours are dropped.
    raw = canonical_intervals(raw)
    rows = []
    for decision in decision_times(first, last, decision_at):
        known_until = last_known_day(decision)
        decision_day = decision.tz_convert(HELSINKI).date()
        for offset in offsets:
            day = decision_day + timedelta(days=offset)
            if day <= known_until:
                continue  # already published: not a forecasting task
            hours = day_hours(day)
            key = {"decision_time": decision, "delivery_day": day, "offset": offset}
            actual = hourly.reindex(hours)
            if actual.isna().any():
                rows.append({**key, "status": "no_actuals"})
                continue
            forecast = model(decision, hours).reindex(hours)
            missing = int(forecast.isna().sum())
            if missing:
                status = "no_forecast" if missing == len(hours) else "partial_forecast"
                rows.append({**key, "status": status, "missing_hours": missing})
                continue
            day_raw = raw[
                (raw["valid_from"] >= hours[0]) & (raw["valid_to"] <= hours[-1] + pd.Timedelta(hours=1))
            ]
            scores = asdict(score_day(forecast, actual, day_raw))
            night = hours[hours.tz_convert(HELSINKI).hour == night_start_hour]
            scores["night_regret3_eur_mwh"] = (
                fixed_block_regret(day_raw, night[0], hours[:-2], 3) if len(night) else float("nan")
            )
            rows.append({**key, "status": "scored", "missing_hours": 0, **scores})
    return pd.DataFrame(rows, columns=[*KEYS, "status", "missing_hours", *METRICS])


def summarise(results: pd.DataFrame) -> pd.DataFrame:
    """Mean scores per offset over the scored days, with how many were eligible and skipped why.

    coverage = scored / days the model could have been scored on (days with actuals).
    """
    if results.empty:
        return results
    counts = pd.crosstab(results["offset"], results["status"]).reindex(columns=list(STATUSES), fill_value=0)
    summary = pd.DataFrame(index=counts.index)
    summary["days"] = counts["scored"]
    summary["eligible"] = counts.sum(axis=1)
    with_actuals = summary["eligible"] - counts["no_actuals"]
    summary["coverage"] = (summary["days"] / with_actuals.where(with_actuals > 0)).astype(float)
    for status in STATUSES[1:]:
        summary[status] = counts[status]
    scored = results[results["status"] == "scored"]
    metrics = [c for c in METRICS if c in results.columns]
    means = scored.groupby("offset")[metrics].mean() if len(scored) else pd.DataFrame(columns=metrics)
    return summary.join(means.astype(float))


def compare(results: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """Summaries of several models on the identical sample: the days every model scored.

    Each model's own coverage (over all its eligible days) stays in the summary,
    so a model that avoids hard days by returning nothing shows low coverage
    instead of a better score.
    """
    scored = [
        set(map(tuple, r.loc[r["status"] == "scored", list(KEYS)].to_numpy())) for r in results.values()
    ]
    common = set.intersection(*scored) if scored else set()
    out = {}
    for name, r in results.items():
        own = summarise(r)
        in_common = r[[tuple(k) in common for k in r[list(KEYS)].to_numpy()]]
        shared = summarise(in_common) if len(in_common) else own.iloc[0:0]
        metrics = [c for c in METRICS if c in shared.columns]
        out[name] = own[["eligible", "days", "coverage", *STATUSES[1:]]].join(
            shared[["days", *metrics]].rename(columns={"days": "common_days"})
        )
    return out
