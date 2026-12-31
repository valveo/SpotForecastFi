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
    from spotforecast.logutil import setup_logging

    setup_logging()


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


def cmd_healthcheck(args: argparse.Namespace) -> int:
    if args.collector:
        from spotforecast.collect.collector import is_healthy

        raw = Path(os.environ.get("RAW_DIR", "/data/raw"))
        ok, reason = is_healthy(raw_store.read_status(raw), datetime.now(UTC))
        print(reason)
        return 0 if ok else 1
    root = Path(os.environ.get("ARCHIVE_DIR", "/data/archive"))
    interval = int(os.environ.get("ARCHIVE_INTERVAL_MINUTES", "15") or 15)
    ok, reason = archiver.is_healthy(raw_store.read_status(root), datetime.now(UTC), interval)
    print(reason)
    return 0 if ok else 1


def _collector():
    from spotforecast.collect.collector import Collector, CollectorSettings
    from spotforecast.collectors.elering import EleringClient
    from spotforecast.collectors.entsoe import EntsoeClient
    from spotforecast.collectors.openmeteo import SINGLE_RUNS_URL, OpenMeteoClient
    from spotforecast.db.session import make_engine

    settings = CollectorSettings.from_env()
    fingrid = FingridClient(settings.fingrid_api_key) if settings.fingrid_api_key else None
    entsoe = EntsoeClient(settings.entsoe_token) if settings.entsoe_token else None
    if fingrid is None:
        logging.warning("FINGRID_API_KEY not set: realised Fingrid values are not collected")
    if entsoe is None:
        logging.warning(
            "ENTSOE_API_TOKEN not set: SE1/SE3 prices and outages are not collected%s",
            "; FI and EE prices come from Elering" if settings.elering_enabled else "",
        )
    weather = OpenMeteoClient(
        os.environ.get("OPEN_METEO_BASE_URL") or SINGLE_RUNS_URL,
        api_key=os.environ.get("OPEN_METEO_API_KEY") or None,
    )
    elering = EleringClient() if settings.elering_enabled else None
    return Collector(settings, make_engine(), fingrid, entsoe, weather, elering)


def cmd_collect(args: argparse.Namespace) -> int:
    try:
        collector = _collector()
    except ConfigError as exc:
        logging.error("%s", exc)
        return 2
    if args.once:
        results = collector.run_cycle(datetime.now(UTC))
        failed = [name for name, r in results.items() if r.status == "failed"]
        for name, r in results.items():
            print(f"{name}: {r.status}, {r.rows} row(s)" + (f" ({r.error})" if r.error else ""))
        # Disabled sources (no key configured) are not failures.
        return 1 if failed else 0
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
    failures = collector.backfill(
        args.since,
        until,
        what,
        weather_runs_per_day=args.weather_runs_per_day or None,
        wait_for_quota=args.wait_for_quota,
        newest_first=args.newest_first,
        run_hours=tuple(args.run_hours) if args.run_hours else None,
    )
    if failures:
        logging.error("backfill incomplete, %d failure(s); rerun to fetch the rest:", len(failures))
        for failure in failures:
            logging.error("  %s", failure)
        return 1
    return 0


def _backtest_models(args, hourly, engine):
    """Name -> forecaster for every model given on the command line."""
    from functools import partial

    from spotforecast.models.baselines import BASELINES

    models = {}
    for name in args.models:
        if name in BASELINES:
            models[name] = partial(BASELINES[name], hourly)
        elif name.startswith("weather:"):
            from spotforecast.collect.collector import CollectorSettings
            from spotforecast.evaluation.data import load_feature_data
            from spotforecast.models.weather_model import WeatherModel

            locations = tuple(loc.name for loc in CollectorSettings.from_env().weather_locations)
            model = WeatherModel.load(Path(name.split(":", 1)[1]), locations)
            data = load_feature_data(engine, locations, model.manifest["weather"].get("model", "ecmwf_ifs"))
            models[name] = model.forecaster(data)
        else:
            raise SystemExit(f"unknown model {name!r}: use last-week, median-4w or weather:<model dir>")
    return models


