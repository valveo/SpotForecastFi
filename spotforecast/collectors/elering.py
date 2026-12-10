"""Elering (Estonian TSO) open data: Nord Pool day-ahead prices for EE, FI, LV and LT.

API: https://dashboard.elering.ee/api/nps/price?start=...&end=... (no key, at most one
year per request). Used as a fallback and history source for FI prices next to ENTSO-E,
which stays the primary source. Elering states no licence for this data: each
installation fetches it for its own use, and nothing is redistributed.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from spotforecast.collectors.entsoe import PricePoint, PriceResponse

log = logging.getLogger(__name__)

BASE_URL = "https://dashboard.elering.ee"
AREAS = ("EE", "FI", "LV", "LT")
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_SPAN = timedelta(days=365)
# Delivery day 1 Oct 2025 (CEST) is the first day of 15-minute day-ahead prices.
FIFTEEN_MINUTE_FROM = datetime(2025, 9, 30, 22, 0, tzinfo=UTC)


class EleringError(RuntimeError):
    """The API answered with an error that retrying did not fix."""


def format_time(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise ValueError("timestamps must be timezone aware")
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _default_step(start: datetime) -> timedelta:
    return timedelta(minutes=15) if start >= FIFTEEN_MINUTE_FROM else timedelta(hours=1)


def parse_prices(body: bytes, areas: tuple[str, ...] = AREAS) -> dict[str, list[PricePoint]]:
    """Points per area. Each item has a start `timestamp` (Unix s); the end is the next start.

    The last point of a series takes the step before it (or the market's resolution at
    that time when a series has a single point).
    """
    payload = json.loads(body)
    if not payload.get("success", False):
        raise EleringError("Elering answered success=false")
    data = payload.get("data") or {}
    result: dict[str, list[PricePoint]] = {}
    for area in areas:
        items = data.get(area.lower()) or []
        rows = sorted(
            (datetime.fromtimestamp(int(i["timestamp"]), UTC), float(i["price"]))
            for i in items
            if i.get("price") is not None
        )
        points: list[PricePoint] = []
        for n, (start, price) in enumerate(rows):
            if n + 1 < len(rows):
                step = rows[n + 1][0] - start
                # A gap in the data must not stretch one price over it.
                if step > timedelta(hours=1):
                    step = _default_step(start)
            elif n > 0:
                step = start - rows[n - 1][0]
            else:
                step = _default_step(start)
            if step not in (timedelta(minutes=15), timedelta(hours=1)):
                step = _default_step(start)
            points.append(PricePoint(area, start, start + step, price))
        result[area] = points
    return result


class EleringClient:
    def __init__(
        self,
        base_url: str = BASE_URL,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 60.0,
        max_attempts: int = 4,
        backoff_base_s: float = 5.0,
        min_interval_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout_s,
            transport=transport,
            headers={"User-Agent": "SpotForecastFi (+https://github.com/valveo/SpotForecastFi)"},
        )
        self._max_attempts = max_attempts
        self._backoff_base_s = backoff_base_s
        self._min_interval_s = min_interval_s
        self._sleep = sleep
        self._now = now
        self._last_request: float | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> EleringClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get(self, path: str, params: dict[str, str]) -> httpx.Response:
        for attempt in range(1, self._max_attempts + 1):
            if self._last_request is not None:
                wait = self._min_interval_s - (time.monotonic() - self._last_request)
                if wait > 0:
                    self._sleep(wait)
            self._last_request = time.monotonic()
            try:
                response = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt == self._max_attempts:
                    raise EleringError(f"network error: {exc.__class__.__name__}") from exc
                self._sleep(self._backoff_base_s * 2 ** (attempt - 1))
                continue
            if response.status_code in RETRY_STATUSES and attempt < self._max_attempts:
                delay = self._backoff_base_s * 2 ** (attempt - 1)
                log.warning("Elering HTTP %s, retry in %.0f s", response.status_code, delay)
                self._sleep(delay)
                continue
            if response.status_code != 200:
                raise EleringError(f"Elering answered HTTP {response.status_code}")
            return response
        raise AssertionError("unreachable")

    def day_ahead_prices(
        self, start: datetime, end: datetime, areas: tuple[str, ...] = ("FI", "EE")
    ) -> tuple[bytes, list[PriceResponse]]:
        """Prices whose period starts in [start, end), one response per area, plus the raw body."""
        if end - start > MAX_SPAN:
            raise ValueError("Elering allows at most one year per request")
        unknown = [a for a in areas if a not in AREAS]
        if unknown:
            raise ValueError(f"Elering has no prices for {unknown}")
        # The API's end is inclusive; stop just before `end`.
        response = self._get(
            "/api/nps/price",
            {"start": format_time(start), "end": format_time(end - timedelta(milliseconds=1))},
        )
        retrieved_at = self._now()
        parsed = parse_prices(response.content, areas)
        responses = [
            PriceResponse(
                area, response.content, retrieved_at, [p for p in parsed[area] if start <= p.valid_from < end]
            )
            for area in areas
        ]
        return response.content, responses
