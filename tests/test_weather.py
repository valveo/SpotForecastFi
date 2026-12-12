import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from spotforecast.collect.collector import Collector, CollectorSettings
from spotforecast.collectors.openmeteo import (
    Location,
    OpenMeteoClient,
    OpenMeteoError,
    QuotaExceededError,
    RunNotAvailableError,
    latest_available_run,
    parse_locations,
    parse_response,
    run_times,
)
from tests.conftest import needs_db

LOCS = (Location("helsinki", 60.17, 24.94), Location("oulu", 65.01, 25.47))
VARS = ("temperature_2m", "shortwave_radiation")


def location_payload(temp):
    return {
        "latitude": 60.2,
        "longitude": 24.9,
        "utc_offset_seconds": 0,
        "hourly_units": {"time": "iso8601", "temperature_2m": "°C", "shortwave_radiation": "W/m²"},
        "hourly": {
            "time": ["2026-12-10T00:00", "2026-12-10T01:00"],
            "temperature_2m": [temp, None],
            "shortwave_radiation": [0.0, 12.5],
        },
    }


def handler_for(seen=None, status=200):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": True, "reason": "Run not available"})
        return httpx.Response(200, json=[location_payload(-5.0), location_payload(-12.0)])

    return handler


def test_parse_response_shifts_preceding_hour_variables():
    values = parse_response([location_payload(-5.0), location_payload(-12.0)], LOCS, VARS)
    temp = [v for v in values if v.variable == "temperature_2m" and v.location == "helsinki"]
    rad = [v for v in values if v.variable == "shortwave_radiation" and v.location == "helsinki"]
    assert temp[0].valid_from == datetime(2026, 12, 10, 0, tzinfo=UTC)
    assert temp[1].value is None
    # Radiation at 01:00 is the mean over 00:00-01:00.
    assert rad[1].valid_from == datetime(2026, 12, 10, 0, tzinfo=UTC)
    assert rad[1].valid_to == datetime(2026, 12, 10, 1, tzinfo=UTC)
    assert {v.location for v in values} == {"helsinki", "oulu"}


def test_parse_response_rejects_wrong_shape():
    with pytest.raises(OpenMeteoError):
        parse_response([location_payload(1.0)], LOCS, VARS)
    bad = location_payload(1.0) | {"utc_offset_seconds": 7200}
    with pytest.raises(OpenMeteoError):
        parse_response([bad, bad], LOCS, VARS)
    with pytest.raises(OpenMeteoError):
        parse_response([location_payload(1.0)] * 2, LOCS, ("wind_speed_100m",))


def test_run_selection():
    now = datetime(2026, 12, 10, 11, 30, tzinfo=UTC)
    assert latest_available_run(now, timedelta(hours=6)) == datetime(2026, 12, 10, 0, tzinfo=UTC)
    assert latest_available_run(now, timedelta(hours=4)) == datetime(2026, 12, 10, 6, tzinfo=UTC)
    runs = run_times(datetime(2026, 12, 9, 22, tzinfo=UTC), datetime(2026, 12, 11, 1, tzinfo=UTC), (0, 12))
    assert [r.isoformat() for r in runs] == [
        "2026-12-10T00:00:00+00:00",
        "2026-12-10T12:00:00+00:00",
        "2026-12-11T00:00:00+00:00",
    ]


def test_parse_locations():
    assert parse_locations("A:60.1:24.9, b:65:25") == (Location("a", 60.1, 24.9), Location("b", 65.0, 25.0))
    with pytest.raises(ValueError):
        parse_locations("broken")


