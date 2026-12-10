import gzip
import json
from datetime import UTC, date, datetime, timedelta

import httpx

from spotforecast.archive import archiver, raw_store
from spotforecast.collectors.fingrid import FingridClient
from spotforecast.config import ArchiverSettings, ConfigError

NOW = datetime(2026, 12, 10, 9, 47, 12, tzinfo=UTC)


def _settings(tmp_path, **kw):
    return ArchiverSettings(fingrid_api_key="secret-key", archive_dir=tmp_path, **kw)


def _client(handler):
    return FingridClient("secret-key", transport=httpx.MockTransport(handler), sleep=lambda s: None)


def _ok(request):
    ds = int(request.url.path.split("/")[3])
    rows = [
        {
            "datasetId": ds,
            "startTime": "2026-12-10T10:00:00.000Z",
            "endTime": "2026-12-10T10:15:00.000Z",
            "value": -1.5,
        }
    ]
    return httpx.Response(200, json={"data": rows, "pagination": {"nextPage": None}})


def test_window_is_hour_aligned():
    start, end = archiver.window(NOW, 2, 96)
    assert start == datetime(2026, 12, 10, 7, tzinfo=UTC)
    assert end == datetime(2026, 12, 14, 9, tzinfo=UTC)


def test_cycle_writes_verifiable_snapshots(tmp_path):
    settings = _settings(tmp_path, datasets=(245, 166))
    with _client(_ok) as client:
        status = archiver.run_cycle(settings, client, NOW)

    assert status["last_cycle_ok"] == 2
    files = sorted(tmp_path.glob("fingrid/*/*/*.json.gz"))
    assert [f.relative_to(tmp_path).as_posix() for f in files] == [
        "fingrid/166/2026-12-10/20261210T094712Z_p1.json.gz",
        "fingrid/245/2026-12-10/20261210T094712Z_p1.json.gz",
    ]
    env = raw_store.read_envelope(files[1])
    assert env["dataset_id"] == 245
    assert json.loads(env["body"])["data"][0]["value"] == -1.5  # negative values kept
    assert "secret-key" not in gzip.decompress(files[1].read_bytes()).decode()
    assert not list(tmp_path.rglob(".tmp-*"))


def test_tampered_snapshot_is_detected(tmp_path):
    settings = _settings(tmp_path, datasets=(245,))
    with _client(_ok) as client:
        archiver.run_cycle(settings, client, NOW)
    path = next(tmp_path.glob("fingrid/245/*/*.json.gz"))
    env = json.loads(gzip.decompress(path.read_bytes()))
    env["body"] = env["body"].replace("-1.5", "99")
    path.write_bytes(gzip.compress(json.dumps(env).encode()))
    try:
        raw_store.read_envelope(path)
    except ValueError as exc:
        assert "checksum" in str(exc)
    else:
        raise AssertionError("tampering not detected")


def test_one_failing_dataset_does_not_stop_others(tmp_path):
    def handler(request):
        if "/246/" in request.url.path:
            return httpx.Response(404)
        return _ok(request)

    settings = _settings(tmp_path, datasets=(245, 246, 248))
    with _client(handler) as client:
        status = archiver.run_cycle(settings, client, NOW)
    assert status["last_cycle_ok"] == 2
    assert "246" in status["last_error"]
    assert set(status["last_success"]) == {"245", "248"}


def test_error_clears_after_success(tmp_path):
    settings = _settings(tmp_path, datasets=(245,))
    with _client(lambda r: httpx.Response(404)) as client:
        archiver.run_cycle(settings, client, NOW)
    with _client(_ok) as client:
        status = archiver.run_cycle(settings, client, NOW + timedelta(minutes=15))
    assert status["last_error"] == {}


def test_empty_response_is_not_success(tmp_path):
    def handler(request):
        if "/246/" in request.url.path:
            return httpx.Response(200, json={"data": [], "pagination": {"nextPage": None}})
        return _ok(request)

    settings = _settings(tmp_path, datasets=(245, 246))
    with _client(_ok) as client:
        first = archiver.run_cycle(settings, client, NOW)
    assert first["coverage_until"] == {"245": "2026-12-10T10:15:00.000Z", "246": "2026-12-10T10:15:00.000Z"}
    later = NOW + timedelta(minutes=15)
    with _client(handler) as client:
        status = archiver.run_cycle(settings, client, later)
    assert status["last_cycle_ok"] == 1
    assert status["last_cycle_empty"] == 1
    assert status["last_success"]["246"] == NOW.isoformat()  # not refreshed by the empty answer
    assert status["last_error"]["246"]["error"] == "no rows"
    assert list(tmp_path.glob("fingrid/246/*/*.json.gz"))  # raw answer still archived

    all_empty = lambda r: httpx.Response(200, json={"data": [], "pagination": {"nextPage": None}})  # noqa: E731
    with _client(all_empty) as client:
        status = archiver.run_cycle(settings, client, later + timedelta(minutes=15))
    assert not archiver.is_healthy(status, later + timedelta(minutes=15), 15)[0]


def test_prune_respects_retention(tmp_path):
    for day in ("2026-08-01", "2026-12-01"):
        (tmp_path / "fingrid" / "245" / day).mkdir(parents=True)
    assert raw_store.prune(tmp_path, 0, date(2026, 12, 10)) == 0
    assert raw_store.prune(tmp_path, 30, date(2026, 12, 10)) == 1
    assert [p.name for p in (tmp_path / "fingrid" / "245").iterdir()] == ["2026-12-01"]


def test_next_run_aligns_to_interval_with_offset():
    assert archiver.next_run(NOW, 15, 120) == datetime(2026, 12, 10, 10, 2, tzinfo=UTC)
    on_edge = datetime(2026, 12, 10, 10, 2, tzinfo=UTC)
    assert archiver.next_run(on_edge, 15, 120) == datetime(2026, 12, 10, 10, 17, tzinfo=UTC)


def test_health():
    ok, _ = archiver.is_healthy({"last_cycle_at": NOW.isoformat(), "last_cycle_ok": 6}, NOW, 15)
    assert ok
    stale, _ = archiver.is_healthy(
        {"last_cycle_at": (NOW - timedelta(hours=1)).isoformat(), "last_cycle_ok": 6}, NOW, 15
    )
    assert not stale
    assert not archiver.is_healthy({}, NOW, 15)[0]
    assert not archiver.is_healthy({"last_cycle_at": NOW.isoformat(), "last_cycle_ok": 0}, NOW, 15)[0]


def test_settings_from_env(tmp_path):
    s = ArchiverSettings.from_env(
        {"FINGRID_API_KEY": "topsecret-123", "ARCHIVE_DATASETS": "245, 166", "ARCHIVE_DIR": str(tmp_path)}
    )
    assert s.datasets == (245, 166)
    assert "topsecret-123" not in repr(s)
    for bad in (
        {},
        {"FINGRID_API_KEY": "k", "ARCHIVE_INTERVAL_MINUTES": "0"},
        {"FINGRID_API_KEY": "k", "ARCHIVE_DATASETS": "a,b"},
    ):
        try:
            ArchiverSettings.from_env(bad)
        except ConfigError:
            continue
        raise AssertionError(f"accepted {bad}")
