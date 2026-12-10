"""Phase 0 forecast archiver.

Every interval it snapshots the Fingrid forecast datasets listed in the
settings and writes the raw responses to disk. Fingrid's API serves only the
latest version of a forecast, so these snapshots are the only way to know
later what the forecast looked like at a given decision time (PLAN.md 8).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from spotforecast.archive import raw_store
from spotforecast.collectors.fingrid import FingridClient, FingridError
from spotforecast.config import ArchiverSettings

log = logging.getLogger(__name__)


def window(now: datetime, lookback_hours: int, lookahead_hours: int) -> tuple[datetime, datetime]:
    hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return hour - timedelta(hours=lookback_hours), hour + timedelta(hours=lookahead_hours)


def run_cycle(settings: ArchiverSettings, client: FingridClient, now: datetime) -> dict:
    """Snapshot every dataset once. One failing dataset does not stop the others."""
    start, end = window(now, settings.lookback_hours, settings.lookahead_hours)
    status = raw_store.read_status(settings.archive_dir)
    last_success = status.get("last_success", {})
    last_error = status.get("last_error", {})
    coverage = status.get("coverage_until", {})
    ok = empty = 0
    for dataset_id in settings.datasets:
        key = str(dataset_id)
        try:
            pages = client.dataset_data(dataset_id, start, end)
            for number, page in enumerate(pages, start=1):
                raw_store.write_page(settings.archive_dir, page, number, now)
            data = [row for p in pages for row in (p.json().get("data") or [])]
        except (FingridError, ValueError, OSError) as exc:
            log.error("dataset %s failed: %s", dataset_id, exc)
            last_error[key] = {"at": now.isoformat(), "error": str(exc)}
            continue
        # The raw pages are kept either way, but an empty answer is not fresh data:
        # it must not refresh last_success or keep the health check green.
        if not data:
            empty += 1
            log.warning("dataset %s returned no rows for %s..%s", dataset_id, start, end)
            last_error[key] = {"at": now.isoformat(), "error": "no rows"}
            continue
        ok += 1
        last_success[key] = now.isoformat()
        last_error.pop(key, None)
        ends = [r["endTime"] for r in data if isinstance(r, dict) and r.get("endTime")]
        if ends:
            coverage[key] = max(ends)
        log.info(
            "dataset %s: %d rows, %d page(s), until %s", dataset_id, len(data), len(pages), coverage.get(key)
        )

    removed = raw_store.prune(settings.archive_dir, settings.retention_days, now.date())
    if removed:
        log.info("pruned %d old day folder(s)", removed)
    status = {
        "last_cycle_at": now.isoformat(),
        "last_cycle_ok": ok,
        "last_cycle_empty": empty,
        "last_cycle_failed": len(settings.datasets) - ok,
        "interval_minutes": settings.interval_minutes,
        "last_success": last_success,
        "last_error": last_error,
        # Latest endTime per dataset: how far ahead the archived forecast reaches.
        "coverage_until": coverage,
    }
    raw_store.write_status(settings.archive_dir, status)
    return status


def next_run(now: datetime, interval_minutes: int, offset_s: int) -> datetime:
    """Next interval boundary plus offset, so runs land just after Fingrid updates."""
    step = interval_minutes * 60
    epoch = int(now.timestamp())
    boundary = (epoch - offset_s) // step * step + step + offset_s
    return datetime.fromtimestamp(boundary, tz=UTC)


def run_forever(
    settings: ArchiverSettings,
    client: FingridClient,
    stop: threading.Event,
    *,
    offset_s: int = 120,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    log.info(
        "archiver started: datasets %s every %d min into %s",
        ",".join(map(str, settings.datasets)),
        settings.interval_minutes,
        settings.archive_dir,
    )
    while not stop.is_set():
        try:
            run_cycle(settings, client, clock())
        except Exception:  # keep archiving even if one cycle breaks unexpectedly
            log.exception("archive cycle failed")
        wake = next_run(clock(), settings.interval_minutes, offset_s)
        stop.wait(max((wake - clock()).total_seconds(), 1.0))
    log.info("archiver stopped")


def is_healthy(settings_dir_status: dict, now: datetime, interval_minutes: int) -> tuple[bool, str]:
    last = settings_dir_status.get("last_cycle_at")
    if not last:
        return False, "no archive cycle has completed yet"
    age = now - datetime.fromisoformat(last)
    if age > timedelta(minutes=2 * interval_minutes + 5):
        return False, f"last cycle {age} ago"
    if settings_dir_status.get("last_cycle_ok", 0) == 0:
        return False, "every dataset failed or was empty in the last cycle"
    return True, "ok"
