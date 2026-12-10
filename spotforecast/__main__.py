"""Command line entry point: python -m spotforecast <command>."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from datetime import UTC, datetime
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
    p_migrate = sub.add_parser("migrate", help="apply database migrations")
    p_migrate.add_argument("revision", nargs="?", default="head")
    p_migrate.set_defaults(func=cmd_migrate)
    args = parser.parse_args(argv)
    _setup_logging()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
