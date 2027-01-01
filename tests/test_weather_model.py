from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from spotforecast.evaluation.backtest import run_backtest, summarise
from spotforecast.features.weather_model import FeatureData, build_features, feature_names, official_holidays
from spotforecast.models.baselines import same_hour_last_week
from spotforecast.models.weather_model import ModelError, WeatherModel, conformal_shift, train, training_rows
from spotforecast.timeutil import day_hours

LOCS = ("pori", "oulu")


def synthetic(days=200, start="2025-06-01T00:00Z", seed=0):
    """Prices driven by wind, temperature and hour; weather runs every 12 h with 6 h delay."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(pd.Timestamp(start), periods=days * 24, freq="h")
    hour = idx.tz_convert("Europe/Helsinki").hour
    wind = pd.Series(
        np.clip(8 + 4 * np.sin(np.arange(len(idx)) / 37) + rng.normal(0, 1.5, len(idx)), 0, 25), idx
    )
    temp = pd.Series(5 - 10 * np.cos(np.arange(len(idx)) / (24 * 58)) + rng.normal(0, 2, len(idx)), idx)
    price = 60 + 25 * np.sin((hour - 6) / 24 * 2 * np.pi) - 5 * wind - 1.5 * temp + rng.normal(0, 3, len(idx))
    prices = {"FI": pd.Series(price, idx)}
    for a in ("SE1", "SE3", "EE"):
        prices[a] = prices["FI"] + rng.normal(0, 5, len(idx))
    rows = []
    for run in pd.date_range(idx[0], idx[-1], freq="12h"):
        horizon = idx[(idx >= run) & (idx < run + pd.Timedelta(hours=120))]
        for loc, bias in (("pori", 0.5), ("oulu", -0.5)):
            for var, series, noise in (("wind_speed_100m", wind, 0.8), ("temperature_2m", temp, 0.5)):
                vals = series.reindex(horizon) + bias + rng.normal(0, noise, len(horizon))
                rows += [
                    {
                        "issued_at": run,
                        "available_at": run + pd.Timedelta(hours=6),
                        "location": loc,
                        "variable": var,
                        "valid_from": t,
                        "value": v,
                    }
                    for t, v in zip(horizon, vals, strict=True)
                ]
    return prices, pd.DataFrame(rows)


@pytest.fixture(scope="module")
def data():
    prices, weather = synthetic()
    return FeatureData(prices=prices, weather=weather, locations=LOCS)


def test_feature_columns_and_point_in_time_weather(data):
    decision = pd.Timestamp("2025-09-10T07:00Z")  # 10:00 in Finland
    hours = day_hours(date(2025, 9, 12))
    feats = build_features(data, decision, hours)
    assert list(feats.columns) == feature_names(LOCS)
    assert len(feats) == 24
    # Newest run available at 07:00 UTC is the 00 UTC run (published 06 UTC).
    assert feats["weather_run_age_h"].iloc[0] == pytest.approx(7)
    assert (feats["day_offset"] == 2).all()
    assert feats["nuclear_unavailable_mw"].isna().all()


def test_future_data_does_not_change_features(data):
    decision = pd.Timestamp("2025-09-10T07:00Z")
    hours = day_hours(date(2025, 9, 12))
    poisoned_prices = {
        a: s.where(s.index < pd.Timestamp("2025-09-10T22:00Z"), 1e9) for a, s in data.prices.items()
    }
    _, w = synthetic()  # FeatureData empties its long weather table after init
    w.loc[w["available_at"] > decision, "value"] = 1e9
    poisoned = FeatureData(prices=poisoned_prices, weather=w, locations=LOCS)
    pd.testing.assert_frame_equal(
        build_features(data, decision, hours), build_features(poisoned, decision, hours)
    )


def test_long_weather_table_is_released_after_init(data):
    assert data.weather.empty and data.has_weather


def test_train_save_load_and_beat_baseline(data, tmp_path):
    rows = training_rows(data, date(2025, 7, 1), date(2025, 11, 15))
    model = train(rows, LOCS, pd.Timestamp("2025-10-15T00:00Z"), {"model": "synthetic"})
    model.save(tmp_path / "m")
    loaded = WeatherModel.load(tmp_path / "m", LOCS)
    assert loaded.manifest["sha256"]
    # 120 h runs published 6 h late reach D+4 and the first hours of D+5.
    assert set(loaded.manifest["conformal"]) == {"1", "2", "3", "4", "5"}
    assert set(loaded.quantiles) == {"p10", "p90"}
    cov = loaded.manifest["validation_coverage"]
    assert all(0.75 <= c <= 0.9 for c in cov.values()), cov

    raw = pd.DataFrame(
        {
            "valid_from": data.prices["FI"].index,
            "valid_to": data.prices["FI"].index + pd.Timedelta(hours=1),
            "price": data.prices["FI"].to_numpy(),
        }
    )
    test_first, test_last = date(2025, 11, 20), date(2025, 12, 10)
    ours = summarise(run_backtest(loaded.forecaster(data), data.prices["FI"], raw, test_first, test_last))
    base = summarise(
        run_backtest(
            lambda d, h: same_hour_last_week(data.prices["FI"], d, h),
            data.prices["FI"],
            raw,
            test_first,
            test_last,
        )
    )
    # Weather drives the synthetic prices, so the model must clearly win.
    assert (ours["mae_eur_mwh"] < base["mae_eur_mwh"] * 0.8).all()
    assert (ours["regret3_eur_mwh"] <= base["regret3_eur_mwh"] + 1e-9).all()

    preds = loaded.predict(
        build_features(data, pd.Timestamp("2025-11-20T08:00Z"), day_hours(date(2025, 11, 22)))
    )
    assert (preds["p10"] <= preds["p50"]).all() and (preds["p50"] <= preds["p90"]).all()


def test_load_refuses_tampered_or_mismatched(data, tmp_path):
    rows = training_rows(data, date(2025, 7, 1), date(2025, 9, 30))
    model = train(rows, LOCS, pd.Timestamp("2025-09-01T00:00Z"), {}, max_rounds=50)
    path = model.save(tmp_path / "m")
    with pytest.raises(ModelError, match="locations"):
        WeatherModel.load(path, ("helsinki",))
    (path / "model.txt").write_text((path / "model.txt").read_text() + "\n# tampered\n")
    with pytest.raises(ModelError, match="checksum"):
        WeatherModel.load(path)
    feats = build_features(data, pd.Timestamp("2025-09-10T07:00Z"), day_hours(date(2025, 9, 12)))
    with pytest.raises(ModelError, match="columns"):
        model.predict(feats[list(reversed(feats.columns))])


def test_training_rows_skip_published_days(data):
    rows = training_rows(data, date(2025, 8, 1), date(2025, 8, 3))
    assert set(rows["offset"]) == {1, 2, 3, 4, 5}
    # D+5: only the hours the 00 UTC run's 120 h still reach (until 00 UTC = 03 local).
    assert len(rows) == 3 * (4 * 24 + 3)
    assert not (rows["decision_time"] + timedelta(0)).isna().any()


def test_conformal_shift_is_an_order_statistic():
    scores = np.arange(1.0, 25.0)  # 24 scores 1..24
    # ceil(25 * 0.8) = 20 -> the 20th smallest, exactly a score, not an interpolation.
    assert conformal_shift(scores[::-1], 0.8) == 20.0
    assert conformal_shift(scores, 0.99) == 24.0  # rank beyond n: the largest score
    assert conformal_shift(np.array([-3.0, -1.0, -2.0]), 0.5) == -2.0


def test_christmas_season_is_a_holiday_only_for_new_models(data):
    rows = training_rows(data, date(2025, 7, 1), date(2025, 9, 30))
    model = train(rows, LOCS, pd.Timestamp("2025-09-01T00:00Z"), {}, max_rounds=50)
    assert model.manifest["holiday_calendar"]
    prices, weather = synthetic(days=40, start="2025-12-10T00:00Z")
    xmas = FeatureData(prices=prices, weather=weather, locations=LOCS)
    hours = day_hours(date(2025, 12, 29))  # a working day inside the season
    feats = build_features(xmas, pd.Timestamp("2025-12-27T08:00Z"), hours)
    assert (feats["is_holiday"] == 1).all()
    assert (official_holidays(hours) == 0).all()
    assert (
        build_features(xmas, pd.Timestamp("2025-12-27T08:00Z"), day_hours(date(2026, 1, 8)))["is_holiday"]
        .eq(0)
        .all()
    )
    # A model saved before the calendar sees the official holidays, as in its training.
    old = WeatherModel(
        model.booster, {k: v for k, v in model.manifest.items() if k != "holiday_calendar"}, model.quantiles
    )
    pd.testing.assert_frame_equal(old.predict(feats), model.predict(feats.assign(is_holiday=0.0)))
