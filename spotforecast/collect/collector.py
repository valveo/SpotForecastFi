"""Collector service (PLAN.md phase 2).

Each cycle:
1. imports new forecast snapshots written by the archiver,
2. fetches realised Fingrid values (wind, consumption, production),
3. fetches ENTSO-E day-ahead prices for FI and its neighbours.
A failing step is logged and the others still run. Raw responses go to
RAW_DIR, pruned after RAW_RETENTION_DAYS.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import Engine

from spotforecast.archive import raw_store
from spotforecast.archive.archiver import next_run
from spotforecast.collectors.elering import AREAS as ELERING_AREAS
from spotforecast.collectors.elering import EleringClient, EleringError
from spotforecast.collectors.elering import format_time as elering_time
from spotforecast.collectors.entsoe import AREAS, EntsoeClient, EntsoeError, format_period
from spotforecast.collectors.entsoe_outages import parse_response as parse_outages
from spotforecast.collectors.fingrid import FingridClient, FingridError
from spotforecast.collectors.fingrid_datasets import DATASETS, OBSERVATION_DATASETS
from spotforecast.collectors.openmeteo import (
    DEFAULT_LOCATIONS,
    DEFAULT_MODEL,
    DEFAULT_VARIABLES,
    Location,
    OpenMeteoClient,
    OpenMeteoError,
    RunNotAvailableError,
    latest_available_run,
    parse_locations,
    run_times,
)
from spotforecast.config import ConfigError, env_int
from spotforecast.ingest import fingrid as fingrid_ingest
from spotforecast.ingest import weather as weather_ingest
from spotforecast.ingest.outages import store_outages
from spotforecast.ingest.prices import store_prices

log = logging.getLogger(__name__)
HELSINKI = ZoneInfo("Europe/Helsinki")


@dataclass(frozen=True)
class CollectorSettings:
    fingrid_api_key: str | None = field(repr=False)
    entsoe_token: str | None = field(repr=False)
    archive_dir: Path
    raw_dir: Path
    price_areas: tuple[str, ...] = tuple(AREAS)
    interval_minutes: int = 15
    raw_retention_days: int = 90
    observation_lookback_hours: int = 48
    weather_enabled: bool = True
    weather_model: str = DEFAULT_MODEL
    weather_variables: tuple[str, ...] = DEFAULT_VARIABLES
    weather_locations: tuple[Location, ...] = DEFAULT_LOCATIONS
    weather_publish_delay: timedelta = timedelta(hours=6)
    # The same 6-hourly cycle as live collection (latest_available_run), so a
    # backtest sees the same runs production would have used.
    weather_backfill_run_hours: tuple[int, ...] = (0, 6, 12, 18)
    outage_areas: tuple[str, ...] = ("FI",)
    outage_interval_minutes: int = 60
    outage_lookahead_days: int = 60
    # Fallback and history source for FI (and EE) prices; ENTSO-E stays primary.
    elering_enabled: bool = True

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> CollectorSettings:
        env = dict(os.environ if env is None else env)
        areas = tuple(
            a.strip().upper() for a in env.get("PRICE_AREAS", ",".join(AREAS)).split(",") if a.strip()
        )
        unknown = [a for a in areas if a not in AREAS]
        if unknown:
            raise ConfigError(f"PRICE_AREAS has unknown areas {unknown}; known: {list(AREAS)}")
        fingrid = env.get("FINGRID_API_KEY", "").strip() or None
        entsoe = env.get("ENTSOE_API_TOKEN", "").strip() or None
        try:
            locations = (
                parse_locations(env["WEATHER_LOCATIONS"])
                if env.get("WEATHER_LOCATIONS", "").strip()
                else DEFAULT_LOCATIONS
            )
        except ValueError as exc:
            raise ConfigError("WEATHER_LOCATIONS must look like name:lat:lon,name:lat:lon") from exc
        variables = tuple(
            v.strip()
            for v in env.get("WEATHER_VARIABLES", ",".join(DEFAULT_VARIABLES)).split(",")
            if v.strip()
        )
        outage_areas = tuple(a.strip().upper() for a in env.get("OUTAGE_AREAS", "FI").split(",") if a.strip())
        bad = [a for a in outage_areas if a not in AREAS]
        if bad:
            raise ConfigError(f"OUTAGE_AREAS has unknown areas {bad}; known: {list(AREAS)}")
        return cls(
            fingrid_api_key=fingrid,
            entsoe_token=entsoe,
            archive_dir=Path(env.get("ARCHIVE_DIR", "/data/archive")),
            raw_dir=Path(env.get("RAW_DIR", "/data/raw")),
            price_areas=areas,
            interval_minutes=env_int(env, "COLLECT_INTERVAL_MINUTES", 15, minimum=1),
            raw_retention_days=env_int(env, "RAW_RETENTION_DAYS", 90),
            observation_lookback_hours=env_int(env, "OBSERVATION_LOOKBACK_HOURS", 48, minimum=1),
            weather_enabled=env.get("WEATHER_ENABLED", "true").strip().lower() not in ("0", "false", "no"),
            weather_model=env.get("WEATHER_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
            weather_variables=variables,
            weather_locations=locations,
            weather_publish_delay=timedelta(hours=env_int(env, "WEATHER_PUBLISH_DELAY_HOURS", 6, minimum=1)),
            outage_areas=outage_areas,
            elering_enabled=env.get("ELERING_ENABLED", "true").strip().lower() not in ("0", "false", "no"),
        )


def local_day_start(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=HELSINKI).astimezone(UTC)


def price_window(now: datetime) -> tuple[datetime, datetime]:
    """Yesterday through D+2 in Finnish days; covers late corrections and new prices."""
    today = now.astimezone(HELSINKI).date()
    return local_day_start(today - timedelta(days=1)), local_day_start(today + timedelta(days=3))


def chunks(start: datetime, end: datetime, size: timedelta) -> Iterator[tuple[datetime, datetime]]:
    cursor = start
    while cursor < end:
        nxt = min(cursor + size, end)
        yield cursor, nxt
        cursor = nxt


class Collector:
    def __init__(
        self,
        settings: CollectorSettings,
        engine: Engine,
        fingrid: FingridClient | None,
        entsoe: EntsoeClient | None,
        weather: OpenMeteoClient | None = None,
        elering: EleringClient | None = None,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.fingrid = fingrid
        self.entsoe = entsoe
        self.weather = weather if settings.weather_enabled else None
        self.elering = elering if settings.elering_enabled else None
        self._last_outage_fetch: datetime | None = None

    def import_archive(self) -> int:
        if not self.settings.archive_dir.exists():
            return 0
        count = fingrid_ingest.import_archive(self.engine, self.settings.archive_dir)
        if count:
            log.info("imported %d archived forecast snapshot(s)", count)
        return count

    def fetch_observations(self, start: datetime, end: datetime) -> int:
        if self.fingrid is None:
            return 0
        total = 0
        for dataset_id in OBSERVATION_DATASETS:
            dataset = DATASETS[dataset_id]
            try:
                pages = self.fingrid.dataset_data(dataset_id, start, end)
            except FingridError as exc:
                log.error("Fingrid dataset %s failed: %s", dataset_id, exc)
                continue
            for number, page in enumerate(pages, start=1):
                raw_store.write_page(self.settings.raw_dir, page, number, page.retrieved_at)
            with self.engine.begin() as conn:
                total += fingrid_ingest.store_observations(conn, dataset, pages)
        return total

    def fetch_prices(self, start: datetime, end: datetime) -> int:
        if self.entsoe is None:
            return 0
        total = 0
        for area in self.settings.price_areas:
            try:
                response = self.entsoe.day_ahead_prices(area, start, end)
            except (EntsoeError, ValueError) as exc:
                log.error("ENTSO-E prices for %s failed: %s", area, exc)
                continue
            raw_store.write_raw(
                self.settings.raw_dir,
                source="entsoe",
                dataset=f"A44-{area}",
                stamp_at=response.retrieved_at,
                retrieved_at=response.retrieved_at,
                # The token is deliberately left out.
                request={"area": area, "periodStart": format_period(start), "periodEnd": format_period(end)},
                status_code=200,
                body=response.body,
            )
            with self.engine.begin() as conn:
                total += store_prices(conn, response)
        return total

    def fetch_elering_prices(self, start: datetime, end: datetime) -> int:
        """FI and EE prices from Elering; stored as source 'elering' next to ENTSO-E's."""
        if self.elering is None:
            return 0
        areas = tuple(a for a in self.settings.price_areas if a in ELERING_AREAS)
        if not areas:
            return 0
        try:
            body, responses = self.elering.day_ahead_prices(start, end, areas)
        except (EleringError, ValueError) as exc:
            log.error("Elering prices failed: %s", exc)
            return 0
        retrieved_at = responses[0].retrieved_at
        raw_store.write_raw(
            self.settings.raw_dir,
            source="elering",
            dataset="nps-price",
            stamp_at=retrieved_at,
            retrieved_at=retrieved_at,
            request={"start": elering_time(start), "end": elering_time(end)},
            status_code=200,
            body=body,
        )
        total = 0
        with self.engine.begin() as conn:
            for response in responses:
                total += store_prices(conn, response, source="elering", dataset=f"nps-price:{response.area}")
        return total

    def fetch_outages(self, start: datetime, end: datetime) -> int:
        """Generation unit unavailability (A80), both active and cancelled messages."""
        if self.entsoe is None:
            return 0
        new = 0
        for area in self.settings.outage_areas:
            for doc_status in (None, "A09"):
                try:
                    pages = self.entsoe.generation_unavailability(area, start, end, doc_status)
                except (EntsoeError, ValueError) as exc:
                    log.error("ENTSO-E outages for %s failed: %s", area, exc)
                    continue
                for number, (body, retrieved_at) in enumerate(pages, start=1):
                    raw_store.write_raw(
                        self.settings.raw_dir,
                        source="entsoe",
                        dataset=f"A80-{area}" + (f"-{doc_status}" if doc_status else ""),
                        stamp_at=retrieved_at,
                        retrieved_at=retrieved_at,
                        request={
                            "area": area,
                            "docStatus": doc_status,
                            "periodStart": format_period(start),
                            "periodEnd": format_period(end),
                        },
                        status_code=200,
                        body_bytes=body,
                        page_number=number,
                    )
                    with self.engine.begin() as conn:
                        new += store_outages(conn, area, parse_outages(body), body, retrieved_at)
        return new

    def fetch_outages_if_due(self, now: datetime) -> int:
        due = self._last_outage_fetch is None or now - self._last_outage_fetch >= timedelta(
            minutes=self.settings.outage_interval_minutes
        )
        if not due:
            return 0
        self._last_outage_fetch = now
        return self.fetch_outages(
            now - timedelta(days=1), now + timedelta(days=self.settings.outage_lookahead_days)
        )

    def fetch_weather_run(self, run: datetime, live: bool) -> int:
        """Fetch one model run unless it is already stored. Returns rows written."""
        if self.weather is None:
            return 0
        s = self.settings
        with self.engine.connect() as conn:
            missing = weather_ingest.missing_pairs(
                conn, s.weather_model, run, (loc.name for loc in s.weather_locations), s.weather_variables
            )
        if not missing:
            return 0
        # Request only what is missing, e.g. a location added after the run was first fetched.
        locations = tuple(loc for loc in s.weather_locations if any(loc.name == m[0] for m in missing))
        variables = tuple(v for v in s.weather_variables if any(v == m[1] for m in missing))
        response = self.weather.run(run, locations, variables, s.weather_model)
        response = replace(
            response, values=[v for v in response.values if (v.location, v.variable) in missing]
        )
        raw_store.write_raw(
            s.raw_dir,
            source="open-meteo",
            dataset=s.weather_model,
            stamp_at=response.retrieved_at,
            retrieved_at=response.retrieved_at,
            request=response.params,
            status_code=200,
            body=response.body,
        )
        with self.engine.begin() as conn:
            return weather_ingest.store_run(conn, response, live=live, publish_delay=s.weather_publish_delay)

    def fetch_latest_weather(self, now: datetime) -> int:
        """Newest run that should be published; fall back one cycle if it is late."""
        run = latest_available_run(now, self.settings.weather_publish_delay)
        for candidate in (run, run - timedelta(hours=6)):
            try:
                return self.fetch_weather_run(candidate, live=True)
            except RunNotAvailableError as exc:
                log.info("weather run not available yet: %s", exc)
        return 0

    def run_cycle(self, now: datetime) -> None:
        steps: list[tuple[str, Callable[[], int]]] = [
            ("archive import", self.import_archive),
            (
                "observations",
                lambda: self.fetch_observations(
                    now - timedelta(hours=self.settings.observation_lookback_hours), now
                ),
            ),
            ("prices", lambda: self.fetch_prices(*price_window(now))),
            ("prices (Elering)", lambda: self.fetch_elering_prices(*price_window(now))),
            ("weather", lambda: self.fetch_latest_weather(now)),
            ("outages", lambda: self.fetch_outages_if_due(now)),
        ]
        for name, step in steps:
            try:
                count = step()
                log.info("%s: %d row(s)", name, count)
            except Exception:
                log.exception("%s failed", name)
        removed = raw_store.prune(self.settings.raw_dir, self.settings.raw_retention_days, now.date())
        if removed:
            log.info("pruned %d raw day folder(s)", removed)

    def run_forever(
        self, stop: threading.Event, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        log.info("collector started, every %d min", self.settings.interval_minutes)
        while not stop.is_set():
            self.run_cycle(clock())
            wake = next_run(clock(), self.settings.interval_minutes, 300)
            stop.wait(max((wake - clock()).total_seconds(), 1.0))

    def backfill(self, since: date, until: date, what: set[str], now: datetime | None = None) -> None:
        """Fetch history in chunks. Safe to rerun: every write is idempotent."""
        start, end = local_day_start(since), local_day_start(until)
        if "prices" in what:
            for a, b in chunks(start, end, timedelta(days=90)):
                log.info("prices %s..%s: %d row(s)", a.date(), b.date(), self.fetch_prices(a, b))
            for a, b in chunks(start, end, timedelta(days=360)):
                count = self.fetch_elering_prices(a, b)
                log.info("prices (Elering) %s..%s: %d row(s)", a.date(), b.date(), count)
        if "weather" in what and self.weather is not None:
            # Runs that cannot be published yet are not requested.
            last_run = latest_available_run(now or datetime.now(UTC), self.settings.weather_publish_delay)
            runs = run_times(
                start, min(end, last_run + timedelta(seconds=1)), self.settings.weather_backfill_run_hours
            )
            for run in runs:
                try:
                    count = self.fetch_weather_run(run, live=False)
                except RunNotAvailableError as exc:
                    log.warning("skip: %s", exc)
                    continue
                except OpenMeteoError as exc:
                    log.error("weather run %s failed: %s", run, exc)
                    continue
                if count:
                    log.info("weather run %s: %d value(s)", run.isoformat(), count)
        if "outages" in what:
            # The API allows at most one year per request.
            for a, b in chunks(start, end, timedelta(days=360)):
                log.info("outages %s..%s: %d new revision(s)", a.date(), b.date(), self.fetch_outages(a, b))
        if "observations" in what:
            # 20 000 rows a page is about 200 days of 15-minute data.
            for a, b in chunks(start, end, timedelta(days=180)):
                log.info("observations %s..%s: %d row(s)", a.date(), b.date(), self.fetch_observations(a, b))
