import gzip
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import text

from spotforecast.archive import archiver
from spotforecast.collect.collector import Collector, CollectorSettings, price_window
from spotforecast.collectors.entsoe import EntsoeClient, PricePoint, PriceResponse
from spotforecast.collectors.fingrid import FingridClient, FingridPage
from spotforecast.collectors.fingrid_datasets import DATASETS
from spotforecast.config import ArchiverSettings
from spotforecast.ingest import fingrid as fingrid_ingest
from spotforecast.ingest.prices import store_prices
from tests.conftest import needs_db
from tests.test_entsoe import doc, period

NOW = datetime(2026, 12, 10, 9, 47, tzinfo=UTC)


def fingrid_handler(value):
    def handler(request):
        ds = int(request.url.path.split("/")[3])
        rows = [
            {
                "datasetId": ds,
                "startTime": "2026-12-10T10:00:00.000Z",
                "endTime": "2026-12-10T10:15:00.000Z",
                "value": value,
            },
            {
                "datasetId": ds,
                "startTime": "2026-12-10T10:15:00.000Z",
                "endTime": "2026-12-10T10:30:00.000Z",
                "value": None,
            },
            {"datasetId": ds, "startTime": "bad", "endTime": "2026-12-10T10:30:00.000Z", "value": 1},
        ]
        return httpx.Response(200, json={"data": rows, "pagination": {"nextPage": None}})

    return handler


def fingrid_client(value=100.0):
    return FingridClient("k", transport=httpx.MockTransport(fingrid_handler(value)), sleep=lambda s: None)


def test_price_window_uses_finnish_days():
    start, end = price_window(datetime(2026, 12, 10, 23, 30, tzinfo=UTC))  # 01:30 on the 11th in Finland
    assert start == datetime(2026, 12, 9, 22, tzinfo=UTC)
    assert end == datetime(2026, 12, 13, 22, tzinfo=UTC)


def test_parse_rows_skips_bad_rows_and_keeps_null():
    rows, skipped = fingrid_ingest.parse_rows(fingrid_handler(5.0)(_req(245)).json(), DATASETS[245])
    assert skipped == 1
    assert [r.value for r in rows] == [5.0, None]


def _req(ds):
    return httpx.Request("GET", f"https://x/api/datasets/{ds}/data")


@needs_db
def test_archive_import_is_idempotent_and_keeps_versions(db, tmp_path):
    settings = ArchiverSettings(fingrid_api_key="k", archive_dir=tmp_path, datasets=(245, 166))
    with fingrid_client(100.0) as c:
        archiver.run_cycle(settings, c, NOW)
    with fingrid_client(120.0) as c:
        archiver.run_cycle(settings, c, NOW + timedelta(minutes=15))

    assert fingrid_ingest.import_archive(db, tmp_path) == 4
    assert fingrid_ingest.import_archive(db, tmp_path) == 0
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT value, available_at FROM input_forecasts WHERE metric='wind_power_forecast' "
                "AND valid_from='2026-12-10T10:00Z' ORDER BY available_at"
            )
        ).all()
        runs = conn.execute(
            text("SELECT count(*) FROM source_runs WHERE availability_basis='retrieved'")
        ).scalar()
    assert [r.value for r in rows] == [100.0, 120.0]
    assert runs == 4


@needs_db
def test_observations_upsert_revisions(db):
    def page(value, at):
        body = fingrid_handler(value)(_req(124)).content
        return FingridPage(124, "u", {}, 200, body, at)

    with db.begin() as conn:
        assert fingrid_ingest.store_observations(conn, DATASETS[124], [page(9000.0, NOW)]) == 2
    with db.begin() as conn:
        fingrid_ingest.store_observations(conn, DATASETS[124], [page(9100.0, NOW + timedelta(hours=1))])
    with db.connect() as conn:
        vals = conn.execute(text("SELECT value FROM observations ORDER BY valid_from")).scalars().all()
    assert vals == [9100.0, None]


@needs_db
def test_prices_stored_and_corrected(db):
    t0 = datetime(2026, 12, 10, tzinfo=UTC)

    def resp(price, at):
        return PriceResponse("FI", b"<x/>", at, [PricePoint("FI", t0, t0 + timedelta(minutes=15), price)])

    with db.begin() as conn:
        store_prices(conn, resp(-3.5, NOW))
        store_prices(conn, resp(-3.5, NOW + timedelta(minutes=15)))
        store_prices(conn, resp(4.0, NOW + timedelta(minutes=30)))
    with db.connect() as conn:
        assert conn.execute(text("SELECT price_eur_mwh FROM market_prices")).scalars().all() == [4.0]