def cmd_backtest(args: argparse.Namespace) -> int:
    import pandas as pd

    from spotforecast.db.session import make_engine
    from spotforecast.evaluation.backtest import compare, run_backtest, summarise
    from spotforecast.evaluation.data import load_prices
    from spotforecast.models.weather_model import OFFSETS
    from spotforecast.timeutil import to_hourly

    engine = make_engine()
    raw = load_prices(engine, args.area)
    if raw.empty:
        logging.error("no prices for %s in the database; run backfill --only prices first", args.area)
        return 1
    hourly = to_hourly(raw)
    pd.set_option("display.width", 200)
    all_results = {}
    for name, model in _backtest_models(args, hourly, engine).items():
        results = run_backtest(model, hourly, raw, args.since, args.until, offsets=OFFSETS)
        all_results[name] = results
        print(f"\n== {name} ({args.since}..{args.until}) ==")
        print(summarise(results).round(3).to_string())
        if args.csv:
            results.assign(model=name).to_csv(
                args.csv, mode="a", index=False, header=not Path(args.csv).exists()
            )
    if len(all_results) > 1:
        print("\n== all models on the days every model scored (common_days) ==")
        for name, table in compare(all_results).items():
            print(f"\n-- {name} --")
            print(table.round(3).to_string())
    return 0


def cmd_train(args: argparse.Namespace) -> int:
    from functools import partial

    import pandas as pd

    from spotforecast.collect.collector import CollectorSettings
    from spotforecast.db.session import make_engine
    from spotforecast.evaluation.backtest import compare, run_backtest
    from spotforecast.evaluation.data import load_feature_data, load_prices
    from spotforecast.models.baselines import BASELINES
    from spotforecast.models.weather_model import OFFSETS, train, training_rows
    from spotforecast.timeutil import HELSINKI

    settings = CollectorSettings.from_env()
    locations = tuple(loc.name for loc in settings.weather_locations)
    engine = make_engine()
    data = load_feature_data(engine, locations, settings.weather_model)
    if data.prices["FI"].empty or not data.has_weather:
        logging.error("need FI prices and weather runs; run backfill first")
        return 1
    test_first = args.until - timedelta(days=args.test_days - 1)
    valid_first = test_first - timedelta(days=args.valid_days)
    logging.info(
        "train ..%s, validate %s..%s, locked test %s..%s",
        valid_first - timedelta(days=1),
        valid_first,
        test_first - timedelta(days=1),
        test_first,
        args.until,
    )
    rows = training_rows(data, args.since, test_first - timedelta(days=1))
    valid_from = pd.Timestamp(datetime.combine(valid_first, datetime.min.time()), tz=HELSINKI).tz_convert(
        "UTC"
    )
    weather_meta = {"model": settings.weather_model, "variables": list(settings.weather_variables)}
    model = train(rows, locations, valid_from, weather_meta, target=args.target)

    raw = load_prices(engine, "FI")
    hourly = data.prices["FI"]
    candidates = {"weather": model.forecaster(data)} | {
        name: partial(fn, hourly) for name, fn in BASELINES.items()
    }
    metrics = {}
    pd.set_option("display.width", 200)
    results = {
        name: run_backtest(fc, hourly, raw, test_first, args.until, offsets=OFFSETS)
        for name, fc in candidates.items()
    }
    # Every candidate is scored on the same days, with its own coverage alongside.
    for name, summary in compare(results).items():
        metrics[name] = {str(k): v for k, v in summary.round(4).to_dict(orient="index").items()}
        print(f"\n== {name}: locked test {test_first}..{args.until} ==")
        print(summary.round(3).to_string())
    model.manifest["metrics"] = {
        "test_from": str(test_first),
        "test_until": str(args.until),
        "by_model": metrics,
    }
    # Diagnostic only, not part of acceptance: the same model with a level correction
    # from its own recent D+1 errors (spotforecast.models.bias).
    from spotforecast.models.bias import WINDOW_DAYS, debiased

    variant = run_backtest(
        debiased(candidates["weather"], hourly), hourly, raw, test_first, args.until, offsets=OFFSETS
    )
    summary = compare(results | {"weather-debiased": variant})["weather-debiased"]
    model.manifest["metrics"]["variants"] = {
        "weather-debiased": {str(k): v for k, v in summary.round(4).to_dict(orient="index").items()}
        | {"window_days": WINDOW_DAYS}
    }
    print(f"\n== weather-debiased ({WINDOW_DAYS}-day D+1 level correction, diagnostic) ==")
    print(summary.round(3).to_string())
    # The forecaster also recalibrates the P10-P90 band from recent errors; show its
    # coverage on the locked test period next to the model's own band.
    from spotforecast.features.weather_model import build_features
    from spotforecast.models.bias import MODES, band_coverage

    def band(issued, hours):
        return model.predict(build_features(data, issued, hours))

    variants: dict[str, tuple] = {
        f"{mode}-{days}d": (mode, days) for mode in MODES for days in (7, WINDOW_DAYS)
    }
    variants |= {f"shift-{WINDOW_DAYS}d-anchor{tau}h": ("shift", WINDOW_DAYS, tau) for tau in (6, 24)}
    variants |= {f"linear-7d-anchor{tau}h": ("linear", 7, tau) for tau in (6, 24)}
    bands = band_coverage(band, hourly, test_first, args.until, OFFSETS, variants)
    model.manifest["metrics"]["variants"]["band"] = bands
    cols = (
        "coverage",
        "width_eur_mwh",
        "mae_eur_mwh",
        "bias_eur_mwh",
        "peak_error_eur_mwh",
        "start_mae_eur_mwh",
    )
    for name, per in bands.items():
        print(f"\n== recent-error calibration {name} (P10-P90 target 0.80; peak = 3 dearest hours) ==")
        print(pd.DataFrame({c: {o: v[c] for o, v in per.items()} for c in cols}).to_string())
    from spotforecast.evaluation.acceptance import acceptance_manifest, full_report

    model.manifest["acceptance"] = acceptance_manifest(model.manifest["metrics"])
    print("\n" + full_report(model.manifest["metrics"]))
    model.manifest["price_sources"] = _price_sources(engine)
    out = Path(args.out or f"/data/models/local-{datetime.now(UTC):%Y%m%dT%H%M}")
    model.save(out)
    print(f"\nsaved {out}")
    return 0


