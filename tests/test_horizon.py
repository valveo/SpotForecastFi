"""Five-day horizon, quantile models and per-lead-day acceptance (PLAN.md phase 6)."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from spotforecast.evaluation.acceptance import acceptance_manifest, accepted_offsets, evaluate_offsets
from spotforecast.evaluation.backtest import decision_times
from spotforecast.features.weather_model import FeatureData, build_features
from spotforecast.forecast import service
from spotforecast.models import release
from spotforecast.models.weather_model import QUANTILE_FILES, WeatherModel, train, training_rows
from spotforecast.timeutil import day_hours
from tests.test_weather_model import LOCS, synthetic


def _run(issued: str, hours: int, value: float) -> pd.DataFrame:
    run = pd.Timestamp(issued)
    valid = pd.date_range(run, periods=hours, freq="h")
    return pd.DataFrame(
        [
            {
                "issued_at": run,
                "available_at": run + pd.Timedelta(hours=6),
                "location": loc,
                "variable": var,
                "valid_from": t,
                "value": value,
            }
            for loc in LOCS
            for var in ("temperature_2m", "wind_speed_100m")
            for t in valid
        ]
    )


def test_each_hour_uses_the_newest_run_that_covers_it():
    # 00 UTC run reaches 120 h; the newer 06 UTC run only 90 h (as ECMWF's 06/18 runs).
    weather = pd.concat([_run("2025-09-10T00:00Z", 120, 1.0), _run("2025-09-10T06:00Z", 90, 2.0)])
    # Only FI prices: a missing neighbour area must not break the features.
    prices = {"FI": pd.Series(50.0, pd.date_range("2025-08-01T00:00Z", "2025-09-11T00:00Z", freq="h"))}
    data = FeatureData(prices=prices, weather=weather, locations=LOCS)
    decision = pd.Timestamp("2025-09-10T13:00Z")  # both runs available
    hours = pd.date_range("2025-09-13T20:00Z", "2025-09-15T04:00Z", freq="h")
    f = build_features(data, decision, hours)
    newer = hours < pd.Timestamp("2025-09-14T00:00Z")  # 06 UTC + 90 h
    older = ~newer & (hours < pd.Timestamp("2025-09-15T00:00Z"))  # 00 UTC + 120 h
    assert (f.loc[newer, "temp_mean"] == 2.0).all() and (f.loc[newer, "weather_run_age_h"] == 7).all()
    assert (f.loc[older, "temp_mean"] == 1.0).all() and (f.loc[older, "weather_run_age_h"] == 13).all()
    assert f.loc[hours >= pd.Timestamp("2025-09-15T00:00Z"), "temp_mean"].isna().all()


def _row(hit, mae, regret, days=60):
    return {"common_days": days, "cheapest_hit_3": hit, "mae_eur_mwh": mae, "regret3_eur_mwh": regret}


def test_acceptance_per_lead_day():
    good, bad, base = _row(0.8, 20, 4), _row(0.6, 40, 9), _row(0.7, 30, 6)
    metrics = {
        "by_model": {
            "weather": {"1": good, "2": good, "3": good, "4": bad, "5": good | {"common_days": 5}},
            "last-week": {str(o): base for o in range(1, 6)},
        }
    }
    by = evaluate_offsets(metrics)
    assert [o for o, a in by.items() if a.accepted] == [1, 2, 3]
    block = acceptance_manifest(metrics)
    assert block["accepted"] and block["accepted_offsets"] == [1, 2, 3]
    assert accepted_offsets({"acceptance": block}) == (1, 2, 3)
    assert accepted_offsets({}) is None  # older model: no per-day acceptance


@pytest.fixture(scope="module")
def trained(tmp_path_factory):
    prices, weather = synthetic(days=200)
    data = FeatureData(prices=prices, weather=weather, locations=LOCS)
    rows = training_rows(data, date(2025, 7, 1), date(2025, 11, 15))
    model = train(rows, LOCS, pd.Timestamp("2025-10-15T00:00Z"), {}, max_rounds=200)
    return data, model.save(tmp_path_factory.mktemp("m") / "local-1")


def test_quantile_models_round_trip_and_release_archive(trained, tmp_path):
    data, path = trained
    model = WeatherModel.load(path, LOCS)
    assert model.manifest["model_type"] == "lightgbm-quantile"
    feats = build_features(data, pd.Timestamp("2025-11-20T08:00Z"), day_hours(date(2025, 11, 24)))
    p = model.predict(feats)
    assert p["p50"].notna().all() and (p["p10"] <= p["p50"]).all() and (p["p50"] <= p["p90"]).all()
    # Hours without weather are never guessed.
    far = build_features(data, pd.Timestamp("2025-11-20T08:00Z"), day_hours(date(2025, 11, 26)))
    assert model.predict(far)["p50"].isna().all()

    archive = release.package(path, tmp_path / "dist")
    out = tmp_path / "x"
    release.extract(archive, out)
    assert {p.name for p in out.iterdir()} == {"model.txt", "manifest.json", *QUANTILE_FILES.values()}
    assert WeatherModel.load(out, LOCS).quantiles.keys() == {"p10", "p90"}

    (out / QUANTILE_FILES["p90"]).unlink()
    with pytest.raises(Exception, match="missing"):
        WeatherModel.load(out, LOCS)


def test_forecaster_extends_to_accepted_lead_days(trained):
    data, path = trained
    model = WeatherModel.load(path, LOCS)
    now = pd.Timestamp("2025-11-20T08:00Z")  # 10:00 local, 00 UTC run available
    hours = service.target_hours(pd.Timestamp("2025-11-20T22:00Z"), now, 72)

    def frame(offsets):
        model.manifest["acceptance"] = {"accepted_offsets": offsets}
        return service.forecast_frame(data, model, now, hours)[0]

    ok = frame([1, 2, 3, 4, 5])
    local_day = ok.index.tz_convert("Europe/Helsinki").date
    # D+4 (24.11) fully forecast by the model, beyond the 72 h baseline horizon.
    d4 = ok[local_day == date(2025, 11, 24)]
    assert len(d4) == 24 and (d4["status"] == "ok").all()
    # D+5 only as far as the 120 h run reaches; nothing after it.
    assert ok.index.max() < pd.Timestamp("2025-11-25T00:00Z")
    assert ok.loc[ok.index > hours[-1], "status"].eq("ok").all()

    only12 = frame([1, 2])
    days = set(only12.index.tz_convert("Europe/Helsinki").date)
    assert date(2025, 11, 24) not in days  # not accepted: not shown
    d3 = only12[only12.index.tz_convert("Europe/Helsinki").date == date(2025, 11, 23)]
    assert len(d3) and (d3["status"] == "degraded").all()  # within 72 h: baseline fallback
    assert np.isnan(d3["p10"]).all()


def test_residual_target_corrects_a_level_shift():
    """Training at one price level, testing 40 €/MWh higher: the residual model keeps up."""
    prices, weather = synthetic(days=220)
    shifted = {a: s.where(s.index < pd.Timestamp("2025-11-01T00:00Z"), s + 40) for a, s in prices.items()}
    data = FeatureData(prices=shifted, weather=weather, locations=LOCS)
    rows = training_rows(data, date(2025, 7, 1), date(2025, 10, 20))
    valid_from = pd.Timestamp("2025-09-20T00:00Z")
    level = train(rows, LOCS, valid_from, {}, max_rounds=200)
    resid = train(rows, LOCS, valid_from, {}, max_rounds=200, target="residual")
    assert resid.manifest["target"] == "residual" and level.manifest["target"] == "level"
    bias = {}
    for name, m in (("level", level), ("residual", resid)):
        errs = []
        for day in range(5):
            decision = pd.Timestamp("2025-12-05T08:00Z") + pd.Timedelta(days=day)
            hours = day_hours(decision.date() + pd.Timedelta(days=2))
            p = m.predict(build_features(data, decision, hours))["p50"]
            errs.append((p - shifted["FI"].reindex(hours)).mean())
        bias[name] = float(np.mean(errs))
    assert bias["level"] < -20  # stuck at the old level
    assert abs(bias["residual"]) < 10, bias


def test_scaled_target_follows_a_rise_in_volatility():
    """Training at one price swing, testing with the swing tripled: the scaled model's
    daily range follows more closely than the residual model's."""
    prices, weather = synthetic(days=220)
    cut = pd.Timestamp("2025-11-01T00:00Z")

    def louder(s):
        daily = s.groupby(s.index.floor("D")).transform("mean")
        return s.where(s.index < cut, daily + 3 * (s - daily))

    loud = {a: louder(s) for a, s in prices.items()}
    data = FeatureData(prices=loud, weather=weather, locations=LOCS)
    rows = training_rows(data, date(2025, 7, 1), date(2025, 10, 20))
    valid_from = pd.Timestamp("2025-09-20T00:00Z")
    resid = train(rows, LOCS, valid_from, {}, max_rounds=200, target="residual")
    scaled = train(rows, LOCS, valid_from, {}, max_rounds=200, target="scaled")
    assert scaled.manifest["target"] == "scaled"
    ratio = {}
    for name, m in (("residual", resid), ("scaled", scaled)):
        r = []
        for day in range(5):
            decision = pd.Timestamp("2025-12-05T08:00Z") + pd.Timedelta(days=day)
            hours = day_hours(decision.date() + pd.Timedelta(days=1))
            band = m.predict(build_features(data, decision, hours))
            actual = loud["FI"].reindex(hours)
            r.append((band["p50"].max() - band["p50"].min()) / (actual.max() - actual.min()))
            assert (band["p10"] <= band["p50"]).all() and (band["p50"] <= band["p90"]).all()
        ratio[name] = float(np.mean(r))
    assert abs(ratio["scaled"] - 1) < abs(ratio["residual"] - 1) / 2, ratio


