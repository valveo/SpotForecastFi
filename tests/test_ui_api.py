"""Endpoints behind the web UI: accuracy, production, outages, status, and serving the app."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from spotforecast.api import accuracy
from spotforecast.api import app as app_module
from spotforecast.api.app import create_app, hourly_means
from tests.conftest import needs_db
from tests.test_outages import _store, outage_doc

H = timedelta(hours=1)


def _hours(start: datetime, n: int) -> list[datetime]:
    return [start + i * H for i in range(n)]


def test_summarise_leads_naive_and_cheapest():
    # Finnish day 2026-12-09 = 22:00Z on 8.12 .. 22:00Z on 9.12; the week before for the naive reference.
    day_start = datetime(2026, 12, 8, 22, tzinfo=UTC)
    hours = _hours(day_start - timedelta(days=7), 24 * 8)
    actual = [{"valid_from": h, "price_eur_mwh": float(i % 24) * 10} for i, h in enumerate(hours)]
    day = _hours(day_start, 24)
    # Lead 1: perfect ranking, every hour 1 c/kWh too high. Lead 2: hours reversed.
    lead1 = [
        {"lead_days": 1, "valid_from": h, "p10": i * 10.0 - 5, "p50": i * 10.0 + 10, "p90": i * 10.0 + 5}
        for i, h in enumerate(day)
    ]
    lead2 = [
        {"lead_days": 2, "valid_from": h, "p10": None, "p50": (23 - i) * 10.0, "p90": None}
        for i, h in enumerate(day)
    ]
    for r in lead1 + lead2:
        r |= {"issued_at": day_start - timedelta(days=r["lead_days"]), "model_version": "m1"}

    out = accuracy.summarise(actual, lead1 + lead2, day_start, cheapest_hours=3)

    l1, l2 = out["leads"]
    assert l1["lead_days"] == 1 and l1["hours"] == 24 and l1["days"] == 1
    assert l1["mae"] == pytest.approx(1.0) and l1["bias"] == pytest.approx(1.0)
    assert l1["naive_mae"] == pytest.approx(0.0)  # the synthetic price repeats every day
    assert l1["p10_p90_coverage"] == pytest.approx(1.0)  # actual is inside p10..p90
    assert l2["p10_p90_coverage"] is None
    assert out["cheapest"]["days"] == 1
    assert out["cheapest"]["hit_rate"] == pytest.approx(1.0)
    assert out["cheapest"]["mean_regret"] == pytest.approx(0.0)
    assert out["daily"] == [
        {"date": "2026-12-09", "hours": 24, "mae": 1.0, "cheapest_regret": 0.0, "cheapest_hit_rate": 1.0}
    ]
    assert len(out["hourly"]) == 24 and out["hourly"][0]["actual"] == 0.0 and out["hourly"][0]["p50"] == 1.0


def test_summarise_pairs_naive_hours_and_counts_ties_at_the_cutoff():
    day_start = datetime(2026, 12, 8, 22, tzinfo=UTC)
    day = _hours(day_start, 24)
    # Only the second half of the day has a week-old price for the naive reference.
    week_before = [{"valid_from": h - timedelta(days=7), "price_eur_mwh": 50.0} for h in day[12:]]
    # Hours 0-3 all cost 10 €/MWh: a four-way tie at the 3-hour cutoff.
    actual = week_before + [
        {"valid_from": h, "price_eur_mwh": 10.0 if i < 4 else 50.0 + i} for i, h in enumerate(day)
    ]
    # The forecast picks hours 1-3; they are as cheap as the cheapest 3, whichever tie wins.
    forecasts = [
        {
            "lead_days": 1,
            "valid_from": h,
            "p10": None,
            "p50": (0.0 if 1 <= i <= 3 else 100.0) + (0.0 if i < 12 else 1000.0),
            "p90": None,
            "issued_at": day_start - timedelta(days=1),
            "model_version": "m1",
        }
        for i, h in enumerate(day)
    ]
    out = accuracy.summarise(actual, forecasts, day_start, cheapest_hours=3)
    (l1,) = out["leads"]
    assert l1["paired_hours"] == 12
    second_half = [abs(1000.0 + 100.0 - (50.0 + i)) / 10 for i in range(12, 24)]
    assert l1["paired_mae"] == pytest.approx(sum(second_half) / 12, abs=1e-3)
    assert l1["mae"] != l1["paired_mae"]
    assert out["cheapest"]["hit_rate"] == pytest.approx(1.0)
    assert out["cheapest"]["mean_regret"] == pytest.approx(0.0)


def test_summarise_skips_incomplete_days_and_handles_dst():
    # 2026-10-25 is 25 hours long in Finland; 24 forecast hours are not a complete day.
    day_start = datetime(2026, 10, 24, 21, tzinfo=UTC)
    hours = _hours(day_start, 25)
    actual = [{"valid_from": h, "price_eur_mwh": 50.0} for h in hours]
    fc = [
        {
            "lead_days": 1,
            "valid_from": h,
            "p10": 40.0,
            "p50": 50.0,
            "p90": 60.0,
            "issued_at": day_start,
            "model_version": "m",
        }
        for h in hours[:24]
    ]
    out = accuracy.summarise(actual, fc, day_start)
    assert out["daily"] == [{"date": "2026-10-25", "hours": 24, "mae": 0.0}]
    assert out["cheapest"]["days"] == 0 and out["cheapest"]["mean_regret"] is None
    full = accuracy.summarise(actual, fc + [fc[0] | {"valid_from": hours[24]}], day_start)
    assert full["cheapest"]["days"] == 1


def test_summarise_empty():
    out = accuracy.summarise([], [], datetime(2026, 12, 1, tzinfo=UTC))
    assert out["leads"] == [] and out["cheapest"] is None and out["hourly"] == []


def test_hourly_means_are_time_weighted():
    t = datetime(2026, 12, 10, tzinfo=UTC)
    q = timedelta(minutes=15)
    rows = [
        {"metric": "wind_power_forecast", "valid_from": t + i * q, "valid_to": t + (i + 1) * q, "value": v}
        for i, v in enumerate([100, 200, 300, None])
    ]
    out = hourly_means(rows, {"wind_power_forecast": "wind_forecast"})
    assert out == {t: {"wind_forecast": 200.0}}


def _model(conn, version="m1", active=True):
    conn.execute(
        text(
            "INSERT INTO model_versions(version, origin, model_type, training_cutoff, feature_schema, "
            "artifact_path, sha256, active) VALUES (:v, 'release', 'weather', '2026-11-01Z', 'v1', '/m', 'x', :a)"
        ),
        {"v": version, "a": active},
    )


@needs_db
def test_metrics_counts_only_forecasts_from_before_the_auction(db):
    now = datetime(2026, 12, 10, 10, tzinfo=UTC)
    day_start = datetime(2026, 12, 8, 22, tzinfo=UTC)  # Finnish day 9.12
    early = datetime(2026, 12, 8, 9, tzinfo=UTC)  # 11:00 Finnish time on 8.12: lead 1
    late = datetime(2026, 12, 8, 11, tzinfo=UTC)  # 13:00: after the decision time
    with db.begin() as conn:
        _model(conn)
        prices = [
            {"f": h, "t": h + timedelta(minutes=15), "p": 100.0}
            for h0 in _hours(day_start - timedelta(days=7), 24 * 8)
            for h in (h0 + timedelta(minutes=15 * k) for k in range(4))
        ]
        conn.execute(
            text(
                "INSERT INTO market_prices(area, valid_from, valid_to, price_eur_mwh, received_at, source) "
                "VALUES ('FI', :f, :t, :p, now(), 'entsoe')"
            ),
            prices,
        )
        fc = [
            {"i": issued, "f": h, "t": h + H, "p": p}
            for issued, p in ((early, 110.0), (late, 100.0))
            for h in _hours(day_start, 24)
        ]
        conn.execute(
            text(
                "INSERT INTO price_forecasts(model_version, issued_at, valid_from, valid_to, p10, p50, p90) "
                "VALUES ('m1', :i, :f, :t, :p - 20, :p, :p + 20)"
            ),
            fc,
        )
    client = TestClient(create_app(db, clock=lambda: now))
    body = client.get("/api/v1/metrics", params={"days": 7}).json()
    lead = {x["lead_days"]: x for x in body["leads"]}
    assert set(lead) == {1}  # the 13:00 forecast is too late for lead 1 and too recent for lead 0
    assert lead[1]["hours"] == 24
    assert lead[1]["mae"] == pytest.approx(1.0)  # the 11:00 forecast (110), not the later perfect one
    assert lead[1]["naive_mae"] == pytest.approx(0.0)
    assert body["cheapest"]["days"] == 1
    assert client.get("/api/v1/metrics", params={"days": 0}).status_code == 422

    # The price chart draws the same lead-1 forecast over the confirmed prices.
    tl = client.get("/api/v1/timeline", params={"hours": 1, "past_hours": 48, "day_ahead": True}).json()
    earlier = tl["day_ahead_forecast"]
    assert len(earlier) == 24
    assert (
        earlier[0]["start"] == "2026-12-08T22:00:00+00:00"
        and earlier[0]["end"] == "2026-12-08T23:00:00+00:00"
    )
    assert {e["price_snt_kwh"] for e in earlier} == {11.0}  # the 11:00 run, not the later one
    assert earlier[0]["low_snt_kwh"] == 9.0 and earlier[0]["high_snt_kwh"] == 13.0
    assert earlier[0]["issued_at"] == "2026-12-08T09:00:00+00:00"
    plain = client.get("/api/v1/timeline", params={"hours": 1, "past_hours": 48}).json()
    assert "day_ahead_forecast" not in plain


@needs_db
def test_tied_forecasts_do_not_depend_on_the_active_model(db):
    from spotforecast.api.queries import latest_forecast, lead_forecasts

    issued = datetime(2026, 12, 8, 9, tzinfo=UTC)
    day_start = datetime(2026, 12, 8, 22, tzinfo=UTC)
    with db.begin() as conn:
        _model(conn, "m-a", active=True)
        _model(conn, "m-b", active=False)
        conn.execute(
            text(
                "INSERT INTO price_forecasts(model_version, issued_at, valid_from, valid_to, p50, status) "
                "VALUES (:v, :i, :f, :f + interval '1 hour', :p, 'ok')"
            ),
            [{"v": v, "i": issued, "f": day_start, "p": p} for v, p in (("m-a", 1.0), ("m-b", 2.0))],
        )

    def chosen():
        end = day_start + H
        with db.connect() as conn:
            latest = [r["model_version"] for r in latest_forecast(conn, day_start, end)]
            leads = [r["model_version"] for r in lead_forecasts(conn, day_start, end)]
        return latest, leads

    before = chosen()
    with db.begin() as conn:
        conn.execute(text("UPDATE model_versions SET active = (version = 'm-b')"))
    assert chosen() == before == (["m-a"], ["m-a"])


@needs_db
def test_production_and_outages(db):
    now = datetime(2026, 12, 10, 0, 20, tzinfo=UTC)
    t = datetime(2026, 12, 10, tzinfo=UTC)
    q = timedelta(minutes=15)
    with db.begin() as conn:
        rid = conn.execute(
            text(
                "INSERT INTO source_runs(source, dataset, retrieved_at, available_at, availability_basis, status) "
                "VALUES ('fingrid', '245', :t, :t, 'retrieved', 'ok') RETURNING id"
            ),
            {"t": t - H},
        ).scalar()
        newer = conn.execute(
            text(
                "INSERT INTO source_runs(source, dataset, retrieved_at, available_at, availability_basis, status) "
                "VALUES ('fingrid', '245', :t, :t, 'retrieved', 'ok') RETURNING id"
            ),
            {"t": t - q},
        ).scalar()
        rows = []
        for run, base in ((rid, 0), (newer, 1000)):
            for metric, value in (
                ("wind_power_forecast", 2000),
                ("consumption_forecast", 9000),
                ("solar_power_forecast", 0),
            ):
                for i in range(8):
                    rows.append(
                        {"r": run, "m": metric, "f": t + i * q, "t": t + (i + 1) * q, "v": value + base + i}
                    )
        conn.execute(
            text(
                "INSERT INTO input_forecasts(run_id, source, metric, area, retrieved_at, available_at, "
                "valid_from, valid_to, value, unit) VALUES (:r, 'fingrid', :m, 'FI', now(), now(), :f, :t, :v, 'MW')"
            ),
            rows,
        )
        conn.execute(
            text(
                "INSERT INTO observations(source, metric, area, valid_from, valid_to, value, unit, received_at) "
                "VALUES ('fingrid', 'wind_power', 'FI', :f, :t, 2500, 'MW', now())"
            ),
            {"f": t - H, "t": t - H + timedelta(minutes=3)},
        )
    _store(
        db,
        outage_doc(created="2026-12-01T10:00:00Z", start="2026-12-10T00:00Z", end="2026-12-12T00:00Z"),
        t - timedelta(days=9),
    )

    client = TestClient(create_app(db, clock=lambda: now))
    body = client.get("/api/v1/production/forecast", params={"hours": 3, "past_hours": 1}).json()
    items = body["production"]
    assert [i["start"] for i in items] == [(t + k * H).isoformat() for k in (-1, 0, 1, 2)]
    past, first, second = items[0], items[1], items[2]
    assert past["wind_actual"] == 2500 and past["wind_forecast"] is None and past["nuclear_unavailable"] == 0
    assert first["wind_forecast"] == pytest.approx(3001.5)  # newest version, mean of 4 quarters
    assert first["net_load_forecast"] == pytest.approx(10001.5 - 3001.5 - 1001.5)
    assert first["nuclear_unavailable"] == 1600
    assert second["wind_forecast"] == pytest.approx(3005.5)
    assert items[3]["wind_forecast"] is None and items[3]["net_load_forecast"] is None

    out = client.get("/api/v1/outages").json()["outages"]
    assert len(out) == 1
    o = out[0]
    assert o["unit_name"] == "OL3" or o["unit_name"] == "Olkiluoto 3"
    assert o["type"] == "nuclear" and o["kind"] == "forced" and o["ongoing"] is True
    assert o["unavailable_mw"] == 1600


@needs_db
def test_status(db):
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    with db.begin() as conn:
        _model(conn)
        for status, hours_ago in (("ok", 3), ("failed", 1)):
            conn.execute(
                text(
                    "INSERT INTO source_runs(source, dataset, retrieved_at, available_at, availability_basis, "
                    "status, error) VALUES ('entsoe', 'A44:FI', :t, :t, 'retrieved', :s, 'url?securityToken=x')"
                ),
                {"t": now - hours_ago * H, "s": status},
            )
        conn.execute(
            text(
                "INSERT INTO price_forecasts(model_version, issued_at, valid_from, valid_to, p50, status) "
                "VALUES ('m1', :i, :f, :t, 1, 'degraded')"
            ),
            {"i": now - H, "f": now, "t": now + H},
        )
        _model(conn, "m2", active=False)
        conn.execute(text("UPDATE model_versions SET artifact_path = '/data/models/local-residual-1'"))
        # m2 forecast Finnish days 11.12 and 12.12 in the latest run: lead days 1 and 2.
        for f in (now + 12 * H, now + 36 * H):
            conn.execute(
                text(
                    "INSERT INTO price_forecasts(model_version, issued_at, valid_from, valid_to, p50, status) "
                    "VALUES ('m2', :i, :f, :t, 1, 'ok')"
                ),
                {"i": now - H, "f": f, "t": f + H},
            )
    body = TestClient(create_app(db, clock=lambda: now)).get("/api/v1/status").json()
    (src,) = body["sources"]
    assert src["source"] == "entsoe:A44"
    assert src["last_status"] == "failed" and src["failed_24h"] == 1 and src["runs_24h"] == 2
    assert src["last_ok"] == (now - 3 * H).isoformat()
    assert "securityToken" not in str(body)
    assert body["models"][0]["version"] == "m1" and body["models"][0]["active"] is True
    by_version = {m["version"]: m for m in body["models"]}
    assert by_version["m2"]["name"] == "local-residual-1"
    assert by_version["m2"]["serves_lead_days"] == [1, 2]
    assert by_version["m1"]["serves_lead_days"] == []  # only baseline-degraded rows
    assert "/data/models" not in str(body)
    assert body["forecast_runs"][0]["degraded"] == 1


def test_serves_built_ui_or_explains(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "UI_DIR", tmp_path / "ui")
    client = TestClient(create_app(engine=object()))
    r = client.get("/")
    assert r.status_code == 503 and "npm run build" in r.text

    (tmp_path / "ui" / "assets").mkdir(parents=True)
    (tmp_path / "ui" / "index.html").write_text("<div id=app></div>")
    (tmp_path / "ui" / "assets" / "index-abc.js").write_text("console.log(1)")
    client = TestClient(create_app(engine=object()))
    assert client.get("/").text == "<div id=app></div>"
    assert client.get("/assets/index-abc.js").status_code == 200
    r = client.get("/settings", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"].endswith("#/settings")


def test_day_ahead_overlay_skips_hours_without_a_confirmed_price():
    from spotforecast.api.app import day_ahead_items

    t0 = datetime(2026, 12, 9, 0, tzinfo=UTC)
    q = timedelta(minutes=15)
    # Confirmed quarter-hours for 00:xx and 02:xx; hour 01 is missing in the source.
    confirmed = [
        {"valid_from": t0 + h * H + k * q, "valid_to": t0 + h * H + (k + 1) * q}
        for h in (0, 2)
        for k in range(4)
    ]
    forecasts = [
        {
            "lead_days": 1,
            "valid_from": t0 + h * H,
            "p10": 1.0,
            "p50": 2.0,
            "p90": 3.0,
            "model_version": "m1",
            "issued_at": t0 - timedelta(hours=12),
        }
        for h in range(3)
    ]
    starts = [i["start"] for i in day_ahead_items(forecasts, confirmed)]
    assert starts == [(t0).isoformat(), (t0 + 2 * H).isoformat()]
