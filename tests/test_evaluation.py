from datetime import date
from functools import partial

import numpy as np
import pandas as pd
import pytest

from spotforecast.evaluation.backtest import decision_times, run_backtest, summarise
from spotforecast.evaluation.metrics import (
    block_cost,
    cheapest_block_start,
    cheapest_hours_hit,
    regret,
    score_day,
    spearman,
)
from spotforecast.models.baselines import median_4_weeks, same_hour_last_week
from spotforecast.timeutil import day_hours, last_known_day, prices_known_at, to_hourly

UTC = "UTC"


def series(values, start="2026-12-10T00:00Z"):
    idx = pd.date_range(pd.Timestamp(start), periods=len(values), freq="h")
    return pd.Series(values, index=idx, dtype=float)


def raw_from(hourly: pd.Series, quarter=False):
    if not quarter:
        return pd.DataFrame(
            {
                "valid_from": hourly.index,
                "valid_to": hourly.index + pd.Timedelta(hours=1),
                "price": hourly.values,
            }
        )
    rows = []
    for ts, v in hourly.items():
        for q in range(4):
            f = ts + pd.Timedelta(minutes=15 * q)
            rows.append({"valid_from": f, "valid_to": f + pd.Timedelta(minutes=15), "price": v})
    return pd.DataFrame(rows)


def test_day_hours_dst():
    assert len(day_hours(date(2026, 3, 29))) == 23
    assert len(day_hours(date(2026, 10, 25))) == 25
    assert len(day_hours(date(2026, 12, 10))) == 24
    assert day_hours(date(2026, 12, 10))[0] == pd.Timestamp("2026-12-09T22:00Z")


def test_publication_rule():
    assert prices_known_at(date(2026, 12, 11)) == pd.Timestamp("2026-12-10T12:30Z")
    assert last_known_day(pd.Timestamp("2026-12-10T08:00Z")) == date(2026, 12, 10)
    assert last_known_day(pd.Timestamp("2026-12-10T13:00Z")) == date(2026, 12, 11)


def test_to_hourly_time_weighted():
    rows = pd.DataFrame(
        {
            "valid_from": pd.date_range("2026-12-10T00:00Z", periods=5, freq="15min"),
            "valid_to": pd.date_range("2026-12-10T00:15Z", periods=5, freq="15min"),
            "price": [10, 20, 30, -40, 99],
        }
    )
    hourly = to_hourly(rows)
    assert list(hourly) == [5.0]  # the incomplete 01:00 hour is dropped


def test_cheapest_hours_and_spearman():
    actual = series([5, 1, 3, 2, 8, 9])
    assert cheapest_hours_hit(actual, actual, 2) == 1.0
    assert cheapest_hours_hit(-actual, actual, 1) == 0.0
    assert spearman(actual, actual) == pytest.approx(1.0)
    assert spearman(-actual, actual) == pytest.approx(-1.0)


def test_block_start_requires_consecutive_hours():
    s = series([5, 1, 1, 9, 9, 9])
    assert cheapest_block_start(s, 2) == s.index[1]
    gappy = s.drop(s.index[2])
    assert cheapest_block_start(gappy, 2) != s.index[1]


def test_regret_uses_original_resolution_and_negative_prices():
    actual = series([10, -5, -5, -5, 50, 50])
    raw = raw_from(actual, quarter=True)
    perfect = regret(actual, raw, 3)
    assert perfect == 0.0
    bad_forecast = series([0, 9, 9, 9, 1, 1])  # picks 03-06 -> cost (−5+50+50)/3
    assert regret(bad_forecast, raw, 3) == pytest.approx((-5 + 50 + 50) / 3 - (-5))
    assert block_cost(raw, actual.index[1], 3) == -5


def test_score_day_runs():
    actual = series(np.arange(24.0))
    scores = score_day(actual + 1, actual, raw_from(actual))
    assert scores.mae_eur_mwh == pytest.approx(1.0)
    assert scores.bias_eur_mwh == pytest.approx(1.0)
    assert scores.regret3_eur_mwh == 0


def synthetic_prices(days=70, start="2026-09-01T00:00Z"):
    idx = pd.date_range(pd.Timestamp(start), periods=days * 24, freq="h")
    hour = idx.tz_convert("Europe/Helsinki").hour
    rng = np.random.default_rng(0)
    values = 50 + 30 * np.sin((hour - 6) / 24 * 2 * np.pi) + rng.normal(0, 5, len(idx))
    return pd.Series(values, index=idx)


def test_baselines_use_only_known_prices():
    prices = synthetic_prices()
    decision = pd.Timestamp("2026-10-20T08:00Z")  # before publication of 21.10
    targets = day_hours(date(2026, 10, 22))
    # Leakage guard: prices after the known cutoff are poisoned and must not matter.
    poisoned = prices.copy()
    poisoned[poisoned.index >= day_hours(date(2026, 10, 21))[0]] = 1e9
    a = same_hour_last_week(prices, decision, targets)
    b = same_hour_last_week(poisoned, decision, targets)
    pd.testing.assert_series_equal(a, b)
    assert (median_4_weeks(poisoned, decision, targets) < 1e6).all()


def test_backtest_end_to_end_with_leakage_check():
    prices = synthetic_prices()
    raw = raw_from(prices)
    first, last = date(2026, 10, 1), date(2026, 10, 20)
    assert len(decision_times(first, last)) == 20

    def oracle_that_peeks(decision, hours):
        return prices.reindex(hours)  # perfect: only possible with leakage

    model = partial(same_hour_last_week, prices)
    results = run_backtest(model, prices, raw, first, last)
    summary = summarise(results)
    assert set(summary.index) == {1, 2, 3}
    assert (summary["days"] == 20).all()
    assert (results["regret3_eur_mwh"] >= -1e-9).all()
    perfect = summarise(run_backtest(oracle_that_peeks, prices, raw, first, last))
    assert (perfect["regret3_eur_mwh"].abs() < 1e-9).all()
    assert (perfect["mae_eur_mwh"] < summary["mae_eur_mwh"]).all()
