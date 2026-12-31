from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from spotforecast.api.app import build_timeline, cheapest_periods, create_app
from spotforecast.features.weather_model import FeatureData
from spotforecast.forecast import service
from spotforecast.models.weather_model import train, training_rows
from tests.conftest import needs_db
from tests.test_weather_model import LOCS, synthetic

NOW = datetime(2025, 12, 10, 10, 20, tzinfo=UTC)  # 12:20 in Finland: tomorrow not yet published


def _insert_prices(conn, prices: dict[str, pd.Series], until: pd.Timestamp, quarter_from: pd.Timestamp):
    rows = []
    for area, s in prices.items():
        for t, v in s[s.index < until].items():
            if area == "FI" and t >= quarter_from:
                for q in range(4):
                    f = t + pd.Timedelta(minutes=15 * q)
                    rows.append({"a": area, "f": f, "t": f + pd.Timedelta(minutes=15), "p": float(v) + q})
            else:
                rows.append({"a": area, "f": t, "t": t + pd.Timedelta(hours=1), "p": float(v)})
    conn.execute(
        text(
            "INSERT INTO market_prices(area, valid_from, valid_to, price_eur_mwh, received_at, source) "
            "VALUES (:a, :f, :t, :p, now(), 'entsoe')"
        ),
        rows,
    )


def _insert_weather(conn, weather: pd.DataFrame, since: pd.Timestamp):
    for run, g in weather[weather["issued_at"] >= since].groupby("issued_at"):
        rid = conn.execute(
            text(
                "INSERT INTO source_runs(source, dataset, retrieved_at, issued_at, available_at, "
                "availability_basis, status) VALUES ('open-meteo:ecmwf_ifs', :d, now(), :i, :av, "
                "'model_run_plus_delay', 'ok') RETURNING id"
            ),
            {"d": str(run), "i": run, "av": run + pd.Timedelta(hours=6)},
        ).scalar()
        conn.execute(
            text(
                "INSERT INTO input_forecasts(run_id, source, metric, area, issued_at, retrieved_at, available_at, "
                "valid_from, valid_to, value, unit) VALUES (:r, 'open-meteo:ecmwf_ifs', :m, :l, :i, now(), :av, "
                ":f, :t, :v, 'x')"
            ),
            [
                {
                    "r": rid,
                    "m": x.variable,
                    "l": x.location,
                    "i": run,
                    "av": run + pd.Timedelta(hours=6),
                    "f": x.valid_from,
                    "t": x.valid_from + pd.Timedelta(hours=1),
                    "v": float(x.value),
                }
                for x in g.itertuples()
            ],
        )


@pytest.fixture
def seeded(db):
    prices, weather = synthetic(days=200, start="2025-06-01T00:00Z")
    # Confirmed through today (Finnish day 10.12 ends 22:00 UTC).
    with db.begin() as conn:
        _insert_prices(conn, prices, pd.Timestamp("2025-12-10T22:00Z"), pd.Timestamp("2025-12-08T22:00Z"))
        _insert_weather(conn, weather, pd.Timestamp("2025-12-07T00:00Z"))
    return db, prices, weather


def test_target_hours_start_after_confirmed():
    now = pd.Timestamp(NOW)
    hours = service.target_hours(pd.Timestamp("2025-12-10T22:00Z"), now, 72)
    assert hours[0] == pd.Timestamp("2025-12-10T22:00Z")
    assert hours[-1] == pd.Timestamp("2025-12-13T10:00Z")
    # Without confirmed prices the current hour is forecast as well.
    assert service.target_hours(None, now, 72)[0] == pd.Timestamp("2025-12-10T10:00Z")


@needs_db
def test_baseline_forecast_when_no_model(seeded, tmp_path):
    db, _, _ = seeded
    settings = service.ForecasterSettings(models_dir=tmp_path, locations=LOCS)
    n = service.run_once(db, settings, NOW)
    assert n == 61
    assert service.run_once(db, settings, NOW) == 61  # same hour: nothing duplicated
    with db.connect() as conn:
        rows = conn.execute(
            text("SELECT status, model_version, count(*) FROM price_forecasts GROUP BY 1, 2")
        ).all()
        active = conn.execute(text("SELECT version FROM model_versions WHERE active")).scalar()
    assert rows == [("degraded", "baseline-median-4w", 61)]
    assert active == "baseline-median-4w"


