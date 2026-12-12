"""Level and band calibration from recent realised errors.

The first full-data models ranked hours well but sat about 25-30 EUR/MWh below the
realised prices for the whole autumn test period: a level error, not skew. This
wrapper shifts a forecast by the mean error of the model's own D+1 forecasts on the
last `window_days` days whose prices are public at the decision time. Ranking metrics
do not change (a constant shift per day); MAE and the shown price level do.

The P10-P90 band is calibrated the same way (recent_calibration): per lead day, the
model's own band on the recent known days is widened or narrowed so that about 10 % of
hours fall below P10 and 10 % above P90 (asymmetric split-conformal, CQR). A band
calibrated on last year's validation set does not follow a regime change; this does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import time, timedelta

import numpy as np
import pandas as pd

from spotforecast.evaluation.backtest import decision_times
from spotforecast.timeutil import HELSINKI, day_hours, last_known_day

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


TARGET_COVERAGE = 0.8  # P10-P90


@dataclass(frozen=True)
class Calibration:
    """Recent-error calibration of one model at one decision time.

    shift: subtracted from P10, P50 and P90 (mean D+1 error, as recent_shift).
    lower / upper: per lead day, how far P10 moves down and P90 moves up (negative
    narrows) so that each side misses about 10 % of the recent hours.
    """

    shift: float = 0.0
    lower: dict[int, float] = field(default_factory=dict)
    upper: dict[int, float] = field(default_factory=dict)
    days: dict[int, int] = field(default_factory=dict)

    def apply(self, band: pd.DataFrame, offsets: pd.Series) -> pd.DataFrame:
        """band (p10/p50/p90) for rows whose lead day is `offsets`, calibrated."""
        lo = offsets.map(lambda o: self.lower.get(int(o), 0.0)).to_numpy(dtype=float)
        hi = offsets.map(lambda o: self.upper.get(int(o), 0.0)).to_numpy(dtype=float)
        out = band[["p10", "p50", "p90"]] - self.shift
        out["p10"] = np.minimum(out["p10"].to_numpy() - lo, out["p50"].to_numpy())
        out["p90"] = np.maximum(out["p90"].to_numpy() + hi, out["p50"].to_numpy())
        return out


def conformal_quantile(scores: np.ndarray, level: float) -> float:
    """Finite-sample split-conformal quantile: the ceil((n+1)*level)-th smallest score."""
    s = np.sort(scores[np.isfinite(scores)])
    if not len(s):
        return 0.0
    k = min(len(s), int(np.ceil((len(s) + 1) * level)))
    return float(s[k - 1])


Band = Callable[[pd.Timestamp, pd.DatetimeIndex], pd.DataFrame]


def recent_calibration(
    band: Band,
    hourly: pd.Series,
    decision: pd.Timestamp,
    offsets: tuple[int, ...],
    window_days: int = WINDOW_DAYS,
    decision_at: time = time(10, 0),
    cache: dict | None = None,
    coverage: float = TARGET_COVERAGE,
) -> Calibration:
    """Level shift (from D+1) and per-lead-day band widening from the model's own
    re-forecasts of the last window_days known days, each issued `offset` days before.

    A lead day with fewer than MIN_DAYS known days gets no band adjustment.
    """
    past = {} if cache is None else cache
    known = last_known_day(decision)
    by_offset: dict[int, list[pd.DataFrame]] = {}
    for offset in offsets:
        for i in range(window_days):
            day = known - timedelta(days=i)
            key = (day, offset)
            if key not in past:
                issued_day = day - timedelta(days=offset)
                (issued,) = decision_times(issued_day, issued_day, decision_at)
                hours = day_hours(day)
                past[key] = band(issued, hours).reindex(hours)
            rows = past[key].assign(actual=hourly.reindex(day_hours(day))).dropna()
            if len(rows):
                by_offset.setdefault(offset, []).append(rows)
    d1 = by_offset.get(1, [])
    shift = float(pd.concat(d1).eval("p50 - actual").mean()) if len(d1) >= MIN_DAYS else 0.0
    side = 1 - (1 - coverage) / 2
    lower, upper, days = {}, {}, {}
    for offset, parts in by_offset.items():
        days[offset] = len(parts)
        if len(parts) < MIN_DAYS:
            continue
        rows = pd.concat(parts)
        lower[offset] = conformal_quantile((rows["p10"] - shift - rows["actual"]).to_numpy(), side)
        upper[offset] = conformal_quantile((rows["actual"] - (rows["p90"] - shift)).to_numpy(), side)
    return Calibration(shift, lower, upper, days)


def band_coverage(
    band: Band,
    hourly: pd.Series,
    first,
    last,
    offsets: tuple[int, ...],
    window_days: int = WINDOW_DAYS,
    decision_at: time = time(10, 0),
) -> dict[str, dict[str, dict[str, float]]]:
    """P10-P90 coverage and mean width per lead day on first..last, for the model's
    own band ("plain") and the recent-error calibrated band ("calibrated")."""
    cache: dict = {}
    stats = {"plain": {}, "calibrated": {}}
    for decision in decision_times(first, last, decision_at):
        cal = recent_calibration(band, hourly, decision, offsets, window_days, decision_at, cache)
        decision_day = decision.tz_convert(HELSINKI).date()
        for offset in offsets:
            day = decision_day + timedelta(days=offset)
            if day <= last_known_day(decision):
                continue
            key = (day, offset)
            if key not in cache:
                hours = day_hours(day)
                cache[key] = band(decision, hours).reindex(hours)
            rows = cache[key].assign(actual=hourly.reindex(day_hours(day))).dropna()
            if not len(rows):
                continue
            fixed = cal.apply(rows, pd.Series(offset, index=rows.index))
            for name, b in (("plain", rows), ("calibrated", fixed)):
                inside = (b["p10"] <= rows["actual"]) & (rows["actual"] <= b["p90"])
                acc = stats[name].setdefault(str(offset), {"hits": 0, "n": 0, "width": 0.0})
                acc["hits"] += int(inside.sum())
                acc["n"] += len(rows)
                acc["width"] += float((b["p90"] - b["p10"]).sum())
    return {
        name: {
            o: {
                "coverage": round(a["hits"] / a["n"], 4),
                "width_eur_mwh": round(a["width"] / a["n"], 2),
                "hours": a["n"],
            }
            for o, a in sorted(per.items())
        }
        for name, per in stats.items()
    }
