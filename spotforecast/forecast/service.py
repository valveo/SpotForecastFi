"""Hourly forecasting job (PLAN.md 5 and 6).

Forecasts every hour from the end of the confirmed prices up to 72 h ahead, and
further, up to the end of D+5, where the WeatherModel was accepted for that lead
day and a weather run reaches the hour. Within 72 h, hours the model cannot cover
fall back to the 4-week median baseline, marked degraded; beyond 72 h there is no
fallback: those hours are simply not forecast. Hours that even the baseline cannot
cover are stored as unavailable with null prices, never as made-up numbers.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import Engine, select, text, update
from sqlalchemy.dialects.postgresql import insert

from spotforecast.db.models import ModelVersion, PriceForecast
from spotforecast.evaluation.acceptance import accepted_offsets
from spotforecast.evaluation.data import load_feature_data
from spotforecast.features.weather_model import FeatureData, build_features
from spotforecast.models.baselines import median_4_weeks, same_hour_last_week
from spotforecast.models.release import RELEASE_DIR_PREFIX, RELEASE_INFO, release_dirs
from spotforecast.models.weather_model import MANIFEST_FILE, ModelError, WeatherModel, has_weather
from spotforecast.timeutil import HELSINKI

log = logging.getLogger(__name__)
BASELINE_VERSION = "baseline-median-4w"
HORIZON_HOURS = 72
MAX_OFFSET = 5  # D+5
# Lead days a model without per-day acceptance (trained before it existed) may forecast.
LEGACY_OFFSETS = (1, 2, 3)


@dataclass(frozen=True)
class ForecasterSettings:
    models_dir: Path = Path("/data/models")
    model_dir: Path | None = None  # pin one model; default: see model_candidates
    locations: tuple[str, ...] = ()
    weather_model: str = "ecmwf_ifs"
    horizon_hours: int = HORIZON_HOURS


def _local_order(directory: Path) -> tuple[int, str]:
    """Sort key for local models: accepted before unknown before rejected, then newest
    `trained_at`. The directory name plays no part, so `train --out <any name>` cannot
    promote a model just by sorting high."""
    try:
        manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (0, "")
    accepted = (manifest.get("acceptance") or {}).get("accepted")
    rank = {True: 2, None: 1, False: 0}.get(accepted, 1)
    return (rank, str(manifest.get("trained_at", "")))


def model_candidates(settings: ForecasterSettings) -> list[Path]:
    """MODEL_DIR if set; else signed release models (newest first), then local ones.

    A local model is used only when no release model loads, or when MODEL_DIR pins it.
    Among local models, one that passed the acceptance check comes first, then the
    newest by training time; a model that failed it is used only if nothing else loads.
    """
    if settings.model_dir:
        return [settings.model_dir]
    releases = release_dirs(settings.models_dir)
    local = sorted(
        (
            p.parent
            for p in settings.models_dir.glob(f"*/{MANIFEST_FILE}")
            if not p.parent.name.startswith((RELEASE_DIR_PREFIX, "."))
        ),
        key=_local_order,
        reverse=True,
    )
    return [*releases, *local]


def find_model(settings: ForecasterSettings) -> WeatherModel | None:
    for directory in model_candidates(settings):
        try:
            model = WeatherModel.load(directory, settings.locations)
        except (ModelError, OSError, ValueError, KeyError) as exc:
            log.warning("skip model %s: %s", directory, exc)
            continue
        model.manifest["_dir"] = str(directory)
        info = directory / RELEASE_INFO
        if info.exists():
            model.manifest["release"] = json.loads(info.read_text(encoding="utf-8"))
        return model
    return None


def model_version(model: WeatherModel) -> str:
    return f"weather-{model.manifest['sha256'][:12]}"


def target_hours(
    confirmed_until: pd.Timestamp | None, now: pd.Timestamp, horizon_hours: int
) -> pd.DatetimeIndex:
    now = _utc(now)
    start = now.floor("h")  # the current hour too, when its price is missing
    if confirmed_until is not None and _utc(confirmed_until) > start:
        start = _utc(confirmed_until).ceil("h")
    end = now.floor("h") + pd.Timedelta(hours=horizon_hours + 1)
    return pd.date_range(start, end, freq="h", inclusive="left")


def _utc(ts: pd.Timestamp) -> pd.Timestamp:
    """One UTC flavour: database drivers return Etc/UTC, pandas uses UTC."""
    return ts.tz_convert("UTC").tz_localize(None).tz_localize("UTC")


def model_offsets(model: WeatherModel) -> set[int]:
    """Lead days the model may forecast (0 = rest of today)."""
    accepted = accepted_offsets(model.manifest)
    return {0, *(LEGACY_OFFSETS if accepted is None else accepted)}


def extended_hours(hours: pd.DatetimeIndex, now: pd.Timestamp, offsets: set[int]) -> pd.DatetimeIndex:
    """`hours` plus the hours up to the end of the furthest allowed lead day (at most D+5)."""
    last = min(max(offsets), MAX_OFFSET)
    if len(hours) == 0 or last <= 0:
        return hours
    end_day = now.tz_convert(HELSINKI).date() + timedelta(days=last + 1)
    end = pd.Timestamp(end_day, tz=HELSINKI).tz_convert("UTC")  # local midnight after the last day
    if end <= hours[-1]:
        return hours
    more = pd.date_range(hours[-1] + pd.Timedelta(hours=1), end, freq="h", inclusive="left")
    return hours.append(more)


def forecast_frame(
    data: FeatureData, model: WeatherModel | None, now: pd.Timestamp, hours: pd.DatetimeIndex
) -> tuple[pd.DataFrame, str]:
    """p10/p50/p90/status per hour and the version that produced the P50.

    `hours` is the baseline horizon (72 h); with a model, hours beyond it that the
    model covers (accepted lead day, weather available) are added.
    """
    fi = data.prices.get("FI", pd.Series(dtype=float))
    base = median_4_weeks(fi, now, hours).fillna(same_hour_last_week(fi, now, hours))
    out = pd.DataFrame({"p10": np.nan, "p50": base, "p90": np.nan, "status": "degraded"}, index=hours)
    version = BASELINE_VERSION
    if model is not None:
        offsets = model_offsets(model)
        all_hours = extended_hours(hours, now, offsets)
        feats = build_features(data, now, all_hours)
        usable = has_weather(feats) & feats["day_offset"].astype(int).isin(offsets)
        if usable.any():
            pred = model.predict(feats[usable])
            version = model_version(model)
            out = out.reindex(all_hours)
            for col in ("p10", "p50", "p90"):
                out.loc[pred.index, col] = pred[col]
            out.loc[pred.index, "status"] = "ok"
            # Beyond the baseline horizon only model hours are kept.
            out = out[out.index.isin(hours) | out.index.isin(pred.index)]
        else:
            log.warning("no weather run covers the horizon; using the baseline")
    out.loc[out["p50"].isna(), "status"] = "unavailable"
    return out, version


def _ensure_version(conn, version: str, model: WeatherModel | None) -> None:
    if model is not None and version != BASELINE_VERSION:
        values = {
            "version": version,
            "origin": "local" if "release" not in model.manifest else "release",
            "model_type": model.manifest["model_type"],
            "training_cutoff": datetime.fromisoformat(model.manifest["training_cutoff"]),
            "feature_schema": model.manifest["feature_schema"],
            "artifact_path": model.manifest.get("_dir", ""),
            "sha256": model.manifest["sha256"],
            # Plus what /status shows: accepted lead days and the band's calibration.
            "metrics": model.manifest.get("metrics", {})
            | {
                "accepted_offsets": sorted(model_offsets(model) - {0}),
                "validation_coverage": model.manifest.get("validation_coverage"),
            },
        }
    else:
        values = {
            "version": version,
            "origin": "local",
            "model_type": "baseline",
            "training_cutoff": datetime(1970, 1, 1, tzinfo=UTC),
            "feature_schema": "none",
            "artifact_path": "",
            "sha256": "",
            "metrics": {},
        }
    conn.execute(insert(ModelVersion).values(**values).on_conflict_do_nothing())
    active = conn.execute(select(ModelVersion.version).where(ModelVersion.active)).scalar()
    if active != version:
        conn.execute(update(ModelVersion).where(ModelVersion.active).values(active=False))
        conn.execute(update(ModelVersion).where(ModelVersion.version == version).values(active=True))
        log.info("active model is now %s", version)


def run_once(engine: Engine, settings: ForecasterSettings, now: datetime | None = None) -> int:
    now_ts = _utc(pd.Timestamp(now or datetime.now(UTC)))
    issued_at = now_ts.floor("h")
    data = load_feature_data(
        engine,
        settings.locations,
        settings.weather_model,
        prices_since=now_ts - pd.Timedelta(days=60),
        weather_since=now_ts - pd.Timedelta(days=3),
    )
    with engine.connect() as conn:
        confirmed_until = conn.execute(
            text("SELECT max(valid_to) FROM market_prices WHERE area = 'FI'")
        ).scalar()
    hours = target_hours(
        pd.Timestamp(confirmed_until) if confirmed_until else None, now_ts, settings.horizon_hours
    )
    if len(hours) == 0:
        return 0
    model = find_model(settings)
    frame, version = forecast_frame(data, model, now_ts, hours)
    with engine.begin() as conn:
        _ensure_version(conn, version, model)
        # Hours the model could not cover are stored under the baseline version.
        for ver, part in frame.groupby(
            frame["status"].eq("ok").map({True: version, False: BASELINE_VERSION})
        ):
            if ver != version:
                _ensure_version_row_only(conn, ver)
            conn.execute(
                insert(PriceForecast).on_conflict_do_nothing(constraint="uq_price_forecasts_key"),
                [
                    {
                        "model_version": ver,
                        "issued_at": issued_at.to_pydatetime(),
                        "valid_from": t.to_pydatetime(),
                        "valid_to": (t + pd.Timedelta(hours=1)).to_pydatetime(),
                        "p10": _num(r.p10),
                        "p50": _num(r.p50),
                        "p90": _num(r.p90),
                        "status": r.status,
                    }
                    for t, r in part.iterrows()
                ],
            )
    log.info(
        "forecast issued %s: %d hours, %d ok, %d degraded, %d unavailable (%s)",
        issued_at.isoformat(),
        len(frame),
        (frame["status"] == "ok").sum(),
        (frame["status"] == "degraded").sum(),
        (frame["status"] == "unavailable").sum(),
        version,
    )
    return len(frame)


def _ensure_version_row_only(conn, version: str) -> None:
    conn.execute(
        insert(ModelVersion)
        .values(
            version=version,
            origin="local",
            model_type="baseline",
            training_cutoff=datetime(1970, 1, 1, tzinfo=UTC),
            feature_schema="none",
            artifact_path="",
            sha256="",
        )
        .on_conflict_do_nothing()
    )


def _num(value) -> float | None:
    return None if value is None or pd.isna(value) else float(value)


def run_forever(
    engine: Engine,
    settings: ForecasterSettings,
    stop: threading.Event,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    log.info("forecaster started")
    while not stop.is_set():
        try:
            run_once(engine, settings, clock())
        except Exception:
            log.exception("forecast failed; the previous forecast stays available")
        now = clock()
        # Run a few minutes after each hour, after the collector's quarter-hour cycle.
        wake = now.replace(minute=7, second=0, microsecond=0)
        if wake <= now:
            wake += timedelta(hours=1)
        stop.wait(max((wake - clock()).total_seconds(), 1.0))