@needs_db
def test_model_forecast_and_api(seeded, tmp_path):
    db, prices, weather = seeded
    data = FeatureData(prices=prices, weather=weather, locations=LOCS)
    rows = training_rows(data, date(2025, 7, 1), date(2025, 11, 20))
    train(rows, LOCS, pd.Timestamp("2025-10-20T00:00Z"), {"model": "ecmwf_ifs"}, max_rounds=200).save(
        tmp_path / "local-1"
    )
    # A second local model (a copy, so the same version) claiming a better D+3: the
    # per-lead-day path must still store one active version and valid rows.
    import json
    import shutil

    shutil.copytree(tmp_path / "local-1", tmp_path / "local-2")
    m2 = json.loads((tmp_path / "local-2" / "manifest.json").read_text())
    m1 = json.loads((tmp_path / "local-1" / "manifest.json").read_text())
    m1["metrics"] = {"by_model": {"weather": {"1": {"regret3_eur_mwh": 1}, "3": {"regret3_eur_mwh": 9}}}}
    m2["metrics"] = {"by_model": {"weather": {"1": {"regret3_eur_mwh": 9}, "3": {"regret3_eur_mwh": 1}}}}
    (tmp_path / "local-1" / "manifest.json").write_text(json.dumps(m1))
    (tmp_path / "local-2" / "manifest.json").write_text(json.dumps(m2))
    settings = service.ForecasterSettings(models_dir=tmp_path, locations=LOCS)
    service.run_once(db, settings, NOW)
    with db.connect() as conn:
        active = conn.execute(text("SELECT count(*) FROM model_versions WHERE active")).scalar()
    assert active == 1
    with db.connect() as conn:
        statuses = dict(conn.execute(text("SELECT status, count(*) FROM price_forecasts GROUP BY 1")).all())
    assert statuses.get("ok", 0) > 40

    client = TestClient(create_app(db, clock=lambda: NOW))
    health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["active_model"].startswith("weather-")
    model_row = next(m for m in client.get("/api/v1/status").json()["models"] if m["active"])
    # Trained without a backtest: no per-day acceptance, so the legacy D+1..D+3.
    assert model_row["accepted_offsets"] == [1, 2, 3]
    assert set(model_row["validation_coverage"]) >= {"1", "2", "3"}

    tl = client.get("/api/v1/timeline", params={"hours": 48}).json()["timeline"]
    states = [i["state"] for i in tl]
    assert states[0] == "confirmed" and "forecast" in states
    first_forecast = next(i for i in tl if i["state"] != "confirmed")
    assert first_forecast["start"] == "2025-12-10T22:00:00+00:00"
    # Confirmed quarter-hours are kept at their own resolution.
    assert tl[0]["end"] == "2025-12-10T10:15:00+00:00"
    assert first_forecast["low_snt_kwh"] <= first_forecast["price_snt_kwh"] <= first_forecast["high_snt_kwh"]

    fc = client.get("/api/v1/forecast").json()["forecast"]
    assert all(f["p50_snt_kwh"] is not None for f in fc)

    cp = client.get("/api/v1/cheap-periods", params={"hours": 3, "within": 48}).json()["periods"]
    assert len(cp) == 3
    starts = [pd.Timestamp(p["start"]) for p in cp]
    ends = [pd.Timestamp(p["end"]) for p in cp]
    assert all(e - s == pd.Timedelta(hours=3) for s, e in zip(starts, ends, strict=True))

    ha = client.get("/api/v1/ha/sensor").json()
    assert ha["unit_of_measurement"] == "c/kWh"
    assert ha["price_state"] == "confirmed"
    assert isinstance(ha["state"], float)
    assert ha["cheapest_start"] is not None

    prices_resp = client.get(
        "/api/v1/prices", params={"start": "2025-12-10T00:00:00Z", "end": "2025-12-10T01:00:00Z"}
    )
    assert len(prices_resp.json()["prices"]) == 4
    assert (
        client.get(
            "/api/v1/prices", params={"start": "2025-12-10T00:00:00", "end": "2025-12-11T00:00:00"}
        ).status_code
        == 422
    )


