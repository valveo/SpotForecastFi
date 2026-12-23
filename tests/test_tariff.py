from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text

from spotforecast.api.app import cheapest_periods, create_app
from spotforecast.pricing import store
from spotforecast.pricing.rates import DatedRates, Rate, default_vat_rows
from spotforecast.pricing.tariff import EPOCH, Profile, ProfileHistory, TariffInput, mean_transfer
from tests.conftest import needs_db

NIGHT = {"name": "night", "price": 1.0, "start": "22:00", "end": "07:00"}
VAT = DatedRates([Rate(EPOCH, 25.5)])


def profile(**kw) -> Profile:
    base = {
        "margin_snt_kwh": 0.5,
        "electricity_tax_snt_kwh": 2.0,
        "transfer_default_snt_kwh": 3.0,
        "vat_rate": 25.5,
    }
    return Profile(1, 1, TariffInput(**(base | kw)), EPOCH)


def utc(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


def test_sum_of_components_and_vat_added_once():
    b = profile().breakdown(10.0, 3.0, 25.5)
    assert b["total_net"] == pytest.approx(10 + 0.5 + 3 + 2)
    assert b["vat"] == pytest.approx(15.5 * 0.255)
    assert b["total_gross"] == pytest.approx(b["total_net"] + b["vat"])
    parts = b["spot"] + b["margin"] + b["transfer"] + b["electricity_tax"]
    assert parts == pytest.approx(b["total_net"])


def test_vat_inclusive_inputs_are_normalised():
    p = profile(margin_snt_kwh=1.255, includes_vat={"margin": True, "transfer": True})
    b = p.breakdown(0.0, p.transfer_net_at(utc("2026-01-05T12:00:00"), 25.5), 25.5)
    assert b["margin"] == pytest.approx(1.0)
    assert b["transfer"] == pytest.approx(3.0 / 1.255)
    # Entering the gross value back gives it back: VAT is not added twice.
    assert b["margin"] * 1.255 == pytest.approx(1.255)


def test_negative_spot_is_kept_and_vat_on_negative_is_a_setting():
    p = profile(margin_snt_kwh=0.0, electricity_tax_snt_kwh=0.0, transfer_default_snt_kwh=0.0)
    b = p.breakdown(-2.0, 0.0, 25.5)
    assert b["total_net"] == pytest.approx(-2.0)
    assert b["total_gross"] == pytest.approx(-2.51)  # default: VAT applies to a negative total
    off = p.breakdown(-2.0, 0.0, 25.5, vat_on_negative=False)
    assert off["vat"] == 0.0 and off["total_gross"] == pytest.approx(-2.0)
    assert p.breakdown(2.0, 0.0, 25.5, vat_on_negative=False)["total_gross"] == pytest.approx(2.51)


def test_vat_on_negative_looks_at_the_total_not_the_spot_component():
    p = profile(margin_snt_kwh=0.5, electricity_tax_snt_kwh=2.0, transfer_default_snt_kwh=0.0)
    # Spot is negative but the total with margin, transfer and tax is positive: VAT is due either way.
    for setting in (True, False):
        b = p.breakdown(-1.0, 3.0, 25.5, vat_on_negative=setting)
        assert b["total_net"] == pytest.approx(4.5)
        assert b["vat"] == pytest.approx(4.5 * 0.255)
    # Only a negative total is affected by the setting.
    neg = p.breakdown(-10.0, 3.0, 25.5, vat_on_negative=False)
    assert neg["total_net"] == pytest.approx(-4.5) and neg["vat"] == 0.0


def test_missing_values_are_not_zero():
    p = Profile(1, 1, TariffInput(margin_snt_kwh=0.0, vat_rate=25.5), EPOCH)
    assert not p.complete
    assert set(p.missing) == {"electricity_tax_snt_kwh", "transfer_default_snt_kwh"}


@pytest.mark.parametrize(
    "bad",
    [
        {"vat_rate": 100},
        {"vat_rate": float("nan")},
        {"electricity_tax_snt_kwh": -1},
        {"includes_vat": {"spot": True}},
        {"transfer_rules": [NIGHT]},  # rules need a default for the rest of the time
        {"transfer_default_snt_kwh": 3, "transfer_rules": [NIGHT | {"start": "22:10"}]},
        {"transfer_default_snt_kwh": 3, "transfer_rules": [NIGHT | {"days": ["xyz"]}]},
        {"transfer_default_snt_kwh": 3, "transfer_rules": [NIGHT | {"start": "07:00"}]},
        {"unknown": 1},
    ],
)
def test_invalid_input_is_rejected(bad):
    with pytest.raises(ValidationError):
        TariffInput(**bad)


def test_overlapping_rules_are_rejected():
    early = {"name": "early", "price": 2.0, "start": "06:00", "end": "08:00", "days": ["mon"]}
    with pytest.raises(ValidationError, match="overlap"):
        TariffInput(transfer_default_snt_kwh=3, transfer_rules=[NIGHT, early])
    # A Monday-only morning rule overlaps the Sunday night window that runs into Monday.
    sunday_night = NIGHT | {"days": ["sun"]}
    with pytest.raises(ValidationError, match="overlap"):
        TariffInput(transfer_default_snt_kwh=3, transfer_rules=[sunday_night, early])
    # But not a Saturday-only night.
    TariffInput(transfer_default_snt_kwh=3, transfer_rules=[NIGHT | {"days": ["sat"]}, early])


def test_day_night_and_dst():
    p = profile(transfer_rules=[NIGHT])
    # Winter (UTC+2): 06:00 local is night, 07:00 local is day.
    assert p.transfer_net_at(utc("2026-01-05T04:00:00").astimezone(_hel()), 25.5) == 1.0
    assert p.transfer_net_at(utc("2026-01-05T05:00:00").astimezone(_hel()), 25.5) == 3.0
    # Summer (UTC+3), day of the DST change: 07:00 local is 04:00 UTC.
    assert p.transfer_net_at(utc("2026-03-29T03:00:00").astimezone(_hel()), 25.5) == 1.0
    assert p.transfer_net_at(utc("2026-03-29T04:00:00").astimezone(_hel()), 25.5) == 3.0
    # The night of the spring change is one hour shorter: 22:00 to 07:00 is 8 hours.
    start, end = utc("2026-03-28T20:00:00"), utc("2026-03-29T06:00:00")
    night = sum((b - a).total_seconds() for a, b, fee in p.transfer_segments(start, end, VAT) if fee == 1.0)
    assert night == 8 * 3600


def test_seasonal_weekday_rule_and_weighted_mean():
    winter_day = {
        "name": "winter day",
        "price": 5.0,
        "start": "07:00",
        "end": "22:00",
        "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
        "months": [11, 12, 1, 2, 3],
    }
    p = profile(transfer_rules=[winter_day])
    hel = _hel()
    assert p.transfer_net_at(datetime(2026, 1, 5, 12, tzinfo=hel), 25.5) == 5.0  # Monday in January
    assert p.transfer_net_at(datetime(2026, 1, 4, 12, tzinfo=hel), 25.5) == 3.0  # Sunday
    assert p.transfer_net_at(datetime(2026, 6, 1, 12, tzinfo=hel), 25.5) == 3.0  # June
    # 06:30-07:30 local: half default, half winter day.
    start = datetime(2026, 1, 5, 6, 30, tzinfo=hel)
    assert mean_transfer(p, start, start + timedelta(hours=1), VAT) == pytest.approx(4.0)


def test_cheapest_period_uses_total_and_splits_at_boundary():
    # Flat spot price; the night transfer fee makes 22:00-01:00 local the cheapest.
    hel = _hel()
    base = datetime(2026, 1, 5, 18, tzinfo=hel)
    items = []
    for i in range(8):
        s = base + timedelta(hours=i)
        items.append(
            {
                "start": s.astimezone(UTC).isoformat(),
                "end": (s + timedelta(hours=1)).astimezone(UTC).isoformat(),
                "price_eur_mwh": 50.0,
                "state": "forecast",
            }
        )
    history = ProfileHistory([profile(transfer_rules=[NIGHT])], VAT)
    spot = cheapest_periods(items, 3, 1)
    total = cheapest_periods(items, 3, 1, history)
    assert spot[0]["start"] == items[0]["start"]  # all equal: earliest wins
    assert datetime.fromisoformat(total[0]["start"]).astimezone(hel).hour == 22
    expected = profile(transfer_rules=[NIGHT]).gross(5.0, 1.0, 25.5)
    assert total[0]["mean_price_snt_kwh"] == pytest.approx(expected)
    assert total[0]["mean_price_eur_mwh"] is None


def test_history_uses_version_valid_at_period():
    v1 = Profile(1, 1, TariffInput(margin_snt_kwh=1.0), EPOCH, utc("2026-06-01T00:00:00"))
    v2 = Profile(2, 2, TariffInput(margin_snt_kwh=2.0), utc("2026-06-01T00:00:00"))
    h = ProfileHistory([v2, v1])
    assert h.at(utc("2026-05-31T23:00:00")).version == 1
    assert h.at(utc("2026-06-01T00:00:00")).version == 2
    assert h.current.version == 2


def _hel():
    from spotforecast.pricing.tariff import HELSINKI

    return HELSINKI


@needs_db
def test_tariff_profile_api(db):
    now = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
    with db.begin() as conn:
        conn.execute(text("DELETE FROM tariff_profiles"))
        conn.execute(text("DELETE FROM market_prices"))
        for i in range(24):
            s = now + timedelta(hours=i)
            conn.execute(
                text(
                    "INSERT INTO market_prices(area, valid_from, valid_to, price_eur_mwh, received_at, source) "
                    "VALUES ('FI', :s, :e, :p, :s, 'test')"
                ),
                {"s": s, "e": s + timedelta(hours=1), "p": 40.0 + i},
            )
    client = TestClient(create_app(db, clock=lambda: now, admin_token="s3cret-token"))
    assert client.get("/api/v1/tariff-profile").json()["profile"] is None

    body = {
        "margin_snt_kwh": 0.5,
        "electricity_tax_snt_kwh": 2.79,
        "transfer_default_snt_kwh": 3.0,
        "transfer_rules": [NIGHT],
        "vat_rate": 25.5,
    }
    assert client.put("/api/v1/tariff-profile", json=body).status_code == 401
    bad = client.put("/api/v1/tariff-profile", json=body, headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401
    auth = {"Authorization": "Bearer s3cret-token"}
    r = client.put("/api/v1/tariff-profile", json=body | {"vat_rate": 120}, headers=auth)
    assert r.status_code == 422
    r = client.put("/api/v1/tariff-profile", json=body, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1 and r.json()["complete"]

    tl = client.get("/api/v1/timeline", params={"hours": 24, "price_mode": "total"}).json()
    assert tl["price_mode"] == "total" and tl["tariff_profile"]["version"] == 1
    first = tl["timeline"][0]
    assert first["price_snt_kwh"] == pytest.approx(4.0)  # spot stays as it is
    assert first["total"]["total_gross"] == pytest.approx((4.0 + 0.5 + 3.0 + 2.79) * 1.255)
    spot_tl = client.get("/api/v1/timeline", params={"hours": 24}).json()
    assert "total" not in spot_tl["timeline"][0]

    ha = client.get("/api/v1/ha/sensor", params={"price_mode": "total"}).json()
    assert ha["state"] == pytest.approx(round(first["total"]["total_gross"], 3))
    cheap = client.get("/api/v1/cheap-periods", params={"price_mode": "total", "within": 24}).json()
    assert cheap["periods"]

    # A second version; the first one is closed, not changed.
    r = client.put("/api/v1/tariff-profile", json=body | {"margin_snt_kwh": 0.0}, headers=auth)
    assert r.json()["version"] == 2 and r.json()["versions"] == 2
    with db.connect() as conn:
        versions = store.load_history(conn).versions
    assert versions[0].valid_to == now and versions[0].data.margin_snt_kwh == 0.5

    # Updates are off without a token.
    off = TestClient(create_app(db, clock=lambda: now, admin_token=""))
    assert off.put("/api/v1/tariff-profile", json=body, headers=auth).status_code == 403


@needs_db
def test_cheap_periods_and_ha_sensor_never_start_in_the_past(db):
    # Issue #87: clock 10:07 UTC, quarter-hours from 10:00; the first three are free.
    now = utc("2026-12-22T10:07:00")
    start = utc("2026-12-22T10:00:00")
    rows = [{"f": start + timedelta(minutes=15 * i), "p": 0.0 if i < 3 else 100.0} for i in range(16)]
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO market_prices(area, valid_from, valid_to, price_eur_mwh, received_at, source) "
                "VALUES ('FI', :f, :f + interval '15 minutes', :p, now(), 'entsoe')"
            ),
            rows,
        )
        store.save(conn, profile().data, now - timedelta(days=1))
    client = TestClient(create_app(db, clock=lambda: now))
    for mode in ("spot", "total"):
        (period,) = client.get(
            "/api/v1/cheap-periods", params={"hours": 3, "within": 4, "count": 1, "price_mode": mode}
        ).json()["periods"]
        assert period["start"] == "2026-12-22T10:15:00+00:00", mode
        assert period["end"] == "2026-12-22T13:15:00+00:00", mode
        ha = client.get("/api/v1/ha/sensor", params={"hours": 3, "price_mode": mode}).json()
        assert ha["cheapest_start"] == "2026-12-22T10:15:00+00:00", mode
        assert ha["price_state"] == "confirmed"
    spot = client.get("/api/v1/ha/sensor", params={"hours": 3}).json()
    assert spot["state"] == 0.0  # the current price is still the running 10:00 quarter
    assert spot["cheapest_mean"] == pytest.approx(25 / 3)
    # No complete window from now on: nothing rather than a past one.
    none = client.get("/api/v1/cheap-periods", params={"hours": 4, "within": 4}).json()["periods"]
    assert none == []


def test_dated_vat_rates_and_finnish_defaults():
    table = DatedRates(default_vat_rows())
    hel = _hel()
    assert table.at(datetime(2012, 12, 31, tzinfo=hel)) is None
    assert table.at(datetime(2022, 11, 30, 23, 59, tzinfo=hel)) == 24.0
    assert table.at(datetime(2022, 12, 1, 0, 0, tzinfo=hel)) == 10.0
    assert table.at(datetime(2023, 4, 30, 23, 59, tzinfo=hel)) == 10.0
    assert table.at(datetime(2023, 5, 1, tzinfo=hel)) == 24.0
    assert table.at(datetime(2024, 8, 31, 23, 45, tzinfo=hel)) == 24.0
    assert table.at(datetime(2024, 9, 1, tzinfo=hel)) == 25.5
    assert table.at(datetime(2030, 1, 1, tzinfo=hel)) == 25.5


def test_cheapest_period_prices_each_piece_at_its_own_vat_rate():
    # VAT changes from 24 % to 25.5 % at local midnight on 1.9.2024 (21:00 UTC).
    hel = _hel()
    base = datetime(2024, 8, 31, 22, tzinfo=hel)
    items = [
        {
            "start": (base + timedelta(hours=i)).astimezone(UTC).isoformat(),
            "end": (base + timedelta(hours=i + 1)).astimezone(UTC).isoformat(),
            "price_eur_mwh": 100.0,
            "state": "confirmed",
        }
        for i in range(4)
    ]
    p = profile(margin_snt_kwh=0.0, electricity_tax_snt_kwh=0.0, transfer_default_snt_kwh=0.0)
    history = ProfileHistory([p], DatedRates(default_vat_rows()))
    (period,) = cheapest_periods(items, 4, 1, history)
    assert period["mean_price_snt_kwh"] == pytest.approx((2 * 12.4 + 2 * 12.55) / 4)
    (first,) = cheapest_periods(items[:1], 1, 1, history)
    assert first["mean_price_snt_kwh"] == pytest.approx(12.4)