def test_local_model_order_ignores_directory_names(trained, tmp_path):
    import json
    import shutil

    _, path = trained
    models = tmp_path / "models"

    def copy(name, trained_at, accepted):
        d = models / name
        shutil.copytree(path, d)
        m = json.loads((d / "manifest.json").read_text())
        m["trained_at"] = trained_at
        m["acceptance"] = {} if accepted is None else {"accepted": accepted}
        (d / "manifest.json").write_text(json.dumps(m))

    copy("local-20261212T0415", "2026-12-12T04:15:00+00:00", True)
    copy("zzz-experiment", "2026-12-12T05:00:00+00:00", False)  # sorts high, newer, rejected
    copy("local-old", "2026-11-01T00:00:00+00:00", None)
    order = [p.name for p in service.model_candidates(service.ForecasterSettings(models_dir=models))]
    assert order == ["local-20261212T0415", "local-old", "zzz-experiment"]


def test_each_lead_day_uses_the_model_with_the_lowest_regret(trained):
    import copy

    data, path = trained
    a, b = WeatherModel.load(path, LOCS), WeatherModel.load(path, LOCS)
    b.manifest = copy.deepcopy(b.manifest) | {"sha256": "b" * 64}

    def metrics(regrets):
        return {"by_model": {"weather": {str(o): {"regret3_eur_mwh": r} for o, r in regrets.items()}}}

    # a ("residual"): better on D+1-2; b ("level"): better on D+3-5, a rejected on D+5.
    a.manifest["metrics"] = metrics({1: 4.9, 2: 5.7, 3: 8.3, 4: 8.0, 5: 1.0})
    a.manifest["acceptance"] = {"accepted": True, "accepted_offsets": [1, 2, 3, 4]}
    b.manifest["metrics"] = metrics({1: 8.0, 2: 8.1, 3: 6.8, 4: 7.2, 5: 9.5})
    b.manifest["acceptance"] = {"accepted": True, "accepted_offsets": [1, 2, 3, 4, 5]}
    chosen = service.assign_models([a, b])
    assert {o: m is a for o, m in chosen.items()} == {0: True, 1: True, 2: True, 3: False, 4: False, 5: False}

    now = pd.Timestamp("2025-11-20T08:00Z")
    hours = service.target_hours(pd.Timestamp("2025-11-20T22:00Z"), now, 72)
    frame, primary = service.forecast_frame(data, chosen, now, hours)
    assert primary == service.model_version(a)
    local_day = frame.index.tz_convert("Europe/Helsinki").date
    assert (frame.loc[local_day == date(2025, 11, 21), "version"] == service.model_version(a)).all()
    assert (frame.loc[local_day == date(2025, 11, 24), "version"] == service.model_version(b)).all()
    assert (frame.loc[frame["status"] != "ok", "version"] == service.BASELINE_VERSION).all()