def test_client_query_and_missing_run():
    seen = []
    client = OpenMeteoClient(transport=httpx.MockTransport(handler_for(seen)), sleep=lambda s: None)
    resp = client.run(datetime(2026, 12, 10, tzinfo=UTC), LOCS, VARS)
    q = seen[0].url.params
    assert q["run"] == "2026-12-10T00:00"
    assert q["models"] == "ecmwf_ifs"
    assert q["latitude"] == "60.1700,65.0100"
    assert q["timezone"] == "GMT"
    assert len(resp.values) == 8

    client = OpenMeteoClient(transport=httpx.MockTransport(handler_for(status=400)), sleep=lambda s: None)
    with pytest.raises(RunNotAvailableError, match="Run not available"):
        client.run(datetime(2026, 12, 10, tzinfo=UTC), LOCS, VARS)


def _collector(db, tmp_path, transport):
    settings = CollectorSettings(
        fingrid_api_key=None,
        entsoe_token=None,
        archive_dir=tmp_path / "archive",
        raw_dir=tmp_path / "raw",
        weather_locations=LOCS,
        weather_variables=VARS,
    )
    return Collector(settings, db, None, None, OpenMeteoClient(transport=transport, sleep=lambda s: None))


@needs_db
def test_live_run_uses_fetch_time_and_is_fetched_once(db, tmp_path):
    seen = []
    collector = _collector(db, tmp_path, httpx.MockTransport(handler_for(seen)))
    now = datetime(2026, 12, 10, 11, 30, tzinfo=UTC)
    assert collector.fetch_latest_weather(now) == 8
    assert collector.fetch_latest_weather(now) == 0
    assert len(seen) == 1
    with db.connect() as conn:
        row = conn.execute(
            text("SELECT source, dataset, issued_at, availability_basis FROM source_runs")
        ).one()
    assert row.source == "open-meteo:ecmwf_ifs"
    assert row.issued_at == datetime(2026, 12, 10, 0, tzinfo=UTC)
    assert row.availability_basis == "retrieved"


@needs_db
def test_backfill_uses_run_plus_delay_and_skips_missing_runs(db, tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.params["run"])
        if request.url.params["run"].endswith("12:00"):
            return httpx.Response(400, content=json.dumps({"error": True, "reason": "not archived"}))
        return handler_for()(request)

    collector = _collector(db, tmp_path, httpx.MockTransport(handler))
    now = datetime(2026, 12, 12, tzinfo=UTC)
    collector.backfill(datetime(2026, 12, 10).date(), datetime(2026, 12, 11).date(), {"weather"}, now=now)
    with db.connect() as conn:
        rows = conn.execute(
            text("SELECT issued_at, available_at, availability_basis FROM source_runs ORDER BY issued_at")
        ).all()
    # Finnish day 10.12 = 09.12 22:00 UTC .. 10.12 22:00 UTC: runs 10.12 00, 06, 12 and 18 UTC,
    # the same 6-hourly cycle that live collection uses.
    assert calls == ["2026-12-10T00:00", "2026-12-10T06:00", "2026-12-10T12:00", "2026-12-10T18:00"]
    assert len(rows) == 3
    rows = rows[:1]
    assert rows[0].available_at - rows[0].issued_at == timedelta(hours=6)
    assert rows[0].availability_basis == "model_run_plus_delay"


@needs_db
def test_backfill_does_not_request_unpublished_runs(db, tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.params["run"])
        return handler_for()(request)

    collector = _collector(db, tmp_path, httpx.MockTransport(handler))
    now = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)  # 06 UTC run not published until 12 UTC
    collector.backfill(datetime(2026, 12, 10).date(), datetime(2026, 12, 13).date(), {"weather"}, now=now)
    assert calls == ["2026-12-10T00:00"]


def echo_handler(seen):
    """Answers with exactly the requested locations and variables."""

    def handler(request):
        params = request.url.params
        seen.append(dict(params))
        variables = params["hourly"].split(",")
        n = len(params["latitude"].split(","))
        item = {
            "utc_offset_seconds": 0,
            "hourly_units": {"time": "iso8601", **{v: "x" for v in variables}},
            "hourly": {
                "time": ["2026-12-10T00:00", "2026-12-10T01:00"],
                **{v: [1.0, 2.0] for v in variables},
            },
        }
        return httpx.Response(200, json=[item] * n if n > 1 else item)

    return handler