def _price_sources(engine) -> dict[str, int]:
    """Rows of FI prices per source that the model's data came from."""
    from sqlalchemy import text

    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT source, count(*) FROM best_market_prices WHERE area = 'FI' GROUP BY source")
        ).all()
    return {source: count for source, count in rows}


def cmd_package_model(args: argparse.Namespace) -> int:
    import json

    from spotforecast.models.release import package
    from spotforecast.models.weather_model import MANIFEST_FILE, ModelError

    model_dir = Path(args.model_dir)
    manifest = json.loads((model_dir / MANIFEST_FILE).read_text(encoding="utf-8"))
    sources = manifest.get("price_sources", {})
    if set(sources) - {"entsoe"}:
        logging.warning(
            "this model was trained partly on prices from %s; check those sources' terms "
            "before publishing it",
            ", ".join(sorted(set(sources) - {"entsoe"})),
        )
    from spotforecast.evaluation.acceptance import evaluate, full_report

    acceptance = evaluate(manifest.get("metrics"))
    print(full_report(manifest.get("metrics")))
    if not acceptance.accepted and not args.force:
        logging.error("model does not beat the baselines on its test set; --force to package anyway")
        return 1
    try:
        path = package(model_dir, Path(args.out))
    except (ModelError, OSError, ValueError, KeyError) as exc:
        logging.error("cannot package %s: %s", model_dir, exc)
        return 1
    from spotforecast.evaluation.acceptance import release_notes

    notes = path.with_name(path.name.removesuffix(".tar.gz") + ".md")
    notes.write_text(release_notes(manifest, path.name), encoding="utf-8")
    print(path)
    print(f"{notes} (paste into the release description)")
    return 0


def cmd_verify_model(args: argparse.Namespace) -> int:
    import tempfile

    from spotforecast.models.release import ReleaseError, extract, verify_signature
    from spotforecast.models.weather_model import ModelError, WeatherModel

    archive = Path(args.archive)
    if args.bundle and not args.tag:
        logging.error("--bundle needs --tag (the release tag it was signed for)")
        return 2
    try:
        if args.bundle:
            verify_signature(archive, Path(args.bundle), args.repo, args.tag)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "model"
            extract(archive, target)
            model = WeatherModel.load(target)
    except (ReleaseError, ModelError, OSError, ValueError, KeyError) as exc:
        logging.error("%s: %s", archive.name, exc)
        return 1
    print(
        f"{archive.name}: ok, cutoff {model.manifest['training_cutoff']}, sha256 {model.manifest['sha256']}"
    )
    from spotforecast.evaluation.acceptance import evaluate, full_report

    acceptance = evaluate(model.manifest.get("metrics"))
    print(full_report(model.manifest.get("metrics")))
    if args.require_accepted and not acceptance.accepted:
        logging.error("%s: not accepted for release", archive.name)
        return 1
    return 0