def test_recent_error_calibration_shifts_the_level_and_recalibrates_the_band(trained):
    from spotforecast.models.bias import recent_calibration, recent_shift

    data, path = trained
    model = WeatherModel.load(path, LOCS)
    model.manifest["acceptance"] = {"accepted_offsets": [1, 2, 3]}
    now = pd.Timestamp("2025-11-20T08:00Z")
    hours = service.target_hours(pd.Timestamp("2025-11-20T22:00Z"), now, 72)
    plain, _ = service.forecast_frame(data, model, now, hours)
    fixed, _ = service.forecast_frame(data, model, now, hours, correction_days=7)
    fi = data.prices["FI"]
    shift = recent_shift(model.forecaster(data), fi, now, 7)
    cal = recent_calibration(service._band(model, data), fi, now, (1, 2, 3), 7)
    assert shift != 0.0 and abs(cal.shift - shift) < 1e-9
    version = service.model_version(model)
    assert fixed.attrs["level_shift"] == {version: round(shift, 2)}
    assert set(fixed.attrs["band_adjust"][version]) == {1, 2, 3}
    ok = plain["status"] == "ok"
    assert np.allclose(plain.loc[ok, "p50"] - shift, fixed.loc[ok, "p50"])
    offsets = pd.Series(
        [(d - date(2025, 11, 20)).days for d in fixed.index[ok].tz_convert("Europe/Helsinki").date],
        index=fixed.index[ok],
    )
    expected = cal.apply(plain.loc[ok], offsets)
    assert np.allclose(expected["p10"], fixed.loc[ok, "p10"])
    assert np.allclose(expected["p90"], fixed.loc[ok, "p90"])
    assert (fixed.loc[ok, "p10"] <= fixed.loc[ok, "p50"]).all()
    assert (fixed.loc[ok, "p50"] <= fixed.loc[ok, "p90"]).all()
    # Baseline hours (no model) are not shifted.
    assert plain.loc[~ok, "p50"].equals(fixed.loc[~ok, "p50"])