@needs_db
def test_added_location_or_variable_is_fetched_once(db, tmp_path):
    from dataclasses import replace

    seen = []
    transport = httpx.MockTransport(echo_handler(seen))
    run = datetime(2026, 12, 10, 0, tzinfo=UTC)
    collector = _collector(db, tmp_path, transport)
    collector.settings = replace(collector.settings, weather_locations=LOCS[:1], weather_variables=VARS[:1])
    assert collector.fetch_weather_run(run, live=False) == 2
    assert collector.fetch_weather_run(run, live=False) == 0  # idempotent

    # Add a location and a variable: only the missing pairs are requested and stored.
    collector.settings = replace(collector.settings, weather_locations=LOCS, weather_variables=VARS)
    assert collector.fetch_weather_run(run, live=False) == 6
    assert seen[-1]["hourly"] == ",".join(VARS)
    assert collector.fetch_weather_run(run, live=False) == 0
    assert len(seen) == 2
    with db.connect() as conn:
        pairs = conn.execute(
            text("SELECT area, metric, count(*) FROM input_forecasts GROUP BY 1, 2 ORDER BY 1, 2")
        ).all()
    assert [tuple(p) for p in pairs] == [
        ("helsinki", "shortwave_radiation", 2),
        ("helsinki", "temperature_2m", 2),
        ("oulu", "shortwave_radiation", 2),
        ("oulu", "temperature_2m", 2),
    ]


@needs_db
def test_backfill_reports_failed_runs(db, tmp_path):
    def handler(request):
        if request.url.params["run"].endswith("06:00"):
            return httpx.Response(500, json={"error": True, "reason": "boom"})
        if request.url.params["run"].endswith("12:00"):
            return httpx.Response(400, json={"error": True, "reason": "Run not available"})
        return handler_for()(request)

    collector = _collector(db, tmp_path, httpx.MockTransport(handler))
    collector.weather._max_attempts = 1
    failures = collector.backfill(
        datetime(2026, 12, 10).date(),
        datetime(2026, 12, 11).date(),
        {"weather"},
        now=datetime(2026, 12, 12, tzinfo=UTC),
    )
    # 06 failed (reported); 12 was never archived by the provider (skipped, not a failure).
    assert len(failures) == 1 and "06:00" in failures[0]


class FakeClock:
    def __init__(self, start):
        self.now = start
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


def _quota_collector(db, tmp_path, transport, clock):
    c = _collector(db, tmp_path, transport)
    c._sleep, c._clock = clock.sleep, clock
    return c


def test_minutely_limit_is_retried_daily_limit_is_not():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": True, "reason": "Minutely API request limit exceeded."})
        return httpx.Response(429, json={"error": True, "reason": "Daily API request limit exceeded."})

    waits = []
    client = OpenMeteoClient(transport=httpx.MockTransport(handler), sleep=waits.append)
    with pytest.raises(QuotaExceededError) as err:
        client.run(datetime(2026, 12, 10, tzinfo=UTC), LOCS, VARS)
    assert err.value.scope == "daily"
    assert len(calls) == 2 and waits == [60.0]


@needs_db
def test_backfill_stops_cleanly_at_daily_quota(db, tmp_path):
    seen = []

    def handler(request):
        seen.append(request.url.params["run"])
        if len(seen) > 2:
            return httpx.Response(429, json={"error": True, "reason": "Daily API request limit exceeded."})
        return handler_for()(request)

    clock = FakeClock(datetime(2026, 12, 12, 8, tzinfo=UTC))
    collector = _quota_collector(db, tmp_path, httpx.MockTransport(handler), clock)
    failures = collector.backfill(
        datetime(2026, 12, 10).date(), datetime(2026, 12, 11).date(), {"weather"}, now=clock.now
    )
    assert len(failures) == 1 and "daily request limit" in failures[0] and "rerun" in failures[0]
    assert len(seen) == 3  # stopped at the first refused run, did not hammer the rest
    assert clock.slept == []


