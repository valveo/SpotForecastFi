"""Metrics for steering consumption, computed per delivery day.

All inputs are pandas Series indexed by UTC hour start. Forecast and actual
must cover the same hours. Prices are EUR/MWh.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


def _aligned(forecast: pd.Series, actual: pd.Series) -> tuple[pd.Series, pd.Series]:
    joined = pd.concat({"f": forecast, "a": actual}, axis=1).dropna()
    if joined.empty:
        raise ValueError("no overlapping hours with both forecast and actual")
    return joined["f"], joined["a"]


def cheapest_hours_hit(forecast: pd.Series, actual: pd.Series, n: int) -> float:
    """Share of the forecast's n cheapest hours that are among the 2n actually cheapest."""
    f, a = _aligned(forecast, actual)
    n = min(n, len(f))
    chosen = set(f.sort_values(kind="stable").index[:n])
    best = set(a.sort_values(kind="stable").index[: min(2 * n, len(a))])
    return len(chosen & best) / n


def spearman(forecast: pd.Series, actual: pd.Series) -> float:
    f, a = _aligned(forecast, actual)
    rf, ra = f.rank(), a.rank()
    if rf.std() == 0 or ra.std() == 0:
        return float("nan")
    return float(np.corrcoef(rf, ra)[0, 1])


def cheapest_block_start(prices: pd.Series, hours: int) -> pd.Timestamp:
    """Start of the cheapest block of `hours` consecutive hours (earliest on ties)."""
    s = prices.dropna().sort_index()
    idx, vals = s.index, s.to_numpy(dtype=float)
    span = pd.Timedelta(hours=hours - 1)
    best: tuple[float, pd.Timestamp] | None = None
    for i in range(len(s) - hours + 1):
        if idx[i + hours - 1] - idx[i] != span:
            continue
        mean = float(vals[i : i + hours].mean())
        if best is None or mean < best[0] - 1e-12:
            best = (mean, idx[i])
    if best is None:
        raise ValueError(f"no block of {hours} consecutive hours")
    return best[1]


def cheapest_block_start_error_h(forecast: pd.Series, actual: pd.Series, hours: int = 3) -> float:
    f, a = _aligned(forecast, actual)
    return abs((cheapest_block_start(f, hours) - cheapest_block_start(a, hours)).total_seconds()) / 3600


def block_cost(actual_raw: pd.DataFrame, start: pd.Timestamp, hours: int) -> float:
    """Mean actual price (EUR/MWh) over [start, start+hours) at the prices' own resolution.

    actual_raw has columns valid_from, valid_to, price (e.g. 15-minute prices).
    Equal power over the block, so this is the cost per MWh consumed.
    """
    end = start + pd.Timedelta(hours=hours)
    vf = pd.to_datetime(actual_raw["valid_from"], utc=True)
    vt = pd.to_datetime(actual_raw["valid_to"], utc=True)
    inside = (vt > start) & (vf < end)
    vf, vt, price = vf[inside], vt[inside], actual_raw["price"][inside].astype(float)
    order = vf.argsort(kind="stable")
    vf, vt, price = vf.iloc[order], vt.iloc[order], price.iloc[order]
    # The block must be covered exactly once: summed duration alone would accept a
    # duplicated quarter in place of a missing one.
    if (
        vf.empty
        or vf.iloc[0] > start
        or vt.iloc[-1] < end
        or not (vf.iloc[1:].to_numpy() == vt.iloc[:-1].to_numpy()).all()
    ):
        raise ValueError("actual prices do not cover the block exactly once")
    overlap = (np.minimum(vt, end) - np.maximum(vf, start)).dt.total_seconds()
    return float((overlap * price).sum() / overlap.sum())


def regret(forecast: pd.Series, actual_raw: pd.DataFrame, hours: int = 3) -> float:
    """Cost of the block the forecast picks minus the best block in hindsight (EUR/MWh, >= 0)."""
    chosen = cheapest_block_start(forecast.dropna(), hours)
    starts = forecast.dropna().index
    costs = []
    for s in starts:
        try:
            costs.append(block_cost(actual_raw, s, hours))
        except ValueError:
            continue
    return block_cost(actual_raw, chosen, hours) - min(costs)


def fixed_block_regret(
    actual_raw: pd.DataFrame, start: pd.Timestamp, candidates: pd.DatetimeIndex, hours: int = 3
) -> float:
    """Regret of always using a fixed start (e.g. a night schedule), for comparison."""
    costs = []
    for s in candidates:
        try:
            costs.append(block_cost(actual_raw, s, hours))
        except ValueError:
            continue
    return block_cost(actual_raw, start, hours) - min(costs)


@dataclass(frozen=True)
class DayScores:
    cheapest_hit_3: float
    cheapest_hit_6: float
    spearman: float
    block3_start_error_h: float
    regret3_eur_mwh: float
    mae_eur_mwh: float
    bias_eur_mwh: float
    # Median of the hourly errors: near zero for an unbiased P50 model even when
    # price spikes make the mean error (bias) negative.
    median_error_eur_mwh: float
    rmse_eur_mwh: float


def score_day(forecast: pd.Series, actual: pd.Series, actual_raw: pd.DataFrame) -> DayScores:
    f, a = _aligned(forecast, actual)
    err = f - a
    return DayScores(
        cheapest_hit_3=cheapest_hours_hit(f, a, 3),
        cheapest_hit_6=cheapest_hours_hit(f, a, 6),
        spearman=spearman(f, a),
        block3_start_error_h=cheapest_block_start_error_h(f, a, 3),
        regret3_eur_mwh=regret(f, actual_raw, 3),
        mae_eur_mwh=float(err.abs().mean()),
        bias_eur_mwh=float(err.mean()),
        median_error_eur_mwh=float(err.median()),
        rmse_eur_mwh=float(np.sqrt((err**2).mean())),
    )
