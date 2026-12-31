from datetime import date
from functools import partial

import numpy as np
import pandas as pd
import pytest

from spotforecast.evaluation.backtest import compare, decision_times, run_backtest, summarise
from spotforecast.evaluation.metrics import (
    block_cost,
    cheapest_block_start,
    cheapest_hours_hit,
    regret,
    score_day,
    spearman,
)
from spotforecast.models.baselines import known_prices, median_4_weeks, same_hour_last_week
from spotforecast.timeutil import (
    HELSINKI,
    day_hours,
    known_cutoff,
    last_known_day,
    prices_known_at,
    same_local_time_weeks_before,
    to_hourly,
)
from tests.conftest import needs_db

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


def quarters(start, prices):
    vf = pd.date_range(pd.Timestamp(start), periods=len(prices), freq="15min")
    return pd.DataFrame({"valid_from": vf, "valid_to": vf + pd.Timedelta(minutes=15), "price": prices})


def test_to_hourly_rejects_duplicates_and_gaps():
    full = quarters("2026-12-10T00:00Z", [10, 20, 30, 40])
    # One quarter missing and another duplicated: the summed duration is still one hour.
    broken = pd.concat([full.iloc[[0, 1, 2, 2]]])
    assert to_hourly(broken).empty
    # An exact duplicate of a whole hour is ambiguous too.
    assert to_hourly(pd.concat([full, full])).empty
    assert list(to_hourly(full)) == [25.0]


def test_to_hourly_mixed_resolution_prefers_quarters():
    q = quarters("2026-12-10T00:00Z", [10, 20, 30, 40])
    hourly = pd.DataFrame(
        {
            "valid_from": [pd.Timestamp("2026-12-10T00:00Z")],
            "valid_to": [pd.Timestamp("2026-12-10T01:00Z")],
            "price": [99.0],
        }
    )
    assert list(to_hourly(pd.concat([hourly, q]))) == [25.0]
    # A half-hour plus two quarters also tiles the hour exactly.
    mixed = pd.concat([hourly.assign(valid_to=pd.Timestamp("2026-12-10T00:30Z"), price=10.0), q.iloc[2:]])
    assert list(to_hourly(mixed)) == [pytest.approx((10 * 2 + 30 + 40) / 4)]


def test_to_hourly_dst_days():
    for day, n in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
        hours = day_hours(day)
        rows = quarters(hours[0], list(range(4 * n)))
        assert len(to_hourly(rows)) == n


def test_block_cost_requires_exact_coverage():
    raw = quarters("2026-12-10T00:00Z", list(range(12)))
    assert block_cost(raw, pd.Timestamp("2026-12-10T00:00Z"), 3) == pytest.approx(5.5)
    dup = pd.concat([raw.drop(index=5), raw.iloc[[4]]])
    with pytest.raises(ValueError):
        block_cost(dup, pd.Timestamp("2026-12-10T00:00Z"), 3)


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
    assert scores.median_error_eur_mwh == pytest.approx(1.0)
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


def test_known_cutoff_on_spring_dst_day():
    # 29.3.2026 has 23 hours. At 15:00 on 28.3 its prices are public, but not 30.3 00:00 local.
    decision = pd.Timestamp("2026-03-28T15:00", tz=HELSINKI).tz_convert(UTC)
    assert known_cutoff(decision) == day_hours(date(2026, 3, 30))[0]
    prices = synthetic_prices(days=40, start="2026-03-01T00:00Z")
    assert known_prices(prices, decision).index.max() == day_hours(date(2026, 3, 29))[-1]


def test_known_cutoff_on_autumn_dst_day():
    decision = pd.Timestamp("2026-10-24T15:00", tz=HELSINKI).tz_convert(UTC)
    prices = synthetic_prices(days=60, start="2026-09-01T00:00Z")
    known = known_prices(prices, decision)
    assert known.index.max() == day_hours(date(2026, 10, 25))[-1]  # all 25 hours of 25.10
    assert len(day_hours(date(2026, 10, 25))) == 25


def test_weekly_lag_keeps_local_hour_across_dst():
    # A week after the spring change, 04:00 local maps to 04:00 local, not 05:00.
    t = pd.Timestamp("2026-04-05T04:00", tz=HELSINKI).tz_convert(UTC)
    assert same_local_time_weeks_before(t, 1).tz_convert(HELSINKI).hour == 4
    # 03:00 on 29.3 did not exist.
    assert (
        same_local_time_weeks_before(pd.Timestamp("2026-04-05T03:00", tz=HELSINKI).tz_convert(UTC), 1) is None
    )
    # 25.10 03:00 occurred twice; a winter-time target picks the winter-time occurrence.
    t = pd.Timestamp("2026-11-01T03:00", tz=HELSINKI).tz_convert(UTC)
    assert same_local_time_weeks_before(t, 1) == pd.Timestamp("2026-10-25T01:00Z")
    # The baseline falls back to two weeks for the missing hour.
    prices = synthetic_prices(days=50, start="2026-03-01T00:00Z")
    decision = pd.Timestamp("2026-04-03T08:00Z")
    targets = day_hours(date(2026, 4, 5))
    out = same_hour_last_week(prices, decision, targets)
    t3 = pd.Timestamp("2026-04-05T03:00", tz=HELSINKI).tz_convert(UTC)
    assert out[t3] == prices[pd.Timestamp("2026-03-22T03:00", tz=HELSINKI).tz_convert(UTC)]
    t10 = pd.Timestamp("2026-04-05T10:00", tz=HELSINKI).tz_convert(UTC)
    assert out[t10] == prices[pd.Timestamp("2026-03-29T10:00", tz=HELSINKI).tz_convert(UTC)]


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


