"""Collector service (PLAN.md phase 2).

Each cycle:
1. imports new forecast snapshots written by the archiver,
2. fetches realised Fingrid values (wind, consumption, production),
3. fetches ENTSO-E day-ahead prices for FI and its neighbours, and FI/EE prices
   from Elering as a fallback.
A failing step is logged and the others still run. Raw responses go to
RAW_DIR, pruned after RAW_RETENTION_DAYS. Each cycle's per-source result and
freshness is written to RAW_DIR/status.json for the health check.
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
    QuotaExceededError,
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
# How often an incompletely published weather run is fetched again: hourly, as each fetch
# costs about one Open-Meteo call per location. A little under an hour, because the last
# fetch finished some seconds after its cycle began.
WEATHER_REFETCH_INTERVAL = timedelta(minutes=55)

# How old a source's last successful fetch may be before it counts as stale.
MAX_AGE = {
    "archive import": timedelta(hours=2),
    "observations": timedelta(hours=2),
    "prices": timedelta(hours=6),
    "prices (Elering)": timedelta(hours=6),
    "weather": timedelta(hours=12),
    "outages": timedelta(hours=3),
}


class StepError(Exception):
    """Some requests of a step failed; the others were stored. rows says how many."""

    def __init__(self, errors: list[str], rows: int) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors
        self.rows = rows


@dataclass
class StepResult:
    status: str  # ok, failed, disabled, skipped
    rows: int = 0
    error: str | None = None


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
        # An empty value (e.g. ${VAR:-} in docker-compose.yml) means "not set".
        env = {k: v for k, v in (os.environ if env is None else env).items() if v.strip()}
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
        *,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.fingrid = fingrid
        self.entsoe = entsoe
        self.weather = weather if settings.weather_enabled else None
        self.elering = elering if settings.elering_enabled else None
        self._last_outage_fetch: datetime | None = None
        self._sleep = sleep or __import__("time").sleep
        self._clock = clock
        self.weather_requests = 0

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
        errors: list[str] = []
        for dataset_id in OBSERVATION_DATASETS:
            dataset = DATASETS[dataset_id]
            try:
                pages = self.fingrid.dataset_data(dataset_id, start, end)
            except FingridError as exc:
                log.error("Fingrid dataset %s failed: %s", dataset_id, exc)
                errors.append(f"dataset {dataset_id}: {exc}")
                continue
            for number, page in enumerate(pages, start=1):
                raw_store.write_page(self.settings.raw_dir, page, number, page.retrieved_at)
            with self.engine.begin() as conn:
                total += fingrid_ingest.store_observations(conn, dataset, pages)
        if errors:
            raise StepError(errors, total)
        return total

    def fetch_prices(self, start: datetime, end: datetime) -> int:
        if self.entsoe is None:
            return 0
        total = 0
        errors: list[str] = []
        for area in self.settings.price_areas:
            try:
                response = self.entsoe.day_ahead_prices(area, start, end)
            except (EntsoeError, ValueError) as exc:
                log.error("ENTSO-E prices for %s failed: %s", area, exc)
                errors.append(f"{area}: {exc}")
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
        if errors:
            raise StepError(errors, total)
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
            raise StepError([f"Elering: {exc}"], 0) from exc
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
        errors: list[str] = []
        for area in self.settings.outage_areas:
            for doc_status in (None, "A09"):
                try:
                    pages = self.entsoe.generation_unavailability(area, start, end, doc_status)
                except (EntsoeError, ValueError) as exc:
                    log.error("ENTSO-E outages for %s failed: %s", area, exc)
                    errors.append(f"{area} {doc_status or 'active'}: {exc}")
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
        if errors:
            raise StepError(errors, new)
        return new

    def outages_due(self, now: datetime) -> bool:
        return self._last_outage_fetch is None or now - self._last_outage_fetch >= timedelta(
            minutes=self.settings.outage_interval_minutes
        )

    def fetch_outages_if_due(self, now: datetime) -> int:
        if not self.outages_due(now):
            return 0
        self._last_outage_fetch = now
        return self.fetch_outages(
            now - timedelta(days=1), now + timedelta(days=self.settings.outage_lookahead_days)
        )

    def fetch_weather_run(self, run: datetime, live: bool) -> int:
        """Fetch what is missing of one model run, if anything. Returns rows written."""
        if self.weather is None:
            return 0
        s = self.settings
        with self.engine.connect() as conn:
            missing = weather_ingest.missing_pairs(
                conn, s.weather_model, run, (loc.name for loc in s.weather_locations), s.weather_variables
            )
            until = weather_ingest.stored_until(conn, s.weather_model, run)
        if not missing:
            return 0
        # Request only what is missing, e.g. a location added after the run was first fetched.
        locations = tuple(loc for loc in s.weather_locations if any(loc.name == m[0] for m in missing))
        variables = tuple(v for v in s.weather_variables if any(v == m[1] for m in missing))
        self.weather_requests += 1
        response = self.weather.run(run, locations, variables, s.weather_model)
        response = replace(response, values=weather_ingest.new_values(response.values, missing, until))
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
        """Newest run that should be published, falling back one cycle if it is late.

        Runs of the last day that were stored while still being published are then
        fetched again, once per WEATHER_REFETCH_INTERVAL each, until complete.
        """
        newest = latest_available_run(now, self.settings.weather_publish_delay)
        rows = 0
        for run in (newest, newest - timedelta(hours=6)):
            if self._weather_fetched_at(run) is not None:
                break  # stored; completing it is handled below
            try:
                rows += self.fetch_weather_run(run, live=True)
                break
            except RunNotAvailableError as exc:
                log.info("weather run not available yet: %s", exc)
        run = newest
        while now - run <= weather_ingest.SETTLED_AGE + WEATHER_REFETCH_INTERVAL:
            fetched_at = self._weather_fetched_at(run)
            if fetched_at is not None and now - fetched_at >= WEATHER_REFETCH_INTERVAL:
                try:
                    added = self.fetch_weather_run(run, live=True)
                except RunNotAvailableError as exc:
                    log.info("weather run not available now: %s", exc)
                else:
                    if added:
                        log.info("weather run %s: %d later value(s)", run.isoformat(), added)
                    rows += added
            run -= timedelta(hours=6)
        return rows

    def _weather_fetched_at(self, run: datetime) -> datetime | None:
        with self.engine.connect() as conn:
            return weather_ingest.last_fetched(conn, self.settings.weather_model, run)

    def enabled(self) -> dict[str, bool]:
        return {
            "archive import": True,
            "observations": self.fingrid is not None,
            "prices": self.entsoe is not None,
            "prices (Elering)": self.elering is not None,
            "weather": self.weather is not None,
            "outages": self.entsoe is not None,
        }

    def run_cycle(self, now: datetime) -> dict[str, StepResult]:
        """Run every step once. Returns each step's result and writes the status file."""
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
        enabled = self.enabled()
        results: dict[str, StepResult] = {}
        for name, step in steps:
            if not enabled[name]:
                results[name] = StepResult("disabled")
                continue
            if name == "outages" and not self.outages_due(now):
                results[name] = StepResult("skipped")
                continue
            try:
                count = step()
                results[name] = StepResult("ok", count)
                log.info("%s: %d row(s)", name, count)
            except StepError as exc:
                results[name] = StepResult("failed", exc.rows, str(exc))
                log.error("%s partly failed (%d row(s) stored): %s", name, exc.rows, exc)
            except Exception as exc:
                results[name] = StepResult("failed", 0, f"{exc.__class__.__name__}: {exc}")
                log.exception("%s failed", name)
        removed = raw_store.prune(self.settings.raw_dir, self.settings.raw_retention_days, now.date())
        if removed:
            log.info("pruned %d raw day folder(s)", removed)
        self._write_status(now, results)
        return results

    def _write_status(self, now: datetime, results: dict[str, StepResult]) -> None:
        try:
            previous = raw_store.read_status(self.settings.raw_dir).get("sources", {})
        except (OSError, ValueError):
            previous = {}
        sources = {}
        for name, result in results.items():
            entry = dict(previous.get(name, {}))
            entry.update(status=result.status, rows=result.rows, max_age_s=MAX_AGE[name].total_seconds())
            if result.status == "ok":
                entry["last_success"] = now.isoformat()
                entry.pop("last_error", None)
            elif result.status == "failed":
                entry["last_error"] = {"at": now.isoformat(), "error": result.error}
            sources[name] = entry
        try:
            raw_store.write_status(
                self.settings.raw_dir,
                {
                    "last_cycle_at": now.isoformat(),
                    "interval_minutes": self.settings.interval_minutes,
                    "sources": sources,
                },
            )
        except OSError as exc:
            log.error("cannot write collector status: %s", exc)

    def run_forever(
        self, stop: threading.Event, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        log.info("collector started, every %d min", self.settings.interval_minutes)
        while not stop.is_set():
            self.run_cycle(clock())
            wake = next_run(clock(), self.settings.interval_minutes, 300)
            stop.wait(max((wake - clock()).total_seconds(), 1.0))

    def _wait_until(self, moment: datetime, why: str) -> None:
        seconds = (moment - self._clock()).total_seconds()
        if seconds > 0:
            log.warning("%s; waiting until %s", why, moment.isoformat(timespec="minutes"))
            self._sleep(seconds)

    def _backfill_weather(
        self, runs: list[datetime], runs_per_day: int | None, wait_for_quota: bool
    ) -> list[str]:
        failures: list[str] = []
        day, used = self._clock().date(), 0
        index = 0
        while index < len(runs):
            run_at = runs[index]
            today = self._clock().date()
            if today != day:
                day, used = today, 0
            if runs_per_day is not None and used >= runs_per_day:
                if not wait_for_quota:
                    failures.append(
                        f"weather: stopped at run {run_at.isoformat()} after {used} request(s) today "
                        "(--weather-runs-per-day); rerun to continue"
                    )
                    return failures
                tomorrow = datetime.combine(day + timedelta(days=1), time(0, 5), tzinfo=UTC)
                self._wait_until(tomorrow, f"{used} weather requests today")
                continue
            before = self.weather_requests
            try:
                count = self.fetch_weather_run(run_at, live=False)
            except RunNotAvailableError as exc:
                log.warning("skip: %s", exc)  # not archived by the provider: not our failure
            except QuotaExceededError as exc:
                if not wait_for_quota:
                    failures.append(f"weather: {exc}; stopped at run {run_at.isoformat()}, rerun to continue")
                    return failures
                now = self._clock()
                if exc.scope == "daily":
                    resume = datetime.combine(now.date() + timedelta(days=1), time(0, 5), tzinfo=UTC)
                else:
                    resume = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1, minutes=1)
                self._wait_until(resume, str(exc))
                continue  # the same run again
            except OpenMeteoError as exc:
                log.error("weather run %s failed: %s", run_at, exc)
                failures.append(f"weather run {run_at.isoformat()}: {exc}")
            else:
                if count:
                    log.info("weather run %s: %d value(s)", run_at.isoformat(), count)
            used += self.weather_requests - before
            index += 1
        return failures

    def backfill(
        self,
        since: date,
        until: date,
        what: set[str],
        now: datetime | None = None,
        *,
        weather_runs_per_day: int | None = None,
        wait_for_quota: bool = False,
        newest_first: bool = False,
        run_hours: tuple[int, ...] | None = None,
    ) -> list[str]:
        """Fetch history in chunks. Safe to rerun: every write is idempotent.

        Returns the failures (empty if everything was fetched); a failed chunk
        does not stop the others. Weather runs already stored cost no request.
        `weather_runs_per_day` caps weather requests per UTC day, leaving room in the
        Open-Meteo quota for live collection; at the cap, or when the API reports its
        hourly or daily limit, the backfill waits for the next period if
        `wait_for_quota`, otherwise stops and reports where to continue. With
        `newest_first` weather runs are fetched from the latest back, so recent history
        is usable for training before the oldest runs arrive. `run_hours` limits the
        weather runs to those UTC initialisation hours (default: all four).
        """
        start, end = local_day_start(since), local_day_start(until)
        failures: list[str] = []

        def run(label: str, fetch: Callable[[], int]) -> None:
            try:
                log.info("%s: %d row(s)", label, fetch())
            except StepError as exc:
                log.error("%s partly failed (%d row(s) stored): %s", label, exc.rows, exc)
                failures.append(f"{label}: {exc}")
            except Exception as exc:
                log.exception("%s failed", label)
                failures.append(f"{label}: {exc.__class__.__name__}: {exc}")

        if "prices" in what:
            if self.entsoe is None and self.elering is None:
                failures.append("prices: ENTSOE_API_TOKEN not set and Elering is off")
            for a, b in chunks(start, end, timedelta(days=90)):
                run(f"prices {a.date()}..{b.date()}", lambda a=a, b=b: self.fetch_prices(a, b))
            for a, b in chunks(start, end, timedelta(days=360)):
                run(
                    f"prices (Elering) {a.date()}..{b.date()}",
                    lambda a=a, b=b: self.fetch_elering_prices(a, b),
                )
        if "weather" in what and self.weather is not None:
            # Runs that cannot be published yet are not requested.
            last_run = latest_available_run(now or datetime.now(UTC), self.settings.weather_publish_delay)
            runs = run_times(
                start,
                min(end, last_run + timedelta(seconds=1)),
                run_hours or self.settings.weather_backfill_run_hours,
            )
            if newest_first:
                runs.reverse()
            failures += self._backfill_weather(runs, weather_runs_per_day, wait_for_quota)
        if "outages" in what:
            if self.entsoe is None:
                failures.append("outages: ENTSOE_API_TOKEN not set")
            # The API allows at most one year per request.
            for a, b in chunks(start, end, timedelta(days=360)):
                run(f"outages {a.date()}..{b.date()}", lambda a=a, b=b: self.fetch_outages(a, b))
        if "observations" in what:
            if self.fingrid is None:
                failures.append("observations: FINGRID_API_KEY not set")
            # 20 000 rows a page is about 200 days of 15-minute data.
            for a, b in chunks(start, end, timedelta(days=180)):
                run(f"observations {a.date()}..{b.date()}", lambda a=a, b=b: self.fetch_observations(a, b))
        return failures


def is_healthy(status: dict, now: datetime) -> tuple[bool, str]:
    """Health of the collector from its status file.

    Unhealthy: no recent cycle, or every enabled source is stale. Degraded (still
    healthy, so optional sources do not restart the container): some enabled
    source has not succeeded within its MAX_AGE.
    """
    last = status.get("last_cycle_at")
    if not last:
        return False, "no collector cycle has completed yet"
    interval = int(status.get("interval_minutes") or 15)
    age = now - datetime.fromisoformat(last)
    if age > timedelta(minutes=2 * interval + 5):
        return False, f"last cycle {age} ago"
    enabled = {n: s for n, s in status.get("sources", {}).items() if s.get("status") != "disabled"}
    stale = []
    for name, src in sorted(enabled.items()):
        success = src.get("last_success")
        default = MAX_AGE.get(name, timedelta(hours=6)).total_seconds()
        max_age = timedelta(seconds=float(src.get("max_age_s") or default))
        if not success or now - datetime.fromisoformat(success) > max_age:
            stale.append(name)
    if enabled and len(stale) == len(enabled):
        return False, "every enabled source is stale: " + ", ".join(stale)
    if stale:
        return True, "degraded: stale " + ", ".join(stale)
    return True, "ok"
