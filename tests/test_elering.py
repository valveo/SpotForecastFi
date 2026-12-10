import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from spotforecast.collect.collector import Collector, CollectorSettings
from spotforecast.collectors.elering import EleringClient, EleringError, parse_prices
from spotforecast.collectors.entsoe import PricePoint, PriceResponse
from spotforecast.evaluation.data import load_prices
from spotforecast.ingest.prices import store_prices
from tests.conftest import needs_db

# The switch to 15-minute prices, as the API returned it (start inclusive, end inclusive).
SWITCH = {
    "success": True,
    "data": {
        "fi": [
            {"timestamp": 1759262400, "price": 61.5},  # 2025-09-30T20:00Z, hourly
            {"timestamp": 1759266000, "price": 41.57},  # 21:00Z
            {"timestamp": 1759269600, "price": 37.65},  # 22:00Z, first 15-minute period
            {"timestamp": 1759270500, "price": -0.5},
            {"timestamp": 1759271400, "price": 34.0},
        ],
        "ee": [{"timestamp": 1759262400, "price": 70.0}],
        "lv": [],
        "lt": [],
    },
}


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


def test_parse_hourly_then_quarter_hours():
    points = parse_prices(json.dumps(SWITCH).encode(), ("FI", "EE"))
    fi = points["FI"]
    assert [p.valid_to - p.valid_from for p in fi] == [timedelta(hours=1)] * 2 + [timedelta(minutes=15)] * 3
    assert fi[0].valid_from == ts("2025-09-30T20:00:00")
    assert fi[2].valid_from == ts("2025-09-30T22:00:00")
    assert fi[3].price_eur_mwh == -0.5  # negative prices are kept
    # A single point gets the market resolution of its time.
    assert points["EE"][0].valid_to - points["EE"][0].valid_from == timedelta(hours=1)


def test_gap_does_not_stretch_a_price():
    body = {
        "success": True,
        "data": {
            "fi": [{"timestamp": 1796853600, "price": 1.0}, {"timestamp": 1796853600 + 7200, "price": 2.0}]
        },
    }
    fi = parse_prices(json.dumps(body).encode(), ("FI",))["FI"]
    assert fi[0].valid_to - fi[0].valid_from == timedelta(minutes=15)


def test_failure_flag_is_an_error():
    with pytest.raises(EleringError):
        parse_prices(b'{"success": false, "data": null}')


def test_client_request_and_window():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=SWITCH)

    client = EleringClient(transport=httpx.MockTransport(handler), sleep=lambda s: None)
    start, end = ts("2025-09-30T21:00:00"), ts("2025-09-30T22:30:00")
    body, responses = client.day_ahead_prices(start, end, ("FI",))
    assert seen == [{"start": "2025-09-30T21:00:00.000Z", "end": "2025-09-30T22:29:59.000Z"}]
    # Only periods starting inside [start, end) are kept.
    assert [p.valid_from for p in responses[0].points] == [
        ts("2025-09-30T21:00:00"),
        ts("2025-09-30T22:00:00"),
        ts("2025-09-30T22:15:00"),
    ]
    with pytest.raises(ValueError):
        client.day_ahead_prices(start, start + timedelta(days=400))
    with pytest.raises(ValueError):
        client.day_ahead_prices(start, end, ("SE1",))


def test_client_retries_then_fails():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    client = EleringClient(transport=httpx.MockTransport(handler), sleep=lambda s: None, max_attempts=3)
    with pytest.raises(EleringError, match="503"):
        client.day_ahead_prices(ts("2026-12-10T00:00:00"), ts("2026-12-11T00:00:00"))
    assert len(calls) == 3


@needs_db
def test_collector_stores_elering_and_entsoe_wins_per_day(db, tmp_path):
    client = EleringClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=SWITCH)), sleep=lambda s: None
    )
    settings = CollectorSettings(
        fingrid_api_key=None, entsoe_token=None, archive_dir=tmp_path / "a", raw_dir=tmp_path / "raw"
    )
    collector = Collector(settings, db, None, None, None, client)
    stored = collector.fetch_elering_prices(ts("2025-09-30T00:00:00"), ts("2025-10-01T00:00:00"))
    assert stored == 6  # 5 FI + 1 EE
    assert list((tmp_path / "raw").glob("elering/*/*/*.json.gz"))

    fi = load_prices(db, "FI")
    assert len(fi) == 5
    # ENTSO-E data for the same UTC day replaces Elering's for that whole day.
    t0 = ts("2025-09-30T20:00:00")
    with db.begin() as conn:
        store_prices(
            conn,
            PriceResponse("FI", b"<x/>", t0, [PricePoint("FI", t0, t0 + timedelta(hours=1), 99.0)]),
        )
    fi = load_prices(db, "FI")
    assert list(fi["price"]) == [99.0]
    assert len(load_prices(db, "FI", source="elering")) == 5
    with db.connect() as conn:
        sources = conn.execute(text("SELECT DISTINCT source FROM market_prices ORDER BY 1")).scalars().all()
    assert sources == ["elering", "entsoe"]


def test_elering_can_be_switched_off(tmp_path):
    env = {"ELERING_ENABLED": "false"}
    settings = CollectorSettings.from_env(env)
    assert not settings.elering_enabled
    collector = Collector(settings, None, None, None, None, EleringClient())
    assert collector.fetch_elering_prices(ts("2026-12-10T00:00:00"), ts("2026-12-11T00:00:00")) == 0


def test_collector_reports_elering_failure(tmp_path):
    from spotforecast.collect.collector import StepError

    client = EleringClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404)), sleep=lambda s: None, max_attempts=1
    )
    settings = CollectorSettings(
        fingrid_api_key=None, entsoe_token=None, archive_dir=tmp_path / "a", raw_dir=tmp_path / "raw"
    )
    collector = Collector(settings, None, None, None, None, client)
    with pytest.raises(StepError, match="Elering"):
        collector.fetch_elering_prices(ts("2026-12-10T00:00:00"), ts("2026-12-11T00:00:00"))
    assert collector.enabled()["prices (Elering)"]
