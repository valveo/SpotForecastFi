"""Realised forecast accuracy, computed from stored forecasts and confirmed prices.

Only forecasts that were available before the day-ahead auction count (see
queries.lead_forecasts), so the numbers show what a user could have acted on.
Prices are c/kWh without tax.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd

DEFAULT_TZ = "Europe/Helsinki"
DECISION_RULE = (
    "Lead N uses the newest forecast issued before 12:00 Finnish time N days before delivery "
    "(the day-ahead auction closes at 13:00)."
)


def _iso(ts) -> str:
    return pd.Timestamp(ts).tz_convert(UTC).isoformat()


def _round(value: float | None, digits: int = 3) -> float | None:
    if value is None or not np.isfinite(value):
        return None
    return round(float(value), digits)


def summarise(
    actuals: list[dict],
    forecasts: list[dict],
    start: datetime,
    cheapest_hours: int = 3,
    tz: str = DEFAULT_TZ,
) -> dict:
    """Accuracy per lead day, cheapest-hours hit rate and the hourly lead-1 series.

    `actuals` must reach back 7 days before `start`: the same hour a week earlier
    is the naive reference every model should beat. Days (daily rows and the
    cheapest hours of each day) are calendar days in `tz`, the site's time zone;
    a DST day there has 23 or 25 hours.
    """
    actual = pd.Series(
        {pd.Timestamp(r["valid_from"]).tz_convert(UTC): r["price_eur_mwh"] / 10 for r in actuals},
        dtype=float,
    )
    columns = ["lead_days", "valid_from", "p10", "p50", "p90", "issued_at", "model_version"]
    frame = pd.DataFrame(forecasts, columns=columns)
    start_ts = pd.Timestamp(start).tz_convert(UTC)
    empty = {
        "decision_rule": DECISION_RULE,
        "unit": "c/kWh, spot price without tax",
        "leads": [],
        "cheapest": None,
        "daily": [],
        "hourly": [],
    }
    if frame.empty or actual.empty:
        return empty

    frame["valid_from"] = pd.to_datetime(frame["valid_from"], utc=True)
    for col in ("p10", "p50", "p90"):
        frame[col] = frame[col].astype(float) / 10
    frame["actual"] = frame["valid_from"].map(actual)
    frame["naive"] = (frame["valid_from"] - pd.Timedelta(days=7)).map(actual)
    frame = frame[frame["actual"].notna() & (frame["valid_from"] >= start_ts)]
    if frame.empty:
        return empty
    frame["error"] = frame["p50"] - frame["actual"]
    frame["day"] = frame["valid_from"].dt.tz_convert(tz).dt.date

    leads = []
    for lead, g in frame.groupby("lead_days"):
        band = g.dropna(subset=["p10", "p90"])
        inside = band["actual"].between(band["p10"], band["p90"]).mean() if len(band) else None
        # The model is compared with the naive reference on the same hours only.
        naive = g.dropna(subset=["naive"])
        leads.append(
            {
                "lead_days": int(lead),
                "hours": len(g),
                "days": int(g["day"].nunique()),
                "mae": _round(g["error"].abs().mean()),
                "rmse": _round(np.sqrt((g["error"] ** 2).mean())),
                "bias": _round(g["error"].mean()),
                "p10_p90_coverage": _round(inside),
                "naive_mae": _round((naive["naive"] - naive["actual"]).abs().mean()) if len(naive) else None,
                "paired_hours": len(naive),
                "paired_mae": _round(naive["error"].abs().mean()) if len(naive) else None,
            }
        )

    lead1 = frame[frame["lead_days"] == 1].sort_values("valid_from")
    daily, regrets, hits = [], [], []
    for day, g in lead1.groupby("day"):
        midnight = pd.Timestamp(day).tz_localize(tz)
        next_midnight = pd.Timestamp(day + timedelta(days=1)).tz_localize(tz)
        expected = int((next_midnight - midnight) / pd.Timedelta(hours=1))  # 23 or 25 on DST days
        entry = {"date": day.isoformat(), "hours": len(g), "mae": _round(g["error"].abs().mean())}
        if len(g) == expected and len(g) >= cheapest_hours:
            chosen = g.sort_values(["p50", "valid_from"], kind="stable").head(cheapest_hours)
            cutoff = g["actual"].nsmallest(cheapest_hours).iloc[-1]
            regret = chosen["actual"].mean() - g["actual"].nsmallest(cheapest_hours).mean()
            # An hour tied with the day's cutoff price is as cheap as the truly cheapest set.
            hit = float((chosen["actual"] <= cutoff + 1e-9).sum()) / cheapest_hours
            entry |= {"cheapest_regret": _round(regret), "cheapest_hit_rate": _round(hit)}
            regrets.append(regret)
            hits.append(hit)
        daily.append(entry)

    return {
        **empty,
        "leads": leads,
        "cheapest": {
            "hours": cheapest_hours,
            "lead_days": 1,
            "days": len(regrets),
            "mean_regret": _round(np.mean(regrets)) if regrets else None,
            "hit_rate": _round(np.mean(hits)) if hits else None,
            "explanation": (
                "Each day the forecast's cheapest hours are compared with the day's truly cheapest hours. "
                "Regret is how much more the chosen hours cost on average."
            ),
        },
        "daily": daily,
        "hourly": [
            {
                "start": _iso(r.valid_from),
                "end": _iso(r.valid_from + timedelta(hours=1)),
                "actual": _round(r.actual),
                "p10": _round(r.p10),
                "p50": _round(r.p50),
                "p90": _round(r.p90),
                "model_version": r.model_version,
            }
            for r in lead1.itertuples()
        ],
    }