def cmd_update_models(args: argparse.Namespace) -> int:
    from spotforecast.models.release import ReleaseError
    from spotforecast.models.updater import Updater, UpdaterSettings

    try:
        settings = UpdaterSettings.from_env()
    except ValueError as exc:
        logging.error("bad model updater setting: %s", exc)
        return 2
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if not settings.enabled:
        logging.info("MODEL_UPDATES is off: prebuilt models are not fetched")
        if not args.once:
            stop.wait()  # stay up quietly, so the restart policy does not loop
        return 0
    updater = Updater(settings)
    try:
        if args.once:
            try:
                updater.update()
            except (ReleaseError, OSError, ValueError) as exc:
                logging.error("model update failed: %s", exc)
                return 1
            return 0
        updater.run_forever(stop)
        return 0
    finally:
        updater.close()


def _forecaster_settings():
    from spotforecast.collect.collector import CollectorSettings
    from spotforecast.forecast.service import ForecasterSettings

    collector = CollectorSettings.from_env()
    pinned = os.environ.get("MODEL_DIR", "").strip()
    return ForecasterSettings(
        models_dir=Path(os.environ.get("MODELS_DIR", "/data/models")),
        model_dir=Path(pinned) if pinned else None,
        locations=tuple(loc.name for loc in collector.weather_locations),
        weather_model=collector.weather_model,
        level_correction_days=int(os.environ.get("LEVEL_CORRECTION_DAYS", "14") or 0),
        level_correction_mode=_correction_mode(),
        anchor_tau_hours=float(os.environ.get("LEVEL_ANCHOR_HOURS", "0") or 0),
        continuity_tau_hours=float(os.environ.get("LEVEL_CONTINUITY_HOURS", "0") or 0),
    )


def _correction_mode() -> str:
    from spotforecast.models.bias import MODES

    mode = os.environ.get("LEVEL_CORRECTION_MODE", "linear").strip() or "linear"
    if mode not in MODES:
        raise ConfigError(f"LEVEL_CORRECTION_MODE must be one of {', '.join(MODES)}")
    return mode


def cmd_forecast(args: argparse.Namespace) -> int:
    from spotforecast.db.session import make_engine
    from spotforecast.forecast import service

    try:
        settings = _forecaster_settings()
    except ConfigError as exc:
        logging.error("%s", exc)
        return 2
    engine = make_engine()
    if args.once:
        service.run_once(engine, settings)
        return 0
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    service.run_forever(engine, settings, stop)
    return 0


