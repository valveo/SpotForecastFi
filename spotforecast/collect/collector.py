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
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import Engine

from spotforecast.archive import raw_store
from spotforecast.archive.archiver import next_run
from spotforecast.collectors.entsoe import AREAS, EntsoeClient, EntsoeError, format_period
from spotforecast.collectors.fingrid import FingridClient, FingridError
from spotforecast.collectors.fingrid_datasets import DATASETS, OBSERVATION_DATASETS
from spotforecast.config import ConfigError, env_int
from spotforecast.ingest import fingrid as fingrid_ingest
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
        if not fingrid and not entsoe:
            raise ConfigError("set FINGRID_API_KEY and/or ENTSOE_API_TOKEN in .env")
        return cls(
            fingrid_api_key=fingrid,
            entsoe_token=entsoe,
            archive_dir=Path(env.get("ARCHIVE_DIR", "/data/archive")),
            raw_dir=Path(env.get("RAW_DIR", "/data/raw")),
            price_areas=areas,
            interval_minutes=env_int(env, "COLLECT_INTERVAL_MINUTES", 15, minimum=1),
            raw_retention_days=env_int(env, "RAW_RETENTION_DAYS", 90),
            observation_lookback_hours=env_int(env, "OBSERVATION_LOOKBACK_HOURS", 48, minimum=1),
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
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.fingrid = fingrid
        self.entsoe = entsoe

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

    def backfill(self, since: date, until: date, what: set[str]) -> None:
        """Fetch history in chunks. Safe to rerun: every write is idempotent."""
        start, end = local_day_start(since), local_day_start(until)
        if "prices" in what:
            for a, b in chunks(start, end, timedelta(days=90)):
                log.info("prices %s..%s: %d row(s)", a.date(), b.date(), self.fetch_prices(a, b))
        if "observations" in what:
            # 20 000 rows a page is about 200 days of 15-minute data.
            for a, b in chunks(start, end, timedelta(days=180)):
                log.info("observations %s..%s: %d row(s)", a.date(), b.date(), self.fetch_observations(a, b))
