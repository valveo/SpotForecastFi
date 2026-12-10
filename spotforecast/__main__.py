"""Command line entry point: python -m spotforecast <command>."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from spotforecast import __version__
from spotforecast.archive import archiver, raw_store
from spotforecast.collectors.fingrid import FingridClient
from spotforecast.config import ArchiverSettings, ConfigError


def _setup_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full request URLs at INFO; keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_archive(args: argparse.Namespace) -> int:
    try:
        settings = ArchiverSettings.from_env()
    except ConfigError as exc:
        logging.error("%s", exc)
        return 2
    with FingridClient(settings.fingrid_api_key, settings.fingrid_base_url) as client:
        if args.once:
            status = archiver.run_cycle(settings, client, datetime.now(UTC))
            return 0 if status["last_cycle_failed"] == 0 else 1
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        archiver.run_forever(settings, client, stop)
    return 0


def cmd_healthcheck(_: argparse.Namespace) -> int:
    root = Path(os.environ.get("ARCHIVE_DIR", "/data/archive"))
    interval = int(os.environ.get("ARCHIVE_INTERVAL_MINUTES", "15") or 15)
    ok, reason = archiver.is_healthy(raw_store.read_status(root), datetime.now(UTC), interval)
    print(reason)
    return 0 if ok else 1


def _collector():
    from spotforecast.collect.collector import Collector, CollectorSettings
    from spotforecast.collectors.entsoe import EntsoeClient
    from spotforecast.collectors.openmeteo import SINGLE_RUNS_URL, OpenMeteoClient
    from spotforecast.db.session import make_engine

    settings = CollectorSettings.from_env()
    fingrid = FingridClient(settings.fingrid_api_key) if settings.fingrid_api_key else None
    entsoe = EntsoeClient(settings.entsoe_token) if settings.entsoe_token else None
    if fingrid is None:
        logging.warning("FINGRID_API_KEY not set: realised Fingrid values are not collected")
    if entsoe is None:
        logging.warning("ENTSOE_API_TOKEN not set: day-ahead prices are not collected")
    weather = OpenMeteoClient(
        os.environ.get("OPEN_METEO_BASE_URL") or SINGLE_RUNS_URL,
        api_key=os.environ.get("OPEN_METEO_API_KEY") or None,
    )
    return Collector(settings, make_engine(), fingrid, entsoe, weather)


def cmd_collect(args: argparse.Namespace) -> int:
    try:
        collector = _collector()
    except ConfigError as exc:
        logging.error("%s", exc)
        return 2
    if args.once:
        collector.run_cycle(datetime.now(UTC))
        return 0
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    collector.run_forever(stop)
    return 0


def cmd_backfill(args: argparse.Namespace) -> int:
    try:
        collector = _collector()
    except ConfigError as exc:
        logging.error("%s", exc)
        return 2
    what = {args.only} if args.only else {"prices", "observations", "weather", "outages"}
    until = args.until or (datetime.now(UTC).date() + timedelta(days=2))
    collector.backfill(args.since, until, what)
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    from functools import partial

    import pandas as pd

    from spotforecast.db.session import make_engine
    from spotforecast.evaluation.backtest import run_backtest, summarise
    from spotforecast.evaluation.data import load_prices
    from spotforecast.models.baselines import BASELINES
    from spotforecast.timeutil import to_hourly

    raw = load_prices(make_engine(), args.area)
    if raw.empty:
        logging.error("no prices for %s in the database; run backfill --only prices first", args.area)
        return 1
    hourly = to_hourly(raw)
    pd.set_option("display.width", 200)
    for name in args.models:
        results = run_backtest(partial(BASELINES[name], hourly), hourly, raw, args.since, args.until)
        print(f"\n== {name} ({args.since}..{args.until}) ==")
        print(summarise(results).round(3).to_string())
        if args.csv:
            results.assign(model=name).to_csv(
                args.csv, mode="a", index=False, header=not Path(args.csv).exists()
            )
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    from spotforecast.db.session import upgrade

    upgrade(args.revision)
    logging.info("database schema at %s", args.revision)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spotforecast")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_archive = sub.add_parser("archive", help="snapshot Fingrid forecasts to disk (phase 0)")
    p_archive.add_argument("--once", action="store_true", help="run one cycle and exit")
    p_archive.set_defaults(func=cmd_archive)
    p_health = sub.add_parser("healthcheck", help="exit 0 if the archiver is fresh")
    p_health.set_defaults(func=cmd_healthcheck)
    p_collect = sub.add_parser("collect", help="collect current data into the database (phase 2)")
    p_collect.add_argument("--once", action="store_true", help="run one cycle and exit")
    p_collect.set_defaults(func=cmd_collect)
    p_backfill = sub.add_parser("backfill", help="fetch history into the database")
    p_backfill.add_argument("--since", type=date.fromisoformat, required=True, help="first day, YYYY-MM-DD")
    p_backfill.add_argument("--until", type=date.fromisoformat, help="day after the last, default D+2")
    p_backfill.add_argument("--only", choices=["prices", "observations", "weather", "outages"])
    p_backfill.set_defaults(func=cmd_backfill)
    p_backtest = sub.add_parser("backtest", help="score baseline models on stored prices (phase 3)")
    p_backtest.add_argument("--since", type=date.fromisoformat, required=True, help="first decision day")
    p_backtest.add_argument("--until", type=date.fromisoformat, required=True, help="last decision day")
    p_backtest.add_argument("--area", default="FI")
    p_backtest.add_argument("--models", nargs="+", default=["last-week", "median-4w"])
    p_backtest.add_argument("--csv", help="append per-day results to this CSV file")
    p_backtest.set_defaults(func=cmd_backtest)
    p_migrate = sub.add_parser("migrate", help="apply database migrations")
    p_migrate.add_argument("revision", nargs="?", default="head")
    p_migrate.set_defaults(func=cmd_migrate)
    args = parser.parse_args(argv)
    _setup_logging()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
