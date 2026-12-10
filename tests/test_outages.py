import io
import zipfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from spotforecast.collectors.entsoe import EntsoeClient
from spotforecast.collectors.entsoe_outages import document_count, parse_document, parse_response
from spotforecast.features.outages import unavailable_capacity
from spotforecast.ingest.outages import store_outages
from tests.conftest import needs_db

NS = "urn:iec62325.351:tc57wg16:451-6:outagedocument:3:0"


def outage_doc(
    mrid="OL3-1",
    revision=1,
    created="2026-12-01T10:00:00Z",
    status=None,
    available=0,
    start="2026-12-10T00:00Z",
    end="2026-12-10T04:00Z",
    points=None,
    nominal=1600,
):
    status_xml = f"<docStatus><value>{status}</value></docStatus>" if status else ""
    points = points or {1: available}
    pts = "".join(
        f"<Point><position>{k}</position><quantity>{v}</quantity></Point>" for k, v in points.items()
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Unavailability_MarketDocument xmlns="{NS}">
  <mRID>{mrid}</mRID>
  <revisionNumber>{revision}</revisionNumber>
  <createdDateTime>{created}</createdDateTime>
  {status_xml}
  <TimeSeries>
    <mRID>1</mRID>
    <businessType>A54</businessType>
    <biddingZone_Domain.mRID codingScheme="A01">10YFI-1--------U</biddingZone_Domain.mRID>
    <start_DateAndOrTime.date>{start[:10]}</start_DateAndOrTime.date>
    <start_DateAndOrTime.time>{start[11:16]}:00Z</start_DateAndOrTime.time>
    <end_DateAndOrTime.date>{end[:10]}</end_DateAndOrTime.date>
    <end_DateAndOrTime.time>{end[11:16]}:00Z</end_DateAndOrTime.time>
    <quantity_Measure_Unit.name>MAW</quantity_Measure_Unit.name>
    <curveType>A03</curveType>
    <production_RegisteredResource.mRID codingScheme="A01">44W-OL3</production_RegisteredResource.mRID>
    <production_RegisteredResource.name>Olkiluoto 3</production_RegisteredResource.name>
    <production_RegisteredResource.pSRType.psrType>B14</production_RegisteredResource.pSRType.psrType>
    <production_RegisteredResource.pSRType.powerSystemResources.mRID codingScheme="A01">44W-OL3-G</production_RegisteredResource.pSRType.powerSystemResources.mRID>
    <production_RegisteredResource.pSRType.powerSystemResources.name>OL3</production_RegisteredResource.pSRType.powerSystemResources.name>
    <production_RegisteredResource.pSRType.powerSystemResources.nominalP unit="MAW">{nominal}</production_RegisteredResource.pSRType.powerSystemResources.nominalP>
    <Available_Period>
      <timeInterval><start>{start}</start><end>{end}</end></timeInterval>
      <resolution>PT60M</resolution>
      {pts}
    </Available_Period>
  </TimeSeries>
  <Reason><code>B18</code><text>Turbine failure</text></Reason>
</Unavailability_MarketDocument>""".encode()


def zipped(*docs):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i, d in enumerate(docs):
            zf.writestr(f"doc{i}.xml", d)
    return buf.getvalue()


def test_parse_document_a03_points():
    rev = parse_document(outage_doc(points={1: 0, 3: 800}))[0]
    assert rev.unit_name == "OL3"
    assert rev.nominal_mw == 1600
    assert rev.psr_type == "B14"
    assert rev.status == "active"
    assert rev.reason == "Turbine failure"
    assert [(p.valid_from.hour, p.valid_to.hour, p.available_mw) for p in rev.periods] == [
        (0, 2, 0.0),
        (2, 4, 800.0),
    ]


def test_parse_zip_and_status():
    body = zipped(outage_doc(), outage_doc(revision=2, status="A09"))
    revs = parse_response(body)
    assert [r.status for r in revs] == ["active", "cancelled"]
    assert document_count(body) == 2


def test_client_pages_with_offset():
    offsets = []

    def handler(request):
        offsets.append(int(request.url.params["offset"]))
        assert request.url.params["documentType"] == "A80"
        assert request.url.params["biddingZone_Domain"] == "10YFI-1--------U"
        n = 200 if len(offsets) == 1 else 3
        return httpx.Response(200, content=zipped(*[outage_doc(mrid=f"m{i}") for i in range(n)]))

    client = EntsoeClient("t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    now = datetime(2026, 12, 10, tzinfo=UTC)
    pages = client.generation_unavailability("FI", now, now + timedelta(days=30))
    assert offsets == [0, 200]
    assert len(pages) == 2


T = datetime(2026, 12, 10, tzinfo=UTC)


def _store(db, body, at):
    with db.begin() as conn:
        return store_outages(conn, "FI", parse_response(body), body, at)


@needs_db
def test_point_in_time_unavailable_capacity(db):
    # Revision 1 (known 1.12): OL3 fully out 00-04. Revision 2 (known 10.12 01:30): back at 800 MW from 02.
    assert _store(db, outage_doc(), T - timedelta(days=9)) == 1
    assert _store(db, outage_doc(), T - timedelta(days=9)) == 0  # idempotent
    _store(db, outage_doc(revision=2, created="2026-12-10T01:30:00Z", points={1: 0, 3: 800}), T)

    with db.connect() as conn:
        before = unavailable_capacity(conn, T - timedelta(days=1), T, T + timedelta(hours=5))
        after = unavailable_capacity(conn, T + timedelta(hours=2), T, T + timedelta(hours=5))
    assert [v for _, v in before] == [1600, 1600, 1600, 1600, 0]
    assert [v for _, v in after] == [1600, 1600, 800, 800, 0]


@needs_db
def test_cancelled_revision_removes_outage(db):
    _store(db, outage_doc(), T - timedelta(days=9))
    _store(db, outage_doc(revision=2, status="A09", created="2026-12-05T00:00:00Z"), T)
    with db.connect() as conn:
        old = unavailable_capacity(conn, T - timedelta(days=6), T, T + timedelta(hours=1))
        new = unavailable_capacity(conn, T - timedelta(days=1), T, T + timedelta(hours=1))
    assert old[0][1] == 1600
    assert new[0][1] == 0


@needs_db
def test_partial_hour_is_time_weighted(db):
    _store(db, outage_doc(start="2026-12-10T00:30Z", end="2026-12-10T01:00Z"), T - timedelta(days=1))
    with db.connect() as conn:
        assert unavailable_capacity(conn, T, T, T + timedelta(hours=1))[0][1] == pytest.approx(800)


@needs_db
def test_rescheduled_revision_hides_old_interval(db):
    # Revision 2 moves the outage to the next week: the old interval must no longer count.
    _store(db, outage_doc(), T - timedelta(days=9))
    _store(
        db,
        outage_doc(
            revision=2, created="2026-12-05T00:00:00Z", start="2026-12-17T00:00Z", end="2026-12-17T04:00Z"
        ),
        T,
    )
    with db.connect() as conn:
        old = unavailable_capacity(conn, T - timedelta(days=6), T, T + timedelta(hours=1))
        new = unavailable_capacity(conn, T - timedelta(days=1), T, T + timedelta(hours=1))
        moved = unavailable_capacity(conn, T, T + timedelta(days=7), T + timedelta(days=7, hours=1))
    assert old[0][1] == 1600
    assert new[0][1] == 0
    assert moved[0][1] == 1600


@needs_db
def test_overlapping_messages_for_one_unit_do_not_add_up(db):
    # A planned and a forced outage of the same unit: 1600 MW is missing, not 3200.
    _store(db, outage_doc(mrid="planned"), T - timedelta(days=9))
    _store(db, outage_doc(mrid="forced", available=800), T - timedelta(days=2))
    with db.connect() as conn:
        rows = unavailable_capacity(conn, T, T, T + timedelta(hours=5))
    assert [v for _, v in rows] == [1600, 1600, 1600, 1600, 0]


@needs_db
def test_collector_fetches_outages_hourly(db, tmp_path):
    from spotforecast.archive import raw_store
    from spotforecast.collect.collector import Collector, CollectorSettings

    calls = []

    def handler(request):
        calls.append(request.url.params.get("docStatus"))
        return httpx.Response(200, content=zipped(outage_doc()))

    entsoe = EntsoeClient("tok", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    settings = CollectorSettings(
        fingrid_api_key=None,
        entsoe_token="tok",
        archive_dir=tmp_path / "a",
        raw_dir=tmp_path / "raw",
        weather_enabled=False,
    )
    collector = Collector(settings, db, None, entsoe)
    assert collector.fetch_outages_if_due(T) == 1
    assert collector.fetch_outages_if_due(T + timedelta(minutes=15)) == 0
    assert calls == [None, "A09"]
    raw = sorted((tmp_path / "raw").rglob("*.json.gz"))
    assert raw and raw_store.read_envelope(raw[0])["body_base64"]