@needs_db
def test_collector_cycle_end_to_end(db, tmp_path):
    archive, raw = tmp_path / "archive", tmp_path / "raw"
    with fingrid_client() as c:
        archiver.run_cycle(
            ArchiverSettings(fingrid_api_key="k", archive_dir=archive, datasets=(245,)), c, NOW
        )

    xml = doc(period("2026-12-09T22:00Z", "2026-12-09T23:00Z", "PT15M", {1: 1.0, 4: 2.0}))
    entsoe = EntsoeClient(
        "tok", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=xml)), sleep=lambda s: None
    )
    settings = CollectorSettings(fingrid_api_key="k", entsoe_token="tok", archive_dir=archive, raw_dir=raw)
    with fingrid_client() as fg:
        Collector(settings, db, fg, entsoe).run_cycle(NOW)

    with db.connect() as conn:
        counts = {
            t: conn.execute(text(f"SELECT count(*) FROM {t}")).scalar()
            for t in ("input_forecasts", "observations", "market_prices")
        }
        areas = conn.execute(text("SELECT DISTINCT area FROM market_prices ORDER BY 1")).scalars().all()
    assert counts == {"input_forecasts": 2, "observations": 6, "market_prices": 16}
    assert areas == ["EE", "FI", "SE1", "SE3"]
    assert list(raw.glob("entsoe/*/*/*.json.gz"))
    assert all(b"tok" not in gzip.decompress(p.read_bytes()) for p in raw.rglob("*.gz"))


@needs_db
def test_large_observation_and_price_upserts_are_batched(db):
    """180 days of quarter-hours would exceed PostgreSQL's 65 535 bind parameters in one INSERT."""
    import json

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    n = 180 * 96
    rows = [
        {
            "datasetId": 124,
            "startTime": (t0 + timedelta(minutes=15 * i)).isoformat(),
            "endTime": (t0 + timedelta(minutes=15 * (i + 1))).isoformat(),
            "value": float(i),
        }
        for i in range(n)
    ]
    body = json.dumps({"data": rows}).encode()
    points = [
        PricePoint("FI", t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)), 1.0)
        for i in range(n)
    ]
    with db.begin() as conn:
        assert (
            fingrid_ingest.store_observations(
                conn, DATASETS[124], [FingridPage(124, "u", {}, 200, body, NOW)]
            )
            == n
        )
        assert store_prices(conn, PriceResponse("FI", b"<x/>", NOW, points)) == n
    with db.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM observations")).scalar() == n
        assert conn.execute(text("SELECT count(*) FROM market_prices")).scalar() == n


@needs_db
def test_cycle_results_status_file_and_health(db, tmp_path):
    from spotforecast.archive import raw_store
    from spotforecast.collect.collector import is_healthy

    raw = tmp_path / "raw"

    def entsoe_failing(request):
        return httpx.Response(503, content=b"down")

    entsoe = EntsoeClient("tok", transport=httpx.MockTransport(entsoe_failing), sleep=lambda s: None)
    settings = CollectorSettings(
        fingrid_api_key="k",
        entsoe_token="tok",
        archive_dir=tmp_path / "a",
        raw_dir=raw,
        weather_enabled=False,
    )
    with fingrid_client() as fg:
        results = Collector(settings, db, fg, entsoe).run_cycle(NOW)
    assert results["observations"].status == "ok"
    assert results["prices"].status == "failed"
    assert "503" in results["prices"].error or "HTTP" in results["prices"].error
    assert results["weather"].status == "disabled"

    status = raw_store.read_status(raw)
    assert status["sources"]["observations"]["last_success"] == NOW.isoformat()
    assert "last_success" not in status["sources"]["prices"]
    ok, reason = is_healthy(status, NOW + timedelta(minutes=5))
    assert ok and reason.startswith("degraded") and "prices" in reason and "weather" not in reason
    # Cycle too old: unhealthy.
    assert not is_healthy(status, NOW + timedelta(hours=1))[0]
    assert not is_healthy({}, NOW)[0]

    # Everything enabled failing: unhealthy even with a fresh cycle.
    def fingrid_down(request):
        return httpx.Response(503)

    later = NOW + timedelta(hours=3)
    with FingridClient("k", transport=httpx.MockTransport(fingrid_down), sleep=lambda s: None) as fg:
        Collector(settings, db, fg, entsoe).run_cycle(later)
    status = raw_store.read_status(raw)
    status["sources"].pop("archive import")
    assert not is_healthy(status, later)[0]


def test_once_and_backfill_exit_codes(monkeypatch):
    from spotforecast import __main__ as cli
    from spotforecast.collect.collector import StepResult

    class Fake:
        def __init__(self, results, failures):
            self.results, self.failures = results, failures

        def run_cycle(self, now):
            return self.results

        def backfill(self, *a, **k):
            return self.failures

    def run(fake, *argv):
        monkeypatch.setattr(cli, "_collector", lambda: fake)
        monkeypatch.setattr(cli, "_setup_logging", lambda: None)
        return cli.main(list(argv))

    ok = {"prices": StepResult("ok", 3), "weather": StepResult("disabled")}
    assert run(Fake(ok, []), "collect", "--once") == 0
    partial = {**ok, "observations": StepResult("failed", 1, "dataset 124: HTTP 503")}
    assert run(Fake(partial, []), "collect", "--once") == 1
    assert run(Fake(ok, []), "backfill", "--since", "2026-01-01") == 0
    assert (
        run(Fake(ok, ["prices 2026-01-01..2026-03-31: HTTP 503"]), "backfill", "--since", "2026-01-01") == 1
    )
