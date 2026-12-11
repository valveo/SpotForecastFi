"""Dated VAT rates, the VAT-on-negative setting and the site time zone, through the API."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from spotforecast.api import accuracy
from spotforecast.api.app import create_app
from spotforecast.pricing import rates
from spotforecast.pricing.rates import RateInput, RatesInput, default_vat_rows
from tests.conftest import needs_db

AUTH = {"Authorization": "Bearer t0ken"}


@pytest.fixture
def vat_db(db):
    yield db
    # Put the migration's Finnish defaults back for the other tests.
    with db.begin() as conn:
        rows = [RateInput(valid_from=r.valid_from, value=r.value, note=r.note) for r in default_vat_rows()]
        rates.replace(conn, RatesInput(rates=rows), datetime.now(UTC))


@needs_db
def test_vat_rates_api(vat_db):
    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    client = TestClient(create_app(vat_db, clock=lambda: now, admin_token="t0ken"))
    body = client.get("/api/v1/rates/vat").json()
    assert [r["value"] for r in body["rates"]] == [24.0, 10.0, 24.0, 25.5]
    assert body["rates"][1]["valid_from"] == "2022-11-30T22:00:00+00:00"  # midnight in Finland
    assert body["vat_on_negative"] is True

    new = {
        "rates": [
            {"valid_from": "2013-01-01T00:00:00+02:00", "value": 24},
            {"valid_from": "2027-01-01T00:00:00+02:00", "value": 26},
        ]
    }
    assert client.put("/api/v1/rates/vat", json=new).status_code == 401
    dup = {"rates": [new["rates"][0], new["rates"][0]]}
    assert client.put("/api/v1/rates/vat", json=dup, headers=AUTH).status_code == 422
    naive = {"rates": [{"valid_from": "2013-01-01T00:00:00", "value": 24}]}
    assert client.put("/api/v1/rates/vat", json=naive, headers=AUTH).status_code == 422
    assert (
        client.put(
            "/api/v1/rates/vat",
            json={"rates": [{"valid_from": "2013-01-01T00:00:00Z", "value": 100}]},
            headers=AUTH,
        ).status_code
        == 422
    )
    r = client.put("/api/v1/rates/vat", json=new, headers=AUTH)
    assert r.status_code == 200, r.text
    assert [x["value"] for x in r.json()["rates"]] == [24.0, 26.0]


@needs_db
def test_total_price_uses_rate_per_hour_and_negative_setting(vat_db):
    # Prices across the VAT change on 1.9.2024 (local midnight = 21:00 UTC), one negative hour.
    start = datetime(2024, 8, 31, 19, tzinfo=UTC)
    with vat_db.begin() as conn:
        for i, p in enumerate([100.0, -20.0, 100.0, 100.0]):
            s = start + timedelta(hours=i)
            conn.execute(
                text(
                    "INSERT INTO market_prices(area, valid_from, valid_to, price_eur_mwh, received_at, source) "
                    "VALUES ('FI', :s, :e, :p, :s, 'test')"
                ),
                {"s": s, "e": s + timedelta(hours=1), "p": p},
            )
    client = TestClient(create_app(vat_db, clock=lambda: start, admin_token="t0ken"))
    profile = {"margin_snt_kwh": 0, "electricity_tax_snt_kwh": 0, "transfer_default_snt_kwh": 0}
    assert client.put("/api/v1/tariff-profile", json=profile, headers=AUTH).status_code == 200

    def totals():
        tl = client.get("/api/v1/timeline", params={"hours": 4, "price_mode": "total"}).json()["timeline"]
        return [(i["total"]["total_gross"], i["total"]["vat_rate"]) for i in tl]

    (a, ra), (b, rb), (c, rc), (d, rd) = totals()
    assert (ra, rb, rc, rd) == (24.0, 24.0, 25.5, 25.5)
    assert a == pytest.approx(12.4) and c == pytest.approx(12.55)
    assert b == pytest.approx(-2.48)  # VAT applies to a negative total by default

    s = client.put(
        "/api/v1/settings", json={"vat_on_negative": False, "timezone": "Europe/Helsinki"}, headers=AUTH
    )
    assert s.status_code == 200 and s.json()["vat_on_negative"] is False
    assert totals()[1][0] == pytest.approx(-2.0)
    assert client.get("/api/v1/rates/vat").json()["vat_on_negative"] is False


@needs_db
def test_settings_api(vat_db):
    client = TestClient(create_app(vat_db, admin_token="t0ken"))
    assert client.get("/api/v1/settings").json() == {"vat_on_negative": True, "timezone": "Europe/Helsinki"}
    bad = client.put(
        "/api/v1/settings", json={"vat_on_negative": True, "timezone": "Mars/Base"}, headers=AUTH
    )
    assert bad.status_code == 422
    assert client.put("/api/v1/settings", json={"timezone": "Europe/Stockholm"}).status_code == 401
    r = client.put("/api/v1/settings", json={"timezone": "Europe/Stockholm"}, headers=AUTH)
    assert r.json() == {"vat_on_negative": True, "timezone": "Europe/Stockholm"}
    off = TestClient(create_app(vat_db, admin_token=""))
    assert off.put("/api/v1/settings", json={}, headers=AUTH).status_code == 403


def _day(start: datetime, hours: int, value: float = 50.0):
    hs = [start + timedelta(hours=i) for i in range(hours)]
    actual = [{"valid_from": h, "price_eur_mwh": value} for h in hs]
    fc = [
        {
            "lead_days": 1,
            "valid_from": h,
            "p10": 40.0,
            "p50": value,
            "p90": 60.0,
            "issued_at": start,
            "model_version": "m",
        }
        for h in hs
    ]
    return actual, fc


@pytest.mark.parametrize(
    ("tz", "local_day", "start", "hours"),
    [
        ("Europe/Helsinki", "2026-03-29", datetime(2026, 3, 28, 22, tzinfo=UTC), 23),  # spring forward
        ("Europe/Helsinki", "2026-10-25", datetime(2026, 10, 24, 21, tzinfo=UTC), 25),  # fall back
        ("Europe/Stockholm", "2026-03-29", datetime(2026, 3, 28, 23, tzinfo=UTC), 23),
        ("UTC", "2026-03-29", datetime(2026, 3, 29, 0, tzinfo=UTC), 24),
    ],
)
def test_days_follow_the_site_time_zone(tz, local_day, start, hours):
    actual, fc = _day(start, hours)
    out = accuracy.summarise(actual, fc, start, tz=tz)
    assert out["daily"] == [
        {"date": local_day, "hours": hours, "mae": 0.0, "cheapest_regret": 0.0, "cheapest_hit_rate": 1.0}
    ]
    # One hour short of the local day: not a complete day.
    short = accuracy.summarise(actual[:-1], fc[:-1], start, tz=tz)
    assert "cheapest_regret" not in short["daily"][0]
