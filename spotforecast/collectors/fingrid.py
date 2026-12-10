"""Client for the Fingrid open data API (https://data.fingrid.fi/instructions).

Limits per API key: 10 000 requests a day and one request every two seconds.
The client enforces the two second spacing itself and retries rate limit,
server and network errors with exponential backoff.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

log = logging.getLogger(__name__)

MIN_REQUEST_SPACING_S = 2.1
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
PAGE_SIZE = 20_000
MAX_PAGES = 50


class FingridError(RuntimeError):
    """The API answered with an error that retrying did not fix."""


@dataclass(frozen=True)
class FingridPage:
    """One raw page of a dataset query, kept byte for byte for the archive."""

    dataset_id: int
    url: str
    params: dict[str, str]
    status_code: int
    body: bytes
    retrieved_at: datetime

    def json(self) -> Any:
        import json

        return json.loads(self.body)


def format_time(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise ValueError("timestamps must be timezone aware")
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FingridClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://data.fingrid.fi/api",
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 30.0,
        max_attempts: int = 5,
        backoff_base_s: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url,
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=timeout_s,
            transport=transport,
        )
        self._max_attempts = max_attempts
        self._backoff_base_s = backoff_base_s
        self._sleep = sleep
        self._monotonic = monotonic
        self._now = now
        self._last_request: float | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> FingridClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _wait_for_slot(self) -> None:
        if self._last_request is not None:
            wait = MIN_REQUEST_SPACING_S - (self._monotonic() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._monotonic()

    def _get(self, path: str, params: dict[str, str]) -> httpx.Response:
        for attempt in range(1, self._max_attempts + 1):
            self._wait_for_slot()
            try:
                response = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt == self._max_attempts:
                    raise FingridError(f"network error on {path}: {exc.__class__.__name__}") from exc
                delay = self._backoff(attempt, None)
                name = exc.__class__.__name__
                log.warning("Fingrid %s network error (%s), retry in %.0f s", path, name, delay)
                self._sleep(delay)
                continue
            if response.status_code in RETRY_STATUSES and attempt < self._max_attempts:
                delay = self._backoff(attempt, response.headers.get("Retry-After"))
                log.warning("Fingrid %s HTTP %s, retry in %.0f s", path, response.status_code, delay)
                self._sleep(delay)
                continue
            if response.status_code >= 400:
                # Never include request headers here: they carry the API key.
                raise FingridError(f"Fingrid {path} answered HTTP {response.status_code}")
            return response
        raise AssertionError("unreachable")

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return max(float(retry_after), MIN_REQUEST_SPACING_S)
            except ValueError:
                pass
        return min(self._backoff_base_s * 2 ** (attempt - 1), 300.0)

    def dataset_data(self, dataset_id: int, start: datetime, end: datetime) -> list[FingridPage]:
        """Fetch every page of one dataset between start and end (UTC)."""
        path = f"/datasets/{dataset_id}/data"
        pages: list[FingridPage] = []
        page = 1
        while True:
            params = {
                "startTime": format_time(start),
                "endTime": format_time(end),
                "format": "json",
                "pageSize": str(PAGE_SIZE),
                "page": str(page),
                "sortBy": "startTime",
                "sortOrder": "asc",
            }
            response = self._get(path, params)
            fetched = FingridPage(
                dataset_id=dataset_id,
                url=str(response.request.url.copy_with(query=None)),
                params=params,
                status_code=response.status_code,
                body=response.content,
                retrieved_at=self._now(),
            )
            pages.append(fetched)
            next_page = _next_page(fetched.json())
            if next_page is None or next_page <= page:
                return pages
            if len(pages) >= MAX_PAGES:
                raise FingridError(f"dataset {dataset_id}: more than {MAX_PAGES} pages, narrow the window")
            page = next_page


def _next_page(payload: Any) -> int | None:
    if not isinstance(payload, dict):
        raise FingridError("unexpected Fingrid response: not a JSON object")
    pagination = payload.get("pagination") or {}
    next_page = pagination.get("nextPage")
    return int(next_page) if next_page else None
