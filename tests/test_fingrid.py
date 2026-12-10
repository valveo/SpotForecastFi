import json
import logging
from datetime import UTC, datetime

import httpx
import pytest

from spotforecast.collectors.fingrid import FingridClient, FingridError, format_time

START = datetime(2026, 12, 10, 8, tzinfo=UTC)
END = datetime(2026, 12, 14, 8, tzinfo=UTC)


def _page(rows, next_page=None):
    return {"data": rows, "pagination": {"currentPage": 1, "nextPage": next_page}}


def _client(handler, sleeps=None):
    sleeps = [] if sleeps is None else sleeps
    clock = iter(range(0, 10_000, 10))
    return FingridClient(
        "secret-key",
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
        monotonic=lambda: float(next(clock)),
    )


def test_format_time_requires_timezone():
    assert format_time(START) == "2026-12-10T08:00:00Z"
    with pytest.raises(ValueError):
        format_time(datetime(2026, 1, 1))


def test_sends_key_header_and_window():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=_page([{"startTime": "x", "value": 1}]))

    with _client(handler) as client:
        pages = client.dataset_data(245, START, END)

    assert len(pages) == 1
    req = seen[0]
    assert req.headers["x-api-key"] == "secret-key"
    assert req.url.path == "/api/datasets/245/data"
    assert req.url.params["startTime"] == "2026-12-10T08:00:00Z"
    assert req.url.params["endTime"] == "2026-12-14T08:00:00Z"
    assert "secret-key" not in pages[0].url


def test_follows_pagination():
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json=_page([{"v": page}], next_page=2 if page == 1 else None))

    with _client(handler) as client:
        pages = client.dataset_data(166, START, END)
    assert [p.json()["data"][0]["v"] for p in pages] == [1, 2]


def test_retries_rate_limit_with_retry_after():
    calls = []
    sleeps = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json=_page([]))

    with _client(handler, sleeps) as client:
        client.dataset_data(245, START, END)
    assert len(calls) == 2
    assert 7.0 in sleeps


def test_gives_up_after_max_attempts_and_hides_key(caplog):
    def handler(request):
        return httpx.Response(503)

    caplog.set_level(logging.DEBUG)
    with _client(handler) as client, pytest.raises(FingridError) as err:
        client.dataset_data(245, START, END)
    assert "503" in str(err.value)
    assert "secret-key" not in caplog.text
    assert "secret-key" not in str(err.value)


def test_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, json={"message": "Access denied"})

    with _client(handler) as client, pytest.raises(FingridError):
        client.dataset_data(245, START, END)
    assert len(calls) == 1


def test_network_error_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, content=json.dumps(_page([])).encode())

    with _client(handler) as client:
        client.dataset_data(245, START, END)
    assert len(calls) == 3


def test_spacing_between_requests():
    sleeps = []
    # monotonic advances 0.5 s per call, less than the 2.1 s spacing
    clock = iter(x * 0.5 for x in range(100))
    client = FingridClient(
        "k",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_page([]))),
        sleep=sleeps.append,
        monotonic=lambda: next(clock),
    )
    client.dataset_data(245, START, END)
    client.dataset_data(246, START, END)
    assert sleeps and all(s > 0 for s in sleeps)
