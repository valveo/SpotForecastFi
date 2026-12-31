"""Open-Meteo weather forecasts, fetched by model run.

Both live collection and the historical backtest use the Single Runs API
(https://open-meteo.com/en/docs/single-runs-api), so production features are
built from exactly the same model and variables as the backtest (PLAN.md 8).
A run is named by its initialisation time; it is published some hours later
(about 4-6 h for global models), so the newest usable run is chosen with
that delay.

Open-Meteo's free API is for non-commercial use only.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

log = logging.getLogger(__name__)

SINGLE_RUNS_URL = "https://single-runs-api.open-meteo.com/v1/forecast"
DEFAULT_MODEL = "ecmwf_ifs"
# 144 h covers all of D+5 from a 00 UTC run (the 5-day forecast). It costs no more of
# the Open-Meteo quota than 120 h (one call per location up to two weeks). Hours past a
# run's end, or not published yet, are null. Runs stored before were 120 h.
FORECAST_HOURS = 144
DEFAULT_VARIABLES = ("temperature_2m", "wind_speed_100m", "shortwave_radiation", "cloud_cover")
# Hourly values that describe the hour before their timestamp (means or sums).
PRECEDING_HOUR = frozenset(
    {
        "shortwave_radiation",
        "direct_radiation",
        "diffuse_radiation",
        "direct_normal_irradiance",
        "precipitation",
        "rain",
        "snowfall",
        "showers",
        "wind_gusts_10m",
    }
)
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True)
class Location:
    name: str
    latitude: float
    longitude: float


# Wind clusters on the west and north coasts, the main consumption areas and the east.
DEFAULT_LOCATIONS: tuple[Location, ...] = (
    Location("helsinki", 60.17, 24.94),
    Location("tampere", 61.50, 23.79),
    Location("turku", 60.45, 22.27),
    Location("pori", 61.49, 21.80),
    Location("vaasa", 63.10, 21.62),
    Location("raahe", 64.68, 24.48),
    Location("oulu", 65.01, 25.47),
    Location("kemi", 65.74, 24.56),
    Location("kajaani", 64.23, 27.73),
    Location("joensuu", 62.60, 29.76),
    Location("rovaniemi", 66.50, 25.73),
)


class OpenMeteoError(RuntimeError):
    pass


class RunNotAvailableError(OpenMeteoError):
    """The requested model run is not (yet) published or not archived."""


class QuotaExceededError(OpenMeteoError):
    """The API's hourly or daily request limit is used up; retrying now will not help.

    The free API counts a request as several calls (one per location, more for many
    variables or long ranges), so a long backfill reaches the daily limit.
    """

    def __init__(self, scope: str, reason: str) -> None:
        super().__init__(f"Open-Meteo {scope} request limit reached: {reason}")
        self.scope = scope


def quota_scope(response: httpx.Response) -> str:
    """'minutely', 'hourly' or 'daily' from a 429 answer's reason (minutely if unknown)."""
    reason = _reason(response).lower()
    for scope in ("daily", "hourly"):
        if scope in reason:
            return scope
    return "minutely"


@dataclass(frozen=True)
class WeatherValue:
    location: str
    variable: str
    valid_from: datetime
    valid_to: datetime
    value: float | None
    unit: str


@dataclass(frozen=True)
class RunResponse:
    model: str
    run: datetime
    body: bytes
    retrieved_at: datetime
    params: dict[str, str]
    values: list[WeatherValue]