def test_calibration_widens_a_band_that_is_too_narrow():
    from spotforecast.models.bias import band_coverage, recent_calibration

    hours = pd.date_range("2026-09-01T00:00Z", "2026-11-30T00:00Z", freq="h")
    rng = np.random.default_rng(1)
    hourly = pd.Series(60 + rng.normal(0, 20, len(hours)), index=hours)

    def narrow(issued, hrs):  # right level, band far too narrow (+-2 around 60)
        return pd.DataFrame({"p10": 58.0, "p50": 60.0, "p90": 62.0}, index=hrs)

    (decision,) = decision_times(date(2026, 11, 1), date(2026, 11, 1))
    cal = recent_calibration(narrow, hourly, decision, (1, 2), window_days=14)
    assert cal.days == {1: 14, 2: 14}
    assert cal.lower[1] > 15 and cal.upper[1] > 15  # about 1.28 sigma - 2
    stats = band_coverage(narrow, hourly, date(2026, 10, 1), date(2026, 11, 20), (1, 2))
    assert stats["plain"]["1"]["coverage"] < 0.2
    assert 0.72 < stats["calibrated"]["1"]["coverage"] < 0.88


def test_linear_calibration_stretches_peaks_that_shift_cannot():
    from spotforecast.models.bias import band_coverage, recent_calibration

    hours = pd.date_range("2026-09-01T00:00Z", "2026-11-30T00:00Z", freq="h")
    rng = np.random.default_rng(2)
    shape = pd.Series(10 * np.sin(np.arange(len(hours)) / 24 * 2 * np.pi), index=hours)
    hourly = 80 + 2 * shape + rng.normal(0, 2, len(hours))  # actual swings twice as wide

    def flat(issued, hrs):  # right shape, half the amplitude, 30 too low
        p50 = 50 + shape.reindex(hrs)
        return pd.DataFrame({"p10": p50 - 5, "p50": p50, "p90": p50 + 5})

    (decision,) = decision_times(date(2026, 11, 1), date(2026, 11, 1))
    lin = recent_calibration(flat, hourly, decision, (1,), 14, mode="linear")
    assert abs(lin.scale - 2) < 0.1
    stats = band_coverage(
        flat,
        hourly,
        date(2026, 10, 1),
        date(2026, 11, 20),
        (1,),
        {"shift": ("shift", 14), "linear": ("linear", 14)},
    )
    assert abs(stats["shift"]["1"]["bias_eur_mwh"]) < 1 and abs(stats["linear"]["1"]["bias_eur_mwh"]) < 1
    assert stats["shift"]["1"]["peak_error_eur_mwh"] < -8  # shift misses the peaks
    assert abs(stats["linear"]["1"]["peak_error_eur_mwh"]) < 3
    assert stats["linear"]["1"]["mae_eur_mwh"] < stats["shift"]["1"]["mae_eur_mwh"] / 2