def test_backtest_reports_skipped_days_and_compares_on_common_sample():
    prices = synthetic_prices()
    raw = raw_from(prices)
    first, last = date(2026, 10, 1), date(2026, 10, 20)
    good = partial(same_hour_last_week, prices)
    hard_days = {date(2026, 10, 10), date(2026, 10, 15)}

    def avoids_hard_days(decision, hours):
        if hours[0].tz_convert(HELSINKI).date() in hard_days:
            return pd.Series(dtype=float)
        out = good(decision, hours)
        if hours[0].tz_convert(HELSINKI).date() == date(2026, 10, 12):
            out.iloc[:3] = np.nan  # degraded: three hours missing
        return out

    full = run_backtest(good, prices, raw, first, last)
    picky = run_backtest(avoids_hard_days, prices, raw, first, last)
    statuses = picky.groupby("status").size().to_dict()
    assert statuses["no_forecast"] == 2 * 3  # two days, each forecast at offsets 1..3
    assert statuses["partial_forecast"] == 3
    assert len(picky) == len(full) == 60

    s = summarise(picky)
    assert (s["eligible"] == 20).all()
    assert (s["days"] == 17).all()
    assert s["coverage"].tolist() == pytest.approx([17 / 20] * 3)

    # Missing actuals are not the model's fault: such days are not counted against coverage.
    gappy = prices.drop(day_hours(date(2026, 10, 18))[:2])
    s2 = summarise(run_backtest(good, gappy, raw_from(gappy), first, last))
    assert (s2["no_actuals"] == 1).all()
    assert s2["coverage"].tolist() == pytest.approx([1.0] * 3)

    both = compare({"full": full, "picky": picky})
    assert (both["full"]["common_days"] == 17).all()
    assert (both["picky"]["common_days"] == 17).all()
    assert (both["full"]["days"] == 20).all()
    # On the identical days the two models' scores are identical.
    assert both["full"]["mae_eur_mwh"].tolist() == pytest.approx(both["picky"]["mae_eur_mwh"].tolist())


def test_median_error_separates_spikes_from_level_bias():
    from spotforecast.evaluation.metrics import score_day

    hours = pd.date_range("2026-01-05T22:00Z", periods=24, freq="h")
    actual = pd.Series(50.0, hours)
    actual.iloc[17:19] = 400.0  # evening spike
    forecast = pd.Series(50.0, hours)
    raw = pd.DataFrame(
        {"valid_from": hours, "valid_to": hours + pd.Timedelta(hours=1), "price": actual.to_numpy()}
    )
    s = score_day(forecast, actual, raw)
    assert s.bias_eur_mwh < -25 and s.median_error_eur_mwh == 0


def test_debiased_removes_a_constant_level_error_without_leaking():
    from spotforecast.models.bias import debiased

    hours = pd.date_range("2026-10-01T00:00Z", "2026-11-30T00:00Z", freq="h")
    rng = np.random.default_rng(0)
    hourly = pd.Series(
        50 + 20 * np.sin(np.arange(len(hours)) / 24 * 2 * np.pi) + rng.normal(0, 3, len(hours)), index=hours
    )
    calls = []

    def low(decision, hrs):  # a model that is right in shape, 30 EUR/MWh too low
        calls.append(decision)
        return hourly.reindex(hrs) - 30

    fixed = debiased(low, hourly, window_days=7)
    (decision,) = decision_times(date(2026, 11, 20), date(2026, 11, 20))
    target = day_hours(date(2026, 11, 22))
    error = (fixed(decision, target) - hourly.reindex(target)).mean()
    assert abs(error) < 1e-9
    # The correction uses only forecasts issued before the decision.
    assert all(c <= decision for c in calls)


@needs_db
def test_load_weather_streams_in_chunks_with_categoricals(db, monkeypatch):
    from sqlalchemy import text

    from spotforecast.evaluation import data as data_module
    from spotforecast.features.weather_model import FeatureData

    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO source_runs(source, dataset, retrieved_at, available_at, availability_basis, status) "
                "SELECT 'open-meteo:ecmwf_ifs', 'x', timestamptz '2025-01-01' + i * interval '1 day', now(), "
                "'retrieved', 'ok' FROM generate_series(0, 2) i"
            )
        )
        conn.execute(
            text(
                "INSERT INTO input_forecasts(run_id, source, metric, area, issued_at, retrieved_at, available_at, "
                "valid_from, valid_to, value, unit) "
                "SELECT d + 1, 'open-meteo:ecmwf_ifs', m, l, r, r, r + interval '6 hours', r + h * interval '1 hour', "
                "r + (h + 1) * interval '1 hour', d * 1000 + h, 'u' "
                "FROM generate_series(0, 2) d, LATERAL (SELECT timestamptz '2025-01-01' + d * interval '1 day' AS r) x, "
                "unnest(array['Helsinki', 'Oulu']) l, generate_series(0, 9) h, unnest(array['temp', 'wind']) m"
            )
        )
    monkeypatch.setattr(data_module, "WEATHER_CHUNK_ROWS", 7)  # many small chunks
    w = data_module.load_weather(db)
    assert len(w) == 3 * 2 * 10 * 2
    assert isinstance(w["location"].dtype, pd.CategoricalDtype) and str(w["issued_at"].dtype).endswith("UTC]")
    fd = FeatureData(prices={}, weather=w, locations=("Helsinki", "Oulu"))
    run = pd.Timestamp("2025-01-02T00:00Z")
    table = fd.run_table(run, run + pd.Timedelta(hours=6))
    assert table.loc[run + pd.Timedelta(hours=3), ("wind", "Oulu")] == 1003
    assert fd.weather.empty and fd.has_weather
