"""ENTSO-E Transparency Platform: day-ahead prices (document type A44).

API guide: https://transparency.entsoe.eu/content/static_content/Static%20content/web%20api/Guide.html
The security token goes in the query string, so request URLs are never logged.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from defusedxml import ElementTree

log = logging.getLogger(__name__)

BASE_URL = "https://web-api.tp.entsoe.eu/api"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

# Bidding zone EIC codes.
AREAS: dict[str, str] = {
    "FI": "10YFI-1--------U",
    "SE1": "10Y1001A1001A44P",
    "SE3": "10Y1001A1001A46L",
    "EE": "10Y1001A1001A39I",
}

_RESOLUTION = re.compile(r"^PT(\d+)M$")


class EntsoeError(RuntimeError):
    """The API answered with an error that retrying did not fix."""


@dataclass(frozen=True)
class PricePoint:
    area: str
    valid_from: datetime
    valid_to: datetime
    price_eur_mwh: float


@dataclass(frozen=True)
class PriceResponse:
    area: str
    body: bytes
    retrieved_at: datetime
    points: list[PricePoint]


def format_period(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise ValueError("timestamps must be timezone aware")
    return ts.astimezone(UTC).strftime("%Y%m%d%H%M")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(elem, name: str):
    for child in elem:
        if _local(child.tag) == name:
            return child
    return None


def _findall(elem, name: str):
    return [child for child in elem if _local(child.tag) == name]


def _text(elem, path: str) -> str:
    node = elem
    for part in path.split("/"):
        node = _find(node, part)
        if node is None:
            raise EntsoeError(f"missing {path} in ENTSO-E response")
    return (node.text or "").strip()


def parse_prices(body: bytes, area: str) -> list[PricePoint]:
    """Parse an A44 Publication_MarketDocument.

    Points may be left out when the price equals the previous position
    (curve type A03); the missing positions repeat the previous price.
    Every series is kept at its own resolution.
    """
    root = ElementTree.fromstring(body)
    kind = _local(root.tag)
    if kind == "Acknowledgement_MarketDocument":
        reason = _find(root, "Reason")
        text = _text(reason, "text") if reason is not None else ""
        if "No matching data" in text:
            return []
        raise EntsoeError(f"ENTSO-E refused the request: {text or 'no reason given'}")
    if kind != "Publication_MarketDocument":
        raise EntsoeError(f"unexpected ENTSO-E document {kind}")

    points: dict[tuple[datetime, datetime], PricePoint] = {}
    for series in _findall(root, "TimeSeries"):
        curve = _find(series, "curveType")
        curve_type = (curve.text or "").strip() if curve is not None else "A01"
        for period in _findall(series, "Period"):
            start = datetime.fromisoformat(_text(period, "timeInterval/start").replace("Z", "+00:00"))
            end = datetime.fromisoformat(_text(period, "timeInterval/end").replace("Z", "+00:00"))
            match = _RESOLUTION.match(_text(period, "resolution"))
            if not match:
                raise EntsoeError(f"unsupported resolution {_text(period, 'resolution')}")
            step = timedelta(minutes=int(match.group(1)))
            count = int((end - start) / step)
            given = {
                int(_text(p, "position")): float(_text(p, "price.amount")) for p in _findall(period, "Point")
            }
            last: float | None = None
            for position in range(1, count + 1):
                price = given.get(position)
                if price is None:
                    if curve_type != "A03" or last is None:
                        continue
                    price = last
                last = price
                frm = start + (position - 1) * step
                points[(frm, frm + step)] = PricePoint(area, frm, frm + step, price)
    return sorted(points.values(), key=lambda p: (p.valid_from, p.valid_to))


class EntsoeClient:
    def __init__(
        self,
        token: str,
        base_url: str = BASE_URL,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 60.0,
        max_attempts: int = 5,
        backoff_base_s: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._token = token
        # The full URL, not httpx's base_url: base_url adds a trailing slash, and
        # ENTSO-E answers /api/ with 404.
        self._url = base_url
        self._client = httpx.Client(timeout=timeout_s, transport=transport)
        self._max_attempts = max_attempts
        self._backoff_base_s = backoff_base_s
        self._sleep = sleep
        self._now = now

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> EntsoeClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get(self, params: dict[str, str]) -> httpx.Response:
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._client.get(self._url, params={**params, "securityToken": self._token})
            except httpx.TransportError as exc:
                if attempt == self._max_attempts:
                    raise EntsoeError(f"network error: {exc.__class__.__name__}") from exc
                self._sleep(self._backoff_base_s * 2 ** (attempt - 1))
                continue
            if response.status_code in RETRY_STATUSES and attempt < self._max_attempts:
                delay = self._backoff_base_s * 2 ** (attempt - 1)
                log.warning("ENTSO-E HTTP %s, retry in %.0f s", response.status_code, delay)
                self._sleep(delay)
                continue
            # A 400 carries an Acknowledgement document; "no data" is not an error.
            if response.status_code in (200, 400):
                return response
            if response.status_code == 401:
                raise EntsoeError("ENTSO-E rejected the security token (HTTP 401)")
            raise EntsoeError(f"ENTSO-E answered HTTP {response.status_code}")
        raise AssertionError("unreachable")

    def generation_unavailability(
        self, area: str, start: datetime, end: datetime, doc_status: str | None = None
    ) -> list[tuple[bytes, datetime]]:
        """Raw A80 responses for one area, paging with offset. Each item is (body, retrieved_at)."""
        from spotforecast.collectors.entsoe_outages import MAX_OFFSET, PAGE_SIZE, document_count

        pages: list[tuple[bytes, datetime]] = []
        for offset in range(0, MAX_OFFSET + 1, PAGE_SIZE):
            params = {
                "documentType": "A80",
                "biddingZone_Domain": AREAS[area],
                "periodStart": format_period(start),
                "periodEnd": format_period(end),
                "offset": str(offset),
            }
            if doc_status:
                params["docStatus"] = doc_status
            response = self._get(params)
            pages.append((response.content, self._now()))
            if document_count(response.content) < PAGE_SIZE:
                return pages
        raise EntsoeError(f"more than {MAX_OFFSET + PAGE_SIZE} outage documents, narrow the window")

    def day_ahead_prices(self, area: str, start: datetime, end: datetime) -> PriceResponse:
        eic = AREAS[area]
        response = self._get(
            {
                "documentType": "A44",
                "in_Domain": eic,
                "out_Domain": eic,
                "periodStart": format_period(start),
                "periodEnd": format_period(end),
                "contract_MarketAgreement.type": "A01",
            }
        )
        points = parse_prices(response.content, area)
        if response.status_code == 400 and points:
            raise EntsoeError("unexpected HTTP 400 with data")
        return PriceResponse(area, response.content, self._now(), points)