def cmd_api(_: argparse.Namespace) -> int:
    from spotforecast.api.app import main as api_main

    api_main()
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    from spotforecast.db.session import API_ROLE, ensure_api_role, make_engine, upgrade

    upgrade(args.revision)
    logging.info("database schema at %s", args.revision)
    password = os.environ.get("API_DB_PASSWORD", "").strip()
    if password:
        ensure_api_role(make_engine(), password)
        logging.info("API role %s is up to date", API_ROLE)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spotforecast")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_archive = sub.add_parser("archive", help="snapshot Fingrid forecasts to disk (phase 0)")
    p_archive.add_argument("--once", action="store_true", help="run one cycle and exit")
    p_archive.set_defaults(func=cmd_archive)
    p_health = sub.add_parser("healthcheck", help="exit 0 if the archiver (or --collector) is fresh")
    p_health.add_argument("--collector", action="store_true", help="check the collector instead")
    p_health.set_defaults(func=cmd_healthcheck)
    p_collect = sub.add_parser("collect", help="collect current data into the database (phase 2)")
    p_collect.add_argument("--once", action="store_true", help="run one cycle and exit")
    p_collect.set_defaults(func=cmd_collect)
    p_backfill = sub.add_parser("backfill", help="fetch history into the database")
    p_backfill.add_argument("--since", type=date.fromisoformat, required=True, help="first day, YYYY-MM-DD")
    p_backfill.add_argument("--until", type=date.fromisoformat, help="day after the last, default D+2")
    p_backfill.add_argument("--only", choices=["prices", "observations", "weather", "outages"])
    p_backfill.add_argument(
        "--weather-runs-per-day",
        type=int,
        default=600,
        help="weather requests per UTC day (each is about 11 Open-Meteo calls of the free 10 000); "
        "0 = no cap. Leaves room for live collection",
    )
    p_backfill.add_argument(
        "--wait-for-quota",
        action="store_true",
        help="at the cap or the API's limit, wait for the next hour/day instead of stopping",
    )
    p_backfill.add_argument(
        "--newest-first",
        action="store_true",
        help="fetch weather runs from the latest back to --since (recent history is usable sooner)",
    )
    p_backfill.add_argument(
        "--run-hours",
        type=int,
        nargs="+",
        choices=[0, 6, 12, 18],
        help="only these UTC weather runs, e.g. '--run-hours 0': training decides at 10:00 local "
        "and uses the 00 UTC run, so this gets a trainable history for a quarter of the quota",
    )
    p_backfill.set_defaults(func=cmd_backfill)
    p_backtest = sub.add_parser("backtest", help="score baseline models on stored prices (phase 3)")
    p_backtest.add_argument("--since", type=date.fromisoformat, required=True, help="first decision day")
    p_backtest.add_argument("--until", type=date.fromisoformat, required=True, help="last decision day")
    p_backtest.add_argument("--area", default="FI")
    p_backtest.add_argument(
        "--models", nargs="+", default=["last-week", "median-4w"], help="last-week, median-4w, weather:<dir>"
    )
    p_backtest.add_argument("--csv", help="append per-day results to this CSV file")
    p_backtest.set_defaults(func=cmd_backtest)
    p_train = sub.add_parser("train", help="train the WeatherModel and score it on a locked test period")
    p_train.add_argument("--since", type=date.fromisoformat, required=True, help="first decision day")
    p_train.add_argument("--until", type=date.fromisoformat, required=True, help="last decision day")
    p_train.add_argument("--test-days", type=int, default=90)
    p_train.add_argument("--valid-days", type=int, default=60)
    p_train.add_argument("--out", help="model directory, default /data/models/local-<time>")
    p_train.add_argument(
        "--target",
        choices=["level", "residual", "scaled"],
        default="level",
        help="level: the price itself; residual: its deviation from the 4-week median of the same "
        "hour (robust to level shifts between training and use); scaled: that deviation divided by "
        "yesterday's price range (the swing follows current volatility)",
    )
    p_train.set_defaults(func=cmd_train)
    p_package = sub.add_parser("package-model", help="make a release archive of a trained model")
    p_package.add_argument("model_dir")
    p_package.add_argument("--out", default=".", help="output directory")
    p_package.add_argument(
        "--force", action="store_true", help="package even if the model does not beat the baselines"
    )
    p_package.set_defaults(func=cmd_package_model)
    p_verify = sub.add_parser("verify-model", help="check a model archive (and its Sigstore bundle)")
    p_verify.add_argument("archive")
    p_verify.add_argument("--bundle", help="Sigstore bundle; without it only the contents are checked")
    p_verify.add_argument("--repo", default="valveo/SpotForecastFi")
    p_verify.add_argument("--tag", help="release tag the bundle was made for")
    p_verify.add_argument(
        "--require-accepted",
        action="store_true",
        help="fail unless the model beat the baselines on its locked test set (PLAN.md section 9)",
    )
    p_verify.set_defaults(func=cmd_verify_model)
    p_update = sub.add_parser("update-models", help="install signed prebuilt models from GitHub Releases")
    p_update.add_argument("--once", action="store_true", help="check once and exit")
    p_update.set_defaults(func=cmd_update_models)
    p_forecast = sub.add_parser("forecast", help="hourly price forecasts into the database (phase 4)")
    p_forecast.add_argument("--once", action="store_true", help="forecast once and exit")
    p_forecast.set_defaults(func=cmd_forecast)
    p_api = sub.add_parser("api", help="serve the REST API and chart page")
    p_api.set_defaults(func=cmd_api)
    p_migrate = sub.add_parser("migrate", help="apply database migrations")
    p_migrate.add_argument("revision", nargs="?", default="head")
    p_migrate.set_defaults(func=cmd_migrate)
    args = parser.parse_args(argv)
    _setup_logging()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