def test_stale_forecast_state():
    now = NOW
    old = now - timedelta(hours=5)
    fc = [
        {
            "valid_from": now + timedelta(hours=1),
            "valid_to": now + timedelta(hours=2),
            "p10": 1.0,
            "p50": 2.0,
            "p90": 3.0,
            "status": "ok",
            "issued_at": old,
            "model_version": "m",
        }
    ]
    assert build_timeline([], fc, now)[0]["state"] == "stale"


def test_cheapest_periods_weighted_and_non_overlapping():
    base = pd.Timestamp("2025-12-10T00:00Z")
    tl = []
    for i, p in enumerate([50, 10, 10, 10, 50, 50, 20, 20, 20, 50]):
        s = base + pd.Timedelta(hours=i)
        tl.append(
            {
                "start": s.isoformat(),
                "end": (s + pd.Timedelta(hours=1)).isoformat(),
                "price_eur_mwh": float(p),
                "state": "confirmed",
            }
        )
    periods = cheapest_periods(tl, 3, 2)
    assert [p["mean_price_eur_mwh"] for p in periods] == [10.0, 20.0]
    assert np.isclose(periods[0]["mean_price_snt_kwh"], 1.0)


def _quarters(start: pd.Timestamp, prices: list[float]) -> list[dict]:
    return [
        {
            "start": (start + pd.Timedelta(minutes=15 * i)).isoformat(),
            "end": (start + pd.Timedelta(minutes=15 * (i + 1))).isoformat(),
            "price_eur_mwh": p,
            "state": "confirmed",
        }
        for i, p in enumerate(prices)
    ]


def test_cheapest_period_does_not_start_in_the_past():
    # Issue #87: at 10:07 the 10:00 quarter is running; a window may not start there.
    start = pd.Timestamp("2026-12-22T10:00Z")
    tl = _quarters(start, [0.0] * 3 + [100.0] * 13)
    assert cheapest_periods(tl, 3, 1)[0]["start"] == "2026-12-22T10:00:00+00:00"  # no `not_before`
    (period,) = cheapest_periods(tl, 3, 1, not_before=datetime(2026, 12, 22, 10, 7, tzinfo=UTC))
    assert period["start"] == "2026-12-22T10:15:00+00:00"
    assert period["end"] == "2026-12-22T13:15:00+00:00"
    assert period["mean_price_snt_kwh"] == pytest.approx(25 / 3)
    # A start exactly at now is still eligible.
    (at_now,) = cheapest_periods(tl, 3, 1, not_before=datetime(2026, 12, 22, 10, 0, tzinfo=UTC))
    assert at_now["start"] == "2026-12-22T10:00:00+00:00"
    # No complete future window: nothing, rather than a past or partial one.
    assert cheapest_periods(tl, 4, 1, not_before=datetime(2026, 12, 22, 10, 7, tzinfo=UTC)) == []


@needs_db
def test_continuity_uses_new_prices_before_the_conservative_publication_time(seeded, tmp_path):
    db, prices, _ = seeded
    # 14:07 in Finland: tomorrow's prices are in, although backtests count on them from 14:30.
    now = datetime(2025, 12, 10, 12, 7, tzinfo=UTC)
    end = pd.Timestamp("2025-12-11T22:00Z")
    fi = prices["FI"]
    tomorrow = fi[(fi.index >= pd.Timestamp("2025-12-10T22:00Z")) & (fi.index < end)]
    with db.begin() as conn:
        _insert_prices(conn, {"FI": tomorrow}, end, end)  # hourly rows
    settings = service.ForecasterSettings(models_dir=tmp_path, locations=LOCS, continuity_tau_hours=12)
    service.run_once(db, settings, now)
    with db.connect() as conn:
        first = conn.execute(
            text("SELECT valid_from, p50 FROM price_forecasts ORDER BY valid_from LIMIT 1")
        ).one()
    assert first.valid_from == end
    assert float(first.p50) == pytest.approx(float(tomorrow.iloc[-1]), abs=0.01)