def parse_locations(raw: str) -> tuple[Location, ...]:
    """Parse "name:lat:lon,name:lat:lon"."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        name, lat, lon = part.split(":")
        out.append(Location(name.strip().lower(), float(lat), float(lon)))
    if not out:
        raise ValueError("no locations")
    return tuple(out)


def run_times(start: datetime, end: datetime, hours: tuple[int, ...]) -> list[datetime]:
    day = start.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    runs = []
    while day < end:
        runs.extend(day.replace(hour=h) for h in sorted(hours) if start <= day.replace(hour=h) < end)
        day += timedelta(days=1)
    return runs


def last_valid_from(run: datetime, variable: str, forecast_hours: int = FORECAST_HOURS) -> datetime:
    """Start of the last hour a complete response of this length covers for a variable."""
    shift = 1 if variable in PRECEDING_HOUR else 0
    return run + timedelta(hours=forecast_hours - 1 - shift)


def latest_available_run(now: datetime, publish_delay: timedelta, cycle_hours: int = 6) -> datetime:
    ready = now.astimezone(UTC) - publish_delay
    hour = ready.hour - ready.hour % cycle_hours
    return ready.replace(hour=hour, minute=0, second=0, microsecond=0)


def parse_response(
    payload: Any, locations: tuple[Location, ...], variables: tuple[str, ...]
) -> list[WeatherValue]:
    items = payload if isinstance(payload, list) else [payload]
    if len(items) != len(locations):
        raise OpenMeteoError(f"expected {len(locations)} locations, got {len(items)}")
    values: list[WeatherValue] = []
    for location, item in zip(locations, items, strict=True):
        if item.get("utc_offset_seconds", 0) != 0:
            raise OpenMeteoError("response is not in UTC")
        hourly = item.get("hourly") or {}
        units = item.get("hourly_units") or {}
        times = [datetime.fromisoformat(t).replace(tzinfo=UTC) for t in hourly.get("time", [])]
        for variable in variables:
            series = hourly.get(variable)
            if series is None:
                raise OpenMeteoError(f"variable {variable} missing from response")
            shift = timedelta(hours=1) if variable in PRECEDING_HOUR else timedelta(0)
            for ts, value in zip(times, series, strict=True):
                values.append(
                    WeatherValue(
                        location=location.name,
                        variable=variable,
                        valid_from=ts - shift,
                        valid_to=ts - shift + timedelta(hours=1),
                        value=None if value is None else float(value),
                        unit=units.get(variable, ""),
                    )
                )
    return values


class OpenMeteoClient:
    def __init__(
        self,
        base_url: str = SINGLE_RUNS_URL,
        *,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 60.0,
        max_attempts: int = 4,
        backoff_base_s: float = 10.0,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        # The exact endpoint URL, not httpx's base_url, which would add a trailing
        # slash (".../v1/forecast/"); the same applies to customer endpoints.
        self._url = base_url
        self._client = httpx.Client(timeout=timeout_s, transport=transport)
        self._api_key = api_key
        self._max_attempts = max_attempts
        self._backoff_base_s = backoff_base_s
        self._sleep = sleep
        self._now = now

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OpenMeteoClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def run(
        self,
        run: datetime,
        locations: tuple[Location, ...],
        variables: tuple[str, ...] = DEFAULT_VARIABLES,
        model: str = DEFAULT_MODEL,
        forecast_hours: int = FORECAST_HOURS,
    ) -> RunResponse:
        params = {
            "latitude": ",".join(f"{loc.latitude:.4f}" for loc in locations),
            "longitude": ",".join(f"{loc.longitude:.4f}" for loc in locations),
            "hourly": ",".join(variables),
            "models": model,
            "run": run.astimezone(UTC).strftime("%Y-%m-%dT%H:%M"),
            "forecast_hours": str(forecast_hours),
            "timezone": "GMT",
            "wind_speed_unit": "ms",
        }
        query = {**params, "apikey": self._api_key} if self._api_key else params
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._client.get(self._url, params=query)
            except httpx.TransportError as exc:
                if attempt == self._max_attempts:
                    raise OpenMeteoError(f"network error: {exc.__class__.__name__}") from exc
                self._sleep(self._backoff_base_s * 2 ** (attempt - 1))
                continue
            if response.status_code == 429:
                scope = quota_scope(response)
                if scope != "minutely":
                    raise QuotaExceededError(scope, _reason(response))
            if response.status_code in RETRY_STATUSES and attempt < self._max_attempts:
                delay = self._backoff_base_s * 2 ** (attempt - 1)
                if response.status_code == 429:
                    delay = max(delay, 60.0)  # the per-minute limit clears within a minute
                log.warning("Open-Meteo HTTP %s, retry in %.0f s", response.status_code, delay)
                self._sleep(delay)
                continue
            break
        if response.status_code == 400:
            reason = _reason(response)
            raise RunNotAvailableError(f"run {params['run']} {model}: {reason}")
        if response.status_code != 200:
            raise OpenMeteoError(f"Open-Meteo answered HTTP {response.status_code}")
        values = parse_response(response.json(), locations, variables)
        return RunResponse(model, run, response.content, self._now(), params, values)


def _reason(response: httpx.Response) -> str:
    try:
        return str(response.json().get("reason", "bad request"))
    except ValueError:
        return "bad request"
