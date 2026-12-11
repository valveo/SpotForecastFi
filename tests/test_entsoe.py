from datetime import UTC, datetime, timedelta

import httpx
import pytest

from spotforecast.collectors.entsoe import EntsoeClient, EntsoeError, parse_prices

NS = "urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"


def doc(periods: str, curve: str = "A03") -> bytes:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<Publication_MarketDocument xmlns="{NS}">
  <mRID>x</mRID>
  <TimeSeries>
    <mRID>1</mRID>
    <curveType>{curve}</curveType>
    {periods}
  </TimeSeries>
</Publication_MarketDocument>""".encode()


def period(start: str, end: str, resolution: str, points: dict[int, float]) -> str:
    pts = "".join(
        f"<Point><position>{pos}</position><price.amount>{price}</price.amount></Point>"
        for pos, price in points.items()
    )
    return (
        f"<Period><timeInterval><start>{start}</start><end>{end}</end></timeInterval>"
        f"<resolution>{resolution}</resolution>{pts}</Period>"
    )


ACK_NO_DATA = b"""<?xml version="1.0" encoding="utf-8"?>
<Acknowledgement_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-1:acknowledgementdocument:7:0">
  <Reason><code>999</code><text>No matching data found for Data item Day-ahead Prices</text></Reason>
</Acknowledgement_MarketDocument>"""


def test_quarter_hour_prices_with_a03_gaps_and_negative_values():
    body = doc(period("2026-12-09T23:00Z", "2026-12-10T00:00Z", "PT15M", {1: 10.5, 3: -1.25}))
    points = parse_prices(body, "FI")
    assert [p.price_eur_mwh for p in points] == [10.5, 10.5, -1.25, -1.25]
    assert points[0].valid_from == datetime(2026, 12, 9, 23, tzinfo=UTC)
    assert all(p.valid_to - p.valid_from == timedelta(minutes=15) for p in points)


def test_a01_does_not_fill_gaps():
    body = doc(period("2026-12-09T23:00Z", "2026-12-10T01:00Z", "PT60M", {1: 50.0}), curve="A01")
    assert len(parse_prices(body, "FI")) == 1


def test_dst_day_has_25_hours():
    # Finnish day 26.10.2025 runs from 00:00 EEST (21:00 UTC) to 00:00 EET (22:00 UTC): 25 hours.
    body = doc(period("2025-10-25T21:00Z", "2025-10-26T22:00Z", "PT60M", {i: float(i) for i in range(1, 26)}))
    assert len(parse_prices(body, "FI")) == 25


def test_no_data_is_empty_and_other_ack_is_error():
    assert parse_prices(ACK_NO_DATA, "FI") == []
    bad = ACK_NO_DATA.replace(b"No matching data found for Data item Day-ahead Prices", b"Invalid token")
    with pytest.raises(EntsoeError, match="Invalid token"):
        parse_prices(bad, "FI")


def test_xml_entities_are_refused():
    evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><Publication_MarketDocument>&a;</Publication_MarketDocument>'
    with pytest.raises(Exception):  # noqa: B017 - defusedxml raises its own error types
        parse_prices(evil, "FI")


def test_client_sends_query_and_hides_token(caplog):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200, content=doc(period("2026-12-09T23:00Z", "2026-12-10T00:00Z", "PT60M", {1: 1.0}))
        )

    client = EntsoeClient("tok-secret", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    start = datetime(2026, 12, 9, 22, tzinfo=UTC)
    resp = client.day_ahead_prices("FI", start, start + timedelta(days=1))
    assert seen[0].url.host == "web-api.tp.entsoe.eu"
    assert seen[0].url.path == "/api"  # /api/ is a 404
    q = seen[0].url.params
    assert q["documentType"] == "A44"
    assert q["in_Domain"] == q["out_Domain"] == "10YFI-1--------U"
    assert q["periodStart"] == "202612092200"
    assert len(resp.points) == 1
    assert "tok-secret" not in caplog.text


def test_client_http_errors():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(400, content=ACK_NO_DATA)

    client = EntsoeClient("t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    now = datetime(2026, 12, 10, tzinfo=UTC)
    assert client.day_ahead_prices("SE1", now, now + timedelta(days=1)).points == []
    assert len(calls) == 2

    client = EntsoeClient(
        "t", transport=httpx.MockTransport(lambda r: httpx.Response(401)), sleep=lambda s: None
    )
    with pytest.raises(EntsoeError, match="401"):
        client.day_ahead_prices("FI", now, now + timedelta(days=1))