def test_anchor_removes_the_step_after_the_last_known_hours():
    from spotforecast.models.bias import band_coverage, recent_calibration

    hours = pd.date_range("2026-09-01T00:00Z", "2026-11-30T00:00Z", freq="h")
    # Level jumps by +40 on 2026-11-01 and stays: a 14-day shift lags behind.
    hourly = pd.Series(np.where(hours >= pd.Timestamp("2026-10-31T22:00Z"), 100.0, 60.0), index=hours)

    def model(issued, hrs):
        return pd.DataFrame({"p10": 50.0, "p50": 60.0, "p90": 70.0}, index=hrs)

    (decision,) = decision_times(date(2026, 11, 3), date(2026, 11, 3))
    plain = recent_calibration(model, hourly, decision, (1,), 14)
    anchored = recent_calibration(model, hourly, decision, (1,), 14, anchor_tau=24)
    assert anchored.anchor > 30 and anchored.anchor_from is not None
    day = day_hours(date(2026, 11, 4))
    rows = model(decision, day)
    offsets = pd.Series(1, index=day)
    first = day[0]
    assert anchored.apply(rows, offsets).loc[first, "p50"] > plain.apply(rows, offsets).loc[first, "p50"] + 25
    stats = band_coverage(
        model,
        hourly,
        date(2026, 11, 2),
        date(2026, 11, 8),
        (1,),
        {"s": ("shift", 14), "a": ("shift", 14, 24)},
    )
    assert stats["a"]["1"]["start_mae_eur_mwh"] < stats["s"]["1"]["start_mae_eur_mwh"] / 2


def test_continuity_starts_the_forecast_from_the_last_confirmed_price():
    hours = pd.date_range("2026-12-20T22:00Z", periods=48, freq="h")
    frame = pd.DataFrame({"p10": 40.0, "p50": 50.0, "p90": 60.0, "status": "ok"}, index=hours)
    known = pd.Series(
        [70.0, 80.0], index=[hours[0] - pd.Timedelta(hours=2), hours[0] - pd.Timedelta(hours=1)]
    )
    gap = service.continuity(frame, known, tau=12)
    assert gap == 30.0
    assert frame.loc[hours[0], "p50"] == 80.0  # no step at the boundary
    assert frame.loc[hours[0], "p10"] == 70.0 and frame.loc[hours[0], "p90"] == 90.0
    assert abs(frame.loc[hours[12], "p50"] - (50 + 30 * np.exp(-1))) < 1e-9
    assert abs(frame.loc[hours[-1], "p50"] - 50.0) < 1.0  # nearly back to the model's level


def test_continuity_needs_the_forecast_to_follow_the_last_known_hour():
    hours = pd.date_range("2026-12-20T22:00Z", periods=24, freq="h")
    frame = pd.DataFrame({"p10": 40.0, "p50": 50.0, "p90": 60.0, "status": "ok"}, index=hours)
    gap_hour = pd.Series([80.0], index=[hours[0] - pd.Timedelta(hours=3)])
    assert service.continuity(frame, gap_hour, tau=12) is None
    assert (
        service.continuity(frame, pd.Series([80.0], index=[hours[0] - pd.Timedelta(hours=1)]), tau=0) is None
    )
    assert (frame["p50"] == 50.0).all()


def test_continuity_keeps_the_publication_rule_unless_told_what_was_received():
    idx = pd.date_range("2026-11-01T22:00Z", "2026-12-30T22:00Z", freq="h", inclusive="left")
    fi = pd.Series(50.0, index=idx)
    fi.iloc[-1] = 90.0
    data = FeatureData(prices={"FI": fi}, weather=pd.DataFrame(), locations=())
    now = pd.Timestamp("2026-12-29T12:07Z")  # 14:07 in Finland, before the 14:30 rule
    end = idx[-1] + pd.Timedelta(hours=1)
    hours = service.target_hours(end, now, 72)
    hindcast, _ = service.forecast_frame(data, None, now, hours, continuity_tau=12)
    assert hindcast.attrs["continuity_gap"] is None
    live, _ = service.forecast_frame(data, None, now, hours, continuity_tau=12, confirmed_until=end)
    assert live.attrs["continuity_gap"] == 40.0 and live["p50"].iloc[0] == 90.0
    # Only the start changes: later hours differ by the fading gap alone.
    weight = np.exp(-np.arange(len(hours)) / 12)
    assert np.allclose(live["p50"] - hindcast["p50"], 40.0 * weight)