@needs_db
def test_backfill_waits_for_quota_and_resumes(db, tmp_path):
    seen = []

    def handler(request):
        seen.append(request.url.params["run"])
        if len(seen) == 2:
            return httpx.Response(429, json={"error": True, "reason": "Daily API request limit exceeded."})
        return handler_for()(request)

    clock = FakeClock(datetime(2026, 12, 12, 8, tzinfo=UTC))
    collector = _quota_collector(db, tmp_path, httpx.MockTransport(handler), clock)
    failures = collector.backfill(
        datetime(2026, 12, 10).date(),
        datetime(2026, 12, 11).date(),
        {"weather"},
        now=clock.now,
        wait_for_quota=True,
    )
    assert failures == []
    assert seen[1] == seen[2]  # the refused run was fetched again after the wait
    assert clock.now >= datetime(2026, 12, 13, 0, 5, tzinfo=UTC)


@needs_db
def test_backfill_daily_cap(db, tmp_path):
    seen = []

    def handler(request):
        seen.append(1)
        return handler_for()(request)

    clock = FakeClock(datetime(2026, 12, 12, 8, tzinfo=UTC))
    collector = _quota_collector(db, tmp_path, httpx.MockTransport(handler), clock)
    failures = collector.backfill(
        datetime(2026, 12, 10).date(),
        datetime(2026, 12, 11).date(),
        {"weather"},
        now=clock.now,
        weather_runs_per_day=2,
    )
    assert len(seen) == 2 and "runs-per-day" in failures[0]
    # Waiting instead: everything is fetched over two "days", stored runs are not requested again.
    failures = collector.backfill(
        datetime(2026, 12, 10).date(),
        datetime(2026, 12, 11).date(),
        {"weather"},
        now=clock.now,
        weather_runs_per_day=1,
        wait_for_quota=True,
    )
    assert failures == [] and len(seen) == 4 and len(clock.slept) == 1


@needs_db
def test_backfill_newest_first(db, tmp_path):
    seen = []

    def handler(request):
        seen.append(request.url.params["run"])
        return handler_for()(request)

    clock = FakeClock(datetime(2026, 12, 12, 8, tzinfo=UTC))
    collector = _quota_collector(db, tmp_path, httpx.MockTransport(handler), clock)
    failures = collector.backfill(
        datetime(2026, 12, 10).date(),
        datetime(2026, 12, 11).date(),
        {"weather"},
        now=clock.now,
        newest_first=True,
    )
    assert failures == [] and len(seen) >= 2
    assert seen == sorted(seen, reverse=True)


@needs_db
def test_backfill_run_hours(db, tmp_path):
    seen = []

    def handler(request):
        seen.append(request.url.params["run"])
        return handler_for()(request)

    clock = FakeClock(datetime(2026, 12, 12, 8, tzinfo=UTC))
    collector = _quota_collector(db, tmp_path, httpx.MockTransport(handler), clock)
    failures = collector.backfill(
        datetime(2026, 12, 9).date(),
        datetime(2026, 12, 11).date(),
        {"weather"},
        now=clock.now,
        run_hours=(0,),
    )
    assert failures == [] and seen and all(r.endswith("T00:00") for r in seen)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://single-runs-api.open-meteo.com/v1/forecast",
        "https://customer-single-runs-api.open-meteo.com/v1/forecast",
    ],
)
def test_client_requests_the_exact_endpoint_path(endpoint):
    seen = []
    client = OpenMeteoClient(endpoint, transport=httpx.MockTransport(handler_for(seen)), sleep=lambda s: None)
    client.run(datetime(2026, 12, 10, tzinfo=UTC), LOCS, VARS)
    assert str(seen[0].url).split("?")[0] == endpoint  # no trailing slash
